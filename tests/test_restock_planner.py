import contextlib
import csv
import io
import json
import tempfile
import unittest
from datetime import date
from pathlib import Path

from restock_planner.cli import main
from restock_planner.inputs import (
    Incoming, InputError, Order, OrderLine, Stock, Supplier, parse_date,
    read_incoming, read_inventory, read_orders, read_suppliers, read_table, sku_normalizer,
)
from restock_planner.planner import Options, build_plan, days_until_stockout, round_order
from restock_planner.render import purchase_orders, render

ROOT = Path(__file__).resolve().parents[1]
TODAY = date(2026, 12, 29)
KEY = sku_normalizer()


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def file(self, name, content, encoding="utf-8"):
        p = self.dir / name
        p.write_bytes(content.encode(encoding))
        return str(p)

    def plan(self, available=10, units=20, lookback=10, incoming_stock=0, supplier=None,
             incoming=None, **kwargs):
        opts = dict(as_of=TODAY, lookback=lookback, lead_time=5, cover_days=10, safety_days=0)
        opts.update(kwargs)
        orders = [Order("#1", TODAY, lines=[OrderLine("A", "Product A", units)])]
        inv = {"A": Stock("A", "Product A", available, incoming_stock, unit_cost=2.5, supplier="Supplier")}
        return build_plan(orders, inv, Options(**opts), {"A": supplier} if supplier else None, incoming)

    def cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(list(args))
        return code, out.getvalue(), err.getvalue()

    def example(self, *args):
        return self.cli(
            "--orders", str(ROOT / "examples/orders.csv"),
            "--inventory", str(ROOT / "examples/inventory.csv"),
            "--suppliers", str(ROOT / "examples/suppliers.csv"),
            "--as-of", "2026-12-29", *args,
        )


