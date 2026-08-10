"""Hardcoded SKU catalogue.

Prices are in minor units (pence) and every SKU here is GBP. A real service
would price per merchant; this is a reference implementation, so the
catalogue is a dict.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Sku:
    sku: str
    name: str
    unit_price_minor: int


CATALOGUE: dict[str, Sku] = {
    s.sku: s
    for s in [
        Sku("ESPRESSO", "Espresso", 220),
        Sku("FLAT_WHITE", "Flat white", 340),
        Sku("LATTE_L", "Latte (large)", 380),
        Sku("COLD_BREW", "Cold brew", 400),
        Sku("TEA_POT", "Pot of tea", 280),
        Sku("ORANGE_JUICE", "Orange juice", 350),
        Sku("CROISSANT", "Butter croissant", 290),
        Sku("MUFFIN_BLUEBERRY", "Blueberry muffin", 310),
        Sku("BACON_ROLL", "Bacon roll", 620),
        Sku("AVO_TOAST", "Avocado toast", 780),
    ]
}


class UnknownSku(Exception):
    def __init__(self, sku: str) -> None:
        super().__init__(f"unknown sku: {sku}")
        self.sku = sku


def price_line(sku: str, qty: int) -> tuple[Sku, int]:
    """Return the catalogue entry and the line total in minor units."""
    entry = CATALOGUE.get(sku)
    if entry is None:
        raise UnknownSku(sku)
    return entry, entry.unit_price_minor * qty
