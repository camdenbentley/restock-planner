"""Command-line interface for restock-planner."""

from __future__ import annotations

import argparse
import os
import sys
import tempfile
from datetime import date
from pathlib import Path
from typing import Optional

from . import __version__
from .inputs import InputError, parse_date, read_incoming, read_inventory, read_orders, read_suppliers, sku_normalizer
from .mapping import map_inputs, read_aliases, read_bundles
from .seasonal import read_seasons
from .planner import STATUS_ORDER, Options, build_plan
from .render import plain, purchase_orders, render


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="restock-planner",
        description="Turn Shopify order and inventory CSV exports into a SKU-level restocking plan.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    p.add_argument("--orders", required=True, nargs="+", metavar="CSV",
                   help="one or more order exports from the same store; later files replace overlapping orders")
    p.add_argument("--inventory", required=True, metavar="CSV", help="inventory or product export CSV")
    p.add_argument("--suppliers", metavar="CSV", help="per-SKU supplier settings CSV")
    p.add_argument("--incoming", metavar="CSV", help="incoming shipments CSV; replaces inventory incoming totals")
    p.add_argument("--incoming-days", type=int, metavar="N",
                   help="assumed arrival delay for undated or overdue shipments (default: SKU lead time)")
    p.add_argument("--location", action="append", metavar="NAME",
                   help="include only this inventory location; repeatable (sales are still store-wide)")
    p.add_argument("--aliases", metavar="CSV", help="renamed SKUs CSV (alias,sku); combines alias sales and inventory")
    p.add_argument("--bundles", metavar="CSV", help="bundles CSV (bundle_sku,component_sku,quantity); converts bundle sales into component demand")
    p.add_argument("--ignore-case", action="store_true", help="match SKUs case-insensitively")
    p.add_argument("--as-of", default="today", metavar="DATE",
                   help="planning date YYYY-MM-DD, 'today', or 'latest' (latest order date in the files)")
    p.add_argument("--lookback", type=int, default=30, metavar="N", help="number of days in the sales window")
    p.add_argument("--history-start", metavar="DATE",
                   help="first date covered by the order export; shortens the window for newer stores")
    p.add_argument("--method", choices=["average", "weighted"], default="average",
                   help="average daily sales, or a 50/50 blend with recent sales")
    p.add_argument("--lead-time", type=int, default=14, metavar="N", help="default supplier lead time in days")
    p.add_argument("--cover-days", type=int, default=30, metavar="N",
                   help="days of demand a new order should cover after arrival")
    p.add_argument("--service-level", type=float, default=95, metavar="PCT",
                   help="service level used for statistical safety stock (50-99.9)")
    p.add_argument("--safety-days", type=float, metavar="N", help="use fixed days of safety stock instead")
    p.add_argument("--demand-multiplier", type=float, default=1.0, metavar="X",
                   help="scale demand, e.g. 1.25 for an expected 25%% increase")
    p.add_argument("--seasonal", metavar="CSV",
                   help="seasonal demand CSV (start_date,end_date,multiplier, optional sku,name)")
    p.add_argument("--normalize-seasonality", action="store_true",
                   help="remove the effect of seasonal rules from historical sales before forecasting; requires --seasonal")
    p.add_argument("--overstock-days", type=int, default=120, metavar="N",
                   help="flag items without incoming stock whose cover exceeds this many days")
    p.add_argument("--ahead", type=int, default=0, metavar="N",
                   help="also include orders expected to become due within N days")
    p.add_argument("--budget", type=float, metavar="AMOUNT",
                   help="limit total purchase cost, funding the most urgent SKUs first")
    p.add_argument("--include-cancelled", action="store_true", help="count cancelled and voided orders as demand")
    p.add_argument("--exclude-refunded", action="store_true", help="exclude fully refunded orders from demand")
    p.add_argument("--status", nargs="+", choices=list(STATUS_ORDER), metavar="STATUS",
                   help="only display these statuses; does not change budget allocation or purchase orders")
    p.add_argument("--supplier", metavar="NAME", help="only display this supplier (case-insensitive)")
    p.add_argument("--format", choices=["table", "csv", "json", "markdown", "html"], default="table")
    p.add_argument("-o", "--output", metavar="FILE", help="write the report to a file instead of stdout")
    p.add_argument("--po-dir", metavar="DIR",
                   help="write draft purchase-order CSV files, one per supplier, into this directory")
    p.add_argument("--force", action="store_true", help="overwrite existing output files (never input files)")
    p.add_argument("--fail-on", choices=["never", "critical", "reorder"], default="never",
                   help="exit 1 if displayed items are critical, or critical/reorder")
    p.add_argument("--quiet", action="store_true", help="suppress warnings on stderr")
    return p


def same_file(a: Path, b: Path) -> bool:
    try:
        if a.exists() and b.exists() and os.path.samefile(a, b):
            return True
    except OSError:
        pass
    return a.resolve() == b.resolve()


def atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".restock-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(content)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def run(args: argparse.Namespace) -> int:
    key = sku_normalizer(args.ignore_case)
    warnings: list[str] = []
    orders = read_orders(args.orders, key, warnings)
    inventory = read_inventory(args.inventory, key, warnings, args.location)
    suppliers = read_suppliers(args.suppliers, key) if args.suppliers else {}
    incoming = read_incoming(args.incoming, key) if args.incoming else None

    if args.aliases or args.bundles:
        aliases = read_aliases(args.aliases, key) if args.aliases else {}
        bundles = read_bundles(args.bundles, key, aliases) if args.bundles else {}
        orders, inventory, suppliers, incoming = map_inputs(
            orders, inventory, suppliers, incoming, warnings, aliases, bundles
        )

    seasons = []
    if args.normalize_seasonality and not args.seasonal:
        raise InputError("--normalize-seasonality requires --seasonal")
    if args.seasonal:
        season_aliases = read_aliases(args.aliases, key) if args.aliases else {}
        seasons = read_seasons(args.seasonal, key, season_aliases)

    if args.as_of == "today":
        as_of = date.today()
    elif args.as_of == "latest":
        dates = [o.created for o in orders if o.created is not None]
        if not dates:
            raise InputError("--as-of latest requires at least one order")
        as_of = max(dates)
    else:
        if len(args.as_of) != 10:
            raise InputError("--as-of must be YYYY-MM-DD, today, or latest")
        as_of = parse_date(args.as_of, "--as-of")
    history = parse_date(args.history_start, "--history-start") if args.history_start else None

    try:
        options = Options(
            as_of=as_of,
            lookback=args.lookback,
            history_start=history,
            lead_time=args.lead_time,
            cover_days=args.cover_days,
            service_level=args.service_level,
            safety_days=args.safety_days,
            method=args.method,
            demand_multiplier=args.demand_multiplier,
            overstock_days=args.overstock_days,
            ahead=args.ahead,
            include_cancelled=args.include_cancelled,
            exclude_refunded=args.exclude_refunded,
            budget=args.budget,
            incoming_days=args.incoming_days,
            seasons=seasons,
            normalize_seasons=args.normalize_seasonality,
        )
        plan = build_plan(orders, inventory, options, suppliers, incoming, warnings)
    except OverflowError as exc:
        raise InputError("date or numeric value is outside the supported range") from exc

    if args.location:
        plan.warnings.append("Location filter applies to inventory only; all order quantities are still counted.")

    outputs: list[tuple[Path, str]] = []
    if args.po_dir:
        po_dir = Path(args.po_dir)
        if po_dir.exists() and not po_dir.is_dir():
            raise InputError(f"{po_dir}: not a directory")
        pos = purchase_orders(plan)
        stale = set()
        if po_dir.is_dir():
            stale = {p.name for p in po_dir.glob("po-*.csv")} - set(pos)
        if stale:
            plan.warnings.append(
                f"{po_dir}: existing purchase-order files not generated by this run were left unchanged: "
                + ", ".join(sorted(stale)) + "."
            )
        outputs.extend((po_dir / name, content) for name, content in pos.items())

    if args.status:
        plan.items = [i for i in plan.items if i.status in args.status]
    if args.supplier is not None:
        plan.items = [i for i in plan.items if i.supplier.casefold() == args.supplier.casefold()]

    report = render(plan, args.format)
    if args.output:
        outputs.append((Path(args.output), report))

    inputs = [Path(p) for p in args.orders]
    inputs += [Path(p) for p in (args.inventory, args.suppliers, args.incoming, args.aliases, args.bundles, args.seasonal) if p]
    for n, (path, _) in enumerate(outputs):
        if any(same_file(path, src) for src in inputs):
            raise InputError(f"{path}: refusing to overwrite an input file")
        if any(same_file(path, other) for other, _ in outputs[:n]):
            raise InputError(f"{path}: multiple outputs refer to the same file")
        if path.is_dir():
            raise InputError(f"{path}: output path is a directory")
        if path.exists() and not args.force:
            raise InputError(f"{path}: already exists; use --force to overwrite")

    for path, content in outputs:
        atomic_write(path, content)
    if not args.output:
        sys.stdout.write(report)
    if not args.quiet:
        for warning in plan.warnings:
            print("warning: " + plain(warning), file=sys.stderr)

    triggers = {"never": set(), "critical": {"critical"}, "reorder": {"critical", "reorder"}}
    if any(i.status in triggers[args.fail_on] for i in plan.items):
        return 1
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return run(args)
    except (InputError, OSError) as exc:
        print(f"restock-planner: error: {exc}", file=sys.stderr)
        return 2
    except BrokenPipeError:
        try:
            sys.stdout = open(os.devnull, "w")
        except OSError:
            pass
        return 0
