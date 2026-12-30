import json
from pathlib import Path

from test_restock_planner import Base, KEY
from restock_planner.inputs import InputError, sku_normalizer
from restock_planner.mapping import map_inputs, read_aliases, read_bundles


class MappingTests(Base):
    def setUp(self):
        super().setUp()
        self.orders = self.file("orders.csv", "order_id,date,sku,quantity\n"
                                "1,2026-12-29,A,2\n1,2026-12-29,KIT,3\n2,2026-12-29,OLD-B,4\n")
        self.inventory = self.file("inventory.csv",
                                   "sku,available,location,title,unit_cost,supplier,incoming\n"
                                   "OLD-B,2,Main,Old B,3,Old Supplier,0\n"
                                   "A,5,Main,Alpha,2,Supplier,0\n"
                                   "B,4,Main,Beta,3,Supplier,1\n")
        self.aliases = self.file("aliases.csv", "alias,sku\nOLDER-B,OLD-B\nOLD-B,B\n")
        self.bundles = self.file("bundles.csv", "bundle_sku,component_sku,quantity\n"
                                 "KIT,A,1\nKIT,OLD-B,2\nBIG,KIT,2\nBIG,A,1\n")

    def run_cli(self, *extra, normalized=True):
        args = ["--orders", self.orders, "--inventory", self.inventory, "--as-of", "2026-12-29",
                "--lookback", "1", "--lead-time", "1", "--cover-days", "1", "--safety-days", "0",
                "--format", "json"]
        if normalized:
            args += ["--aliases", self.aliases, "--bundles", self.bundles]
        return self.cli(*args, *extra)

    def data(self, *extra, **kw):
        code, out, err = self.run_cli(*extra, **kw)
        self.assertEqual(code, 0, err)
        return {i["sku"]: i for i in json.loads(out)["items"]}, json.loads(out)["warnings"]

    def test_aliases_and_bundles_combine_sales_and_stock(self):
        items, warnings = self.data()
        self.assertEqual(set(items), {"A", "B"})
        self.assertEqual(items["A"]["units_sold"], 5)
        self.assertEqual(items["B"]["units_sold"], 10)
        self.assertEqual(items["B"]["available"], 6)
        self.assertEqual(items["B"]["incoming"], 1)
        self.assertEqual(items["B"]["name"], "Beta")
        self.assertEqual(len(warnings), 1)
        self.assertIn("no expected date", warnings[0])

    def test_without_mapping_behavior_is_unchanged(self):
        items, warnings = self.data(normalized=False)
        self.assertEqual(set(items), {"A", "B", "OLD-B"})
        self.assertEqual(items["A"]["units_sold"], 2)
        self.assertTrue(any("KIT" in w for w in warnings))

    def test_nested_and_shared_components(self):
        self.assertEqual(read_bundles(self.bundles, KEY, read_aliases(self.aliases, KEY)),
                         {"KIT": {"A": 1, "B": 2}, "BIG": {"A": 3, "B": 4}})

    def test_supplier_incoming_and_purchase_orders(self):
        suppliers = self.file("sup.csv", "sku,supplier,moq,unit_cost\nOLD-B,New Supplier,20,4\n")
        incoming = self.file("inc.csv", "sku,quantity,expected_date\nOLDER-B,2,2026-12-30\n")
        po = self.dir / "po"
        items, _ = self.data("--suppliers", suppliers, "--incoming", incoming, "--po-dir", str(po))
        self.assertEqual(items["B"]["incoming"], 2)
        self.assertEqual(items["B"]["supplier"], "New Supplier")
        self.assertEqual(items["B"]["order_qty"], 20)
        rows = []
        for p in po.glob("*.csv"):
            rows.append(p.read_text())
        self.assertIn("New Supplier", " ".join(rows))
        self.assertNotIn("OLD-B", " ".join(rows))

    def test_canonical_supplier_settings_take_precedence(self):
        suppliers = self.file("sup.csv", "sku,supplier\nB,Canonical\nOLD-B,Previous\n")
        items, warnings = self.data("--suppliers", suppliers)
        self.assertEqual(items["B"]["supplier"], "Canonical")
        self.assertTrue(any("Ignored supplier settings" in w for w in warnings))
        suppliers = self.file("sup.csv", "sku,supplier\nOLDER-B,One\nOLD-B,Two\n")
        self.assertEqual(self.run_cli("--suppliers", suppliers)[0], 2)

    def test_overlapping_orders_are_replaced_before_expansion(self):
        second = self.file("second.csv", "order_id,date,sku,quantity\n1,2026-12-29,BIG,1\n")
        code, out, err = self.cli("--orders", self.orders, second, "--inventory", self.inventory,
                                  "--aliases", self.aliases, "--bundles", self.bundles,
                                  "--as-of", "2026-12-29", "--format", "json", "--quiet")
        self.assertEqual(code, 0, err)
        items = {i["sku"]: i for i in json.loads(out)["items"]}
        self.assertEqual(items["A"]["units_sold"], 3)
        self.assertEqual(items["B"]["units_sold"], 8)

    def test_case_insensitive_mapping(self):
        key = sku_normalizer(True)
        aliases = read_aliases(self.file("a.csv", "old_sku,new_sku\nold,a\n"), key)
        self.assertEqual(aliases, {"old": "a"})
        b = read_bundles(self.file("b.csv", "bundle_sku,component_sku\nkit,OLD\n"), key, aliases)
        self.assertEqual(b, {"kit": {"a": 1}})
        mapped = self.file("lower.csv", "alias,sku\nold-b,b\nolder-b,b\n")
        bundles = self.file("lb.csv", "bundle_sku,component_sku,quantity\nkit,a,1\nkit,b,2\n")
        code, out, err = self.cli("--orders", self.orders, "--inventory", self.inventory,
                                  "--aliases", mapped, "--bundles", bundles, "--ignore-case",
                                  "--as-of", "2026-12-29", "--format", "json")
        self.assertEqual(code, 0, err)
        items = {i["sku"]: i for i in json.loads(out)["items"]}
        self.assertEqual(items["b"]["units_sold"], 10)

    def test_invalid_aliases(self):
        for content in ["wrong,sku\nA,B\n", "alias,sku\n,A\n", "alias,sku\nA,\n",
                        "alias,sku\nA,A\n", "alias,sku\nA,B\nA,C\n",
                        "alias,sku\nA,B\nB,C\nC,A\n"]:
            with self.subTest(content=content), self.assertRaises(InputError):
                read_aliases(self.file("bad.csv", content), KEY)

    def test_invalid_bundles(self):
        for content in ["bundle_sku,quantity\nA,1\n", "bundle_sku,component_sku,quantity\n,A,1\n",
                        "bundle_sku,component_sku,quantity\nK,,1\n",
                        "bundle_sku,component_sku,quantity\nK,A,\n",
                        "bundle_sku,component_sku,quantity\nK,A,0\n",
                        "bundle_sku,component_sku,quantity\nK,A,1.5\n",
                        "bundle_sku,component_sku,quantity\nK,A,1\nK,A,2\n",
                        "bundle_sku,component_sku,quantity\nK,K,1\n",
                        "bundle_sku,component_sku,quantity\nK,L,1\nL,K,1\n",
                        "bundle_sku,component_sku,quantity\nK,L,100000\nL,A,100000\n"]:
            with self.subTest(content=content), self.assertRaises(InputError):
                read_bundles(self.file("bad.csv", content), KEY)

    def test_aliases_cannot_hide_bundle_cycle(self):
        b = self.file("b.csv", "bundle_sku,component_sku\nK,OLD-B\nB,K\n")
        with self.assertRaisesRegex(InputError, "cycle"):
            read_bundles(b, KEY, {"OLD-B": "B"})

    def test_deep_mappings(self):
        aliases = "".join(f"S{i},S{i+1}\n" for i in range(1500))
        self.assertEqual(read_aliases(self.file("a.csv", "alias,sku\n" + aliases), KEY)["S0"], "S1500")
        bundles = "".join(f"S{i},S{i+1},1\n" for i in range(1500))
        self.assertEqual(read_bundles(self.file("b.csv", "bundle_sku,component_sku,quantity\n" + bundles), KEY)["S0"],
                         {"S1500": 1})

    def test_virtual_and_stocked_bundle_inventory(self):
        with open(self.inventory, "a") as f:
            f.write("KIT,0,Main,Kit,,,\n")
        items, _ = self.data()
        self.assertNotIn("KIT", items)
        self.inventory = self.file("inventory.csv", "sku,available\nA,1\nB,1\nKIT,2\n")
        code, _, err = self.run_cli()
        self.assertEqual(code, 2)
        self.assertIn("bundle 'KIT'", err)
        self.inventory = self.file("inventory.csv", "sku,available\nA,1\nB,1\n")
        incoming = self.file("inc.csv", "sku,quantity\nKIT,2\n")
        self.assertEqual(self.run_cli("--incoming", incoming)[0], 2)

    def test_missing_component_warning(self):
        self.inventory = self.file("inventory.csv", "sku,available\nA,1\n")
        _, warnings = self.data()
        self.assertTrue(any("Bundle 'KIT' has component" in w for w in warnings))

    def test_conflicting_alias_costs_warn(self):
        self.inventory = self.file("inventory.csv", "sku,available,unit_cost\nB,1,3\nOLD-B,1,4\nA,1,2\n")
        items, warnings = self.data()
        self.assertEqual(items["B"]["unit_cost"], 3)
        self.assertTrue(any("Different inventory costs" in w for w in warnings))

    def test_duplicate_inventory_still_rejected(self):
        self.inventory = self.file("inventory.csv", "sku,available\nB,1\nB,1\n")
        self.assertEqual(self.run_cli()[0], 2)

    def test_mapping_files_cannot_be_overwritten(self):
        for source in (self.aliases, self.bundles):
            before = Path(source).read_text()
            code, _, err = self.run_cli("--output", source, "--force")
            self.assertEqual(code, 2)
            self.assertIn("refusing to overwrite an input file", err)
            self.assertEqual(Path(source).read_text(), before)

    def test_library_mapping_does_not_mutate_inputs(self):
        from restock_planner.inputs import Order, OrderLine, Stock
        from datetime import date
        orders = [Order("1", date(2026, 12, 29), lines=[OrderLine("KIT", "", 2)])]
        inventory = {"A": Stock("A", available=3), "KIT": Stock("KIT")}
        out = map_inputs(orders, inventory, {}, None, [], bundles={"KIT": {"A": 2}})
        self.assertEqual(out[0][0].lines[0].quantity, 4)
        self.assertEqual(orders[0].lines[0].sku, "KIT")
        self.assertIn("KIT", inventory)
        self.assertNotIn("KIT", out[1])
