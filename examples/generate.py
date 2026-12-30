"""Regenerate the synthetic example data: python3 examples/generate.py"""
import csv
from datetime import date, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent


def write(name, header, rows):
    with (HERE / name).open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(header)
        w.writerows(rows)


def main():
    end = date(2026, 12, 29)
    orders = []
    number = 1001
    products = [("CAP-BLK", "Linen Cap - Black"), ("CAP-NAT", "Linen Cap - Natural"),
                ("TOTE-01", "Canvas Tote"), ("SOAP-02", "Handmade Soap")]
    for offset in range(30):
        day = end - timedelta(days=29 - offset)
        order = f"#{number}"
        number += 1
        quantities = [3 + offset % 3, 1 + offset % 2, 1 if offset % 3 == 0 else 0, 2]
        first = True
        for (sku, name), qty in zip(products, quantities):
            if not qty:
                continue
            orders.append([
                order, f"{day.isoformat()} 10:30:00 -0600" if first else "",
                "paid" if first else "", "", qty, name, sku,
            ])
            first = False
    orders.append(["#2001", "2026-12-28 12:00:00 -0600", "paid", "2026-12-28 13:00:00 -0600",
                   50, "Linen Cap - Black", "CAP-BLK"])
    write("orders.csv",
          ["Name", "Created at", "Financial Status", "Cancelled at", "Lineitem quantity",
           "Lineitem name", "Lineitem sku"], orders)
    write("inventory.csv",
          ["Handle", "Title", "SKU", "Location", "Incoming (not editable)", "Available (not editable)"],
          [
              ["linen-cap", "Linen Cap - Black", "CAP-BLK", "Main", 0, 18],
              ["linen-cap", "Linen Cap - Black", "CAP-BLK", "Warehouse", 0, 12],
              ["linen-cap", "Linen Cap - Natural", "CAP-NAT", "Main", 20, 35],
              ["canvas-tote", "Canvas Tote", "TOTE-01", "Main", 0, 100],
              ["handmade-soap", "Handmade Soap", "SOAP-02", "Main", 0, 10],
              ["old-scarf", "Old Scarf", "SCARF-01", "Main", 0, 14],
          ])
    write("suppliers.csv",
          ["sku", "supplier", "lead_time_days", "unit_cost", "moq", "case_pack", "discontinued"],
          [
              ["CAP-BLK", "North Apparel", 14, "6.50", 50, 10, "false"],
              ["CAP-NAT", "North Apparel", 14, "6.50", 50, 10, "false"],
              ["TOTE-01", "North Apparel", 21, "4.00", 20, 10, "false"],
              ["SOAP-02", "Local Goods", 5, "3.25", 24, 12, "false"],
              ["SCARF-01", "North Apparel", 14, "8.00", 1, 1, "true"],
          ])
    write("incoming.csv", ["sku", "quantity", "expected_date"], [["CAP-NAT", 20, "2027-01-03"]])


if __name__ == "__main__":
    main()
