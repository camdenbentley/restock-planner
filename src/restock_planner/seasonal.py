"""Date-based seasonal and promotional demand adjustments."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Callable, Optional, Union

from .inputs import InputError, get, parse_date, parse_number, read_table


@dataclass(frozen=True)
class Season:
    start: Union[date, tuple]
    end: Union[date, tuple]
    multiplier: float
    sku: Optional[str] = None
    annual: bool = False
    name: str = ""

    def contains(self, day: date) -> bool:
        if not self.annual:
            return self.start <= day <= self.end  # type: ignore[operator]
        md = (day.month, day.day)
        if self.start <= self.end:  # type: ignore[operator]
            return self.start <= md <= self.end  # type: ignore[operator]
        return md >= self.start or md <= self.end  # type: ignore[operator]


def _parse_bound(value: str, where: str) -> tuple:
    if re.fullmatch(r"\d{2}-\d{2}", value):
        try:
            d = date(2000, int(value[:2]), int(value[3:]))
        except ValueError as exc:
            raise InputError(f"{where}: invalid annual date '{value}'") from exc
        return ((d.month, d.day), True)
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise InputError(f"{where}: expected YYYY-MM-DD or recurring MM-DD, got '{value}'")
    return (parse_date(value, where), False)


def read_seasons(path: str | Path, key: Callable[[str], str],
                 aliases: Optional[dict[str, str]] = None) -> list[Season]:
    t = read_table(path)
    c_start = t.require("season start", "Start Date", "Start")
    c_end = t.require("season end", "End Date", "End")
    c_mult = t.require("multiplier", "Multiplier", "Demand Multiplier")
    c_sku = t.find("SKU")
    c_name = t.find("Name", "Season")
    aliases = aliases or {}
    result = []
    for line, row in t.rows:
        where = f"{t.path}:{line}"
        start, annual = _parse_bound(get(row, c_start), where)
        end, end_annual = _parse_bound(get(row, c_end), where)
        if annual != end_annual:
            raise InputError(f"{where}: start and end must both be YYYY-MM-DD or both be MM-DD")
        if not annual and end < start:
            raise InputError(f"{where}: season end is before its start")
        multiplier = parse_number(get(row, c_mult), where + " multiplier", minimum=0)
        if multiplier > 1000:
            raise InputError(f"{where}: multiplier must be at most 1000")
        raw_sku = get(row, c_sku)
        sku = None if raw_sku in ("", "*") else key(raw_sku)
        if sku is not None:
            sku = aliases.get(sku, sku)
        result.append(Season(start, end, multiplier, sku, annual, get(row, c_name)))
    Calendar(result)
    return result


def annual_days(rule: Season) -> set[tuple]:
    result = set()
    d = date(2000, 1, 1)
    while d.year == 2000:
        if rule.contains(d):
            result.add((d.month, d.day))
        d += timedelta(days=1)
    return result


def overlap(a: Season, b: Season) -> Optional[date]:
    if not a.annual and not b.annual:
        start = max(a.start, b.start)  # type: ignore[type-var]
        end = min(a.end, b.end)  # type: ignore[type-var]
        return start if start <= end else None  # type: ignore[return-value,operator]
    if a.annual and b.annual:
        common = annual_days(a) & annual_days(b)
        if common:
            month, day = min(common)
            return date(2000, month, day)
        return None
    fixed, annual = (b, a) if a.annual else (a, b)
    assert isinstance(fixed.start, date) and isinstance(fixed.end, date)
    days = annual_days(annual)
    # Nine consecutive years contain every month and day, including February 29.
    length = (fixed.end.toordinal() - fixed.start.toordinal()) + 1
    if length <= 3660:
        for n in range(length):
            d = date.fromordinal(fixed.start.toordinal() + n)
            if (d.month, d.day) in days:
                return d
        return None
    for month, day in sorted(days):
        for year in range(fixed.start.year, min(fixed.end.year, fixed.start.year + 9) + 1):
            try:
                d = date(year, month, day)
            except ValueError:
                continue
            if fixed.start <= d <= fixed.end:
                return d
    return None


class Calendar:
    def __init__(self, seasons: list[Season]):
        self.groups: dict[Optional[str], list[Season]] = {}
        for season in seasons:
            if not math.isfinite(season.multiplier) or not 0 <= season.multiplier <= 1000:
                raise InputError("seasonal multiplier must be between 0 and 1000")
            self.groups.setdefault(season.sku, []).append(season)
        for sku, group in self.groups.items():
            for i in range(len(group)):
                for j in range(i):
                    day = overlap(group[j], group[i])
                    if day is not None:
                        label = "all SKUs" if sku is None else f"SKU '{sku}'"
                        when = day.strftime("%m-%d") if group[j].annual and group[i].annual else day.isoformat()
                        raise InputError(f"overlapping seasonal rules for {label} on {when}")
        self._cache: dict[Optional[str], dict[int, float]] = {}

    def factor(self, sku: str, day: date) -> float:
        scope = sku if sku in self.groups else None
        cache = self._cache.setdefault(scope, {})
        ordinal = day.toordinal()
        if ordinal not in cache:
            value = 1.0
            for group in ((self.groups.get(sku, []) if scope is not None else []), self.groups.get(None, [])):
                found = next((s for s in group if s.contains(day)), None)
                if found is not None:
                    value = found.multiplier
                    break
            cache[ordinal] = value
        return cache[ordinal]


# Projections beyond this horizon are not supported; ten years exceeds normal purchasing cycles.
MAX_PROJECTION = 3650


class Forecast:
    """Day-by-day demand starting on the planning date."""

    def __init__(self, calendar: Calendar, sku: str, as_of: date, daily: float):
        self.calendar = calendar
        self.sku = sku
        self.as_of = as_of
        self.daily = daily
        self.cumulative = [0.0]
        self.rates: list[float] = []

    def ensure(self, n: int) -> None:
        limit = date.max.toordinal() - self.as_of.toordinal() + 1
        if n > limit:
            raise InputError("projected date is outside the supported calendar range")
        start = self.as_of.toordinal()
        for i in range(len(self.rates), n):
            rate = self.daily * self.calendar.factor(self.sku, date.fromordinal(start + i))
            self.rates.append(rate)
            self.cumulative.append(self.cumulative[-1] + rate)

    def at(self, t: float) -> float:
        whole = int(math.floor(t))
        fraction = t - whole
        self.ensure(whole + (1 if fraction else 0))
        if not fraction:
            return self.cumulative[whole]
        return self.cumulative[whole] + self.rates[whole] * fraction

    def between(self, start: int, end: int) -> float:
        self.ensure(max(start, end))
        return self.cumulative[end] - self.cumulative[start]

    def average(self, start: int, end: int) -> float:
        if end <= start:
            self.ensure(start + 1)
            return self.rates[start]
        return self.between(start, end) / (end - start)

    def factor_average(self, start: int, end: int) -> float:
        if self.daily > 0:
            return self.average(start, end) / self.daily
        return 1.0


def seasonal_stockout(available: float, forecast: Forecast, receipts: dict[int, int]) -> tuple[Optional[float], bool]:
    """Return the first stockout and whether the projection reached its limit."""
    stock = float(available)
    pending = dict(receipts)
    last_receipt = max(pending) if pending else 0
    max_days = min(max(MAX_PROJECTION, last_receipt + 1), date.max.toordinal() - forecast.as_of.toordinal() + 1)
    if stock <= 1e-9 and pending.get(0, 0) <= 0:
        return 0.0, False
    chunk = 64
    day = 0
    while day < max_days:
        end = min(max_days, day + chunk)
        forecast.ensure(end)
        while day < end:
            if day in pending:
                stock += pending[day]
            if stock <= 1e-9:
                return float(day), False
            rate = forecast.rates[day]
            if rate > 0 and stock <= rate + 1e-9:
                if abs(stock - rate) <= 1e-9:
                    next_day = day + 1
                    if pending.get(next_day, 0) > 0:
                        stock = 0.0
                        day += 1
                        continue
                return day + min(1.0, stock / rate), False
            stock -= rate
            day += 1
        chunk = min(chunk * 2, 1024)
    return None, True
