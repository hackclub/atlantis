from datetime import datetime
from zoneinfo import ZoneInfo

from django.db.models import Sum
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone

from ...daily_streak import can_keep_streak, daily_streak
from ...models import T1, T2, T3, Timelapse
from ..helpers import check_perms, staff_member_required
from .queue import QUEUE_PERMS, QUEUES, cached_pending_hours, can_open_queue

# The desks in the order a ship passes through them, which is also the order
# the public /queue/ page lists them in.
PIPELINE = ("lookout", "t1", "t2", "t3")

FULFILLMENT_PERMS = ["atlantis_site.organizer", "atlantis_site.fulfillment"]


def _has_any(user, perms):
    return any(user.has_perm(perm) for perm in perms)


EASTERN = ZoneInfo("America/New_York")
REVIEW_SPRINT_START = datetime(2026, 11, 26, tzinfo=EASTERN)
REVIEW_SPRINT_END = datetime(2026, 12, 4, tzinfo=EASTERN)
REVIEW_SPRINT_MILESTONE = 1000
REVIEW_SPRINT_GOAL = 2500


def review_sprint(now):
    """Recorded project time on ships approved or rejected during the sprint.

    The IN filter sums each recording once even if a ship has decisions at
    several tiers (or several passes at the same tier). A new ship can add
    new recordings from the same project without re-counting earlier ones.
    """
    window = {
        "reviewed_at__gte": REVIEW_SPRINT_START,
        "reviewed_at__lt": REVIEW_SPRINT_END,
        "reviewed_at__lte": now,
    }
    t1 = T1.objects.filter(changes_requested=False, **window).values_list("ship_id", flat=True)
    t2 = T2.objects.filter(decision=T2.Decision.APPROVE, **window).values_list("ship_id", flat=True)
    t3 = T3.objects.filter(decision=T3.Decision.APPROVE, **window).values_list("ship_id", flat=True)
    reviewed_ships = t1.order_by().union(t2.order_by(), t3.order_by(), all=True)
    seconds = Timelapse.objects.filter(
        journal__ship_id__in=reviewed_ships,
        journal__ship__project__deleted=False,
    ).aggregate(total=Sum("tracked_seconds"))["total"] or 0
    minutes = seconds // 60
    return {
        "hours": minutes // 60,
        "progress_minutes": min(minutes, REVIEW_SPRINT_GOAL * 60),
        "goal_minutes": REVIEW_SPRINT_GOAL * 60,
        "milestone": REVIEW_SPRINT_MILESTONE,
        "goal": REVIEW_SPRINT_GOAL,
        "first_reached": minutes >= REVIEW_SPRINT_MILESTONE * 60,
        "goal_reached": minutes >= REVIEW_SPRINT_GOAL * 60,
        "ended": now >= REVIEW_SPRINT_END,
    }


def desks_for(request):
    """What is waiting on each desk the request's user can open, for the
    admin home.

    The counts are the rail's own cached ones, so the home page and the badges
    beside it can't disagree and a warm page load counts nothing. The hours
    are the desk's own "hours pending" figure, cached and cleared alongside
    them (queue.cached_pending_hours); an empty desk isn't asked for any.
    """
    user = request.user
    # Imported here: nav_badges imports this package (for QUEUES), so a
    # module-level import is circular whenever nav_badges loads first.
    from ...templatetags.nav_badges import cached_pending_count

    desks = []
    for key in PIPELINE:
        if not can_open_queue(user, key):
            continue
        queue = QUEUES[key]
        count = cached_pending_count(key, request)
        desks.append({
            "short": queue.short,
            "label": queue.label,
            "accent": queue.accent,
            "count": count,
            "noun": queue.noun,
            # Filled in below, with one cache read for every desk.
            "hours": None,
            "key": key,
            "hours_title": (
                "Recorded hours waiting for timelapse review" if key == "lookout"
                else "Approved hours these ships would pay out"
            ),
            "url": queue.dash_url(),
            # Starting takes a claim, which is narrower than looking: a
            # reviewer lead can read the T1 desk but not work it.
            "start_url": (
                reverse(queue.next_url)
                if count and _has_any(user, QUEUE_PERMS[key]) else None
            ),
        })
    hours = cached_pending_hours(*(desk["key"] for desk in desks if desk["count"]))
    for desk in desks:
        desk["hours"] = hours.get(desk.pop("key"))
    if _has_any(user, FULFILLMENT_PERMS):
        desks.append({
            "short": "Shop",
            "label": "Fulfillment",
            "accent": "good",
            "count": cached_pending_count("fulfillment", request),
            "noun": "order",
            # Orders aren't hours of anybody's work.
            "hours": None,
            "url": reverse("fulfillment_dash"),
            "start_url": None,
        })
    return desks


@staff_member_required
@check_perms(["atlantis_site.organizer", "atlantis_site.fulfillment", "atlantis_site.t1_review", "atlantis_site.t2_review", "atlantis_site.baller", "atlantis_site.t3_review", "atlantis_site.timelapse_review", "atlantis_site.reviewer_lead", "atlantis_site.metrics"])
def admin_dash(request):
    user = request.user
    show_sprint = can_keep_streak(user) or _has_any(user, [
        "atlantis_site.timelapse_review", "atlantis_site.reviewer_lead",
    ])
    return render(request, "root/home.html", {
        "review_sprint": review_sprint(timezone.now()) if show_sprint else None,
        "desks": desks_for(request),
        # Only for whoever can make the reviews it counts.
        "daily": daily_streak(user) if can_keep_streak(user) else None,
    })
