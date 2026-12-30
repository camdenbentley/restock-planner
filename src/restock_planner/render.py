"""Render restock plans as terminal tables, CSV, JSON, Markdown, or HTML."""

from __future__ import annotations

import csv
import html
import io
import json
import re
from dataclasses import fields

from .planner import Plan, PlanItem

COLUMNS = [f.name for f in fields(PlanItem)]


def safe_cell(value):
    """Prevent spreadsheet programs from interpreting exported text as formulas."""
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    if isinstance(value, str) and value.startswith(("\t", "\r", "\n")):
        return "'" + value
    return value


def csv_text(plan: Plan) -> str:
    out = io.StringIO(newline="")
    writer = csv.DictWriter(out, fieldnames=COLUMNS, lineterminator="\n")
    writer.writeheader()
    for item in plan.items:
        writer.writerow({k: "" if v is None else safe_cell(v) for k, v in vars(item).items()})
    return out.getvalue()


def supplier_filename(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:60]
    return slug or "supplier"


def purchase_orders(plan: Plan) -> dict[str, str]:
    groups: dict[str, list[PlanItem]] = {}
    for item in plan.items:
        if item.order_qty > 0:
            groups.setdefault(item.supplier, []).append(item)
    result: dict[str, str] = {}
    used: set[str] = set()
    for supplier in sorted(groups):
        base = "po-" + supplier_filename(supplier)
        filename = base + ".csv"
        n = 2
        while filename in used:
            filename = f"{base}-{n}.csv"
            n += 1
        used.add(filename)
        out = io.StringIO(newline="")
        w = csv.writer(out, lineterminator="\n")
        w.writerow(["Supplier", "SKU", "Product", "Status", "Order Date", "Quantity", "Unit Cost", "Total Cost"])
        for i in groups[supplier]:
            order_date = plan.as_of
            if i.status == "upcoming" and i.reorder_date:
                order_date = i.reorder_date
            w.writerow([
                safe_cell(supplier), safe_cell(i.sku), safe_cell(i.name), i.status,
                order_date, i.order_qty,
                "" if i.unit_cost is None else f"{i.unit_cost:.2f}" if round(i.unit_cost, 2) == i.unit_cost else str(i.unit_cost),
                "" if i.order_cost is None else f"{i.order_cost:.2f}",
            ])
        result[filename] = out.getvalue()
    return result


def fmt(v) -> str:
    if v is None:
        return "-"
    return str(v)


def display_headers() -> list[str]:
    return ["SKU", "Status", "Available", "Incoming", "Daily", "Cover", "Stockout", "Reorder by", "Order", "Cost"]


def display_row(i: PlanItem) -> list[str]:
    return [
        i.sku,
        i.status,
        str(i.available),
        str(i.incoming),
        f"{i.daily_demand:.2f}",
        "-" if i.days_of_cover is None else f"{i.days_of_cover:.1f}d",
        fmt(i.stockout_date),
        fmt(i.reorder_date),
        str(i.order_qty),
        "-" if i.order_cost is None else f"{i.order_cost:.2f}",
    ]


def summary_line(plan: Plan) -> str:
    s = plan.summary()
    counts = ", ".join(f"{n} {k}" for k, n in s["statuses"].items() if n)
    line = f"{s['skus']} SKU(s)" + (f": {counts}" if counts else "") + "."
    line += f" Recommended purchase: {s['order_units']} unit(s), known cost {s['order_cost']:.2f}."
    if s["unpriced_order_skus"]:
        line += f" {s['unpriced_order_skus']} ordered SKU(s) have no unit cost."
    if plan.budget is not None:
        limited = sum(1 for i in plan.items if i.budget_limited)
        line += f" Budget {plan.budget:.2f}; {limited} SKU(s) limited by budget."
    return line


def plain(s: str) -> str:
    return "".join(ch if ch.isprintable() else " " for ch in s)


def text(plan: Plan) -> str:
    lines = [
        f"Restock plan as of {plan.as_of} | sales {plan.window_start} to {plan.as_of} "
        f"({plan.window_days} days, {plan.method}) | {plan.orders_used} order(s)",
        "",
    ]
    rows = [display_headers()] + [display_row(i) for i in plan.items]
    rows = [[plain(c) for c in row] for row in rows]
    widths = [max(len(r[c]) for r in rows) for c in range(len(rows[0]))]
    for n, row in enumerate(rows):
        cells = []
        for c, value in enumerate(row):
            cells.append(value.ljust(widths[c]) if c < 2 else value.rjust(widths[c]))
        lines.append("  ".join(cells).rstrip())
        if n == 0:
            lines.append("  ".join("-" * w for w in widths))
    lines += ["", summary_line(plan)]
    return "\n".join(lines) + "\n"


