"""The pending counts the admin rail wears next to each desk.

A reviewer arriving at /root asks one question first — which queue needs me? —
and answering it used to mean opening all five pages. The badges put the answer
in the sidebar, so the rail is the triage.

The rail is on every admin page, so the counts are cached for half a minute
(PENDING_COUNT_TTL). A count doesn't depend on who is asking — permissions only
decide which badges are drawn — so every desk's count sits in one cache entry
shared by every reviewer. When it has run out, the next page load counts every
desk and writes them back together, since the cache is a database table and a
key per desk would cost a query for each. That means a reviewer who holds one
desk can pay for every desk's count, at most once per TTL for everyone.

A decision clears the counts on its way to the next item (go_to_next), so the
reviewer who made it never sees their own work still counted; somebody else's
decision can take up to the TTL to show.
"""

from django import template
from django.core.cache import cache
from django.db.models import Count, Q
from django.urls import reverse
from django.utils.html import format_html
from django.utils.safestring import mark_safe

from ..models import Order, Ship
from ..views.admin.queue import (
    PENDING_COUNT_KEYS, PENDING_COUNT_TTL, PENDING_COUNTS_CACHE_KEY, QUEUES,
)

register = template.Library()

# Past this the exact number stops being information a reviewer acts on, and a
# four-digit badge would push the rail's links around.
BADGE_MAX = 99


def pending_count(key):
    """How many things are waiting on one desk.

    The review desks answer with their own queue — the same set `next` walks —
    so a badge can never disagree with the page it links to.
    """
    return pending_counts((key,))[key]


# The desks whose queues are ships, counted together by pending_counts.
SHIP_DESKS = ("t1", "t2", "t3")


def pending_counts(keys=PENDING_COUNT_KEYS):
    """{desk: pending_count(desk)} for each of `keys`.

    The ship desks are counted in one query, each over its own queue as a
    subquery, so every desk still answers with exactly the set its page
    walks; the others are a query each.
    """
    counts = {}
    ship_keys = [key for key in keys if key in SHIP_DESKS]
    if ship_keys:
        counts.update(Ship.objects.aggregate(**{
            key: Count("id", filter=Q(pk__in=QUEUES[key].pending().values("pk")))
            for key in ship_keys
        }))
    for key in keys:
        if key == "fulfillment":
            counts[key] = Order.objects.filter(status=Order.OrderStatus.PENDING).count()
        elif key not in SHIP_DESKS:
            counts[key] = QUEUES[key].pending().count()
    return counts


def cached_pending_count(key, request=None):
    """pending_count, as of at most PENDING_COUNT_TTL seconds ago.

    Every desk's count is read with one cache query and, given the request,
    kept on it, so the rail's badges and the admin home's desks cost that one
    query between them.
    """
    counts = getattr(request, "_pending_counts", None)
    if counts is None:
        counts = cache.get(PENDING_COUNTS_CACHE_KEY)
        if counts is None or set(counts) != set(PENDING_COUNT_KEYS):
            counts = pending_counts()
            cache.set(PENDING_COUNTS_CACHE_KEY, counts, PENDING_COUNT_TTL)
        if request is not None:
            request._pending_counts = counts
    return counts[key]


@register.simple_tag(takes_context=True)
def nav_badge(context, key):
    """The rail's badge for one desk — nothing at all when it's empty.

    An empty queue is the state that needs no attention, and a rail of zeroes
    is five things to read past on the way to the one that isn't.
    """
    count = cached_pending_count(key, context.get("request"))
    if not count:
        return ""
    return format_html(
        '<span class="nav-badge" title="{} pending">{}</span>',
        count,
        count if count <= BADGE_MAX else f"{BADGE_MAX}+",
    )


# Every page the rail links to, by URL name. nav_current needs the whole set to
# tell "review audit" from "T1 review": the audit lives under the T1 desk's
# path, so the link that owns a page is the one with the longest matching path,
# not merely one that matches.
NAV_PAGES = (
    "admin_dash", "review_dash", "ysws_review_dash", "fraud_review_dash",
    "timelapse_review_dash", "returned_approvals", "all_returns", "review_decisions", "review_audit", "payout_audit", "shop_dash", "fulfillment_dash",
    "reviewer_shop_dash", "users", "manage_projects", "challenge_dash",
    "audit_log", "review_counts", "metrics",
)


def nav_owner(path):
    """The NAV_PAGES entry whose page `path` is, or is underneath."""
    best, best_length = None, 0
    for name in NAV_PAGES:
        root = reverse(name)
        # Compared without the trailing slash so /root/users/edit/3 belongs to
        # /root/users, and on a segment boundary so /root/review_x would not
        # belong to /root/review.
        stem = root.rstrip("/")
        if name == "admin_dash":
            matches = path.rstrip("/") == stem
        else:
            matches = path.rstrip("/") == stem or path.startswith(stem + "/")
        if matches and len(stem) > best_length:
            best, best_length = name, len(stem)
    return best


@register.simple_tag(takes_context=True)
def nav_current(context, name):
    """` aria-current="page"` for the rail link whose page this is."""
    request = context.get("request")
    if request is not None and nav_owner(request.path) == name:
        return mark_safe(' aria-current="page"')
    return ""
