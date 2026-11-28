"""Vendor order-coverage rules and WhatsApp message builders.

A vendor declares where they accept orders:
  own_area    - only the town they are based in
  all_ghana   - anywhere in Ghana
  selected    - a set of regions, each with a set of towns

Coverage is stored on the users row as:
  order_coverage  'own_area' | 'all_ghana' | 'selected'
  order_regions   JSON list of region names
  order_towns     JSON list of town names
"""

import json

from ghana_locations import normalise, region_of_town, towns_for

COVERAGE_OWN_AREA = "own_area"
COVERAGE_ALL_GHANA = "all_ghana"
COVERAGE_SELECTED = "selected"

COVERAGE_LABELS = {
    COVERAGE_OWN_AREA: "My area only",
    COVERAGE_ALL_GHANA: "All of Ghana",
    COVERAGE_SELECTED: "Selected areas",
}


def _load_list(raw):
    """Parse a JSON list column, tolerating NULL and malformed values."""
    if not raw:
        return []
    if isinstance(raw, (list, tuple)):
        return [str(item) for item in raw]
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return []
    if not isinstance(parsed, list):
        return []
    return [str(item) for item in parsed]


def vendor_coverage(vendor):
    """Return the normalised coverage settings for a vendor row."""
    if not vendor:
        return {
            "mode": COVERAGE_ALL_GHANA,
            "regions": [],
            "towns": [],
            "home_town": "",
            "home_region": "",
            "label": COVERAGE_LABELS[COVERAGE_ALL_GHANA],
        }

    mode = (vendor.get("order_coverage") or COVERAGE_ALL_GHANA).strip().lower()
    if mode not in COVERAGE_LABELS:
        mode = COVERAGE_ALL_GHANA

    home_town = (vendor.get("business_location") or "").strip()
    home_region = (vendor.get("delivery_region") or "").strip() or (region_of_town(home_town) or "")

    return {
        "mode": mode,
        "regions": _load_list(vendor.get("order_regions")),
        "towns": _load_list(vendor.get("order_towns")),
        "home_town": home_town,
        "home_region": home_region,
        "label": COVERAGE_LABELS[mode],
    }


def vendor_serves(vendor, region, town):
    """True when the vendor accepts orders delivered to this region/town.

    An unknown buyer location is treated as served so that a missing profile
    field never blocks a legitimate order; the checkout step collects it.
    """
    coverage = vendor_coverage(vendor)
    mode = coverage["mode"]

    if mode == COVERAGE_ALL_GHANA:
        return True

    town_key = normalise(town)
    region_key = normalise(region)

    if not town_key and not region_key:
        return True

    if mode == COVERAGE_OWN_AREA:
        home = normalise(coverage["home_town"])
        if not home:
            return True
        return bool(town_key) and town_key == home

    # selected areas
    selected_towns = {normalise(t) for t in coverage["towns"]}
    selected_regions = {normalise(r) for r in coverage["regions"]}

    if town_key and town_key in selected_towns:
        return True
    if region_key and region_key in selected_regions:
        # A region is only fully covered when the vendor ticked every town in it.
        region_towns = {normalise(t) for t in towns_for(region)}
        if region_towns and region_towns.issubset(selected_towns):
            return True
    return False


def coverage_summary(vendor):
    """Human-readable description of where a vendor takes orders."""
    coverage = vendor_coverage(vendor)
    mode = coverage["mode"]

    if mode == COVERAGE_ALL_GHANA:
        return "All of Ghana"
    if mode == COVERAGE_OWN_AREA:
        return coverage["home_town"] or "My area only"

    towns = coverage["towns"]
    if not towns:
        return "Selected areas"
    if len(towns) <= 4:
        return ", ".join(towns)
    return f"{', '.join(towns[:4])} and {len(towns) - 4} more"


def build_order_message(store_name, items, total, location, out_of_area=False):
    """Prefilled WhatsApp text for a buyer contacting a vendor about an order.

    items is a list of (title, quantity) pairs.
    """
    store = (store_name or "there").strip()
    lines = [f"Hi {store},"]

    if items:
        lines.append("I want to buy:")
        for title, qty in items:
            lines.append(f"• {qty} x {title}")
    else:
        lines.append("I want to place an order.")

    lines.append(f"Total: GHS {total:.2f}")
    lines.append(f"Deliver to: {location or 'my location'}")

    if out_of_area:
        lines.append(
            f"But you do not take orders from {location or 'my location'} "
            "and I want to be sure about it."
        )
        lines.append("May I proceed with payment?")
    else:
        lines.append("May I proceed with payment?")

    return "\n".join(lines)


def build_out_of_area_message(store_name, items, total, location):
    """The shorter warning message used from the cart page."""
    store = (store_name or "there").strip()
    count = sum(qty for _, qty in items) if items else 0
    return (
        f"Hi {store}, I want to buy these {count} item(s) for GHS {total:.2f} "
        f"but you do not take orders from {location or 'my location'} "
        "and I want to be sure about it."
    )
