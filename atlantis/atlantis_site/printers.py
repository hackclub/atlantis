"""The printer tech trees, one per manufacturer track.

Everyone starts by logging `ENTRY_HOURS` hours, which buys the cheapest
printer on their track; from there each printer is unlocked by spending pearls
on the step that leads to it. A track's map under
assets/img/printer/map_<slug>.webp draws that tree as a constellation, and the
`x`/`y` on each printer is the percentage position of its dot on that image —
the star overlay in printer_track.html is laid over the map at those points,
so the two have to be edited together.

Pearl figures are the per-step costs off the tech-tree diagrams, less 4% on
the printer tracks (each step rounded to the nearest pearl). What a
printer costs in total is the sum of the steps leading to it plus the track's
entry pearls, which is what `tracks()` works out. What a printer *sells* for
is deliberately absent: the cost a person is shown is only ever hours and
pearls. The BYOP tiers are the exception, and not really one — the dollars in
their names are the grant each tier hands you, not a price it charges.

Alongside that cost, `tracks()` also works out a pace: the steady hours-a-week
someone would need to CAD, every week of the season, to have exactly that many
pearls banked by the end. See `_weekly_hours_estimate`.
"""

from decimal import ROUND_CEILING, Decimal

from . import weeks
from .models import CHALLENGE_BASE_PEARLS_PER_HOUR, CHALLENGE_BONUS_PEARLS_PER_HOUR

ENTRY_HOURS = 40

# Each printer is (name, parent, pearls-for-this-step, x%, y%). The parent is
# the printer it is upgraded from, and None marks the one the entry hours buy.
# Order is the order they are drawn in; it plays no part in the costing.
TRACKS = (
    {
        "slug": "bambu",
        "unit": "printers",
        "name": "Bambu Lab",
        "creature": "the hammerhead",
        # Qidi is the only track whose entry hours stop short of its cheapest
        # printer, so every other track opens at zero pearls.
        "entry_pearls": 0,
        "printers": (
            ("A1 Mini", None, 0, 10.68, 60.53),
            ("A1 Mini Combo", "A1 Mini", 230, 23.29, 65.49),
            ("A1", "A1 Mini", 230, 23.55, 54.20),
            ("A1 Combo", "A1", 278, 36.38, 59.12),
            ("P1S", "A1", 278, 36.42, 43.23),
            ("P1S Combo", "P1S", 422, 50.03, 53.33),
            ("P2S", "P1S", 422, 49.24, 39.59),
            ("P2S Combo", "P2S", 278, 62.78, 50.72),
            ("X2D", "P2S", 278, 63.60, 40.00),
            ("X2D Combo", "X2D", 701, 76.52, 53.97),
            ("H2S", "X2D", 1680, 75.45, 34.22),
            ("H2S Combo", "H2S", 701, 89.26, 27.56),
        ),
    },
    {
        "slug": "elegoo",
        "unit": "printers",
        "name": "Elegoo",
        "creature": "the conch",
        "entry_pearls": 0,
        "printers": (
            ("Neptune 4", None, 0, 23.82, 67.64),
            ("Neptune 4 Pro", "Neptune 4", 67, 35.63, 67.27),
            ("Neptune 4 Plus", "Neptune 4 Pro", 384, 49.26, 54.34),
            ("Neptune 4 Max Bundle", "Neptune 4 Plus", 259, 58.58, 39.19),
            ("Centauri Carbon 2", "Neptune 4 Pro", 211, 52.81, 69.10),
            ("Centauri Carbon 2 Combo", "Centauri Carbon 2", 230, 65.02, 62.10),
        ),
    },
    {
        "slug": "qidi",
        "unit": "printers",
        "name": "Qidi",
        "creature": "the humpback",
        # 40 hours is worth $300 on this track and the Q2C is about $495, so
        # the opening printer is hours plus pearls where the others are hours.
        "entry_pearls": 390,
        "printers": (
            ("Q2C", None, 0, 20.60, 20.63),
            ("Q2C Combo", "Q2C", 374, 26.93, 44.83),
            ("Q2", "Q2C", 298, 34.36, 30.01),
            ("Q2 Combo", "Q2", 374, 43.40, 58.98),
            ("Plus 4", "Q2", 374, 46.46, 40.40),
            ("Plus 4 Combo", "Plus 4", 374, 59.09, 65.55),
            ("Plus 5", "Plus 4", 250, 62.60, 39.89),
            ("Plus 5 Combo", "Plus 5", 374, 74.05, 71.17),
            ("Max 4", "Plus 5", 874, 75.91, 43.68),
            ("Max 4 Combo", "Max 4", 499, 86.44, 52.80),
        ),
    },
    {
        "slug": "creality",
        "unit": "printers",
        "name": "Creality",
        "creature": "the coral",
        "entry_pearls": 0,
        "printers": (
            ("Ender 3 V3 SE", None, 0, 16.82, 67.36),
            ("Ender 3 V3 KE", "Ender 3 V3 SE", 154, 26.87, 55.94),
            ("Ender 3 V3 Plus", "Ender 3 V3 KE", 355, 37.92, 36.78),
            ("K2", "Ender 3 V3 KE", 317, 41.26, 55.90),
            ("K2 Combo", "K2", 355, 62.69, 36.09),
            ("K2 Pro", "K2", 499, 65.51, 46.14),
            ("K2 Pro Combo", "K2 Pro", 499, 77.44, 30.41),
            ("K2 Plus", "K2 Pro", 998, 80.14, 40.64),
            ("K2 Plus Combo", "K2 Plus", 547, 90.58, 23.00),
        ),
    },
    {
        "slug": "byop",
        "unit": "grant tiers",
        "name": "Buy your own printer",
        "creature": "the ray",
        "entry_pearls": 0,
        # A tier is named by the grant it carries, which is the one dollar
        # figure the site shows: it is a budget to spend, not a price to pay.
        # $50 of grant was 105 pearls — the diagrams' "grant cost times 2.1" —
        # until every pearl tier was inflated by 10%, to 115.5 a step. Steps
        # alternate 116 and 115 so each tier's total is its old one times 1.1,
        # rounded: 116, 231, 347, ... 924. The $250 tier stays pearl-free.
        "printers": (
            ("$250 grant", None, 0, 14.77, 33.27),
            ("$300 grant", "$250 grant", 116, 23.48, 24.08),
            ("$350 grant", "$300 grant", 115, 34.09, 33.36),
            ("$400 grant", "$350 grant", 116, 42.17, 42.50),
            ("$450 grant", "$400 grant", 115, 51.18, 37.50),
            ("$500 grant", "$450 grant", 116, 64.96, 38.33),
            ("$550 grant", "$500 grant", 115, 72.90, 45.96),
            ("$600 grant", "$550 grant", 116, 80.97, 36.06),
            ("$650 grant", "$600 grant", 115, 90.16, 53.30),
        ),
    },
)


