"""Shipping quotes, in cents. The basket asks for a quote on every page view,
so quotes are memoized."""
from memo import memoize

FIRST_KG = {"domestic": 500, "europe": 1200, "world": 2000}
EXTRA_KG = {"domestic": 100, "europe": 300, "world": 500}


@memoize
def quote(weight_kg, zone, express=False):
    """Price to ship a parcel of `weight_kg` whole kilograms (at least 1)."""
    cents = FIRST_KG[zone] + EXTRA_KG[zone] * (weight_kg - 1)
    return cents * 2 if express else cents
