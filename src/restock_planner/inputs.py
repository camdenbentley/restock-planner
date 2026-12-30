"""Read Shopify and generic order, inventory, and supplier CSV files."""

from __future__ import annotations

import csv
import math
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Callable, Optional


class InputError(ValueError):
    """An input file or option cannot be used."""


def norm(name: str) -> str:
    return re.sub(r"[\s_]+", " ", name.replace("\ufeff", "").strip().lower())


@dataclass
class Table:
    path: str
    headers: list[str]
    rows: list[tuple[int, dict[str, str]]]

    def find(self, *aliases: str) -> Optional[str]:
        for alias in aliases:
            if norm(alias) in self.headers:
                return norm(alias)
        return None

    def require(self, label: str, *aliases: str) -> str:
        col = self.find(*aliases)
        if col is None:
            raise InputError(
                f"{self.path}: missing {label} column (expected one of: {', '.join(aliases)})"
            )
        return col


def read_table(path: str | Path) -> Table:
    p = Path(path)
    try:
        raw = p.read_bytes()
    except OSError as exc:
        raise InputError(f"{p}: {exc.strerror or exc}") from exc
    try:
        if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
            text = raw.decode("utf-16")
        else:
            text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise InputError(f"{p}: save the file as UTF-8 or UTF-16 CSV") from exc
    if not text.strip():
        raise InputError(f"{p}: file is empty")
    first = text.splitlines()[0]
    delimiter = max([",", "\t", ";"], key=lambda d: first.count(d))
    rows: list[tuple[int, dict[str, str]]] = []
    try:
        reader = csv.reader(text.splitlines(keepends=True), delimiter=delimiter)
        header = next(reader)
        headers = [norm(h) for h in header]
        seen: set[str] = set()
        for h in headers:
            if h and h in seen:
                raise InputError(f"{p}: duplicate column '{h}'")
            seen.add(h)
        for values in reader:
            if not any(v.strip() for v in values):
                continue
            if len(values) > len(headers) and any(v.strip() for v in values[len(headers):]):
                raise InputError(f"{p}:{reader.line_num}: more fields than header columns")
            values = values + [""] * (len(headers) - len(values))
            rows.append((reader.line_num, {h: v.strip() for h, v in zip(headers, values)}))
    except csv.Error as exc:
        raise InputError(f"{p}: invalid CSV: {exc}") from exc
    return Table(str(p), headers, rows)


def get(row: dict[str, str], col: Optional[str]) -> str:
    return row.get(col, "") if col is not None else ""


def parse_date(value: str, where: str = "date") -> date:
    """Return the calendar date as recorded, preserving the store's local day."""
    v = value.strip()
    if not re.match(r"^\d{4}-\d{2}-\d{2}(?:$|[ T])", v):
        raise InputError(f"{where}: invalid date '{value}' (expected YYYY-MM-DD)")
    try:
        day = date.fromisoformat(v[:10])
        if len(v) > 10:
            rest = v[10:].strip()
            rest = rest[1:].strip() if rest.startswith("T") else rest
            rest = re.sub(r"Z$", "+00:00", rest)
            rest = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", rest)
            datetime.fromisoformat(v[:10] + "T" + rest)
        return day
    except ValueError as exc:
        raise InputError(f"{where}: invalid date '{value}'") from exc


def parse_number(value: str, where: str, *, integer: bool = False, minimum: Optional[float] = None) -> float:
    v = value.strip()
    if re.fullmatch(r"[+-]?\d{1,3}(?:,\d{3})+(?:\.\d+)?", v):
        v = v.replace(",", "")
    try:
        n = float(v)
    except ValueError as exc:
        raise InputError(f"{where}: invalid number '{value}'") from exc
    if not math.isfinite(n):
        raise InputError(f"{where}: number must be finite")
    if integer and not n.is_integer():
        raise InputError(f"{where}: expected a whole number, got '{value}'")
    if minimum is not None and n < minimum:
        raise InputError(f"{where}: must be at least {minimum:g}, got '{value}'")
    return n