def _total_pearls(printers, entry_pearls):
    """What each printer costs in pearls all in, keyed by name.

    Walks up the parent chain per printer rather than assuming the tuples are
    in tree order, so the tables above can stay in drawing order.
    """
    steps = {name: (parent, pearls) for name, parent, pearls, _x, _y in printers}
    totals = {}

    for name in steps:
        total, at, seen = entry_pearls, name, set()
        while at is not None:
            if at in seen:
                raise ValueError(f"{name} sits on a cycle of upgrades")
            seen.add(at)
            parent, pearls = steps[at]
            total += pearls
            at = parent
        totals[name] = total

    return totals


def _label(pearls):
    """The one cost a person is shown: hours, and pearls when there are any."""
    if pearls:
        return f"{ENTRY_HOURS} hours + {pearls} pearls"
    return f"{ENTRY_HOURS} hours"


# A week of the minimum alone banks this many pearls: the required five hours,
# paid at the base rate, and nowhere else. Free money in the sense that it
# happens just by staying in the program — the season pays out
# WEEKLY_BASELINE_PEARLS * weeks.week_count() of it to everyone who survives,
# before a single bonus hour is worked.
WEEKLY_BASELINE_PEARLS = weeks.WEEKLY_HOURS * CHALLENGE_BASE_PEARLS_PER_HOUR


def _weekly_hours_estimate(pearls):
    """The steady weekly pace a printer costing `pearls` works out to.

    Assumes the same number of hours every week of the season: the required
    five at the base rate, and the same handful more each week at the bonus
    rate, landing on exactly `pearls` by the last week. That's a plan, not a
    prediction — nobody's weeks are actually this even — but it is the only
    single number that answers "about how much CAD a week does this take,"
    which is what a person staring at a tree of stars actually wants to know.

    A cost the required hours alone would cover over the season (everything up
    to WEEKLY_BASELINE_PEARLS * weeks.week_count()) costs no extra time at all,
    so the floor is always the required five.
    """
    season = weeks.week_count()
    baseline_total = WEEKLY_BASELINE_PEARLS * season
    extra_pearls = max(Decimal(pearls) - baseline_total, Decimal(0))
    extra_hours_per_week = extra_pearls / (CHALLENGE_BONUS_PEARLS_PER_HOUR * season)
    return weeks.WEEKLY_HOURS + extra_hours_per_week


