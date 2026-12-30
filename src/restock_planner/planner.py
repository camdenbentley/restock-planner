"""Demand estimation, stock projection, and purchase recommendations."""

from __future__ import annotations

import math
import statistics
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP
from typing import Optional

from .inputs import Incoming, InputError, Order, Stock, Supplier
from .seasonal import MAX_PROJECTION, Calendar, Forecast, Season, seasonal_stockout

STATUS_ORDER = {
    "critical": 0,
    "reorder": 1,
    "upcoming": 2,
    "ok": 3,
    "overstock": 4,
    "no_sales": 5,
    "discontinued": 6,
}


@dataclass
class Options:
    as_of: date
    lookback: int = 30
    history_start: Optional[date] = None
    lead_time: int = 14
    cover_days: int = 30
    service_level: float = 95.0
    safety_days: Optional[float] = None
    method: str = "average"
    demand_multiplier: float = 1.0
    overstock_days: int = 120
    ahead: int = 0
    include_cancelled: bool = False
    exclude_refunded: bool = False
    budget: Optional[float] = None
    incoming_days: Optional[int] = None
    seasons: list[Season] = field(default_factory=list)
    normalize_seasons: bool = False


@dataclass
class PlanItem:
    sku: str
    name: str
    supplier: str
    status: str
    available: int
    incoming: int
    units_sold: int
    daily_demand: float
    daily_std: float
    trend_pct: Optional[float]
    lead_time_days: int
    cover_days: int
    safety_stock: int
    reorder_point: int
    target_stock: int
    days_of_cover: Optional[float]
    stockout_date: Optional[str]
    reorder_date: Optional[str]
    moq: int
    case_pack: int
    suggested_qty: int = 0
    order_qty: int = 0
    unit_cost: Optional[float] = None
    order_cost: Optional[float] = None
    budget_limited: bool = False