def md(s: str) -> str:
    return html.escape(s, quote=False).replace("|", "\\|").replace("\n", " ").replace("\r", " ")


def markdown(plan: Plan) -> str:
    headers = display_headers()
    lines = [
        f"# Restock plan — {plan.as_of}",
        "",
        f"Sales window: {plan.window_start} to {plan.as_of} ({plan.window_days} days, {plan.method}).",
        "",
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join(["---", "---"] + ["---:"] * (len(headers) - 2)) + " |",
    ]
    for item in plan.items:
        lines.append("| " + " | ".join(md(v) for v in display_row(item)) + " |")
    lines += ["", summary_line(plan)]
    if plan.warnings:
        lines += ["", "## Warnings", ""] + [f"- {md(w)}" for w in plan.warnings]
    return "\n".join(lines) + "\n"


def html_report(plan: Plan) -> str:
    e = lambda x: html.escape(str(x), quote=True)
    headers = ["Product"] + display_headers() + ["Supplier"]
    head = "".join(f"<th>{e(h)}</th>" for h in headers)
    rows = []
    for i in plan.items:
        cells = [i.name] + display_row(i) + [i.supplier]
        rows.append(
            f'<tr class="{e(i.status)}">' + "".join(f"<td>{e(c)}</td>" for c in cells) + "</tr>"
        )
    warnings = ""
    if plan.warnings:
        warnings = "<h2>Warnings</h2><ul>" + "".join(f"<li>{e(w)}</li>" for w in plan.warnings) + "</ul>"
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Restock plan — {e(plan.as_of)}</title>
<style>
body {{ font: 15px/1.5 system-ui, sans-serif; margin: 2rem; color: #17202a; }}
.scroll {{ overflow-x: auto; }}
table {{ border-collapse: collapse; width: 100%; }}
th, td {{ padding: .5rem .65rem; border-bottom: 1px solid #ddd; text-align: left; white-space: nowrap; }}
th {{ background: #f1f3f5; cursor: pointer; }}
.critical {{ background: #fff0ee; }} .reorder {{ background: #fff8e6; }}
.overstock {{ background: #eef5ff; }}
input {{ padding: .5rem; width: min(100%, 28rem); margin: 1rem 0; }}
@media print {{ input {{ display: none; }} body {{ margin: 0; }} }}
</style>
</head>
<body>
<h1>Restock plan — {e(plan.as_of)}</h1>
<p>Sales window: {e(plan.window_start)} to {e(plan.as_of)} ({plan.window_days} days, {e(plan.method)}).</p>
<p>{e(summary_line(plan))}</p>
<input id="filter" type="search" placeholder="Filter products, SKUs, status or supplier" aria-label="Filter">
<div class="scroll"><table id="plan"><thead><tr>{head}</tr></thead>
<tbody>
{chr(10).join(rows)}
</tbody></table></div>
{warnings}
<script>
document.getElementById('filter').addEventListener('input', function () {{
  const q = this.value.toLowerCase();
  document.querySelectorAll('#plan tbody tr').forEach(r => {{
    r.hidden = !r.textContent.toLowerCase().includes(q);
  }});
}});
document.querySelectorAll('#plan th').forEach((th, idx) => {{
  th.addEventListener('click', () => {{
    const body = document.querySelector('#plan tbody');
    const asc = th.dataset.order !== 'asc';
    document.querySelectorAll('#plan th').forEach(h => delete h.dataset.order);
    th.dataset.order = asc ? 'asc' : 'desc';
    const rows = Array.from(body.rows);
    rows.sort((a, b) => {{
      const x = a.cells[idx].textContent, y = b.cells[idx].textContent;
      const num = v => {{ const s = v.endsWith('d') ? v.slice(0, -1) : v; return s !== '' && Number.isFinite(Number(s)) ? Number(s) : null; }};
      const aNum = num(x), bNum = num(y);
      const cmp = aNum !== null && bNum !== null ? aNum - bNum : x.localeCompare(y);
      return asc ? cmp : -cmp;
    }});
    rows.forEach(r => body.appendChild(r));
  }});
}});
</script>
</body>
</html>
"""


def render(plan: Plan, fmt_name: str) -> str:
    if fmt_name == "table":
        return text(plan)
    if fmt_name == "csv":
        return csv_text(plan)
    if fmt_name == "json":
        return json.dumps(plan.to_dict(), indent=2, ensure_ascii=False) + "\n"
    if fmt_name == "markdown":
        return markdown(plan)
    if fmt_name == "html":
        return html_report(plan)
    raise ValueError(f"unknown format: {fmt_name}")