def parse_int(value: str, where: str, minimum: Optional[int] = None) -> int:
    return int(parse_number(value, where, integer=True, minimum=minimum))


def truthy(value: str, where: str) -> bool:
    v = value.strip().lower()
    if v in ("", "0", "false", "no", "n"):
        return False
    if v in ("1", "true", "yes", "y"):
        return True
    raise InputError(f"{where}: expected true or false, got '{value}'")


def money(value: str, where: str) -> float:
    v = value.strip()
    if v.startswith("$"):
        v = v[1:]
    return parse_number(v, where, minimum=0)


@dataclass
class OrderLine:
    sku: str
    name: str
    quantity: int


@dataclass
class Order:
    name: str
    created: Optional[date]
    cancelled: bool = False
    financial: str = ""
    lines: list[OrderLine] = field(default_factory=list)


@dataclass
class Stock:
    sku: str
    name: str = ""
    available: int = 0
    incoming: int = 0
    unit_cost: Optional[float] = None
    supplier: str = ""


@dataclass
class Supplier:
    sku: str
    supplier: str = ""
    lead_time: Optional[int] = None
    cover_days: Optional[int] = None
    unit_cost: Optional[float] = None
    moq: Optional[int] = None
    case_pack: Optional[int] = None
    discontinued: bool = False


@dataclass
class Incoming:
    sku: str
    quantity: int
    expected: Optional[date] = None


def sku_normalizer(ignore_case: bool = False) -> Callable[[str], str]:
    if ignore_case:
        return lambda s: s.strip().casefold()
    return lambda s: s.strip()


def read_orders(paths: list[str], key: Callable[[str], str], warnings: list[str]) -> list[Order]:
    orders: dict[str, Order] = {}
    missing_sku = 0
    duplicates = 0
    for fi, path in enumerate(paths):
        t = read_table(path)
        shopify = t.find("Lineitem quantity") is not None
        c_order = t.require("order ID", "Name", "Order", "Order ID", "Order Name", "Order Number") if shopify else t.require(
            "order ID", "Order ID", "Order", "Order Name", "Order Number", "Name"
        )
        c_date = t.require("order date", "Created at", "Date", "Created", "Order Date")
        c_sku = t.require("SKU", "Lineitem sku", "SKU", "Variant SKU")
        c_qty = t.require("quantity", "Lineitem quantity", "Quantity", "Units")
        c_name = t.find("Lineitem name", "Product", "Title", "Product Name")
        c_cancel = t.find("Cancelled at", "Canceled at", "Cancelled")
        c_fin = t.find("Financial Status", "Payment Status")
        local: dict[str, Order] = {}
        current: Optional[Order] = None
        for line, row in t.rows:
            where = f"{t.path}:{line}"
            oid = get(row, c_order)
            sku = key(get(row, c_sku))
            qty_s = get(row, c_qty)
            if not oid:
                # Continuation rows may omit order-level fields.
                if current is None:
                    raise InputError(f"{where}: missing order identifier")
                order = current
            else:
                if oid not in local:
                    local[oid] = Order(oid, None)
                order = local[oid]
                current = order
            ds = get(row, c_date)
            if ds:
                d = parse_date(ds, where)
                if order.created is not None and order.created != d:
                    raise InputError(f"{where}: order '{order.name}' has conflicting creation dates")
                order.created = d
            cs = get(row, c_cancel)
            if cs:
                if c_cancel == "cancelled" and cs.lower() in ("false", "0", "no", "true", "yes", "1"):
                    order.cancelled = order.cancelled or truthy(cs, where)
                else:
                    order.cancelled = True
            fin = get(row, c_fin).lower().replace("_", " ")
            if fin:
                order.financial = fin
            if not sku:
                if qty_s:
                    q = parse_int(qty_s, where + " quantity", minimum=0)
                    if q:
                        missing_sku += q
                continue
            if not qty_s:
                raise InputError(f"{where}: missing quantity for SKU '{sku}'")
            q = parse_int(qty_s, where + " quantity", minimum=0)
            order.lines.append(OrderLine(sku, get(row, c_name), q))
        for oid, order in local.items():
            if order.created is None:
                raise InputError(f"{t.path}: order '{oid}' has no creation date")
            if oid in orders:
                duplicates += 1
            orders[oid] = order
    if duplicates:
        warnings.append(
            f"{duplicates} overlapping order(s) appeared in multiple files; used the last file's version."
        )
    if missing_sku:
        warnings.append(f"Ignored {missing_sku} ordered unit(s) without a SKU.")
    return list(orders.values())


