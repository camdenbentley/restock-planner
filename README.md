# restock-planner

Plan when and how much inventory to reorder using your Shopify order and inventory CSV exports. The tool estimates daily demand for every SKU, projects stockouts while accounting for incoming shipments, identifies overstock, and creates draft purchase orders grouped by supplier.

Everything runs locally with Python's standard library. No Shopify API access, account, or third-party packages are required.

## Why

Spreadsheet-based restocking becomes error-prone when orders span multiple rows, inventory is split across locations, and suppliers have different lead times and minimum order quantities. A Shopify merchant described outgrowing manual spreadsheets while bestsellers ran out of stock in [Looking for inventory forecasting for Shopify](https://www.reddit.com/r/shopify/comments/1uin6px/looking_for_inventory_forecasting_for_shopify/). Similar needs appear in [r/ecommerce's inventory forecasting discussion](https://reddit.com/r/ecommerce/comments/1li4kdi/inventory_forecasting/).

This project is an independent implementation of standard reorder-point planning.

## Installation

Requires Python 3.9 or later.

```bash
pip install "git+https://github.com/camdenbentley/restock-planner.git"
```

From a local clone:

```bash
pip install .
# Or run without installing:
PYTHONPATH=src python -m restock_planner --help
```

## Quick start

Export orders from Shopify under **Orders → Export**, and inventory from **Products → Inventory → Export**. Then run:

```bash
restock-planner --orders orders.csv --inventory inventory.csv
```

Try the included synthetic data:

```bash
restock-planner --orders examples/orders.csv --inventory examples/inventory.csv \
  --suppliers examples/suppliers.csv --incoming examples/incoming.csv --as-of 2026-12-29
```

Output (the command also warns on stderr that the separate incoming file replaces incoming totals in the inventory file):

```text
Restock plan as of 2026-12-29 | sales 2026-11-30 to 2026-12-29 (30 days, average) | 30 order(s)

SKU       Status        Available  Incoming  Daily   Cover    Stockout  Reorder by  Order     Cost
--------  ------------  ---------  --------  -----  ------  ----------  ----------  -----  -------
CAP-BLK   critical             30         0   4.00    7.5d  2027-01-05  2026-12-29    160  1040.00
SOAP-02   reorder              10         0   2.00    5.0d  2027-01-03  2026-12-29     60   195.00
CAP-NAT   ok                   35        20   1.50   36.7d  2027-02-03  2027-01-18      0     0.00
TOTE-01   overstock           100         0   0.33  300.0d  2027-10-25  2027-09-22      0     0.00
SCARF-01  discontinued         14         0   0.00       -           -           -      0     0.00

5 SKU(s): 1 critical, 1 reorder, 1 ok, 1 overstock, 1 discontinued. Recommended purchase: 220 unit(s), known cost 1235.00.
```

The cancelled order in the example is excluded. Black caps are projected to run out before a new 14-day delivery could arrive, so the tool recommends an immediate order, rounded to the supplier's 10-unit case pack.

## More examples

```bash
# Save an interactive HTML report and draft purchase orders by supplier
restock-planner --orders examples/orders.csv --inventory examples/inventory.csv \
  --suppliers examples/suppliers.csv --as-of 2026-12-29 \
  --format html --output report.html --po-dir purchase-orders

# Limit spending and include orders coming due in the next week
restock-planner --orders examples/orders.csv --inventory examples/inventory.csv \
  --suppliers examples/suppliers.csv --as-of 2026-12-29 \
  --budget 900 --ahead 7 --format json --output report.json

# Give recent sales more weight and prepare for a promotion
restock-planner --orders orders.csv --inventory inventory.csv \
  --method weighted --demand-multiplier 1.25

# Combine overlapping exports from the same store
restock-planner --orders orders-october.csv orders-november.csv --inventory inventory.csv

# Use in a scheduled job; exit with status 1 if any item is critical
restock-planner --orders orders.csv --inventory inventory.csv --status critical --fail-on critical
```

## Input formats

CSV files can use UTF-8 (with or without a BOM) or UTF-16 with a BOM, and comma, tab, or semicolon delimiters. Column names are case-insensitive; underscores and spaces are treated equivalently.

### Orders

Shopify order exports are recognized by the **Lineitem quantity** column.

| Column | Required | Meaning |
| --- | --- | --- |
| Name | Yes | Order identifier, repeated for each Shopify line item |
| Created at | Yes, once per order | Order date; the recorded calendar date is used |
| Lineitem sku | Yes | SKU matched against inventory |
| Lineitem quantity | Yes | Units ordered |
| Cancelled at, Financial Status | No | Used to exclude cancelled and voided orders |

A generic CSV can use **order_id,date,sku,quantity**, with optional **cancelled** and **financial_status** columns.

If the same order occurs in multiple files, the last file replaces the entire earlier version. Identical line items within a single file are retained because they may be separate purchases. Only combine files from the same store.

### Inventory

- **Shopify inventory exports:** **SKU**, **Available (not editable)**, optional **Location**, and optional **Incoming (not editable)**. Quantities are summed across locations.
- **Shopify product exports:** **Variant SKU** and **Variant Inventory Qty**, or **SKU** and **Inventory quantity**. Image-only rows and untracked variants are skipped. Optional cost and vendor columns are read.
- **Generic CSV:** **sku,available**, with optional **title**, **incoming**, **location**, **unit_cost**, and **supplier**.

Duplicate inventory entries for the same SKU and location are errors. SKU matching is case-sensitive unless **--ignore-case** is used.

### Supplier settings

Pass **--suppliers suppliers.csv** with a required **sku** column and any of these optional columns:

| Column | Meaning |
| --- | --- |
| supplier | Supplier name; overrides the inventory vendor |
| lead_time_days | Days from placing an order to receiving it |
| cover_days | Days of demand to cover after the new order arrives |
| unit_cost | Purchase cost per unit |
| moq | Minimum order quantity |
| case_pack | Order quantities must be multiples of this number |
| discontinued | **true** to stop recommending purchases |

See [examples/suppliers.csv](examples/suppliers.csv).

### Renamed SKUs and aliases

Pass **--aliases aliases.csv** to combine old and new SKU names:

```csv
alias,sku
CAP-BLACK-OLD,CAP-BLK
CAP-BLK-2025,CAP-BLK
```

Aliases apply to orders, inventory, supplier settings, incoming shipments, and bundle definitions. Chains are followed to the final SKU; cycles and repeated aliases are errors. Stock under old and new SKUs is added together, and purchase orders use the final SKU. The final SKU's title, cost, and supplier take precedence when present. Different SKUs may share a location when they are aliases, but duplicate rows for the identical SKU and location remain errors. Supplier settings for the final SKU override alias settings.

### Bundles

Pass **--bundles bundles.csv** for products that are assembled from other inventory when sold:

```csv
bundle_sku,component_sku,quantity
GIFT-SET,CAP-BLK,1
GIFT-SET,SOAP-02,2
LARGE-GIFT,GIFT-SET,2
```

Selling one **GIFT-SET** adds demand for one black cap and two soaps. Bundles can contain other bundles; cycles are rejected. If **quantity** is omitted as a column, each component defaults to one unit; a blank quantity is an error. Bundle definitions affect only the orders in which the bundle SKU appears, so exports that already list individual components are not expanded twice.

Bundles are not purchased themselves. Record their stock and incoming shipments under the component SKUs. A bundle with its own stock or incoming units is an error; for a preassembled product that is purchased as a unit, keep it as an ordinary inventory SKU. Missing components produce warnings. Use **--ignore-case** to match bundle and alias SKUs case-insensitively.

### Incoming shipments

Pass **--incoming incoming.csv** with columns **sku,quantity,expected_date**. Dates are optional. This file **replaces** the incoming totals in the inventory file for the whole run, preventing double counting.

Undated and overdue shipments are assumed to arrive after the SKU's lead time. Change that assumption with **--incoming-days**. Overdue shipments produce a warning.

### Seasonal demand and promotions

Pass **--seasonal seasons.csv** to vary forecast demand by date. Both start and end dates are inclusive.

```csv
start_date,end_date,multiplier,sku,name
2027-01-01,2027-01-07,1.5,*,New Year promotion
11-20,11-30,2.0,,November campaign
12-20,01-02,0.5,TOTE-01,Winter slowdown
```

Use **YYYY-MM-DD** for a single period or **MM-DD** for a period that repeats every year. Annual periods can cross New Year. A blank **sku** or ***** applies to every product. A product-specific rule overrides a general rule; overlapping rules for the same scope are errors. Multipliers range from 0 to 1000, where 0 means no demand. Unlisted dates use 1. Seasonal multipliers are combined with **--demand-multiplier**, and **--aliases** also applies to seasonal rules.

The forecast uses each future day's demand to calculate stockouts, safety stock, reorder dates, and order quantities. When seasonal rules are active, the reported **Daily** demand and daily standard deviation are adjusted by the average seasonal factor over the lead time and coverage period.

By default, historical sales are used as recorded. Add **--normalize-seasonality** to divide historical sales by the seasonal factor for each past day before estimating baseline demand. Use this when your rules also describe the historical sales window. Historical days with a multiplier of 0 are excluded from that estimate. Units sold and trend still describe actual sales.

Seasonal projections look up to 3,650 days ahead. If no stockout or reorder occurs within that period, the corresponding date is left blank.

## How the plan is calculated

1. **Demand:** Divide units sold by the number of calendar days in the sales window, including days with no sales. The window ends on and includes the planning date. The default planning date is today; use **--as-of latest** to plan as of the latest order. **--method weighted** averages the full-window rate and the recent rate equally. The recent period is the shorter of 14 days and half the window, with a minimum of one day.
2. **Safety stock:** Multiply the population standard deviation of daily sales by the square root of lead time and the normal-distribution value for the chosen service level. Use **--safety-days** for a fixed number of days instead.
3. **Stock projection:** Consume stock continuously and add incoming shipments at the beginning of their expected day.
4. **Reorder point:** Daily demand during lead time plus safety stock, rounded up. Inventory position is available stock plus all incoming stock.
5. **Order quantity:** If reordering is needed, order enough to bring inventory position to demand during lead time plus coverage days, plus safety stock. Apply minimum order quantities and case packs.
6. **Budget:** Fund items in the same priority order as the report. If a full order does not fit, buy the largest allowed partial quantity and continue to the next item. This is a priority-based allocation, not a global optimizer.

| Status | Meaning |
| --- | --- |
| critical | No available stock, or projected stockout before a new order arrives |
| reorder | Inventory position is at or below the reorder point |
| upcoming | Reorder will become due within **--ahead** days |
| ok | No immediate reorder needed |
| overstock | No incoming stock and projected cover exceeds both **--overstock-days** and the replenishment horizon |
| no_sales | No demand recorded in the window; no purchase recommended |
| discontinued | Marked discontinued in supplier settings |

A critical item normally orders its usual replenishment quantity. If enough incoming units exist in total but arrive too late, the tool instead suggests one coverage period of additional stock, so an expedited order can be considered.

## Options

| Option | Default | Description |
| --- | --- | --- |
| --orders CSV [CSV ...] | Required | One or more order exports from the same store |
| --inventory CSV | Required | Inventory or product export |
| --suppliers CSV | None | Per-SKU supplier settings |
| --incoming CSV | None | Incoming shipment file |
| --incoming-days N | SKU lead time | Arrival delay for undated or overdue shipments |
| --location NAME | All | Include an inventory location; repeat for multiple locations |
| --aliases CSV | None | Map old SKUs to current SKUs |
| --bundles CSV | None | Expand bundle sales into component demand |
| --ignore-case | Off | Match SKUs case-insensitively |
| --as-of DATE | today | YYYY-MM-DD, today, or latest |
| --lookback N | 30 | Days in the sales window |
| --history-start DATE | None | First day covered by exported history; shortens the window |
| --method average or weighted | average | Demand estimation method |
| --lead-time N | 14 | Default supplier lead time in days |
| --cover-days N | 30 | Days of demand to cover after arrival |
| --service-level PCT | 95 | Service level for safety stock, from 50 to 99.9 |
| --safety-days N | Statistical | Fixed safety stock in days |
| --demand-multiplier X | 1 | Multiply estimated demand |
| --seasonal CSV | None | Seasonal or promotional demand multipliers |
| --normalize-seasonality | Off | Remove seasonal effects from historical sales |
| --overstock-days N | 120 | Threshold for overstock |
| --ahead N | 0 | Include orders due within N days |
| --budget AMOUNT | None | Maximum purchase cost; requires costs for recommended items |
| --include-cancelled | Off | Count cancelled and voided orders |
| --exclude-refunded | Off | Exclude fully refunded orders |
| --status STATUS ... | All | Filter displayed statuses |
| --supplier NAME | All | Filter displayed supplier |
| --format FORMAT | table | table, csv, json, markdown, or html |
| -o, --output FILE | stdout | Write report to a file |
| --po-dir DIR | None | Write draft purchase-order CSVs per supplier |
| --force | Off | Overwrite existing outputs; input files are always protected |
| --fail-on never, critical, or reorder | never | Exit 1 for critical items, or for critical and reorder items |
| --quiet | Off | Hide warnings on stderr |
| --version | | Show version |

Display filters do not change budget allocation or generated purchase orders. Old purchase-order files are not deleted automatically; the tool warns if the directory contains files that the current run did not generate.

Exit codes: **0** success, **1** a condition selected by **--fail-on**, and **2** invalid input or a file error.

## Library use

```python
from datetime import date
from restock_planner.inputs import read_inventory, read_orders, sku_normalizer
from restock_planner.planner import Options, build_plan

key = sku_normalizer()
orders = read_orders(["examples/orders.csv"], key, [])
inventory = read_inventory("examples/inventory.csv", key, [])
plan = build_plan(orders, inventory, Options(as_of=date(2026, 12, 29)))
print(plan.summary())
```

## Limitations

- Historical sales during stockouts can underestimate demand. The tool does not automatically infer past stockouts or seasonal patterns; supply expected seasonal changes with **--seasonal**.
- Fully refunded orders count as historical demand unless **--exclude-refunded** is set. Partial refunds are not subtracted.
- Filtering inventory by location does not filter sales, which are treated as store-wide.
- All costs are assumed to use one currency.
- Bundles and renamed SKUs are recognized only when **--bundles** or **--aliases** is provided.
- Statistical safety stock assumes independent daily demand.
- Export a complete date range. If the available history is shorter than the lookback, set **--history-start**.

## Data references

- [Shopify: Exporting orders](https://help.shopify.com/en/manual/fulfillment/managing-orders/exporting-orders)
- [Shopify: Inventory CSV files](https://help.shopify.com/en/manual/products/inventory/setup/inventory-csv)

## Development

```bash
PYTHONPATH=src python -m unittest discover -s tests -v
python examples/generate.py  # regenerate synthetic examples
```

## Contributing

Bug reports and pull requests are welcome. Include a small synthetic example when reporting an import or calculation problem, and remove customer information from shared data. Add tests for behavior changes and run the test suite before submitting a pull request.

## License

[MIT](LICENSE) © 2026 Camden Bentley.