def _pace_label(pearls):
    """"~7.7h/week" — the estimate, rounded up to a tenth of an hour.

    A tenth rather than a whole hour because so many of these land just past a
    round number (Bambu's A1 is 7.7, not 7 or 8) that rounding off would make
    every printer on a track look like it costs the same pace as its neighbor.

    Rounded up rather than to the nearest tenth: this is a pace to follow, not
    a figure to audit, and the ordinary rounding a display number gets can
    land exactly on a tenth's boundary and round it down — 11.25 becomes 11.2,
    not 11.3, under the banker's rounding Decimal uses by default. Someone
    doing exactly what the star tells them every week must end up with at
    least as many pearls as it costs, never a hair short of it.
    """
    return f"~{_pace_hours(pearls)}h/week"


def _pace_hours(pearls):
    """The weekly-hours estimate as the pace labels show it: up to a tenth."""
    return _weekly_hours_estimate(pearls).quantize(Decimal("0.1"), rounding=ROUND_CEILING)


def tracks():
    """The tracks with every printer costed, ready for a template.

    Each printer gains `pearls` (the total, not the step), a `cost` string for
    the hover label, a `pace` string estimating the weekly hours it takes, and
    an `align` telling the overlay which way to hang that label so it does not
    run off the edge of the map.
    """
    out = []

    for track in TRACKS:
        totals = _total_pearls(track["printers"], track["entry_pearls"])
        printers = [
            {
                "name": name,
                "pearls": totals[name],
                "cost": _label(totals[name]),
                "pace": _pace_label(totals[name]),
                "x": x,
                "y": y,
            }
            for name, _parent, _pearls, x, y in track["printers"]
        ]
        out.append({
            **track,
            "printers": printers,
            "entry_cost": _label(track["entry_pearls"]),
            "entry_pace": _pace_label(track["entry_pearls"]),
            # Whole hours print without the ".0": "from 5 hours per week".
            "entry_hours_per_week": f"{_pace_hours(track['entry_pearls']).normalize():f}",
        })

    return out


def track(slug):
    """One costed track by slug, or None if there is no such track."""
    return next((t for t in tracks() if t["slug"] == slug), None)


def printer(slug, name):
    """One costed printer by track and name, or None."""
    chosen = track(slug)
    if chosen is None:
        return None
    return next((p for p in chosen["printers"] if p["name"] == name), None)


def item_key(slug, name):
    """The stable key tying a shop Item row back to a printer on a tree."""
    return f"{slug}:{name}"


# Every printer needs a shop Item behind it, because a claim becomes an
# ordinary Order and fulfillment already knows how to post one of those. These
# rows are hidden from the shelves — Item.Kind.PRINTER is filtered out of the
# shop — and exist only as that join.
PRINTER_CATEGORY = "Printers"


def sync_printer_items(Item=None):
    """Make the hidden printer Items match the trees above. Returns counts.

    Idempotent, and safe to run whenever printers.py changes: a printer that is
    new gets a row, one whose price moved gets updated, and one that has been
    taken off a tree is marked deleted rather than removed, because orders
    already point at it.

    `Item` is passed in by the data migration, which has to use the historical
    model rather than the live one.
    """
    if Item is None:
        from .models import Item

    seen, created, updated = set(), [], []
    rows = {row.printer_key: row for row in Item.objects.exclude(printer_key="")}

    for spec in tracks():
        for entry in spec["printers"]:
            key = item_key(spec["slug"], entry["name"])
            seen.add(key)
            fields = {
                "name": entry["name"][:60],
                "description": f"{spec['name']} · {entry['cost']}"[:500],
                "cost": entry["pearls"],
                "category": PRINTER_CATEGORY,
                "kind": "printer",
                "stock": -1,
                "deleted": False,
            }
            row = rows.get(key)
            if row is None:
                created.append(Item(printer_key=key, **fields))
                continue
            if any(getattr(row, f) != v for f, v in fields.items()):
                for f, v in fields.items():
                    setattr(row, f, v)
                updated.append(row)

    Item.objects.bulk_create(created)
    if updated:
        Item.objects.bulk_update(updated, list(fields))

    retired = (
        Item.objects.filter(kind="printer", deleted=False)
        .exclude(printer_key__in=seen)
        .update(deleted=True)
    )
    return {"created": len(created), "updated": len(updated), "retired": retired}