def variant_name(t: Table, row: dict[str, str], title: str) -> str:
    options = []
    for i in range(1, 4):
        v = get(row, t.find(f"Option{i} Value", f"Option{i} value"))
        if v and v.lower() != "default title":
            options.append(v)
    return f"{title} - {' / '.join(options)}" if title and options else title


def read_inventory(
    path: str,
    key: Callable[[str], str],
    warnings: list[str],
    locations: Optional[list[str]] = None,
) -> dict[str, Stock]:
    t = read_table(path)
    product = t.find("Variant SKU") is not None or (
        t.find("Inventory quantity") is not None and t.find("SKU") is not None
    )
    if product:
        c_sku = t.require("SKU", "Variant SKU", "SKU")
        c_qty = t.require("inventory quantity", "Variant Inventory Qty", "Inventory quantity")
    else:
        c_sku = t.require("SKU", "SKU", "Variant SKU")
        c_qty = t.require(
            "available stock",
            "Available (not editable)",
            "Available",
            "Inventory",
            "Stock",
            "Quantity",
            "On hand (current)",
            "On hand",
        )
        if c_qty in ("on hand (current)", "on hand"):
            warnings.append(
                f"{t.path}: using on-hand stock because no available-stock column exists; "
                "on-hand units may include committed inventory."
            )
    c_inc = t.find("Incoming (not editable)", "Incoming")
    c_loc = t.find("Location", "Location Name")
    c_title = t.find("Title", "Product", "Name")
    c_cost = t.find("Cost per item", "Unit Cost", "Cost", "Cost per item (current)")
    c_vendor = t.find("Supplier", "Vendor")
    c_handle = t.find("Handle", "URL handle")
    c_tracker = t.find("Variant Inventory Tracker", "Inventory tracker")
    c_option = t.find("Option1 Value")
    selected = {x.casefold() for x in locations or []}
    if selected and c_loc is None:
        raise InputError(f"{t.path}: --location requires an inventory file with a Location column")

    stock: dict[str, Stock] = {}
    seen: set[tuple[str, str]] = set()
    titles: dict[str, str] = {}
    vendors: dict[str, str] = {}
    matched_locations: set[str] = set()
    missing = untracked = not_stocked = 0

    for line, row in t.rows:
        where = f"{t.path}:{line}"
        handle = get(row, c_handle)
        title = get(row, c_title)
        vendor = get(row, c_vendor)
        if handle:
            if title:
                titles[handle] = title
            else:
                title = titles.get(handle, "")
            if vendor:
                vendors[handle] = vendor
            else:
                vendor = vendors.get(handle, "")
        sku = key(get(row, c_sku))
        qty = get(row, c_qty)
        loc = get(row, c_loc)
        if selected:
            if loc.casefold() not in selected:
                continue
            matched_locations.add(loc.casefold())
        if not sku:
            if product and not qty and not get(row, c_option):
                continue  # image-only continuation row
            if qty or get(row, c_option) or not product:
                missing += 1
            continue
        if product and c_tracker is not None:
            tracker = get(row, c_tracker).lower()
            if tracker in ("", "none", "not tracked", "false"):
                untracked += 1
                continue
        if qty.lower() in ("not stocked", "not tracked"):
            not_stocked += 1
            continue
        if not qty:
            raise InputError(f"{where}: missing stock quantity for SKU '{sku}'")
        pair = (sku, loc.casefold())
        if pair in seen:
            suffix = f" at location '{loc}'" if loc else ""
            raise InputError(f"{where}: duplicate inventory for SKU '{sku}'{suffix}")
        seen.add(pair)
        item = stock.setdefault(sku, Stock(sku=sku))
        item.available += parse_int(qty, where + " stock")
        inc = get(row, c_inc)
        if inc and inc.lower() not in ("not stocked", "not tracked"):
            item.incoming += parse_int(inc, where + " incoming", minimum=0)
        name = variant_name(t, row, title)
        if name and not item.name:
            item.name = name
        cost = get(row, c_cost)
        if cost:
            value = money(cost, where + " cost")
            if item.unit_cost is not None and item.unit_cost != value:
                raise InputError(f"{where}: conflicting unit costs for SKU '{sku}'")
            item.unit_cost = value
        if vendor and not item.supplier:
            item.supplier = vendor

    unmatched = selected - matched_locations
    if unmatched:
        raise InputError(f"{t.path}: location(s) not found: {', '.join(sorted(unmatched))}")
    if missing:
        warnings.append(f"{t.path}: ignored {missing} inventory row(s) without a SKU.")
    if untracked:
        warnings.append(f"{t.path}: ignored {untracked} product variant(s) whose inventory is not tracked.")
    if not_stocked:
        warnings.append(f"{t.path}: ignored {not_stocked} not-stocked or untracked inventory row(s).")
    return stock