class InputTests(Base):
    def test_bom_and_multiline(self):
        p = self.file("a.csv", '\ufeffSKU,Available,Title\nA,2,"Two\nlines"\n')
        t = read_table(p)
        self.assertEqual(t.rows[0][1]["title"], "Two\nlines")

    def test_utf16_and_tsv(self):
        p = self.file("a.csv", "SKU\tAvailable\n001\t3\n", "utf-16")
        self.assertEqual(read_inventory(p, KEY, [])["001"].available, 3)

    def test_semicolon(self):
        p = self.file("a.csv", "sku;available\nA;4\n")
        self.assertEqual(read_inventory(p, KEY, [])["A"].available, 4)

    def test_invalid_files(self):
        for content in ["", "SKU,SKU\nA,B\n", "SKU,Available\nA,1,2\n"]:
            with self.subTest(content=content), self.assertRaises(InputError):
                read_table(self.file("bad.csv", content))
        with self.assertRaises(InputError):
            read_table(self.dir / "missing.csv")

    def test_dates(self):
        for value in ["2026-12-29", "2026-12-29 10:30:00 -0600", "2026-12-29T23:30:00Z"]:
            self.assertEqual(parse_date(value), TODAY)
        for value in ["2026-02-30", "12/29/2026", "2026-12-29 garbage", ""]:
            with self.subTest(value=value), self.assertRaises(InputError):
                parse_date(value)

    def test_shopify_continuation_rows(self):
        orders = read_orders([str(ROOT / "examples/orders.csv")], KEY, [])
        self.assertEqual(len(orders), 31)
        self.assertEqual(len(orders[0].lines), 4)
        self.assertTrue(orders[-1].cancelled)

    def test_overlap_uses_last_file(self):
        a = self.file("a.csv", "order_id,date,sku,quantity\n1,2026-12-29,A,2\n1,2026-12-29,A,2\n")
        b = self.file("b.csv", "order_id,date,sku,quantity\n1,2026-12-29,A,7\n")
        self.assertEqual(len(read_orders([a], KEY, [])[0].lines), 2)
        warnings = []
        result = read_orders([a, b], KEY, warnings)
        self.assertEqual(result[0].lines[0].quantity, 7)
        self.assertEqual(len(warnings), 1)

    def test_missing_order_data(self):
        for content in [
            "order_id,date,sku,quantity\n,2026-12-29,A,2\n",
            "order_id,date,sku,quantity\n1,,A,2\n",
            "order_id,date,sku,quantity\n1,2026-12-29,A,-1\n",
            "order_id,date,sku,quantity\n1,2026-12-29,A,1.5\n",
            "order_id,date,sku,quantity\n1,2026-12-29,A,\n",
            "order_id,date,sku,quantity\n1,2026-12-29,A,1\n1,2026-12-28,A,1\n",
        ]:
            with self.subTest(content=content), self.assertRaises(InputError):
                read_orders([self.file("o.csv", content)], KEY, [])

    def test_missing_sku_warning(self):
        p = self.file("o.csv", "order_id,date,sku,quantity\n1,2026-12-29,,3\n")
        warnings = []
        read_orders([p], KEY, warnings)
        self.assertIn("3 ordered unit", warnings[0])

    def test_aggregate_locations_and_filter(self):
        path = str(ROOT / "examples/inventory.csv")
        self.assertEqual(read_inventory(path, KEY, [])["CAP-BLK"].available, 30)
        self.assertEqual(read_inventory(path, KEY, [], ["warehouse"])["CAP-BLK"].available, 12)
        with self.assertRaises(InputError):
            read_inventory(path, KEY, [], ["Missing"])

    def test_product_export(self):
        p = self.file("p.csv",
            "Handle,Title,Option1 Value,Variant SKU,Variant Inventory Tracker,Variant Inventory Qty,Cost per item,Vendor\n"
            "cap,Cap,Black,CAP-B,shopify,5,4.50,North\n"
            "cap,,White,CAP-W,shopify,8,4.50,North\n"
            "cap,,,,,,,\n"
            "gift,Gift,Default Title,GIFT,,0,,\n")
        warnings = []
        result = read_inventory(p, KEY, warnings)
        self.assertEqual(set(result), {"CAP-B", "CAP-W"})
        self.assertEqual(result["CAP-W"].name, "Cap - White")
        self.assertEqual(result["CAP-W"].supplier, "North")
        self.assertEqual(result["CAP-B"].unit_cost, 4.5)
        self.assertEqual(len(warnings), 1)

    def test_new_product_headers(self):
        p = self.file("p.csv", "URL handle,Title,SKU,Inventory quantity\ncap,Cap,A,3\n")
        self.assertEqual(read_inventory(p, KEY, [])["A"].available, 3)

    def test_inventory_errors_and_untracked(self):
        p = self.file("i.csv", "SKU,Available\nA,1\nA,2\n")
        with self.assertRaisesRegex(InputError, "duplicate"):
            read_inventory(p, KEY, [])
        for value in ["", "nan", "inf", "abc"]:
            with self.subTest(value=value), self.assertRaises(InputError):
                read_inventory(self.file("i.csv", f"SKU,Available\nA,{value}\n"), KEY, [])
        warnings = []
        result = read_inventory(self.file("i.csv", "SKU,Available\nA,not stocked\nB,-2\n"), KEY, warnings)
        self.assertEqual(result["B"].available, -2)
        self.assertTrue(warnings)

    def test_on_hand_fallback(self):
        warnings = []
        p = self.file("i.csv", "SKU,On hand (current)\nA,4\n")
        self.assertEqual(read_inventory(p, KEY, warnings)["A"].available, 4)
        self.assertIn("on-hand", warnings[0])

    def test_case_insensitive_sku(self):
        p = self.file("i.csv", "SKU,Available\nAbC,4\n")
        self.assertIn("abc", read_inventory(p, sku_normalizer(True), []))

    def test_supplier_validation(self):
        suppliers = read_suppliers(str(ROOT / "examples/suppliers.csv"), KEY)
        self.assertEqual(suppliers["CAP-BLK"].lead_time, 14)
        self.assertEqual(suppliers["CAP-BLK"].case_pack, 10)
        for content in [
            "sku,moq\nA,0\n",
            "sku,moq\nA,2\nA,3\n",
            "sku,discontinued\nA,perhaps\n",
            "sku,unit_cost\nA,-2\n",
        ]:
            with self.subTest(content=content), self.assertRaises(InputError):
                read_suppliers(self.file("s.csv", content), KEY)

    def test_incoming_file(self):
        result = read_incoming(str(ROOT / "examples/incoming.csv"), KEY)
        self.assertEqual(result[0], Incoming("CAP-NAT", 20, date(2027, 1, 3)))


