"""Resolve renamed SKUs and expand sold bundles into component products."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Callable, Optional

from .inputs import (
    Incoming, InputError, Order, OrderLine, Stock, Supplier,
    get, parse_int, read_table,
)

Key = Callable[[str], str]
Recipe = dict[str, list[tuple[str, int]]]


def read_aliases(path: str | Path, key: Key) -> dict[str, str]:
    t = read_table(path)
    c_alias = t.require("alias", "Alias", "Old SKU", "From SKU")
    c_sku = t.require("canonical SKU", "SKU", "Canonical SKU", "New SKU", "To SKU")
    aliases: dict[str, str] = {}
    for line, row in t.rows:
        where = f"{t.path}:{line}"
        alias, sku = key(get(row, c_alias)), key(get(row, c_sku))
        if not alias or not sku:
            raise InputError(f"{where}: alias and canonical SKU are required")
        if alias == sku:
            raise InputError(f"{where}: SKU '{alias}' cannot be an alias of itself")
        if alias in aliases:
            raise InputError(f"{where}: duplicate alias '{alias}'")
        aliases[alias] = sku
    return resolve_aliases(aliases, t.path)


def resolve_aliases(aliases: dict[str, str], path: str = "aliases") -> dict[str, str]:
    """Flatten chains so every alias points directly to its final SKU."""
    result: dict[str, str] = {}
    for start in aliases:
        path_nodes: list[str] = []
        visiting: set[str] = set()
        current = start
        while current in aliases and current not in result:
            if current in visiting:
                cycle = path_nodes[path_nodes.index(current):] + [current]
                raise InputError(f"{path}: SKU alias cycle: {' -> '.join(cycle)}")
            visiting.add(current)
            path_nodes.append(current)
            current = aliases[current]
        final = result.get(current, current)
        for node in path_nodes:
            result[node] = final
    return result


def read_bundles(
    path: str | Path, key: Key, aliases: Optional[dict[str, str]] = None
) -> dict[str, dict[str, int]]:
    """Read and flatten a bundle definition; nested bundles become leaf components."""
    aliases = aliases or {}

    def canonical(value: str) -> str:
        sku = key(value)
        return aliases.get(sku, sku)

    t = read_table(path)
    c_bundle = t.require("bundle SKU", "Bundle SKU", "Bundle", "Parent SKU")
    c_component = t.require("component SKU", "Component SKU", "Component")
    c_qty = t.find("Quantity", "Component Quantity")
    raw: dict[str, dict[str, int]] = {}
    for line, row in t.rows:
        where = f"{t.path}:{line}"
        bundle, component = canonical(get(row, c_bundle)), canonical(get(row, c_component))
        if not bundle or not component:
            raise InputError(f"{where}: bundle SKU and component SKU are required")
        q = get(row, c_qty)
        if c_qty is not None and not q:
            raise InputError(f"{where}: missing component quantity")
        quantity = parse_int(q, where + " quantity", minimum=1) if q else 1
        parts = raw.setdefault(bundle, {})
        if component in parts:
            raise InputError(
                f"{where}: duplicate component '{component}' in bundle '{bundle}'; combine the rows"
            )
        parts[component] = quantity

    # Iterative depth-first search keeps deeply nested definitions from exhausting the stack.
    flat: dict[str, dict[str, int]] = {}
    for root in raw:
        if root in flat:
            continue
        stack: list[tuple[str, bool]] = [(root, False)]
        active: list[str] = []
        on_path: set[str] = set()
        while stack:
            node, expanded = stack.pop()
            if expanded:
                active.pop()
                on_path.remove(node)
                totals: dict[str, int] = {}
                for component, quantity in raw[node].items():
                    leaves = flat[component] if component in raw else {component: 1}
                    for leaf, count in leaves.items():
                        total = totals.get(leaf, 0) + count * quantity
                        if total > 1_000_000_000:
                            raise InputError(f"{t.path}: bundle '{node}' has too many units of '{leaf}'")
                        totals[leaf] = total
                flat[node] = totals
                continue
            if node in flat:
                continue
            if node in on_path:
                cycle = active[active.index(node):] + [node]
                raise InputError(f"{t.path}: bundle cycle: {' -> '.join(cycle)}")
            active.append(node)
            on_path.add(node)
            stack.append((node, True))
            for component in reversed(list(raw[node])):
                if component in raw and component not in flat:
                    stack.append((component, False))
    return flat


def merge_inventory(
    inventory: dict[str, Stock], aliases: dict[str, str], warnings: list[str]
) -> dict[str, Stock]:
    result: dict[str, Stock] = {}
    # Put canonical rows first so their descriptive data wins.
    ordered = sorted(inventory.items(), key=lambda pair: pair[0] in aliases)
    for sku, stock in ordered:
        target = aliases.get(sku, sku)
        if target not in result:
            result[target] = replace(stock, sku=target)
            continue
        current = result[target]
        current.available += stock.available
        current.incoming += stock.incoming
        if not current.name:
            current.name = stock.name
        if not current.supplier:
            current.supplier = stock.supplier
        if current.unit_cost is None:
            current.unit_cost = stock.unit_cost
        elif stock.unit_cost is not None and stock.unit_cost != current.unit_cost:
            warnings.append(
                f"Different inventory costs for alias '{sku}' and SKU '{target}'; "
                f"using {current.unit_cost:g} unless supplier settings override it."
            )
    return result


def map_inputs(
    orders: list[Order],
    inventory: dict[str, Stock],
    suppliers: dict[str, Supplier],
    incoming: Optional[list[Incoming]],
    warnings: list[str],
    aliases: Optional[dict[str, str]] = None,
    bundles: Optional[dict[str, dict[str, int]]] = None,
) -> tuple[list[Order], dict[str, Stock], dict[str, Supplier], Optional[list[Incoming]]]:
    """Return mapped copies of inputs. Bundles must already be flattened and canonical."""
    aliases = aliases or {}
    bundles = bundles or {}

    def canonical(sku: str) -> str:
        return aliases.get(sku, sku)

    stock = merge_inventory(inventory, aliases, warnings)
    shipments = (
        [replace(s, sku=canonical(s.sku)) for s in incoming] if incoming is not None else None
    )
    settings: dict[str, Supplier] = {}
    for sku, setting in sorted(suppliers.items(), key=lambda pair: pair[0] in aliases):
        target = canonical(sku)
        mapped = replace(setting, sku=target)
        if target not in settings:
            settings[target] = mapped
        elif sku not in aliases or settings[target] == mapped:
            if settings[target] != mapped:
                raise InputError(f"conflicting supplier settings for SKU '{target}'")
        elif target in suppliers:
            warnings.append(
                f"Ignored supplier settings for alias '{sku}'; using settings for '{target}'."
            )
        else:
            raise InputError(f"conflicting supplier settings for aliases of SKU '{target}'")

    incoming_bundles = {s.sku for s in shipments or [] if s.sku in bundles}
    for bundle, components in bundles.items():
        existing = stock.pop(bundle, None)
        if existing is not None and (
            existing.available != 0 or (shipments is None and existing.incoming != 0)
        ):
            raise InputError(
                f"bundle '{bundle}' has inventory recorded for the bundle itself; "
                "record its stock under the component SKUs, or remove it from the bundle file "
                "if it is a preassembled product"
            )
        if bundle in incoming_bundles:
            raise InputError(
                f"incoming shipments for bundle '{bundle}' must be recorded under its component SKUs"
            )
        if bundle in settings:
            del settings[bundle]
            warnings.append(f"Ignored supplier settings for bundle '{bundle}'; purchasing uses its components.")
        missing = sorted(c for c in components if c not in stock)
        if missing:
            warnings.append(
                f"Bundle '{bundle}' has component SKU(s) absent from inventory: {', '.join(missing)}."
            )

    mapped_orders: list[Order] = []
    for order in orders:
        lines: list[OrderLine] = []
        for line in order.lines:
            sku = canonical(line.sku)
            if sku in bundles:
                for component, count in bundles[sku].items():
                    name = stock[component].name if component in stock else ""
                    lines.append(OrderLine(component, name, line.quantity * count))
            else:
                lines.append(replace(line, sku=sku))
        mapped_orders.append(replace(order, lines=lines))
    return mapped_orders, stock, settings, shipments