def read_suppliers(path: str, key: Callable[[str], str]) -> dict[str, Supplier]:
    t = read_table(path)
    c_sku = t.require("SKU", "SKU")
    cols = {
        "supplier": t.find("Supplier", "Vendor"),
        "lead_time": t.find("Lead Time Days", "Lead Time"),
        "cover_days": t.find("Cover Days"),
        "unit_cost": t.find("Unit Cost", "Cost"),
        "moq": t.find("MOQ"),
        "case_pack": t.find("Case Pack"),
        "discontinued": t.find("Discontinued"),
    }
    result: dict[str, Supplier] = {}
    for line, row in t.rows:
        where = f"{t.path}:{line}"
        sku = key(get(row, c_sku))
        if not sku:
            raise InputError(f"{where}: missing SKU")
        if sku in result:
            raise InputError(f"{where}: duplicate supplier settings for SKU '{sku}'")
        s = Supplier(sku=sku, supplier=get(row, cols["supplier"]))
        for attr, minimum in (("lead_time", 0), ("cover_days", 1), ("moq", 1), ("case_pack", 1)):
            v = get(row, cols[attr])
            if v:
                setattr(s, attr, parse_int(v, f"{where} {attr}", minimum=minimum))
        v = get(row, cols["unit_cost"])
        if v:
            s.unit_cost = money(v, where + " unit cost")
        s.discontinued = truthy(get(row, cols["discontinued"]), where + " discontinued")
        if s.lead_time is not None and s.lead_time > 3650:
            raise InputError(f"{where}: lead time exceeds 3650 days")
        if s.cover_days is not None and s.cover_days > 3650:
            raise InputError(f"{where}: cover days exceeds 3650")
        result[sku] = s
    return result


def read_incoming(path: str, key: Callable[[str], str]) -> list[Incoming]:
    t = read_table(path)
    c_sku = t.require("SKU", "SKU")
    c_qty = t.require("quantity", "Quantity", "Incoming")
    c_date = t.find("Expected Date", "ETA", "Date")
    result = []
    for line, row in t.rows:
        where = f"{t.path}:{line}"
        sku = key(get(row, c_sku))
        if not sku:
            raise InputError(f"{where}: missing SKU")
        d = get(row, c_date)
        result.append(
            Incoming(
                sku,
                parse_int(get(row, c_qty), where + " quantity", minimum=0),
                parse_date(d, where) if d else None,
            )
        )
    return result