@dataclass
class Plan:
    as_of: str
    window_start: str
    window_days: int
    method: str
    orders_used: int
    orders_excluded: int
    items: list[PlanItem] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    budget: Optional[float] = None

    def summary(self) -> dict:
        counts = Counter(i.status for i in self.items)
        total = sum((Decimal(str(i.order_cost)) for i in self.items if i.order_cost is not None), Decimal("0"))
        return {
            "skus": len(self.items),
            "statuses": {s: counts.get(s, 0) for s in STATUS_ORDER},
            "order_units": sum(i.order_qty for i in self.items),
            "order_cost": float(total.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
            "unpriced_order_skus": sum(1 for i in self.items if i.order_qty and i.unit_cost is None),
            "budget": self.budget,
        }

    def to_dict(self) -> dict:
        d = asdict(self)
        d["summary"] = self.summary()
        return d


def ceil_units(x: float) -> int:
    """Ceil while ignoring tiny floating-point errors such as 3.00000000001."""
    nearest = round(x)
    if abs(x - nearest) < 1e-8:
        return int(nearest)
    return math.ceil(x)


def cost_of(qty: int, unit_cost: Optional[float]) -> Optional[Decimal]:
    if unit_cost is None:
        return None
    return (Decimal(str(unit_cost)) * qty).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def round_order(need: float, moq: int = 1, case_pack: int = 1) -> int:
    if need <= 1e-9:
        return 0
    qty = max(ceil_units(need), moq)
    return ceil_units(qty / case_pack) * case_pack


def validate(o: Options) -> None:
    def check(ok: bool, message: str) -> None:
        if not ok:
            raise InputError(message)

    for name, lo, hi in (
        ("lookback", 1, 3650),
        ("lead_time", 0, 3650),
        ("cover_days", 1, 3650),
        ("overstock_days", 1, 36500),
        ("ahead", 0, 3650),
    ):
        v = getattr(o, name)
        check(isinstance(v, int) and lo <= v <= hi, f"{name} must be an integer from {lo} to {hi}")
    check(math.isfinite(o.service_level) and 50 <= o.service_level <= 99.9,
          "service level must be between 50 and 99.9")
    check(math.isfinite(o.demand_multiplier) and o.demand_multiplier > 0,
          "demand multiplier must be a positive finite number")
    if o.safety_days is not None:
        check(math.isfinite(o.safety_days) and 0 <= o.safety_days <= 3650,
              "safety days must be between 0 and 3650")
    if o.budget is not None:
        check(math.isfinite(o.budget) and o.budget >= 0, "budget must be a non-negative finite number")
    if o.incoming_days is not None:
        check(isinstance(o.incoming_days, int) and 0 <= o.incoming_days <= 3650,
              "incoming days must be between 0 and 3650")
    check(o.method in ("average", "weighted"), "method must be average or weighted")
    if o.history_start is not None:
        check(o.history_start <= o.as_of, "history start cannot be after as-of date")
    if o.normalize_seasons and not o.seasons:
        check(False, "normalizing seasonal history requires seasonal rules")


class SeasonalPlan:
    """Calculate time-dependent safety stock and reorder thresholds."""

    def __init__(self, forecast: Forecast, o: Options, std_base: float, z: float, lead: int, cover: int):
        self.f = forecast
        self.o = o
        self.std_base = std_base
        self.z = z
        self.lead = lead
        self.cover = cover
        self.squares = [0.0]

    def levels(self, day: int) -> tuple[int, int, int]:
        f, lead, cover = self.f, self.lead, self.cover
        end = day + lead + cover
        f.ensure(end)
        if self.o.safety_days is not None:
            safety = ceil_units(f.average(day, end) * self.o.safety_days)
        else:
            if self.std_base and lead and f.daily > 0:
                for i in range(len(self.squares) - 1, day + lead):
                    factor = f.rates[i] / f.daily
                    self.squares.append(self.squares[-1] + factor * factor)
                variance = max(0.0, self.squares[day + lead] - self.squares[day])
                safety = ceil_units(self.z * self.std_base * math.sqrt(variance))
            else:
                safety = 0
        reorder = ceil_units(f.between(day, day + lead) + safety)
        target = ceil_units(f.between(day, end) + safety)
        return safety, reorder, target

    def reorder_time(self, position: float) -> Optional[float]:
        f = self.f
        limit = min(MAX_PROJECTION, date.max.toordinal() - f.as_of.toordinal() - self.lead - self.cover)
        for day in range(max(0, limit) + 1):
            _, reorder, _ = self.levels(day)
            remaining = position - f.at(day)
            if remaining <= reorder:
                return float(day)
            f.ensure(day + 1)
            rate = f.rates[day]
            if rate > 0:
                fraction = (remaining - reorder) / rate
                if fraction < 1:
                    return day + fraction
        return None


def normalized_history(series: list[int], factors: list[float], recent_days: int,
                       method: str, sku: str) -> tuple[float, float]:
    values = [v / factor if factor > 0 else None for v, factor in zip(series, factors)]
    valid = [v for v in values if v is not None]
    if not valid:
        raise InputError(f"SKU '{sku}': every historical day has a zero seasonal multiplier; cannot normalize history")
    average = sum(valid) / len(valid)
    recent_values = [v for v in values[-recent_days:] if v is not None]
    recent = sum(recent_values) / len(recent_values) if recent_values else average
    base = average if method == "average" else 0.5 * average + 0.5 * recent
    std = statistics.pstdev(valid) if len(valid) > 1 else 0.0
    return base, std


def days_until_stockout(available: float, daily: float, receipts: dict[int, int]) -> Optional[float]:
    """Continuous demand; deliveries arrive at the start of their expected day."""
    if daily <= 0:
        return None
    stock = float(available)
    t = 0.0
    pending = sorted(receipts.items())
    i = 0
    while True:
        while i < len(pending) and pending[i][0] <= t:
            stock += pending[i][1]
            i += 1
        if stock <= 1e-9:
            return t
        duration = stock / daily
        if i < len(pending):
            next_t = float(pending[i][0])
            if t + duration <= next_t + 1e-9:
                # Exactly exhausting stock when a delivery arrives is not a stockout.
                if abs(t + duration - next_t) <= 1e-9:
                    t = next_t
                    stock = 0.0
                    continue
                return t + duration
            stock -= daily * (next_t - t)
            t = next_t
        else:
            return t + duration


def add_days(day: date, n: float) -> date:
    try:
        return day + timedelta(days=math.floor(n + 1e-9))
    except OverflowError as exc:
        raise InputError("projected date is outside the supported calendar range") from exc


def build_plan(
    orders: list[Order],
    inventory: dict[str, Stock],
    options: Options,
    suppliers: Optional[dict[str, Supplier]] = None,
    incoming: Optional[list[Incoming]] = None,
    warnings: Optional[list[str]] = None,
) -> Plan:
    o = options
    validate(o)
    suppliers = suppliers or {}
    warn = list(warnings or [])
    start = o.as_of - timedelta(days=o.lookback - 1)
    if o.history_start and o.history_start > start:
        start = o.history_start
    days = (o.as_of - start).days + 1

    sales: dict[str, list[int]] = defaultdict(lambda: [0] * days)
    unknown: Counter = Counter()
    used = excluded = 0
    for order in orders:
        if order.created is None or not (start <= order.created <= o.as_of):
            continue
        if not o.include_cancelled and (order.cancelled or order.financial in ("voided", "cancelled", "canceled")):
            excluded += 1
            continue
        if o.exclude_refunded and order.financial == "refunded":
            excluded += 1
            continue
        used += 1
        idx = (order.created - start).days
        for line in order.lines:
            if line.sku not in inventory:
                unknown[line.sku] += line.quantity
                continue
            sales[line.sku][idx] += line.quantity

    if unknown:
        names = ", ".join(sorted(unknown)[:10])
        extra = f" and {len(unknown) - 10} more" if len(unknown) > 10 else ""
        warn.append(
            f"{len(unknown)} ordered SKU(s) are absent from inventory and were not planned: {names}{extra}."
        )
    if used == 0:
        warn.append(f"No orders found between {start.isoformat()} and {o.as_of.isoformat()}; check the dates.")

    unknown_suppliers = sorted(set(suppliers) - set(inventory))
    if unknown_suppliers:
        warn.append("Supplier settings for unknown SKU(s): " + ", ".join(unknown_suppliers[:10]) + ".")

    shipments: dict[str, list[Incoming]] = defaultdict(list)
    if incoming is not None:
        if any(s.incoming for s in inventory.values()):
            warn.append("Separate incoming file replaces incoming quantities from the inventory file.")
        unknown_inc = sorted({s.sku for s in incoming if s.sku not in inventory})
        if unknown_inc:
            raise InputError("Incoming file contains unknown SKU(s): " + ", ".join(unknown_inc[:10]))
        for s in incoming:
            shipments[s.sku].append(s)
    else:
        for sku, st in inventory.items():
            if st.incoming:
                shipments[sku].append(Incoming(sku, st.incoming))

    z = statistics.NormalDist().inv_cdf(o.service_level / 100)
    calendar = Calendar(o.seasons) if o.seasons else None
    if calendar:
        unknown_seasons = sorted(s for s in calendar.groups if s is not None and s not in inventory)
        if unknown_seasons:
            warn.append("Seasonal rules for unknown SKU(s): " + ", ".join(unknown_seasons[:10]) + ".")
    recent_days = max(1, min(14, days // 2)) if days >= 2 else 1
    undated = 0
    items: list[PlanItem] = []

    for sku, st in inventory.items():
        sup = suppliers.get(sku, Supplier(sku=sku))
        series = sales.get(sku, [0] * days)
        average = sum(series) / days
        recent = sum(series[-recent_days:]) / recent_days
        base = average if o.method == "average" else 0.5 * average + 0.5 * recent
        std_base = statistics.pstdev(series) if days > 1 else 0.0
        if calendar and o.normalize_seasons:
            factors = [calendar.factor(sku, start + timedelta(days=i)) for i in range(days)]
            base, std_base = normalized_history(series, factors, recent_days, o.method, sku)
        daily = base * o.demand_multiplier
        std = std_base * o.demand_multiplier
        trend = None
        if days >= 2:
            previous = series[:-recent_days]
            prev_avg = sum(previous) / len(previous)
            if prev_avg > 0:
                trend = round((recent - prev_avg) / prev_avg * 100, 1)

        lead = sup.lead_time if sup.lead_time is not None else o.lead_time
        cover = sup.cover_days if sup.cover_days is not None else o.cover_days
        moq = sup.moq or 1
        pack = sup.case_pack or 1
        unit_cost = sup.unit_cost if sup.unit_cost is not None else st.unit_cost

        seasonal = None
        if calendar:
            forecast = Forecast(calendar, sku, o.as_of, daily)
            seasonal = SeasonalPlan(forecast, o, std, z, lead, cover)
            safety, reorder_point, target = seasonal.levels(0)
        elif o.safety_days is not None:
            safety = ceil_units(daily * o.safety_days)
        else:
            safety = ceil_units(z * std * math.sqrt(lead))
        if not seasonal:
            reorder_point = ceil_units(daily * lead + safety)
            target = ceil_units(daily * (lead + cover) + safety)

        receipts: dict[int, int] = defaultdict(int)
        in_total = 0
        for sh in shipments.get(sku, []):
            if sh.quantity == 0:
                continue
            in_total += sh.quantity
            if sh.expected is None:
                undated += 1
                offset = o.incoming_days if o.incoming_days is not None else lead
            else:
                offset = (sh.expected - o.as_of).days
                if offset < 0:
                    warn.append(
                        f"Incoming {sh.quantity} unit(s) of {sku} expected {sh.expected.isoformat()} is overdue; "
                        f"projected to arrive after the supplier lead time."
                    )
                    offset = o.incoming_days if o.incoming_days is not None else lead
            receipts[offset] += sh.quantity

        position = st.available + in_total
        reorder_in: Optional[float] = None
        status = "ok"
        beyond_projection = False
        no_future_demand = False

        if seasonal:
            if daily > 0 and not sup.discontinued:
                stockout, beyond_projection = seasonal_stockout(st.available, seasonal.f, receipts)
                reorder_in = seasonal.reorder_time(position)
                # A forecast with no future demand should not trigger a purchase.
                limit = min(MAX_PROJECTION + lead + cover, date.max.toordinal() - o.as_of.toordinal() + 1)
                if seasonal.f.cumulative[-1] <= 0:
                    seasonal.f.ensure(limit)
                if seasonal.f.cumulative[-1] <= 0:
                    stockout = None
                    reorder_in = None
                    beyond_projection = False
                    no_future_demand = True
            else:
                stockout = None
        else:
            stockout = days_until_stockout(st.available, daily, receipts)
            if daily > 0:
                reorder_in = max(0.0, (position - reorder_point) / daily)

        if sup.discontinued:
            status = "discontinued"
            reorder_in = None
        elif daily <= 0 or no_future_demand:
            status = "no_sales"
            reorder_in = None
        elif st.available <= 0 or (stockout is not None and stockout < lead):
            status = "critical"
            reorder_in = 0.0
        elif position <= reorder_point:
            status = "reorder"
            reorder_in = 0.0
        elif in_total == 0 and ((stockout is not None and stockout > max(o.overstock_days, lead + cover))
                                or (beyond_projection and MAX_PROJECTION > max(o.overstock_days, lead + cover))):
            status = "overstock"
        elif o.ahead and reorder_in is not None and reorder_in <= o.ahead:
            status = "upcoming"

        suggested = 0
        if status in ("critical", "reorder", "upcoming"):
            need = target - position
            if status == "upcoming" and reorder_in is not None:
                # Plan the quantity for the future reorder date, after intervening sales.
                future_day = math.floor(reorder_in + 1e-9)
                if seasonal:
                    future_target = seasonal.levels(future_day)[2]
                    need = future_target - (position - seasonal.f.between(0, future_day))
                else:
                    need = target - (position - daily * future_day)
            if need <= 1e-9 and status == "critical":
                # Late existing shipments may cover total demand but leave a near-term gap.
                need = seasonal.f.between(lead, lead + cover) if seasonal else daily * cover
            suggested = round_order(need, moq, pack)

        reported_daily, reported_std = daily, std
        if seasonal:
            factor = seasonal.f.factor_average(0, lead + cover)
            reported_daily = daily * factor
            reported_std = std * factor

        item = PlanItem(
            sku=sku,
            name=st.name,
            supplier=sup.supplier or st.supplier or "Unassigned",
            status=status,
            available=st.available,
            incoming=in_total,
            units_sold=sum(series),
            daily_demand=round(reported_daily, 4),
            daily_std=round(reported_std, 4),
            trend_pct=trend,
            lead_time_days=lead,
            cover_days=cover,
            safety_stock=safety,
            reorder_point=reorder_point,
            target_stock=target,
            days_of_cover=round(stockout, 1) if stockout is not None else None,
            stockout_date=add_days(o.as_of, stockout).isoformat() if stockout is not None else None,
            reorder_date=add_days(o.as_of, math.floor(max(0.0, reorder_in + 1e-9))).isoformat()
            if reorder_in is not None else None,
            moq=moq,
            case_pack=pack,
            suggested_qty=suggested,
            order_qty=suggested,
            unit_cost=unit_cost,
        )
        c = cost_of(item.order_qty, unit_cost)
        item.order_cost = float(c) if c is not None else None
        items.append(item)

    if undated:
        when = f"{o.incoming_days} day(s) from the as-of date" if o.incoming_days is not None else "each SKU's supplier lead time"
        warn.append(f"{undated} incoming shipment(s)/total(s) have no expected date; assumed arrival: {when}.")

    items.sort(key=lambda i: (
        STATUS_ORDER[i.status],
        i.days_of_cover if i.days_of_cover is not None else math.inf,
        i.sku,
    ))

    if o.budget is not None:
        missing_cost = [i.sku for i in items if i.suggested_qty and i.unit_cost is None]
        if missing_cost:
            raise InputError(
                "--budget requires a unit cost for every recommended SKU; missing: "
                + ", ".join(missing_cost[:10])
            )
        remaining = Decimal(str(o.budget))
        for item in items:
            if not item.suggested_qty:
                continue
            assert item.unit_cost is not None
            full = cost_of(item.suggested_qty, item.unit_cost) or Decimal("0")
            if full > remaining:
                if item.unit_cost == 0:
                    qty = item.suggested_qty
                else:
                    unit = Decimal(str(item.unit_cost))
                    packs = int(remaining / (unit * item.case_pack))
                    qty = min(item.suggested_qty, packs * item.case_pack)
                    while qty > 0 and (cost_of(qty, item.unit_cost) or Decimal("0")) > remaining:
                        qty -= item.case_pack
                if qty < item.moq:
                    qty = 0
                item.order_qty = max(0, qty)
                item.budget_limited = True
            spent = cost_of(item.order_qty, item.unit_cost) or Decimal("0")
            remaining -= spent
            item.order_cost = float(spent)

    return Plan(
        as_of=o.as_of.isoformat(),
        window_start=start.isoformat(),
        window_days=days,
        method=o.method,
        orders_used=used,
        orders_excluded=excluded,
        items=items,
        warnings=warn,
        budget=o.budget,
    )