class PlanningTests(Base):
    def test_basic_replenishment(self):
        item = self.plan(available=30).items[0]
        # Demand is 2/day over 10 days, including days without sales.
        self.assertEqual(item.units_sold, 20)
        self.assertEqual(item.daily_demand, 2)
        self.assertEqual(item.target_stock, 30)
        self.assertEqual(item.status, "ok")
        self.assertEqual(item.order_qty, 0)
        self.assertEqual(item.reorder_date, "2027-01-08")

    def test_critical_quantity(self):
        item = self.plan(available=4).items[0]
        self.assertEqual(item.status, "critical")
        self.assertEqual(item.order_qty, 26)
        self.assertEqual(item.order_cost, 65)
        self.assertEqual(item.stockout_date, "2026-12-31")

    def test_negative_stock(self):
        item = self.plan(available=-4).items[0]
        self.assertEqual(item.status, "critical")
        self.assertEqual(item.days_of_cover, 0)
        self.assertEqual(item.order_qty, 34)

    def test_reorder_status(self):
        item = self.plan(available=10).items[0]
        self.assertEqual(item.status, "reorder")

    def test_safety_stock(self):
        orders = [Order("1", TODAY, lines=[OrderLine("A", "", 10)])]
        inv = {"A": Stock("A", available=100)}
        fixed = build_plan(orders, inv, Options(TODAY, lookback=10, safety_days=3)).items[0]
        self.assertEqual(fixed.safety_stock, 3)
        statistical = build_plan(orders, inv, Options(TODAY, lookback=10, lead_time=4)).items[0]
        self.assertGreater(statistical.safety_stock, 0)
        zero = build_plan(orders, inv, Options(TODAY, lookback=10, service_level=50)).items[0]
        self.assertEqual(zero.safety_stock, 0)

    def test_weighted_demand_and_multiplier(self):
        item = self.plan(units=20, method="weighted", demand_multiplier=2, available=1000).items[0]
        self.assertEqual(item.daily_demand, 6)
        self.assertIsNone(item.trend_pct)

    def test_history_start(self):
        p = self.plan(history_start=date(2026, 12, 28))
        self.assertEqual(p.window_days, 2)
        self.assertEqual(p.items[0].daily_demand, 10)

    def test_exclusions_and_window(self):
        orders = [
            Order("1", TODAY, cancelled=True, lines=[OrderLine("A", "", 5)]),
            Order("2", TODAY, financial="voided", lines=[OrderLine("A", "", 5)]),
            Order("3", TODAY, financial="refunded", lines=[OrderLine("A", "", 5)]),
            Order("4", date(2026, 1, 1), lines=[OrderLine("A", "", 5)]),
            Order("5", date(2027, 1, 1), lines=[OrderLine("A", "", 5)]),
            Order("6", TODAY, lines=[OrderLine("UNKNOWN", "", 5)]),
        ]
        inv = {"A": Stock("A", available=1)}
        p = build_plan(orders, inv, Options(TODAY))
        self.assertEqual(p.orders_excluded, 2)
        self.assertEqual(p.items[0].units_sold, 5)
        self.assertTrue(any("UNKNOWN" in w for w in p.warnings))
        p = build_plan(orders, inv, Options(TODAY, include_cancelled=True, exclude_refunded=True))
        self.assertEqual(p.items[0].units_sold, 10)

    def test_projection(self):
        self.assertEqual(days_until_stockout(10, 2, {}), 5)
        self.assertEqual(days_until_stockout(10, 2, {5: 10}), 10)
        self.assertEqual(days_until_stockout(10, 2, {6: 10}), 5)
        self.assertEqual(days_until_stockout(0, 2, {0: 4}), 2)
        self.assertEqual(days_until_stockout(-2, 2, {0: 6}), 2)
        self.assertIsNone(days_until_stockout(0, 0, {}))

    def test_incoming_replaces_inventory_total(self):
        p = self.plan(available=4, incoming_stock=100, incoming=[Incoming("A", 6, date(2026, 12, 30))])
        self.assertEqual(p.items[0].incoming, 6)
        self.assertEqual(p.items[0].days_of_cover, 5)

    def test_overdue_incoming(self):
        p = self.plan(incoming=[Incoming("A", 6, date(2026, 12, 1))])
        self.assertTrue(any("overdue" in w for w in p.warnings))

    def test_unknown_incoming(self):
        with self.assertRaises(InputError):
            self.plan(incoming=[Incoming("B", 1)])

    def test_late_incoming_still_critical(self):
        item = self.plan(available=2, incoming_stock=100).items[0]
        self.assertEqual(item.status, "critical")
        self.assertEqual(item.order_qty, 20)

    def test_rounding(self):
        self.assertEqual(round_order(0, 10, 6), 0)
        self.assertEqual(round_order(3, 10, 6), 12)
        self.assertEqual(round_order(12.0), 12)
        self.assertEqual(round_order(12.1), 13)
        item = self.plan(available=4, supplier=Supplier("A", moq=30, case_pack=12)).items[0]
        self.assertEqual(item.order_qty, 36)

    def test_special_statuses(self):
        self.assertEqual(self.plan(units=0).items[0].status, "no_sales")
        self.assertEqual(self.plan(supplier=Supplier("A", discontinued=True)).items[0].status, "discontinued")
        self.assertEqual(self.plan(available=500).items[0].status, "overstock")

    def test_ahead(self):
        item = self.plan(available=16, ahead=3).items[0]
        self.assertEqual(item.status, "upcoming")
        self.assertEqual(item.reorder_date, "2027-01-01")
        self.assertEqual(item.order_qty, 20)

    def test_budget(self):
        p = self.plan(available=4, supplier=Supplier("A", case_pack=5), budget=28)
        item = p.items[0]
        self.assertEqual(item.order_qty, 10)
        self.assertEqual(item.order_cost, 25)
        self.assertTrue(item.budget_limited)
        item = self.plan(available=4, supplier=Supplier("A", moq=20), budget=28).items[0]
        self.assertEqual(item.order_qty, 0)
        self.assertEqual(self.plan(available=4, budget=0).items[0].order_qty, 0)

    def test_budget_requires_cost(self):
        with self.assertRaisesRegex(InputError, "unit cost"):
            build_plan([Order("1", TODAY, lines=[OrderLine("A", "", 10)])],
                       {"A": Stock("A")}, Options(TODAY, budget=10))

    def test_invalid_options(self):
        for kwargs in [
            {"lookback": 0}, {"lead_time": -1}, {"cover_days": 0}, {"service_level": 100},
            {"demand_multiplier": float("nan")}, {"budget": -1}, {"method": "bad"},
            {"history_start": date(2027, 1, 1)}, {"safety_days": -1},
        ]:
            with self.subTest(kwargs=kwargs), self.assertRaises(InputError):
                self.plan(**kwargs)


