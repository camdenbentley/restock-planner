import json
from datetime import date, timedelta
from pathlib import Path

from test_restock_planner import Base, KEY, TODAY
from restock_planner.inputs import Incoming, InputError
from restock_planner.seasonal import Calendar, Forecast, read_seasons, seasonal_stockout, overlap


class SeasonalTests(Base):
    def seasons(self, rows):
        return read_seasons(self.file("seasons.csv", "start_date,end_date,multiplier,sku\n" + rows), KEY)

    def day(self, n):
        return (TODAY + timedelta(days=n)).isoformat()

    def rule(self, a, b, m, sku="*"):
        return f"{self.day(a)},{self.day(b)},{m},{sku}\n"

    def test_inclusive_dates_and_sku_override(self):
        rules = self.seasons(self.rule(0, 2, 2) + self.rule(1, 1, 0.5, "A"))
        c = Calendar(rules)
        self.assertEqual([c.factor("A", TODAY + timedelta(days=i)) for i in range(4)], [2, 0.5, 2, 1])
        self.assertEqual(c.factor("B", TODAY + timedelta(days=1)), 2)

    def test_annual_new_year_and_leap_day(self):
        c = Calendar(self.seasons("12-20,01-02,1.5,\n02-29,02-29,3,\n"))
        for d, expected in [
            (date(2026, 12, 19), 1), (date(2026, 12, 20), 1.5),
            (date(2027, 1, 2), 1.5), (date(2027, 1, 3), 1),
            (date(2028, 2, 29), 3), (date(2028, 3, 1), 1),
        ]:
            self.assertEqual(c.factor("A", d), expected)

    def test_forecast_integrates_changing_demand(self):
        rules = self.seasons(self.rule(0, 1, 2) + self.rule(5, 9, 0.5))
        item = self.plan(available=15, seasons=rules).items[0]
        # 2 units/day baseline: days 0-1 consume 4/day, then 2/day.
        # Lead 5: 8 + 6 = 14. Cover 10: 5*1 + 5*2 = 15.
        self.assertEqual(item.reorder_point, 14)
        self.assertEqual(item.target_stock, 29)
        self.assertEqual(item.status, "ok")
        self.assertEqual(item.days_of_cover, 6.0)
        self.assertEqual(item.daily_demand, round(29 / 15, 4))

    def test_promotion_changes_status_and_order(self):
        plain = self.plan(available=16).items[0]
        promo = self.plan(available=16, seasons=self.seasons(self.rule(3, 7, 3))).items[0]
        self.assertEqual(plain.status, "ok")
        self.assertEqual(promo.status, "critical")
        self.assertGreater(promo.order_qty, 0)
        other = self.plan(available=16, seasons=self.seasons(self.rule(3, 7, 3, "B")))
        self.assertEqual(other.items[0], plain)
        self.assertTrue(any("unknown SKU" in w for w in other.warnings))

    def test_neutral_rules_match_existing_plan(self):
        rules = self.seasons(self.rule(-100, 100, 1))
        for available in (-2, 0, 1, 9, 10, 11, 20, 31, 100, 500):
            for safety in (0, 2, None):
                for lead in (0, 5):
                    with self.subTest(available=available, safety=safety, lead=lead):
                        args = dict(available=available, safety_days=safety, lead_time=lead, ahead=7)
                        self.assertEqual(self.plan(**args).items, self.plan(**args, seasons=rules).items)

    def test_deliveries_and_fractional_stockouts(self):
        f = Forecast(Calendar(self.seasons(self.rule(0, 0, 0) + self.rule(1, 1, 2))), "A", TODAY, 2)
        self.assertEqual(seasonal_stockout(4, f, {2: 3}), (3.5, False))
        self.assertEqual(seasonal_stockout(2, f, {}), (1.5, False))
        self.assertEqual(seasonal_stockout(0, f, {}), (0.0, False))
        self.assertEqual(seasonal_stockout(0, f, {0: 4}), (2.0, False))
        # Delivery exactly when chunk boundary occurs.
        f2 = Forecast(Calendar(self.seasons("01-01,12-31,1,")), "A", TODAY, 1)
        self.assertEqual(seasonal_stockout(64, f2, {64: 2}), (66.0, False))

    def test_upcoming_order_uses_future_season(self):
        rules = self.seasons(self.rule(0, 2, 1) + self.rule(3, 30, 2))
        item = self.plan(available=18, units=20, seasons=rules, ahead=7).items[0]
        self.assertEqual(item.status, "upcoming")
        day = (date.fromisoformat(item.reorder_date) - TODAY).days
        cal = Calendar(rules)
        consumed = sum(2 * cal.factor("A", TODAY + timedelta(days=i)) for i in range(day))
        future = sum(2 * cal.factor("A", TODAY + timedelta(days=i)) for i in range(day, day + 15))
        self.assertEqual(item.order_qty, future - (18 - consumed))

    def test_normalize_historical_sales(self):
        from restock_planner.inputs import Order, OrderLine, Stock
        from restock_planner.planner import Options, build_plan
        rules = self.seasons(self.rule(-20, -1, 2))
        orders = [Order("1", TODAY - timedelta(days=1), lines=[OrderLine("A", "", 20)])]
        inventory = {"A": Stock("A", available=20)}
        plans = []
        for normalize in (False, True):
            options = Options(as_of=TODAY, lookback=10, lead_time=5, cover_days=10,
                              safety_days=0, seasons=rules, normalize_seasons=normalize)
            plans.append(build_plan(orders, inventory, options).items[0])
        normal, adjusted = plans
        self.assertEqual(normal.daily_demand, 2)
        self.assertEqual(adjusted.daily_demand, 1)
        self.assertEqual(adjusted.units_sold, 20)
        self.assertEqual(adjusted.daily_std, normal.daily_std / 2)

    def test_normalization_excludes_closed_days(self):
        rules = self.seasons(self.rule(-1, -1, 0))
        item = self.plan(seasons=rules, normalize_seasons=True, method="weighted").items[0]
        self.assertEqual(item.units_sold, 20)
        self.assertGreater(item.daily_demand, 2)
        with self.assertRaises(InputError):
            self.plan(seasons=self.seasons("01-01,12-31,0,\n"), normalize_seasons=True)
        with self.assertRaises(InputError):
            self.plan(normalize_seasons=True)

    def test_zero_future_demand(self):
        rules = self.seasons("01-01,12-31,0,\n")
        for available in (0, 10):
            item = self.plan(available=available, seasons=rules).items[0]
            self.assertEqual(item.status, "no_sales")
            self.assertEqual(item.order_qty, 0)
            self.assertIsNone(item.stockout_date)
        temporary = self.plan(available=10, seasons=self.seasons(self.rule(0, 2, 0))).items[0]
        self.assertEqual(temporary.days_of_cover, 8)

    def test_projection_limit(self):
        item = self.plan(available=100000, seasons=self.seasons(self.rule(0, 1, 2))).items[0]
        self.assertEqual(item.status, "overstock")
        self.assertIsNone(item.stockout_date)
        self.assertIsNone(item.reorder_date)
        disc = self.plan(seasons=self.seasons(self.rule(0, 1, 2)), available=0)
        self.assertEqual(disc.items[0].status, "critical")

    def test_late_incoming_shipment(self):
        rules = self.seasons(self.rule(5, 14, 3))
        item = self.plan(available=2, incoming=[Incoming("A", 100, TODAY + timedelta(days=3))],
                         seasons=rules).items[0]
        self.assertEqual(item.status, "critical")
        self.assertEqual(item.order_qty, 60)

    def test_invalid_rules_and_overlaps(self):
        bad = [
            "2027-01-02,2027-01-01,1,\n",
            "2027-02-30,2027-03-01,1,\n",
            "02-30,03-01,1,\n",
            "2027-01-01,01-02,1,\n",
            "2027-01-01,2027-01-02,-1,\n",
            "2027-01-01,2027-01-02,nan,\n",
            "2027-01-01,2027-01-02,inf,\n",
            "2027-01-01,2027-01-02,1001,\n",
            "2027-01-01,2027-01-02,,\n",
            "2027-01-01,2027-01-02,1,\n2027-01-02,2027-01-03,2,*\n",
            "12-20,01-02,1,A\n01-01,01-03,2,A\n",
            "12-20,01-02,1,\n2027-01-01,2027-01-01,2,\n",
            "0001-01-01,9999-12-31,1,\n02-29,02-29,2,\n",
        ]
        for content in bad:
            with self.subTest(content=content), self.assertRaises(InputError):
                self.seasons(content)
        with self.assertRaises(InputError):
            read_seasons(self.file("bad.csv", "start_date,multiplier\n01-01,1\n"), KEY)

    def test_no_overlap_on_non_leap_year(self):
        rules = self.seasons("02-29,02-29,1,\n2027-01-01,2027-12-31,2,\n")
        self.assertIsNone(overlap(rules[0], rules[1]))
        self.assertEqual(len(self.seasons(self.rule(0, 1, 2, "A") + self.rule(0, 1, 3, "B"))), 2)

    def test_cli_aliases_and_output_protection(self):
        orders = self.file("o.csv", "order_id,date,sku,quantity\n1,2026-12-29,A,2\n")
        inventory = self.file("i.csv", "sku,available\nA,100\n")
        self.seasons(self.rule(0, 19, 2, "old-a"))
        seasonal = str(self.dir / "seasons.csv")
        aliases = self.file("a.csv", "alias,sku\nOLD-A,A\n")
        args = ["--orders", orders, "--inventory", inventory, "--as-of", "2026-12-29",
                "--lookback", "1", "--ignore-case", "--aliases", aliases, "--format", "json"]
        code, out, err = self.cli(*args, "--seasonal", seasonal)
        self.assertEqual(code, 0, err)
        self.assertGreater(json.loads(out)["items"][0]["daily_demand"], 2)
        code, _, err = self.cli(*args, "--normalize-seasonality")
        self.assertEqual(code, 2)
        self.assertIn("requires --seasonal", err)
        code, _, err = self.cli(*args, "--seasonal", seasonal, "--output", seasonal, "--force")
        self.assertEqual(code, 2)
        self.assertIn("refusing to overwrite", err)
        self.assertTrue(Path(seasonal).read_text().startswith("start_date"))