class OutputTests(Base):
    def test_formats(self):
        p = self.plan(available=4)
        p.items[0].sku = "<script>|A"
        p.items[0].name = "<b>Product</b>"
        self.assertEqual(json.loads(render(p, "json"))["summary"]["order_units"], 26)
        rows = list(csv.DictReader(io.StringIO(render(p, "csv"))))
        self.assertEqual(rows[0]["order_qty"], "26")
        h = render(p, "html")
        self.assertNotIn("<script>|A", h)
        self.assertIn("&lt;script&gt;", h)
        self.assertIn("\\|", render(p, "markdown"))
        self.assertIn("Restock plan", render(p, "table"))

    def test_formula_escape_and_negative_numbers(self):
        p = self.plan(available=-2)
        p.items[0].sku = "=SUM(A1)"
        row = next(csv.DictReader(io.StringIO(render(p, "csv"))))
        self.assertEqual(row["sku"], "'=SUM(A1)")
        self.assertEqual(row["available"], "-2")

    def test_purchase_order_names(self):
        p = self.plan(available=4)
        from dataclasses import replace
        p.items.append(replace(p.items[0], supplier="SUPPLIER!"))
        self.assertEqual(set(purchase_orders(p)), {"po-supplier.csv", "po-supplier-2.csv"})

    def test_cli_example(self):
        code, out, err = self.example("--format", "json")
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertEqual(data["orders_used"], 30)
        self.assertEqual(data["orders_excluded"], 1)
        self.assertEqual(data["summary"]["order_units"], 220)

    def test_cli_filters_and_exit_codes(self):
        code, out, _ = self.example("--format", "json", "--status", "critical", "--fail-on", "critical")
        self.assertEqual(code, 1)
        self.assertEqual([i["sku"] for i in json.loads(out)["items"]], ["CAP-BLK"])
        code, _, _ = self.example("--supplier", "nobody", "--fail-on", "reorder")
        self.assertEqual(code, 0)

    def test_cli_outputs(self):
        out = self.dir / "report.html"
        po = self.dir / "po"
        code, stdout, err = self.example("--format", "html", "-o", str(out), "--po-dir", str(po))
        self.assertEqual(code, 0, err)
        self.assertEqual(stdout, "")
        self.assertTrue(out.read_text().startswith("<!doctype html>"))
        self.assertEqual(len(list(po.glob("*.csv"))), 2)
        code, _, err = self.example("-o", str(out))
        self.assertEqual(code, 2)
        self.assertIn("--force", err)
        code, _, err = self.example("-o", str(out), "--force")
        self.assertEqual(code, 0, err)

    def test_cli_protects_inputs(self):
        inv = self.file("i.csv", "SKU,Available\nA,1\n")
        orders = self.file("o.csv", "order_id,date,sku,quantity\n1,2026-12-29,A,1\n")
        before = Path(inv).read_bytes()
        code, _, err = self.cli("--orders", orders, "--inventory", inv, "--output", inv, "--force")
        self.assertEqual(code, 2)
        self.assertIn("input file", err)
        self.assertEqual(Path(inv).read_bytes(), before)
        code, out, _ = self.cli("--orders", orders, "--inventory", inv, "--as-of", "latest", "--format", "json")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["as_of"], "2026-12-29")

    def test_cli_bad_date(self):
        code, _, err = self.cli(
            "--orders", str(ROOT / "examples/orders.csv"),
            "--inventory", str(ROOT / "examples/inventory.csv"), "--as-of", "bad")
        self.assertEqual(code, 2)
        self.assertIn("error", err)


if __name__ == "__main__":
    unittest.main()
