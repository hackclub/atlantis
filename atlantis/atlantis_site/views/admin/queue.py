"""Queue navigation shared by the four review desks.

Every desk (T1, T2, T3 and timelapse review) is the same shape: an ordered list of
things waiting, one of which a reviewer is looking at right now. This module is
what makes that shape explicit, so a reviewer can walk the queue — open the
oldest, decide, land on the next one — without going back to a dashboard
between every item.

Two ideas do most of the work:

*Position.* A review page knows where it sits in its queue ("4 of 17") and what
comes next, so "next" is a link that already exists rather than a search the
reviewer performs by eye.

*Claims.* Opening a review takes a short lease on it, held in the cache rather
than the database: a claim is a fact about right now, it expires on its own,
and nothing about it is worth keeping once it has. Two reviewers can still
force their way onto the same item — the lease only steers `next` past it and
warns whoever arrives second — because the real guard against a double decision
is the status check inside each decision's transaction, and that has to stay
the thing that's authoritative.
"""

import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone as dt_timezone

from django.conf import settings
from django.contrib import messages
from django.db import transaction
from django.contrib.auth.models import User
from django.core.cache import cache
from django.core.paginator import Paginator
from django.db.models import (
    BooleanField, Case, Count, Exists, ExpressionWrapper, IntegerField, Min, OuterRef, Q, Subquery,
    Sum, Value, When,
)
from django.contrib.postgres.aggregates import ArrayAgg
from django.db.models.functions import Coalesce
from django.http import JsonResponse, HttpResponseForbidden, HttpResponseNotFound, HttpResponseBadRequest
from django.shortcuts import redirect, get_object_or_404
from django.template.defaultfilters import pluralize
from django.urls import reverse
from django.utils import timezone
from django.utils.http import urlencode
from django.views.decorators.http import require_POST

from ...models import (
    ALLOWED_EDITORS, Journal, PrintablesListing, Timelapse, Project, Ship, T1, T2, T3, TimelapseAnnotation,
    TimelapseReview, ShipQueueDeferral,
)
from ...queue_deferral import defer_rows, next_followers
from ..helpers import (
    staff_member_required, record_audit, approved_minutes_by_project, approved_minutes_for_journals, display_name, format_minutes,
    approved_minutes_of_annotated, payable_minutes_by_ship, printables_complete_project_ids, printables_model_id,
    timelapse_cleared_ships, tracked_minutes_for_journals,
)

# How long a claim survives without a heartbeat. Long enough to read a project
# and write feedback, short enough that a reviewer who closed the tab isn't
# still holding the queue up ten minutes later.
CLAIM_TTL = 6 * 60
# The review page beats faster than the lease expires, so one dropped request
# doesn't cost the reviewer their claim mid-sentence.
CLAIM_HEARTBEAT_SECONDS = 90

# Days a ship may sit in a queue before its row is called out as overdue. These
# are display thresholds only — nothing enforces them — and they get shorter as
# the ship moves up the ladder, because time spent late in the pipeline is time
# the shipper has already waited through once.
QUEUE_SLA_DAYS = {"t1": 4, "t2": 3, "t3": 2, "lookout": 3}


SHIP_STATUS_FOR = {
    "t1": Ship.ShipStatus.T1_QUEUE,
    "t2": Ship.ShipStatus.T2_QUEUE,
    "t3": Ship.ShipStatus.T3_QUEUE,
}


def project_lapse_totals():
    """What the timelapse desk shows of a project's unreviewed lapses, summed
    in SQL on the project's own row: when the oldest arrived, how many there
    are, their footage counted and timed, and the ships they hold out of T1.

    The desk only ever shows these totals, and loading every waiting lapse as
    a model to add them up was most of its load time. Every review page in a
    session that started from the desk rebuilds the desk's table to place
    itself in it, so that cost was paid on every page, not just the desk.

    One annotate() call, so all five share the one join onto journals and
    recordings: the lapse count is distinct because each lapse appears once
    per recording, and the rest read either the recordings or a minimum,
    which that repetition doesn't change.
    """
    unreviewed = Q(journals__timelapse_review__isnull=True)
    return {
        "waiting_since": Min("journals__created_at", filter=unreviewed),
        "lapse_count": Count("journals", filter=unreviewed, distinct=True),
        "recording_count": Count("journals__timelapses", filter=unreviewed),
        "tracked_seconds_total": Coalesce(
            Sum("journals__timelapses__tracked_seconds", filter=unreviewed), 0,
        ),
        # Oldest first, once per recording: decorate_rows drops the repeats.
        # DISTINCT can't be combined with ordering by another column.
        "lapse_id_list": ArrayAgg(
            "journals__id",
            filter=unreviewed,
            order_by=("journals__created_at", "journals__id"),
            default=Value([]),
        ),
        "held_ship_ids": ArrayAgg(
            "journals__ship_id",
            filter=unreviewed & Q(journals__ship_id__isnull=False),
            distinct=True,
            default=Value([]),
        ),
    }


def owner_in_debt(owner_path):
    """True when the item's owner has a negative pearl balance.

    A balance goes below zero when someone borrows for a life preserver
    (Order.loaned), and only payouts pay it back — so their reviews are moved
    to the front of every desk. `owner_path` is the lookup from the queued
    item to its owner: "owner" for a project, "project__owner" for a ship. A
    user without a profile has no balance and so no debt.
    """
    return ExpressionWrapper(
        Q(**{f"{owner_path}__hackclub_profile__layers__lt": 0}),
        output_field=BooleanField(),
    )


# Debt jumps the line, but not forever: a ship that's been waiting this long
# with no debt goes ahead of a debt ship that's only waited DEBT_FRESH_DAYS.
LONG_WAIT_DAYS = 30
DEBT_FRESH_DAYS = 20


def queue_priority(waiting_field):
    """Which band of the queue an item sits in, lowest first.

    0: in debt and waiting DEBT_FRESH_DAYS or more
    1: not in debt and waiting LONG_WAIT_DAYS or more
    2: in debt and waiting less than DEBT_FRESH_DAYS
    3: everyone else

    Expects `in_debt` already annotated. `waiting_field` is when the item
    started waiting: "created_at" for a ship, "waiting_since" for a project.
    """
    now = timezone.now()
    long_wait = {f"{waiting_field}__lte": now - timedelta(days=LONG_WAIT_DAYS)}
    debt_fresh = {f"{waiting_field}__gt": now - timedelta(days=DEBT_FRESH_DAYS)}
    return Case(
        When(Q(in_debt=True) & ~Q(**debt_fresh), then=Value(0)),
        When(Q(in_debt=False) & Q(**long_wait), then=Value(1)),
        When(in_debt=True, then=Value(2)),
        default=Value(3),
        output_field=IntegerField(),
    )


# A project sent back to its owner more often than this goes to the bottom of
# the ship desks, under every priority band.
SEND_BACK_LIMIT = 2
# Only ships made from this moment on count towards SEND_BACK_LIMIT: it is
# when the rule came in, and nobody is sent down the queue for send-backs
# they got before it existed.
SEND_BACK_CUTOFF = datetime(2026, 12, 5, 20, 40, tzinfo=dt_timezone.utc)


def send_backs(project_path):
    """How many times a reviewer has sent the item's project back to its
    owner, over all of its ships made since SEND_BACK_CUTOFF: every T1
    rejection or request for changes, and every T2 request for changes.
    Returns to an earlier tier stay with the
    reviewers and don't count. A rolled-back review has had its row deleted,
    so it doesn't count either.

    `project_path` is the lookup from the queued item to its project.
    """
    def count(model, sent_back):
        return Coalesce(Subquery(
            model.objects.filter(
                sent_back,
                ship__project=OuterRef(project_path),
                ship__created_at__gte=SEND_BACK_CUTOFF,
            )
            .order_by().values("ship__project").annotate(n=Count("id")).values("n")
        ), 0)

    return (
        count(T1, Q(approved=False))
        + count(T2, Q(decision=T2.Decision.CHANGES))
    )


# The ship desks a reviewer's own rejections come back to the top of, and how
# many of them do.
REJECTED_FIRST_DESKS = {"t1", "t2"}
REJECTED_FIRST_LIMIT = 15


def rejected_by(user, project_path):
    """Whether `user` has rejected the item's project at T1, on any of its
    ships. A request for changes isn't a rejection (T1.verdict), and T2 has
    no rejection of its own, so a T1 rejection is the only kind there is. A
    rolled-back review has had its row deleted, so it doesn't count.

    `project_path` is the lookup from the queued item to its project.
    """
    return Exists(T1.objects.filter(
        ship__project=OuterRef(project_path),
        reviewer=user,
        approved=False,
        changes_requested=False,
    ))


@dataclass(frozen=True)
class Queue:
    """One review desk: what's in it, and the URLs for moving through it."""

    key: str
    label: str
    # What a page calls a set of them: "Pending Project reviews", "All
    # Timelapse reviews". Spelled out rather than label + "s" so the acronyms
    # survive.
    plural: str
    short: str
    dash: str
    detail: str
    next_url: str
    accent: str
    noun: str

    @property
    def sla_days(self):
        return QUEUE_SLA_DAYS[self.key]

    def dash_url(self):
        return reverse(self.dash)

    def detail_url(self, item_id):
        return reverse(self.detail, args=[item_id])

    def pending(self, user=None):
        """The queue itself, in the order it should be worked: owners in
        debt first, then oldest first.

        Someone with a negative pearl balance only gets out of it through a
        payout, and a payout needs these reviews done, so theirs jump the
        line (owner_in_debt) — except that anyone not in debt who has waited
        LONG_WAIT_DAYS goes ahead of debt that's younger than DEBT_FRESH_DAYS
        (queue_priority). Within each band it's oldest first and not
        newest-first, unlike the tables this replaces. A queue worked
        newest-first starves its tail, and the tail is exactly the set of
        people who have been waiting longest.

        On the ship desks, ships whose projects have every STEP, STL and 3MF
        file on their Printables page uploaded (printables_complete_project_ids,
        read from the stored listings) go ahead of the rest, each group in the
        order above. A project sent back to its owner more than
        SEND_BACK_LIMIT times goes below all of that (send_backs).

        Given the reviewer looking at it, the T1 and T2 desks then put up to
        REJECTED_FIRST_LIMIT projects that reviewer rejected before at the
        very top (rejected_first), in the order above, and everything else
        after them as it was. Without a reviewer, as for counts and hours,
        the order is everyone's.
        """
        if self.key == "lookout":
            # A project, not a lapse. Every lapse on a project is the same
            # footage of the same person working on the same thing, and judging
            # them one at a time meant re-learning that context on every visit.
            # One project is one sitting: all of its lapses, all of their
            # recordings, one decision.
            #
            # A project has been waiting since its oldest unreviewed lapse,
            # worked out as one grouped MIN over a join. A correlated
            # "ORDER BY ... LIMIT 1" subquery per project gave the same answer
            # and was most of the desk's load time.
            return (
                Project.objects
                .filter(deleted=False)
                .annotate(**project_lapse_totals())
                .filter(waiting_since__isnull=False)
                .annotate(in_debt=owner_in_debt("owner"))
                .annotate(priority=queue_priority("waiting_since"))
                .select_related("owner", "owner__hackclub_profile")
                .order_by("priority", "waiting_since", "id")
            )
        base = Ship.objects.filter(status=SHIP_STATUS_FOR[self.key], project__deleted=False)
        if self.key == "t1":
            # A ship whose lapses haven't been signed off isn't reviewable yet,
            # so it isn't in the queue — same rule review_dash has always used.
            base = timelapse_cleared_ships(base)
        # A project sent back more than SEND_BACK_LIMIT times waits behind
        # everything else, debt and long waits included. Above that line,
        # ships whose projects have every Printables file uploaded go first.
        order = ("sent_back_often", "-files_uploaded", "priority", "created_at", "id")
        complete = printables_complete_project_ids()
        items = (
            base
            .annotate(files_uploaded=Case(
                When(project_id__in=complete, then=Value(True)),
                default=Value(False),
                output_field=BooleanField(),
            ))
            .annotate(in_debt=owner_in_debt("project__owner"))
            .annotate(priority=queue_priority("created_at"))
            .annotate(send_backs=send_backs("project"))
            .annotate(sent_back_often=ExpressionWrapper(
                Q(send_backs__gt=SEND_BACK_LIMIT), output_field=BooleanField(),
            ))
            .select_related("project", "project__owner", "project__owner__hackclub_profile")
            .order_by(*order)
        )
        return apply_queue_deferrals(self.key, self.rejected_first(items, user, order))

    def rejected_first(self, items, user, order):
        """`items` with up to REJECTED_FIRST_LIMIT ships whose projects `user`
        rejected before moved to the top, keeping their order among
        themselves, and every other ship where it was.

        The ships picked are the first ones this reviewer would be handed:
        their own, flagged and locked projects, and on T2 the ships whose
        latest T1 review was theirs, are passed over by "next" and don't take
        up a place. Each row carries `rejected_by_you`.
        """
        if self.key not in REJECTED_FIRST_DESKS or user is None or not user.is_authenticated:
            return items
        workable = exclude_t1_reviewed(
            self.key, exclude_own(self.key, exclude_held_back(self.key, items), user), user
        )
        picked = list(
            workable.filter(rejected_by(user, "project"))
            .values_list("id", flat=True)[:REJECTED_FIRST_LIMIT]
        )
        if not picked:
            return items.annotate(rejected_by_you=Value(False, output_field=BooleanField()))
        return items.annotate(rejected_by_you=Case(
            When(id__in=picked, then=Value(True)),
            default=Value(False),
            output_field=BooleanField(),
        )).order_by("-rejected_by_you", *order)


DEFERRAL_DESKS = {"t1", "t2"}
DEFERRAL_TTL = timedelta(hours=24)
DEFERRAL_BAND_FIELDS = ("sent_back_often", "files_uploaded", "priority", "project__flagged", "project__locked")


def queue_deferrals_enabled(queue_key):
    return settings.QUEUE_DEFERRALS_ENABLED and queue_key in DEFERRAL_DESKS


def active_deferrals(queue_key):
    # A decision ends the deferral even if this ship comes back to the desk.
    review_model = T1 if queue_key == "t1" else T2
    decided = review_model.objects.filter(
        ship_id=OuterRef("ship_id"), reviewed_at__gte=OuterRef("created_at"),
    )
    return ShipQueueDeferral.objects.filter(
        queue_key=queue_key, revoked_at__isnull=True,
        expires_at__gt=timezone.now(), ship__status=SHIP_STATUS_FOR[queue_key],
    ).exclude(Exists(decided)).order_by("created_at", "id")


def apply_queue_deferrals(queue_key, items):
    if not queue_deferrals_enabled(queue_key):
        return items
    deferrals = list(active_deferrals(queue_key).values_list("ship_id", "follower_ids"))
    if not deferrals:
        return items
    band = DEFERRAL_BAND_FIELDS
    # Do not break a reviewer's rejected-first priority band, either.
    if "rejected_by_you" in items.query.annotations:
        band = ("rejected_by_you", *band)
    rows = list(items.values_list("id", *band))
    adjusted = defer_rows(rows, deferrals)
    if adjusted == rows:
        return items
    return items.order_by(Case(
        *[When(pk=row[0], then=Value(i)) for i, row in enumerate(adjusted)],
        default=Value(len(adjusted)), output_field=IntegerField(),
    ))


def can_defer(request, queue_key):
    return (
        queue_deferrals_enabled(queue_key)
        and request.user.has_perm("atlantis_site.organizer")
        and not getattr(request, "impersonator", None)
    )


@require_POST
@staff_member_required
def review_queue_deferral(request, queue_key, item_id):
    if not queue_deferrals_enabled(queue_key):
        return HttpResponseNotFound()
    if not can_defer(request, queue_key):
        return HttpResponseForbidden()
    action = request.POST.get("action")
    reason = request.POST.get("reason", "").strip()
    if action not in {"defer", "undo"} or (action == "defer" and not 0 < len(reason) <= 240):
        return HttpResponseBadRequest("A reason is required to defer a ship (up to 240 characters).")
    queue = QUEUES[queue_key]
    with transaction.atomic():
        ship = get_object_or_404(Ship.objects.select_for_update(), pk=item_id)
        existing = ShipQueueDeferral.objects.filter(ship=ship, queue_key=queue_key).first()
        if action == "undo":
            if existing and existing.revoked_at is None:
                existing.revoked_at = timezone.now()
                existing.revoked_by = request.user
                existing.save(update_fields=["revoked_at", "revoked_by"])
                record_audit(request, "queue_deferral_undone", target=f"Ship #{ship.pk}",
                             metadata={"queue": queue_key, "deferral_id": existing.pk})
                messages.success(request, "Queue deferral removed.")
            return redirect(queue.detail_url(ship.pk))
        if existing:
            messages.info(request, "This ship has already been deferred at this desk.")
            return redirect(queue.detail_url(ship.pk))
        if ship.status != SHIP_STATUS_FOR[queue_key] or ship.project.owner_id == request.user.id:
            return HttpResponseBadRequest("This ship cannot be deferred at this desk.")
        holder = claim_holder(queue_key, ship.pk)
        if holder and holder.get("user_id") != request.user.id:
            return HttpResponseBadRequest("Another reviewer is working on this ship.")
        # Snapshot the current global queue, not the organizer's personal
        # rejected-first order or an arbitrary narrowed/sorted desk.
        rows = list(exclude_held_back(queue_key, queue.pending()).values_list("id", *DEFERRAL_BAND_FIELDS))
        followers = next_followers(rows, ship.pk)
        if not followers:
            messages.info(request, "No eligible ships follow this one in its priority band.")
            return redirect(queue.detail_url(ship.pk))
        deferral = ShipQueueDeferral.objects.create(
            ship=ship, queue_key=queue_key, follower_ids=followers,
            created_by=request.user, reason=reason, expires_at=timezone.now() + DEFERRAL_TTL,
        )
        record_audit(request, "queue_deferral_created", target=f"Ship #{ship.pk}",
                     metadata={"queue": queue_key, "deferral_id": deferral.pk, "places": len(followers)})
        messages.success(request, f"Deferred behind {len(followers)} waiting ships (at most 24 hours).")
    release_claim(request.user)
    return redirect(queue.dash)


QUEUES = {
    "t1": Queue(
        key="t1", label="Project review", plural="Project reviews",
        short="T1", accent="tide", noun="ship",
        dash="review_dash", detail="review_project", next_url="review_next",
    ),
    "t2": Queue(
        key="t2", label="YSWS review", plural="YSWS reviews",
        short="T2", accent="lagoon", noun="ship",
        dash="ysws_review_dash", detail="ysws_review_project", next_url="ysws_review_next",
    ),
    "t3": Queue(
        key="t3", label="Fraud review", plural="Fraud reviews",
        short="T3", accent="warn", noun="ship",
        dash="fraud_review_dash", detail="fraud_review_project", next_url="fraud_review_next",
    ),
    "lookout": Queue(
        key="lookout", label="Timelapse review", plural="Timelapse reviews",
        short="Timelapse", accent="sand", noun="project",
        dash="timelapse_review_dash", detail="timelapse_review_project",
        next_url="timelapse_review_next",
    ),
}


# ------------------------------------------------------- pending counts

# The admin rail's badges (templatetags/nav_badges.py) are cached this long, so
# a page load costs one cache read instead of five counts — the timelapse
# desk's is a grouped aggregate over every lapse.
PENDING_COUNT_TTL = 30
# Every desk the rail counts, the shop's included. They share one cache entry,
# so a page load reads them in one query and a recount writes them in one, and
# one forget clears them all: a T1 approval takes one off T1 and puts one on T2.
PENDING_COUNT_KEYS = (*QUEUES, "fulfillment")
PENDING_COUNTS_CACHE_KEY = "nav-badges"
# Every desk's hours pending, in one entry for the same reason: the admin home
# shows them all.
PENDING_HOURS_CACHE_KEY = "queue-hours"


def forget_pending_counts():
    """Drop the rail's cached counts so the next page load counts afresh.

    Called on the way out of every decision (see go_to_next), which is when a
    stale badge would be most confusing: the reviewer has just taken something
    off a desk and the next page would still be wearing it. The hours beside
    each count go with them, so the two can't describe different queues.
    """
    cache.delete_many(
        [PENDING_COUNTS_CACHE_KEY, PENDING_HOURS_CACHE_KEY]
    )


def pending_hours(*queue_keys):
    """{desk: hours of work sitting on it right now, to a tenth}.

    A ship desk counts what each ship's payout would cover
    (payable_minutes_by_ship): a reship after a rejection carries only the
    entries written since, and would otherwise hide every hour the rejected
    ship held. The ship desks asked for are counted together, in one
    payable_minutes_by_ship pass over all their ships, since a ship's status
    says which desk it is waiting on. The timelapse desk counts the time
    recorded on the lapses waiting there — nothing has been cut from them
    yet, since cutting is what that desk does.
    """
    hours = {}
    if "lookout" in queue_keys:
        seconds = (
            Timelapse.objects
            .filter(journal__project__deleted=False)
            .exclude(Exists(TimelapseReview.objects.filter(journal=OuterRef("journal"))))
            .aggregate(total=Sum("tracked_seconds"))["total"]
        ) or 0
        hours["lookout"] = round(seconds / 3600, 1)
    ship_keys = [key for key in queue_keys if key in SHIP_STATUS_FOR]
    if ship_keys:
        waiting = Q()
        for key in ship_keys:
            waiting |= Q(pk__in=QUEUES[key].pending().order_by().values("pk"))
        desk_of = {status: key for key, status in SHIP_STATUS_FOR.items()}
        ship_desk = {
            ship_id: desk_of[status]
            for ship_id, status in Ship.objects.filter(waiting).values_list("id", "status")
        }
        minutes = dict.fromkeys(ship_keys, 0)
        for ship_id, ship_minutes in payable_minutes_by_ship(
            Ship.objects.filter(pk__in=ship_desk)
        ).items():
            minutes[ship_desk[ship_id]] += ship_minutes
        hours.update((key, round(total / 60, 1)) for key, total in minutes.items())
    return hours


def cached_pending_hours(*queue_keys):
    """{desk: pending_hours} for each desk asked for, kept as long as the count
    beside it and cleared with it.

    The admin home and the desk's own hours card both read this, so they
    agree with each other and with the count of what's waiting. Every desk's
    figure shares one cache entry, so the desks asked for cost one read and,
    for any that have run out, one write. Each figure carries when it was
    worked out, since a desk added later rewrites the entry and would
    otherwise keep the others alive past the TTL; only the desks asked for
    are worked out, so a desk page never pays for another desk's hours.
    """
    now = time.time()
    stored = cache.get(PENDING_HOURS_CACHE_KEY) or {}
    fresh = {
        key: (hours, at) for key, (hours, at) in stored.items()
        if now - at < PENDING_COUNT_TTL
    }
    missing = [key for key in queue_keys if key not in fresh]
    if missing:
        for key, hours in pending_hours(*missing).items():
            fresh[key] = (hours, now)
        cache.set(PENDING_HOURS_CACHE_KEY, fresh, PENDING_COUNT_TTL)
    return {key: fresh[key][0] for key in queue_keys}


# ---------------------------------------------------------------- claims

def _claim_key(queue_key, item_id):
    return f"review-claim:{queue_key}:{item_id}"


def _holder_key(user_id):
    return f"review-claim-of:{user_id}"


def claim_holder(queue_key, item_id):
    """Who holds this item right now, or None. `{"user_id", "name"}`."""
    return cache.get(_claim_key(queue_key, item_id))


def claim_review(queue_key, item_id, user):
    """Take (or renew) the lease on an item, dropping whatever this user held.

    Returns True when the caller owns the item afterwards. One claim per
    reviewer, across every desk: a reviewer is only ever looking at one thing,
    and a stale claim left behind on another desk holds up a queue nobody can
    see them in.
    """
    return take_claim(queue_key, item_id, user)[0]


def take_claim(queue_key, item_id, user):
    """claim_review, along with whoever holds the item instead: (True, None)
    or (False, their holder dict).

    The cache is a database table, so every call here is a query. What this
    user holds and who holds this item are read together, and a renewal, which
    every open review sends every CLAIM_HEARTBEAT_SECONDS, writes both back
    together: two queries in all.
    """
    holder = {"user_id": user.id, "name": display_name(user)}
    place = [queue_key, item_id]
    key, holder_key = _claim_key(queue_key, item_id), _holder_key(user.id)
    found = cache.get_many([key, holder_key])
    held = found.get(holder_key)
    if held and list(held) != place:
        _drop_claim(user, held)

    existing = found.get(key)
    if existing is None:
        if cache.add(key, holder, CLAIM_TTL):
            cache.set(holder_key, place, CLAIM_TTL)
            return True, None
        # Somebody took it since the read above.
        existing = cache.get(key)
    if existing and existing.get("user_id") == user.id:
        # Ours already — a heartbeat, or a reload. Push the expiry back out.
        cache.set_many({key: holder, holder_key: place}, CLAIM_TTL)
        return True, None
    return False, existing


def release_claim(user, known=None):
    """Drop whatever claim this user holds. `known` is {(desk, item id):
    holder} for claims the page has just read, so theirs isn't read again."""
    held = cache.get(_holder_key(user.id))
    if not held:
        return False
    _drop_claim(user, held, known)
    return True


def _drop_claim(user, held, known=None):
    """Let go of `held`, the [desk, item] this user's holder key names."""
    queue_key, item_id = held
    existing = (known or {}).get((queue_key, item_id))
    if existing is None:
        existing = cache.get(_claim_key(queue_key, item_id))
    if existing and existing.get("user_id") == user.id:
        cache.delete(_claim_key(queue_key, item_id))
    cache.delete(_holder_key(user.id))


def claims_for(queue_key, item_ids):
    """`{item_id: holder}` for the rows on one page of a queue."""
    keys = {_claim_key(queue_key, item_id): item_id for item_id in item_ids}
    if not keys:
        return {}
    found = cache.get_many(list(keys))
    return {keys[key]: holder for key, holder in found.items() if holder}


# ------------------------------------------------------------ ownership

# Desks a reviewer may not work their own items on. T3 is left out: it is
# organizers, who are the last word on everything anyway.
OWN_ITEM_BLOCKED = {"t1", "t2", "lookout"}


def own_items_blocked(queue_key):
    """Whether this desk turns reviewers away from their own items.

    Never under DEBUG: a developer working locally is usually the only user
    there is, and testing a desk means shipping a project and then reviewing
    it themselves. Read on every call rather than at import, so it follows
    override_settings.
    """
    return not settings.DEBUG and queue_key in OWN_ITEM_BLOCKED

OWN_ITEM_MESSAGE = "You can't review your own project."


def owner_id_of(queue_key, item):
    """Who shipped the item: a lookout item is a project, the rest are ships."""
    return item.owner_id if queue_key == "lookout" else item.project.owner_id


def is_own_item(queue_key, item, user):
    return own_items_blocked(queue_key) and owner_id_of(queue_key, item) == user.id


def exclude_own(queue_key, items, user):
    """`items` without the ones this reviewer may not review."""
    if not own_items_blocked(queue_key) or user is None:
        return items
    if queue_key == "lookout":
        return items.exclude(owner_id=user.id)
    return items.exclude(project__owner_id=user.id)


def refuse_own_item(request, queue_key):
    """Back to the desk with a message, for a reviewer who opened their own item."""
    from django.contrib import messages

    messages.error(request, OWN_ITEM_MESSAGE)
    return redirect(QUEUES[queue_key].dash)


# ------------------------------------------------------- second opinions

# T2 is a second pair of eyes on T1's call, which it isn't when they're the
# same eyes. "Next" walks a T2 reviewer past any ship whose latest T1 review is
# theirs; an earlier T1 on a ship that has since been resubmitted and re-reviewed
# by someone else doesn't count. It doesn't lock them out: a ship opened
# directly (a link from Slack, say) still opens, with a warning, the way a
# claim conflict does.

def latest_t1_reviewer_id(ship):
    latest = ship.t1_reviews.order_by("-reviewed_at", "-id").first()
    return latest.reviewer_id if latest else None


def reviewed_at_t1(queue_key, item, user):
    return queue_key == "t2" and latest_t1_reviewer_id(item) == user.id


def exclude_t1_reviewed(queue_key, items, user):
    """`items` without the T2 ships whose latest T1 review was this reviewer's."""
    if queue_key != "t2" or user is None:
        return items
    latest = T1.objects.filter(ship=OuterRef("pk")).order_by("-reviewed_at", "-id")
    return items.alias(
        latest_t1_reviewer=Subquery(latest.values("reviewer_id")[:1])
    ).filter(Q(latest_t1_reviewer__isnull=True) | ~Q(latest_t1_reviewer=user.id))


# ------------------------------------------------------------ navigation

def parse_skip(request):
    """The `?skip=` list: items this reviewer has passed over this session."""
    raw = request.GET.get("skip", "")
    ids = []
    for part in raw.split(",")[:200]:
        part = part.strip()
        if part.isdigit():
            value = int(part)
            if value not in ids:
                ids.append(value)
    return ids


def skip_param(skip_ids):
    return ",".join(str(i) for i in skip_ids)


# A review session walks the table it was started from. The desk's narrowing —
# its filter tab, project type, search and sort — rides along on every URL in
# the session the same way the skip list does, so "next" is the next row the
# reviewer was looking at, not the next thing in the whole queue.

def session_narrowing(request, queue_key):
    """The narrowing a review URL carries, or None for the whole queue.

    Unlike the desk, a review URL names its filter or has none: none is the
    whole queue, even on the timelapse desk, whose table opens on Shipped. The
    desk spells its tab out on the links it hands a session for that reason.
    """
    narrowing = parse_narrowing(request, queue_key)
    return narrowing if any(narrowing.values()) else None


def session_query(skip_ids, narrowing):
    """The querystring every URL in a session carries, without its `?`."""
    parts = [f"skip={skip_param(skip_ids)}"] if skip_ids else []
    params = {key: value for key, value in (narrowing or {}).items() if value}
    if params:
        parts.append(urlencode(params))
    return "&".join(parts)


def session_dash_url(queue_key, narrowing):
    """The desk, showing the table the session was walking."""
    url = QUEUES[queue_key].dash_url()
    if narrowing is None:
        return url
    params = {key: value for key, value in narrowing.items() if value}
    # No filter is the All tab, which a desk with a default tab has to name.
    if not narrowing["filter"] and DEFAULT_FILTERS.get(queue_key):
        params = {"filter": "all", **params}
    return f"{url}?{urlencode(params)}"


def session_ids(queue_key, narrowing, user=None, waiting=None):
    """The ids of the desk's table under `narrowing`, in the table's order.
    `waiting` is the desk's pending(user), when the caller has already built
    it: building it asks which of its ships go first (rejected_first)."""
    if waiting is None:
        waiting = QUEUES[queue_key].pending(user)
    rows = decorate_rows(queue_key, waiting)
    if user is not None:
        for row in rows:
            # The reviewer's own lease is on the item they're looking at, which
            # is still unclaimed as far as they're concerned.
            if row.claim and row.claim.get("user_id") == user.id:
                row.claim = None
    return [row.id for row in narrow_rows(queue_key, rows, narrowing)]


def next_item_id(queue_key, skip_ids=(), user=None, items=None, narrowing=None, table_ids=None):
    """The next item to work: first unskipped, unclaimed thing in the queue.

    `items` narrows the search to part of the queue; it defaults to all of it.
    `narrowing` narrows it to a desk's table, and walks it in the table's order.
    `table_ids` is that table's `session_ids`, when the caller has already
    built it, so a page doesn't build the whole table twice.
    """
    queue = QUEUES[queue_key]
    waiting = None
    if items is None:
        items = waiting = queue.pending(user)
    if narrowing is None:
        items = exclude_held_back(queue_key, items)
    items = exclude_t1_reviewed(queue_key, exclude_own(queue_key, items, user), user)
    ids = list(items.values_list("id", flat=True))
    if narrowing is not None:
        allowed = set(ids)
        if table_ids is None:
            table_ids = session_ids(queue_key, narrowing, user, waiting)
        ids = [item_id for item_id in table_ids if item_id in allowed]
    claims = claims_for(queue_key, ids)
    for item_id in ids:
        if item_id in skip_ids:
            continue
        holder = claims.get(item_id)
        if holder and (user is None or holder.get("user_id") != user.id):
            continue
        return item_id
    return None


def go_to_next(request, queue_key, skip_ids=(), empty_message=None, items=None):
    """Send the reviewer to the next item, or back to the desk when it's clear."""
    from django.contrib import messages

    queue = QUEUES[queue_key]
    narrowing = session_narrowing(request, queue_key)
    # Whatever the reviewer was holding is done with — released before the
    # search so a re-entrant "next" can't hand them back the item they just
    # decided on.
    release_claim(request.user)
    # Every decision ends here, after its transaction has committed, so this
    # is where the rail's badges learn about it. A plain "next" with nothing
    # decided clears them too, which costs one recount and nothing else.
    forget_pending_counts()
    item_id = next_item_id(queue_key, skip_ids, request.user, items, narrowing)
    if item_id is None:
        release_claim(request.user)
        if empty_message is None:
            empty_message = f"Nothing else waiting in {queue.label.lower()}"
            empty_message += " that matches this filter." if narrowing else "."
        messages.info(request, empty_message)
        return redirect(session_dash_url(queue_key, narrowing))
    url = queue.detail_url(item_id)
    query = session_query(skip_ids, narrowing)
    if query:
        url = f"{url}?{query}"
    return redirect(url)


# --------------------------------------------------------------- context

def age_bucket(created_at, sla_days):
    """How overdue something is, as a class name the CSS can colour."""
    days = (timezone.now() - created_at).total_seconds() / 86400
    if days >= sla_days:
        return "overdue"
    if days >= sla_days / 2:
        return "aging"
    return "fresh"


def age_display(created_at):
    """Compact wait, in the largest unit that isn't a lie: `4d`, `7h`, `12m`.

    Reads as a duration wherever it lands, including mid-sentence — so
    something that has only just arrived is `<1m` rather than a word.
    """
    seconds = max((timezone.now() - created_at).total_seconds(), 0)
    if seconds >= 86400:
        return f"{int(seconds // 86400)}d"
    if seconds >= 3600:
        return f"{int(seconds // 3600)}h"
    if seconds >= 60:
        return f"{int(seconds // 60)}m"
    return "<1m"


def decorate_rows(queue_key, items):
    """Annotate a queue's rows with everything its table shows.

    Returns a list, deliberately: the callers all iterate it more than once
    (count, then render) and the annotations are per-object.
    """
    queue = QUEUES[queue_key]
    rows = list(items)
    claims = claims_for(queue_key, [row.id for row in rows])
    if queue_key != "lookout":
        approved = approved_minutes_by_project(row.project_id for row in rows)
    for index, row in enumerate(rows, start=1):
        row.queue_index = index
        row.claim = claims.get(row.id)
        # A lookout row is a project, and a project has been waiting since its
        # oldest unreviewed lapse — not since the project was created.
        waiting = getattr(row, "waiting_since", None) or row.created_at
        row.age_display = age_display(waiting)
        row.age_bucket = age_bucket(waiting, queue.sla_days)
        if queue_key == "lookout":
            # Counted by project_lapse_totals, not decorate_lapses: the desk
            # never loads the lapses or recordings themselves.
            row.lapse_ids = list(dict.fromkeys(row.lapse_id_list))
            row.tracked_label = format_minutes(row.tracked_seconds_total // 60)
            # The ships this project can't get into T1 until the queue clears it.
            row.held_ships = sorted(row.held_ship_ids)
        else:
            row.approved_minutes = approved[row.project_id]
            row.time_spent_display = format_minutes(row.approved_minutes)

    # Which rows are another go at a project that has shipped before, for the
    # re-ship filter. One query for the page, not one per row.
    if queue_key != "lookout" and rows:
        reshipped = set(
            Ship.objects
            .filter(project_id__in={row.project_id for row in rows})
            .values("project_id")
            .annotate(n=Count("id"))
            .filter(n__gt=1)
            .values_list("project_id", flat=True)
        )
        for row in rows:
            row.is_reship = row.project_id in reshipped
    return rows


# ---------------------------------------------------------------- filters

# The narrowings a desk's table offers, as (key, label, test). Each test reads
# only what decorate_rows has already hung on a row, so filtering is free. The
# timelapse desk's rows are projects and the rest are ships, hence the split.
def _project_of(queue_key, row):
    return row if queue_key == "lookout" else row.project


QUEUE_FILTERS = {
    "ship": [
        ("unclaimed", "Unclaimed", lambda key, row: not row.claim),
        ("overdue", "Overdue", lambda key, row: row.age_bucket == "overdue"),
        ("flagged", "Flagged", lambda key, row: _project_of(key, row).flagged),
        ("reship", "Re-ships", lambda key, row: row.is_reship),
        ("locked", "Locked", lambda key, row: _project_of(key, row).locked),
    ],
    "lookout": [
        # A waiting lapse on a ship holds that ship out of T1.
        ("shipped", "Shipped", lambda key, row: bool(row.held_ships)),
        ("unclaimed", "Unclaimed", lambda key, row: not row.claim),
        ("overdue", "Overdue", lambda key, row: row.age_bucket == "overdue"),
        ("flagged", "Flagged", lambda key, row: _project_of(key, row).flagged),
    ],
}

# A flagged or locked project is waiting on something other than a review, so
# on the ship desks it shows only under its own Flagged or Locked tab — not
# under All, and not as the next item in a session walking the whole queue.
HELD_BACK_DESKS = {"t1", "t2", "t3"}
HELD_BACK_FILTERS = {"flagged", "locked"}


def exclude_held_back(queue_key, items):
    """`items` without the flagged and locked projects the ship desks hold back."""
    if queue_key not in HELD_BACK_DESKS:
        return items
    return items.exclude(project__flagged=True).exclude(project__locked=True)


# The project types a ship desk's table can be narrowed to, by `?type=`, as
# key -> label. A project's type is the editor its source file came from, which
# detect_editor already works out for the Flags column. Archives and anything
# else it can't name are "other". The timelapse desk has none of these: its
# projects mostly haven't attached a source file yet.
PROJECT_TYPES = {
    **{editor.lower().replace(" ", "-"): editor for editor in ALLOWED_EDITORS},
    "other": "Other",
}
_PROJECT_TYPE_OF_EDITOR = {editor: key for key, editor in PROJECT_TYPES.items()}


def _project_type_of(queue_key, row):
    return _PROJECT_TYPE_OF_EDITOR.get(_project_of(queue_key, row).editor_name, "other")


# The tab a desk opens on when the URL names none. The timelapse desk opens on
# Shipped, since those are the lapses holding a ship out of T1; its All tab is
# then spelled `?filter=all`.
DEFAULT_FILTERS = {"lookout": "shipped"}

# The orders a desk's table can be put in, by `?sort=`. The queue's own order,
# owners in debt and then oldest first (see queue_priority), goes unsaid. Hours are the column the table already shows:
# approved project time on the ship desks, tracked footage on the timelapse
# desk. Ties keep their queue order, so the longest-waiting of two equal rows
# still comes first.
QUEUE_SORTS = {
    "hours": ("Most hours first", True),
    "hours_asc": ("Fewest hours first", False),
}


def _hours_of(queue_key, row):
    if queue_key == "lookout":
        return row.tracked_seconds_total
    return row.approved_minutes


# Longest search a desk takes. Matching is a substring test over a page that is
# already in memory, so this is about keeping the URL sensible, not the query.
FILTER_SEARCH_MAX_LENGTH = 100


def _filters_for(queue_key):
    return QUEUE_FILTERS["lookout" if queue_key == "lookout" else "ship"]


def _types_for(queue_key):
    return {} if queue_key == "lookout" else PROJECT_TYPES


def parse_narrowing(request, queue_key, default=""):
    """`?filter=`, `?type=`, `?q=` and `?sort=`, each one checked, as a dict.

    `?shipped=1` is the timelapse desk's older spelling of its shipped filter,
    and it still works so bookmarks and links in Slack keep working.
    """
    tests = {key for key, _label, _test in _filters_for(queue_key)}
    active = request.GET.get("filter", default)
    if queue_key == "lookout" and request.GET.get("shipped") == "1":
        active = "shipped"
    if active not in tests:
        active = ""

    project_type = request.GET.get("type", "")
    if project_type not in _types_for(queue_key):
        project_type = ""

    sort = request.GET.get("sort", "")
    if sort not in QUEUE_SORTS:
        sort = ""

    query = request.GET.get("q", "").strip()[:FILTER_SEARCH_MAX_LENGTH]
    return {"filter": active, "type": project_type, "q": query, "sort": sort}


def _matches_search(queue_key, row, query):
    if not query:
        return True
    project = _project_of(queue_key, row)
    owner = project.owner
    profile = getattr(owner, "hackclub_profile", None)
    haystack = " ".join(filter(None, [
        project.title,
        str(project.id),
        owner.username,
        profile.slack_username if profile else "",
    ])).lower()
    return query.lower() in haystack


def _of_type(queue_key, row, type_key):
    return not type_key or _project_type_of(queue_key, row) == type_key


def _held_back(queue_key, row):
    """Whether a row is kept out of every tab but its own Flagged or Locked."""
    if queue_key not in HELD_BACK_DESKS:
        return False
    project = _project_of(queue_key, row)
    return project.flagged or project.locked


def _passes(queue_key, row, filter_key):
    if filter_key not in HELD_BACK_FILTERS and _held_back(queue_key, row):
        return False
    tests = {key: test for key, _label, test in _filters_for(queue_key)}
    return not filter_key or tests[filter_key](queue_key, row)


def _sorted_rows(queue_key, rows, sort):
    if sort:
        _label, descending = QUEUE_SORTS[sort]
        rows.sort(key=lambda row: _hours_of(queue_key, row), reverse=descending)
    return rows


def narrow_rows(queue_key, rows, narrowing):
    """`rows` as the desk's table shows them under `narrowing`."""
    return _sorted_rows(queue_key, [
        row for row in rows
        if _matches_search(queue_key, row, narrowing["q"])
        and _of_type(queue_key, row, narrowing["type"])
        and _passes(queue_key, row, narrowing["filter"])
    ], narrowing["sort"])


def filter_rows(request, queue_key, rows):
    """Narrow a desk's decorated rows by `?filter=`, `?type=` and `?q=`, and
    put them in `?sort=` order.

    Only the table is narrowed. Rows keep their place number in the whole
    queue, and the stats above the table still describe all of it. Returns the
    narrowed rows and the context the filter bar renders from.
    """
    filters = _filters_for(queue_key)
    default = DEFAULT_FILTERS.get(queue_key, "")
    narrowing = parse_narrowing(request, queue_key, default)
    active, project_type = narrowing["filter"], narrowing["type"]
    query, sort = narrowing["q"], narrowing["sort"]
    types = _types_for(queue_key)
    scope = "all" if request.GET.get("scope") == "all" else ""
    # The decided table's narrowing and order, kept while the queue's is changed.
    reviewer = parse_reviewer(request, queue_key) or ""
    reviews_sort = parse_reviews_sort(request, queue_key)

    # Type and filter narrow together, so each bar counts within the other.
    searched = [row for row in rows if _matches_search(queue_key, row, query)]
    typed = [row for row in searched if _of_type(queue_key, row, project_type)]
    filtered = [row for row in searched if _passes(queue_key, row, active)]
    shown = _sorted_rows(
        queue_key, [row for row in typed if _passes(queue_key, row, active)], sort
    )

    def filter_param(filter_key):
        """How `filter_key` is spelled in the URL: the default goes unsaid."""
        if filter_key == default:
            return ""
        return filter_key or "all"

    def querystring(filter_key, sort_key=sort, type_key=project_type, reviews_sort_key=reviews_sort):
        params = {
            key: value
            for key, value in (
                ("filter", filter_param(filter_key)), ("type", type_key), ("q", query),
                ("scope", scope), ("sort", sort_key), ("reviewer", reviewer),
                ("reviews_sort", reviews_sort_key),
            )
            if value
        }
        return "?" + urlencode(params) if params else "?"

    # The Hours header steps through most, fewest, then back to queue order.
    next_sort = {"": "hours", "hours": "hours_asc", "hours_asc": ""}[sort]
    # The decided table's Multiplier header does the same: highest, lowest,
    # then back to every decision, newest first.
    next_reviews_sort = {"": "multiplier", "multiplier": "multiplier_asc", "multiplier_asc": ""}[reviews_sort]

    options = [{
        "key": "", "label": "All", "count": sum(1 for row in typed if _passes(queue_key, row, "")),
        "active": not active,
        "href": querystring(""),
    }]
    options += [
        {
            "key": key,
            "label": label,
            "count": sum(1 for row in typed if test(queue_key, row)),
            "active": key == active,
            "href": querystring(key),
        }
        for key, label, test in filters
    ]
    type_options = [{
        "key": "", "label": "Any type", "count": len(filtered), "active": not project_type,
        "href": querystring(active, type_key=""),
    }] if types else []
    type_options += [
        {
            "key": key,
            "label": label,
            "count": sum(1 for row in filtered if _of_type(queue_key, row, key)),
            "active": key == project_type,
            "href": querystring(active, type_key=key),
        }
        for key, label in types.items()
    ]
    current = querystring(active)
    return shown, {
        "filter_options": options,
        "active_filter": active,
        "active_filter_param": filter_param(active),
        "type_options": type_options,
        "active_type": project_type,
        "filter_query": query,
        "filtering": bool(active or project_type or query),
        "clearable": bool(active != default or project_type or query),
        "filter_search_max": FILTER_SEARCH_MAX_LENGTH,
        "active_sort": sort,
        "sort_label": QUEUE_SORTS[sort][0] if sort else "",
        "hours_sort_href": querystring(active, next_sort),
        "reviews_sort_href": querystring(active, reviews_sort_key=next_reviews_sort),
        "search_scope": scope,
        "search_reviewer": reviewer,
        "search_reviews_sort": reviews_sort,
        # With ?scope=all the search leaves the queue and looks everywhere;
        # the table above shows those matches in place of the queue's rows.
        "searching_all": bool(scope and query),
        "search_results": search_everything(queue_key, query) if scope and query else [],
        "search_limit": SEARCH_ALL_LIMIT,
        # Carried onto the decided table's pager, so paging it doesn't drop
        # the narrowing on the table above, or its own reviewer.
        "filter_params": "&" + current[1:] if current != "?" else "",
        # Carried onto "Start reviewing" and every row's link, so the session
        # they open walks this table rather than the whole queue.
        "review_query": session_query((), narrowing),
        "has_pending": bool(shown),
    }


# Most matches a search across everything shows. It runs in SQL rather than
# over a page in memory, so this one is about the query.
SEARCH_ALL_LIMIT = 50


def _search_q(query, prefix=""):
    """Title, owner or Slack name contains `query`; or, for a number (with or
    without its #), that project id."""
    q = (
        Q(**{f"{prefix}title__icontains": query})
        | Q(**{f"{prefix}owner__username__icontains": query})
        | Q(**{f"{prefix}owner__hackclub_profile__slack_username__icontains": query})
    )
    number = query.lstrip("#")
    if number.isdigit():
        q |= Q(**{f"{prefix}id": int(number)})
    return q


def search_everything(queue_key, query):
    """Every ship (or, on the timelapse desk, every project with lapses) that
    matches `query`, whatever state it's in — not just what's waiting here.

    For finding something that has already left the queue, or hasn't reached
    it yet. Newest first, as rows the desk's search table renders.
    """
    queue = QUEUES[queue_key]
    if queue_key == "lookout":
        projects = (
            Project.objects
            .filter(deleted=False, journals__isnull=False)
            .filter(_search_q(query))
            .annotate(
                lapse_total=Count("journals", distinct=True),
                lapse_waiting=Count(
                    "journals", filter=Q(journals__timelapse_review__isnull=True), distinct=True,
                ),
            )
            .select_related("owner", "owner__hackclub_profile")
            .order_by("-created_at", "-id")[:SEARCH_ALL_LIMIT]
        )
        return [{
            "url": queue.detail_url(project.id),
            "title": project.title,
            "subject": f"Project #{project.id} · {project.lapse_total} journal{pluralize(project.lapse_total)}",
            "owner": display_name(project.owner),
            "status": f"{project.lapse_waiting} waiting" if project.lapse_waiting else "all signed off",
            "in_queue": bool(project.lapse_waiting),
            "flagged": project.flagged,
            "at": project.created_at,
        } for project in projects]

    number = query.lstrip("#")
    q = _search_q(query, prefix="project__")
    if number.isdigit():
        q |= Q(id=int(number))
    ships = (
        Ship.objects
        .filter(project__deleted=False)
        .filter(q)
        .select_related("project", "project__owner", "project__owner__hackclub_profile")
        .order_by("-created_at", "-id")[:SEARCH_ALL_LIMIT]
    )
    return [{
        "url": queue.detail_url(ship.id),
        "title": ship.project.title,
        "subject": f"Ship #{ship.id} · project #{ship.project_id}",
        "owner": display_name(ship.project.owner),
        "status": ship.get_status_display(),
        "in_queue": ship.status == SHIP_STATUS_FOR[queue_key],
        "flagged": ship.project.flagged,
        "at": ship.created_at,
    } for ship in ships]


def decorate_lapses(lapses, sla_days):
    """Annotate a project's lapses with what the desk and the review page show."""
    for lapse in lapses:
        # Journal.tracked_seconds re-aggregates per row and ignores the
        # prefetch; the sessions are already in memory, so count them there.
        lapse.tracked_seconds_total = sum(
            session.tracked_seconds for session in lapse.timelapses.all()
        )
        lapse.tracked_label = format_minutes(lapse.tracked_seconds_total // 60)
        lapse.recording_count = len(lapse.timelapses.all())
        lapse.age_display = age_display(lapse.created_at)
        lapse.age_bucket = age_bucket(lapse.created_at, sla_days)
    return lapses


def queue_stats(queue_key, rows, user=None, extra=()):
    """The shape of the queue, as the one line printed above it.

    Facts about the list directly below, as distinct from the windowed metrics
    in the cards at the top of the page: how long it is, how long its oldest
    item has waited, how much of it is late, and how much of it you have
    cleared today.

    Everything here is read off `rows`, which the dash already has in memory,
    so the line costs one extra query at most (the reviewer's own count) no
    matter how long the queue is. `phrase` is how the number reads in the
    sentence; `label` is what it is, and the two are not the same words.
    """
    queue = QUEUES[queue_key]
    oldest = rows[0] if rows else None  # rows are oldest-first
    overdue = sum(1 for row in rows if row.age_bucket == "overdue")

    stats = [
        {
            "label": "Waiting",
            "value": str(len(rows)),
            "phrase": queue.noun + ("" if len(rows) == 1 else "s") + " waiting",
        },
        *extra,
        {
            "label": "Oldest",
            "value": oldest.age_display if oldest else "n/a",
            "phrase": f"oldest, against a {queue.sla_days}d SLA",
            "tone": "bad" if oldest and oldest.age_bucket == "overdue" else "",
        },
        {
            "label": "Overdue",
            "value": str(overdue),
            "phrase": "past that SLA",
            "tone": "bad" if overdue else "good",
        },
    ]
    if user is not None:
        stats.append({
            "label": "Your reviews today",
            "value": str(reviews_today(queue_key, user)),
            "phrase": "cleared by you since midnight",
        })
    return stats


def reviews_today(queue_key, user):
    model = {"t1": T1, "t2": T2, "t3": T3, "lookout": TimelapseReview}[queue_key]
    start = timezone.localtime().replace(hour=0, minute=0, second=0, microsecond=0)
    return model.objects.filter(reviewer=user, reviewed_at__gte=start).count()


def review_context(request, queue_key, item, claimable=True, waiting_since=None, peek=False):
    """Everything the reviewer shell needs to place one item in its queue.

    Claiming happens here rather than in each view, because every path onto a
    review page goes through it. `claimable` is False for a page that can no
    longer be decided — an already-reviewed lapse, a ship that has moved on —
    where a lease would hold the queue up for nothing. `peek` is a look opened
    from another review (a ship reviewer checking its footage, say): it leaves
    every claim where it is, so the review it was opened from keeps its own.
    """
    queue = QUEUES[queue_key]
    skip_ids = parse_skip(request)
    narrowing = session_narrowing(request, queue_key)
    # Placed in the table the session is walking, when it's walking one.
    waiting = queue.pending(request.user)
    if narrowing is None:
        ids = list(exclude_held_back(queue_key, waiting).values_list("id", flat=True))
    else:
        ids = session_ids(queue_key, narrowing, request.user, waiting)

    # Someone else's lease: they keep it, and this reviewer is told rather than
    # bounced, so a deliberate visit (a link from Slack, say) still works.
    conflict = None
    if peek:
        claimable = False
    elif claimable:
        _, conflict = take_claim(queue_key, item.id, request.user)
    else:
        release_claim(request.user)

    try:
        position = ids.index(item.id) + 1
    except ValueError:
        position = None

    next_url = reverse(queue.next_url)
    forward_skip = skip_param(skip_ids)
    forward_query = session_query(skip_ids, narrowing)
    skip_url = reverse(queue.next_url) + f"?{session_query(skip_ids + [item.id], narrowing)}"
    if forward_query:
        next_url = f"{next_url}?{forward_query}"

    deferral = None
    deferral_url = None
    if can_defer(request, queue_key) and item.project.owner_id != request.user.id:
        existing = ShipQueueDeferral.objects.filter(ship_id=item.id, queue_key=queue_key).first()
        if existing and active_deferrals(queue_key).filter(pk=existing.pk).exists():
            deferral = existing
        if deferral or (not existing and claimable and position and not conflict):
            deferral_url = reverse("review_queue_deferral", args=[queue_key, item.id])

    return {
        "queue": queue,
        "queue_key": queue_key,
        "queue_deferral": deferral,
        "queue_deferral_url": deferral_url,
        "queue_label": queue.label,
        "queue_short": queue.short,
        "queue_accent": queue.accent,
        "queue_dash_url": session_dash_url(queue_key, narrowing),
        "queue_total": len(ids),
        "queue_position": position,
        "queue_remaining": max(len(ids) - (position or len(ids)), 0),
        "skip_url": skip_url,
        "next_url": next_url,
        "skip_value": forward_skip,
        # What a decision form posts back with, so the decision lands on the
        # next item of the same session.
        "session_query": forward_query,
        "claim_conflict": conflict,
        "reviewed_at_t1": reviewed_at_t1(queue_key, item, request.user),
        "claim_held": claimable,
        "heartbeat_url": reverse("review_heartbeat", args=[queue_key, item.id]),
        "heartbeat_seconds": CLAIM_HEARTBEAT_SECONDS,
        "age_display": age_display(waiting_since or item.created_at),
        "age_bucket": age_bucket(waiting_since or item.created_at, queue.sla_days),
        "prefetch": prefetch_context(
            queue_key, item, skip_ids, request.user, narrowing, claimable,
            None if narrowing is None else ids, waiting,
        ),
    }


def prefetch_context(queue_key, item, skip_ids, user, narrowing, claimable, table_ids, waiting):
    """What root/_rv_prefetch.html tells prefetch.js: the ship on screen,
    whose prefetched files the browser keeps while it is reviewed, and, only
    while working the queue, the next ship and what to fetch for it. A page
    opened to read, or a peek, isn't followed by Skip or a decision."""
    if queue_key not in SHIP_STATUS_FOR:
        return {}
    context = {"item": f"ship-{item.id}"}
    if claimable:
        context.update(next_project_prefetch(
            queue_key, skip_ids + [item.id], user, narrowing, table_ids, waiting,
        ))
    return context


def next_project_prefetch(queue_key, skip_ids, user, narrowing, table_ids, waiting):
    """What the page fetches ahead for the project Skip or a decision opens
    next, so its CAD card has what it needs by the time the reviewer gets
    there. `skip_ids` is the list Skip carries, the current item included, and
    `waiting` is the desk's pending(user).

    The page keeps what it fetches in browser storage under the next ship's
    key, and deletes it once that ship is decided or stops being next (see
    prefetch.js).
    """
    if queue_key not in SHIP_STATUS_FOR:
        return {}
    ship_id = next_item_id(
        queue_key, skip_ids, user, items=waiting, narrowing=narrowing, table_ids=table_ids,
    )
    if ship_id is None:
        return {}
    project = Project.objects.filter(ships__id=ship_id).only("id", "editor_model_url", "printablesUrl").first()
    if project is None:
        return {}
    context = {}
    if project.onshape_document:
        context["onshape_url"] = reverse("onshape_document", args=[project.id])
    else:
        file_url = (
            project.fusion_preview_url or project.freecad_preview_url
            or project.solidworks_preview_url or project.zip_preview_url
        )
        if file_url:
            context["file_url"] = file_url
    step = next_step_upload(project)
    if step is not None:
        context["printables_url"] = reverse("review_printables_file", args=[step.id, step.name])
    return {"next": f"ship-{ship_id}", **context} if context else {}


def next_step_upload(project):
    """The project's uploaded copy of a STEP file on its Printables page, for
    meshing ahead: the biggest one that matches the stored listing, since it
    takes longest to mesh. None without one."""
    model_id = printables_model_id(project.printablesUrl)
    listing = PrintablesListing.objects.filter(model_id=model_id).first() if model_id else None
    if listing is None:
        return None
    current = {tuple(pair) for pair in listing.files}
    steps = [
        upload for upload in project.printables_uploads.order_by("-size", "id")
        if upload.name.lower().endswith((".step", ".stp")) and (upload.printables_file_id, upload.etag) in current
    ]
    return steps[0] if steps else None


def dash_context(request, queue_key, rows, extra_stats=()):
    """The header a desk shows above its table."""
    queue = QUEUES[queue_key]
    # Back at the desk: not reviewing anything.
    release_claim(request.user, {(queue_key, row.id): row.claim for row in rows})
    reviewers = reviewer_options(queue_key)
    reviewer = parse_reviewer(request, queue_key)
    if reviewer and reviewer not in {option["id"] for option in reviewers}:
        reviewer = None
    reviews_sort = parse_reviews_sort(request, queue_key)
    page, reviews = all_reviews_page(queue_key, request.GET.get("page"), reviewer, reviews_sort)
    return {
        "reviews_sortable": queue_key in REVIEWS_SORT_DESKS,
        "reviews_sort": reviews_sort,
        "reviews_sort_label": REVIEWS_SORTS[reviews_sort][0] if reviews_sort else "",
        "reviewer_options": reviewers,
        "active_reviewer": reviewer,
        "queue": queue,
        "queue_key": queue_key,
        "queue_label": queue.label,
        "queue_plural": queue.plural,
        "queue_short": queue.short,
        "queue_accent": queue.accent,
        "queue_stats": queue_stats(queue_key, rows, request.user, extra_stats),
        "stat_cards": review_stats(queue_key),
        "sla_days": queue.sla_days,
        "start_url": reverse(queue.next_url),
        "has_pending": bool(rows),
        "pending_count": len(rows),
        "all_reviews": reviews,
        "reviews_page": page,
    }


# ------------------------------------------------------------ desk stats

# Windowed stats compare the last three days against the three before them. A
# short window keeps the figure about now rather than smoothing a week of state
# into it; a delta against the prior window is what turns a number into a
# direction.
STATS_WINDOW = timedelta(days=3)
STATS_CACHE_TTL = 5 * 60

# Which cards each desk carries, and in what order. Not every metric means
# something at every tier: timelapse review has no verdict to average, so it gets
# no approval ratio. All three ship queues report approved hours; T1 only
# includes ships whose lapse review has cleared.
REVIEW_STAT_KEYS = {
    "lookout": ["turnaround"],
    "t1": ["hours_pending", "turnaround", "approval_ratio", "reship_ratio"],
    "t2": ["hours_pending", "turnaround", "approval_ratio"],
    "t3": ["hours_pending", "turnaround", "approval_ratio"],
}

STAT_CARDS = {
    "hours_pending": {
        "label": "Hours pending review",
        "description": "approved hours waiting in this queue",
        "better": "down",
    },
    "turnaround": {
        "label": "P90 turnaround (3d)",
        "description": "90th-percentile wait, backlog included",
        "better": "down",
    },
    "approval_ratio": {
        "label": "Approval ratio (3d)",
        "description": "share of decisions that approved",
        "better": "up",
    },
    "reship_ratio": {
        "label": "Reship ratio (3d)",
        "description": "ships that follow a rejected attempt",
        "better": "down",
    },
}

REVIEW_MODEL = {"t1": T1, "t2": T2, "t3": T3, "lookout": TimelapseReview}


def percentile(values, fraction):
    """Linear-interpolated percentile, or None for an empty set.

    The 90th and not the mean: most reviews are fast, and a mean is dragged
    down by them until the tail everybody actually complains about is
    invisible in it.
    """
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    rank = fraction * (len(ordered) - 1)
    low = ordered[int(rank)]
    high = ordered[min(int(rank) + 1, len(ordered) - 1)]
    return low + (high - low) * (rank - int(rank))


def _waited_seconds(queue_key, window, as_of):
    """Every wait this desk saw in `window`, in seconds.

    Two populations, and the second is the point. Decided reviews say how long
    the work that finished took; things *still waiting* at `as_of` are counted
    by the wait they had accrued by then, so a queue that is quietly growing
    shows up now rather than in a fortnight when its oldest items finally get
    looked at. A 90th percentile makes that safe — a review submitted this
    morning lands at the bottom of the distribution and cannot drag it down.

    Reconstructing "was this waiting at `as_of`" costs nothing for the items
    still in the queue, and for the ones since decided it is exactly `created
    before, decided after`. A ship that bounced back down a tier is counted
    once per decision, which slightly over-weights the few that do.
    """
    model = REVIEW_MODEL[queue_key]
    subject_created = "journal__created_at" if queue_key == "lookout" else "ship__created_at"

    waits = [
        (reviewed_at - created_at).total_seconds()
        for reviewed_at, created_at in model.objects
        .filter(reviewed_at__gte=window[0], reviewed_at__lte=window[1])
        .values_list("reviewed_at", subject_created)
    ]

    still_waiting = list(
        model.objects
        .filter(reviewed_at__gt=as_of, **{f"{subject_created}__lte": as_of})
        .values_list(subject_created, flat=True)
    )
    if queue_key == "lookout":
        still_waiting += list(
            Journal.objects
            .filter(project__deleted=False, timelapse_review__isnull=True, created_at__lte=as_of)
            .values_list("created_at", flat=True)
        )
    else:
        still_waiting += list(
            QUEUES[queue_key].pending()
            .filter(created_at__lte=as_of)
            .values_list("created_at", flat=True)
        )

    waits += [(as_of - created_at).total_seconds() for created_at in still_waiting]
    return waits


def _decisions(queue_key, window):
    """(approved, total) for the decisions this desk made inside `window`."""
    model = REVIEW_MODEL[queue_key]
    approval = Q(approved=True) if queue_key == "t1" else Q(decision=model.Decision.APPROVE)
    counts = model.objects.filter(
        reviewed_at__gte=window[0], reviewed_at__lte=window[1],
    ).aggregate(approved=Count("id", filter=approval), total=Count("id"))
    return counts["approved"], counts["total"]


def _reships(window, as_of):
    """(reships, total) across the ships T1 saw in `window` or was holding.

    A reship is a ship on a project that already had one rejected. An approved
    sibling doesn't count — a second ship after a clean finish is a new piece
    of work, not another go at a failed one.
    """
    earlier_rejection = Exists(Ship.objects.filter(
        project=OuterRef("project"),
        created_at__lt=OuterRef("created_at"),
        status=Ship.ShipStatus.REJECTED,
    ))
    decided_ships = Ship.objects.filter(
        t1_reviews__reviewed_at__gte=window[0], t1_reviews__reviewed_at__lte=window[1]
    )
    waiting_ships = Ship.objects.filter(
        status=Ship.ShipStatus.T1_QUEUE, project__deleted=False, created_at__lte=as_of
    )
    # By id, so a ship with two decisions in the window is counted once.
    counts = Ship.objects.filter(
        pk__in=(decided_ships | waiting_ships).values("pk")
    ).aggregate(reships=Count("id", filter=Q(earlier_rejection)), total=Count("id"))
    return counts["reships"], counts["total"]


def _delta(current, prior):
    """The move against the prior window, or None when there's nothing to compare.

    None and zero are different answers: no prior data means no signal, and a
    flat three days means we looked and it hasn't moved. The card renders them
    differently.
    """
    if current is None or prior is None:
        return None
    return round(current - prior, 1)


def _tone(delta, better):
    """"good", "bad", "flat", or None when there is nothing to compare against."""
    if delta is None:
        return None
    if delta == 0:
        return "flat"
    rising = delta > 0
    return "good" if rising == (better == "up") else "bad"


def _stat_value(queue_key, key, window, as_of):
    """One metric over one window. `None` where there is nothing to measure."""
    if key == "hours_pending":
        return {"value": cached_pending_hours(queue_key)[queue_key], "count": None}
    if key == "turnaround":
        waits = _waited_seconds(queue_key, window, as_of)
        days = percentile(waits, 0.9)
        return {
            "value": round(days / 86400, 1) if days is not None else None,
            "count": len(waits),
        }
    if key == "approval_ratio":
        approved, total = _decisions(queue_key, window)
        return {
            "value": round(approved / total * 100, 1) if total else None,
            "count": total,
        }
    reships, total = _reships(window, as_of)
    return {"value": round(reships / total * 100, 1) if total else None, "count": total}


def review_stats(queue_key):
    """The cards above a desk's queue, with their three-day direction.

    Cached briefly: these are aggregates over every review ever made, the desk
    is the most-reloaded page in /root, and a number five minutes stale has
    never changed anybody's mind about which project to open next.
    """
    keys = REVIEW_STAT_KEYS[queue_key]
    cached = cache.get(f"review-stats:{queue_key}")
    if cached is not None:
        # Hours pending is a snapshot with no window, so it's read on the
        # badges' clock rather than the cards': a decision clears it, and the
        # desk can't show a different number from the admin home's.
        return [
            {**card, "value": cached_pending_hours(queue_key)[queue_key]}
            if card["key"] == "hours_pending" else card
            for card in cached
        ]

    now = timezone.now()
    current = (now - STATS_WINDOW, now)
    prior = (now - 2 * STATS_WINDOW, now - STATS_WINDOW)

    cards = []
    for key in keys:
        meta = STAT_CARDS[key]
        here = _stat_value(queue_key, key, current, current[1])
        # A snapshot of right now has no prior window to sit against.
        there = (
            _stat_value(queue_key, key, prior, prior[1])
            if key != "hours_pending" else {"value": None}
        )
        delta = _delta(here["value"], there["value"])
        cards.append({
            "key": key,
            "label": meta["label"],
            "description": meta["description"],
            # What the card is counting, which is not the same thing at every
            # desk: timelapse review measures the wait of a lapse, the ship
            # queues measure the wait of a ship.
            "count_noun": (
                "decision" if key == "approval_ratio"
                else ("lapse" if queue_key == "lookout" and key == "turnaround" else "ship")
            ),
            "unit": "h" if key == "hours_pending" else ("d" if key == "turnaround" else "%"),
            "value": here["value"],
            "count": here["count"],
            "delta": delta,
            "delta_size": abs(delta) if delta is not None else None,
            "delta_up": delta is not None and delta > 0,
            # Whether the move is the direction this metric wants to go. A
            # turnaround falling is good news; an approval ratio falling is not.
            "tone": _tone(delta, meta["better"]),
            # Turnaround is the only card with a threshold to breach: the SLA
            # is a statement about how long a queue may take, and this is how
            # long it is taking.
            "breached": (
                key == "turnaround"
                and here["value"] is not None
                and here["value"] >= QUEUE_SLA_DAYS[queue_key]
            ),
        })

    cache.set(f"review-stats:{queue_key}", cards, STATS_CACHE_TTL)
    return cards


# ------------------------------------------------- everything decided so far

# One page of the "all reviews" table. Long enough to scan, short enough that
# the desk stays a desk rather than an archive.
REVIEWS_PER_PAGE = 25


def _review_row(queue_key, review):
    """One decided review, in the shape the desk's second table renders.

    Four models with four different verdict fields, flattened once here so the
    table is one template instead of four near-copies of one.
    """
    if queue_key == "lookout":
        journal = review.journal
        project = journal.project
        # Off the prefetched removals; review.removed_seconds would aggregate
        # again for every row.
        removed = sum(removal.duration_seconds for removal in review.removals.all())
        return {
            "id": review.id,
            "project": project.title,
            "subject": journal.title,
            "owner": display_name(project.owner),
            "status": "signed off",
            "note": f"−{format_minutes(removed // 60)}" if removed else "",
            "reviewer": display_name(review.reviewer),
            "at": review.reviewed_at,
            "url": reverse("timelapse_review_project", args=[project.id]),
        }

    ship = review.ship
    if queue_key == "t1":
        status = review.verdict
        note = ""
    else:
        status = tier_state(review)
        note = review.get_decision_display() if status == "returned" else ""
    # Only a T3 approval pays out, so only it has a multiplier worth showing.
    multiplier = (
        review.payout_multiplier
        if queue_key == "t3" and review.decision == T3.Decision.APPROVE else None
    )
    return {
        "multiplier": multiplier,
        "id": review.id,
        "project": ship.project.title,
        "subject": f"Ship #{ship.id}",
        "owner": display_name(ship.project.owner),
        "status": status,
        "note": note,
        "reviewer": display_name(review.reviewer),
        "at": review.reviewed_at,
        "url": QUEUES[queue_key].detail_url(ship.id),
    }


# Desks whose decided table can be narrowed to one reviewer, by `?reviewer=`.
REVIEWER_FILTER_DESKS = {"lookout"}


def parse_reviewer(request, queue_key):
    """The `?reviewer=` user id, on a desk that takes one, or None."""
    raw = request.GET.get("reviewer", "")
    if queue_key not in REVIEWER_FILTER_DESKS or not raw.isdigit():
        return None
    return int(raw)


def reviewer_options(queue_key):
    """Everyone who has decided something on this desk, busiest first."""
    if queue_key not in REVIEWER_FILTER_DESKS:
        return []
    counts = (
        REVIEW_MODEL[queue_key].objects
        .values("reviewer")
        .annotate(n=Count("id"))
        .order_by("-n", "reviewer")
    )
    counts = [(row["reviewer"], row["n"]) for row in counts]
    users = User.objects.select_related("hackclub_profile").in_bulk(
        [user_id for user_id, _n in counts]
    )
    return [
        {"id": user_id, "name": display_name(users.get(user_id)), "count": n}
        for user_id, n in counts
    ]


# The orders the T3 desk's decided table can be put in, by `?reviews_sort=`,
# as key -> (label, column). Either one shows approvals only, since a return
# pays nothing and its multiplier means nothing. Ties go newest first.
REVIEWS_SORTS = {
    "multiplier": ("Highest multiplier first", "-payout_multiplier"),
    "multiplier_asc": ("Lowest multiplier first", "payout_multiplier"),
}
REVIEWS_SORT_DESKS = {"t3"}


def parse_reviews_sort(request, queue_key):
    """The `?reviews_sort=` key, on a desk that takes one, or ""."""
    sort = request.GET.get("reviews_sort", "")
    if queue_key not in REVIEWS_SORT_DESKS or sort not in REVIEWS_SORTS:
        return ""
    return sort


def all_reviews_page(queue_key, page_number, reviewer=None, sort=""):
    """Every decision this desk has ever made, newest first, one page of it.

    `reviewer` narrows it to the decisions one user made. `sort`, a key of
    REVIEWS_SORTS, narrows it to approvals in that order instead.
    """
    model = REVIEW_MODEL[queue_key]
    if queue_key == "lookout":
        rows = model.objects.select_related(
            "journal", "journal__project", "journal__project__owner",
            "journal__project__owner__hackclub_profile",
            "reviewer", "reviewer__hackclub_profile",
        ).prefetch_related("removals")
    else:
        rows = model.objects.select_related(
            "ship", "ship__project", "ship__project__owner",
            "ship__project__owner__hackclub_profile",
            "reviewer", "reviewer__hackclub_profile",
        )
    if reviewer is not None:
        rows = rows.filter(reviewer_id=reviewer)

    order = ("-reviewed_at", "-id")
    if sort:
        rows = rows.filter(decision=model.Decision.APPROVE)
        order = (REVIEWS_SORTS[sort][1], *order)

    paginator = Paginator(rows.order_by(*order), REVIEWS_PER_PAGE)
    page = paginator.get_page(page_number)
    return page, [_review_row(queue_key, review) for review in page]


def owner_snapshot(user):
    """What a reviewer wants to know about the person behind the ship.

    Shipped/finalized/rejected counts and pearls, so a decision can be made in
    the light of what this person has shipped before without opening their
    profile in another tab.
    """
    profile = getattr(user, "hackclub_profile", None)
    counts = Ship.objects.filter(project__owner=user).aggregate(
        ships=Count("id"),
        finalized=Count("id", filter=Q(status=Ship.ShipStatus.FINALIZED)),
        rejected=Count("id", filter=Q(status=Ship.ShipStatus.REJECTED)),
    )
    return {
        "user": user,
        "name": display_name(user),
        "slack_id": profile.slack_id if profile else "",
        "avatar": profile.slack_pfp_url if profile else "",
        "pearls": profile.layers if profile else 0,
        "projects": user.projects.filter(deleted=False).count(),
        "ships": counts["ships"],
        "finalized": counts["finalized"],
        "rejected": counts["rejected"],
        "verified": bool(profile and profile.is_ysws_eligible),
    }


# ----------------------------------------------------------------- views

# Who may hold a claim on each desk. Same lists the desks' own views enforce —
# the heartbeat is only a lease renewal, but it names an item and a queue, so
# it answers to the same permissions the page behind it does.
QUEUE_PERMS = {
    "t1": [
        "atlantis_site.t1_review", "atlantis_site.t2_review",
        "atlantis_site.baller", "atlantis_site.t3_review", "atlantis_site.organizer",
    ],
    "t2": [
        "atlantis_site.t2_review", "atlantis_site.baller", "atlantis_site.t3_review",
        "atlantis_site.organizer",
    ],
    "t3": ["atlantis_site.t3_review", "atlantis_site.organizer"],
    "lookout": ["atlantis_site.timelapse_review", "atlantis_site.baller", "atlantis_site.organizer"],
}

# Who can open an item's review page, which is a little wider than who can hold
# a claim on it: a reviewer lead reads T1, T2 and T3 pages to roll decisions back.
QUEUE_VIEW_PERMS = {
    **QUEUE_PERMS,
    "t1": QUEUE_PERMS["t1"] + ["atlantis_site.reviewer_lead"],
    "t2": QUEUE_PERMS["t2"] + ["atlantis_site.reviewer_lead"],
    "t3": QUEUE_PERMS["t3"] + ["atlantis_site.reviewer_lead"],
}


def can_open_queue(user, queue_key):
    return any(user.has_perm(perm) for perm in QUEUE_VIEW_PERMS[queue_key])


def review_links_for_project(project, user):
    """The review pages this project is waiting on that `user` can open.

    For the project page, so a reviewer who lands on a project from Slack or
    explore can go straight to its review without finding it on a desk. Only
    queues the project really is in right now, and never the reviewer's own
    project on a desk that refuses those.
    """
    links = []

    if can_open_queue(user, "lookout") and not is_own_item("lookout", project, user):
        waiting = QUEUES["lookout"].pending().filter(pk=project.pk).exists()
        if waiting:
            links.append({
                "queue": QUEUES["lookout"],
                "url": QUEUES["lookout"].detail_url(project.id),
            })

    ship = project.ships.order_by("-created_at", "-id").first()
    for queue_key in ("t1", "t2", "t3"):
        if ship is None or ship.status != SHIP_STATUS_FOR[queue_key]:
            continue
        if not can_open_queue(user, queue_key) or is_own_item(queue_key, ship, user):
            continue
        # A T1 ship still waiting on its lapses isn't on the T1 desk yet, and
        # its page turns the reviewer away until it is.
        if not QUEUES[queue_key].pending().filter(pk=ship.pk).exists():
            continue
        links.append({
            "queue": QUEUES[queue_key],
            "url": QUEUES[queue_key].detail_url(ship.id),
        })
    return links


@require_POST
@staff_member_required
def review_heartbeat(request, queue_key, item_id):
    """Renew the open review's lease. Called by the page every 90 seconds.

    409 is the interesting answer: someone else holds the item now, and the
    reviewer is told before they spend any longer writing feedback that will
    land on top of a decision already made.
    """
    if queue_key not in QUEUES:
        return JsonResponse({"ok": False, "error": "unknown_queue"}, status=404)
    if not any(request.user.has_perm(perm) for perm in QUEUE_PERMS[queue_key]):
        return JsonResponse({"ok": False, "error": "forbidden"}, status=403)

    mine, holder = take_claim(queue_key, item_id, request.user)
    if mine:
        return JsonResponse({"ok": True, "seconds": CLAIM_TTL})

    holder = holder or {}
    return JsonResponse(
        {"ok": False, "error": "claim_lost", "holder": holder.get("name", "")},
        status=409,
    )


def ship_snapshot(ship, journals=None):
    """The shape of the work behind a ship, counted once for the header strip.

    Everything a reviewer would otherwise scroll the journal list to count:
    how many entries there are, how many belong to *this* ship rather than an
    earlier one, how much Lookout footage backs them, and how much of the
    tracked time survived timelapse review.

    `journals` is every journal of the project from annotate_recordings, which
    the review pages already have: counted off them, the strip costs one
    query instead of six.
    """
    if journals is None:
        journals = list(ship.project.journals.all())
        tracked = tracked_minutes_for_journals(journals)
        approved = approved_minutes_for_journals(journals)
        recordings = Timelapse.objects.filter(journal__in=journals).count()
    else:
        tracked = sum(journal.review_tracked_seconds for journal in journals) // 60
        approved = approved_minutes_of_annotated(journals)
        recordings = sum(len(journal.timelapses.all()) for journal in journals)
    ship_journals = [journal for journal in journals if journal.ship_id == ship.id]
    ship_ids = list(ship.project.ships.order_by("created_at", "id").values_list("id", flat=True))
    return {
        "journals": len(journals),
        "ship_journals": len(ship_journals),
        # Both sources count: a Lapse timelapse and a Lookout session are the
        # same evidence for the same hours.
        "recordings": recordings,
        "tracked": tracked,
        "tracked_display": format_minutes(tracked),
        "approved": approved,
        "approved_display": format_minutes(approved),
        "removed_display": format_minutes(max(tracked - approved, 0)),
        "removed": max(tracked - approved, 0),
        "attempt": ship_ids.index(ship.id) + 1 if ship.id in ship_ids else None,
        "attempts": len(ship_ids),
        "unreviewed_lapses": sum(
            1 for journal in ship_journals if not journal.timelapse_reviewed
        ),
    }


def tier_state(review):
    """A T2 or T3 decision as one word or two: what the badges and tables say."""
    if review.decision == review.Decision.APPROVE:
        return "approved"
    if review.decision == T2.Decision.CHANGES:
        return "changes requested"
    return "returned"


def sibling_reviews(ship, review_history):
    """Where this ship stands at each tier, as one row of badges.

    The question a reviewer asks first and used to answer by scrolling the
    history: has anyone else looked at this, and what did they say. Only the
    latest pass per tier — a ship that went round the loop has older ones, and
    those are the history's business, not this row's.

    Takes the ship's build_review_history(), which has already loaded every
    review and who wrote it, so this asks the database nothing.
    """
    tiers = []
    for key, state_of in (("t1", lambda t1: t1.verdict), ("t2", tier_state), ("t3", tier_state)):
        latest = max(
            (e for e in review_history if e["type"] == key and e["ship_id"] == ship.id),
            key=lambda e: (e["at"], e["review"].id),
            default=None,
        )
        tiers.append({
            "label": key.upper(),
            "state": state_of(latest["review"]) if latest else "",
            "reviewer": latest["actor"] if latest else "",
        })
    return tiers


def journal_stats(journals):
    """The shape of the log, for the journal card's collapsed summary.

    How many entries, how long in total, and how evenly spread — a project
    logged in five even sittings and one logged in one nineteen-hour entry
    are different-looking claims, and this is where the difference shows
    without opening the card.

    Approved minutes rather than tracked, everywhere: tracked is what the
    shipper's clock said, approved is what the timelapse reviewer let stand,
    and it is the second one every tier below them is deciding about. Expects
    journals from annotate_recordings(), whose prefetch it reads.
    """
    journals = list(journals)
    each = sorted(journal.review_approved_minutes for journal in journals)
    total = sum(each)
    return {
        "count": len(journals),
        "total": total,
        "total_display": format_minutes(total),
        "average_display": format_minutes(total // len(each)) if each else format_minutes(0),
        "low_display": format_minutes(each[0] if each else 0),
        "high_display": format_minutes(each[-1] if each else 0),
    }


def annotate_recordings(journals):
    """Hang the timelapse reviewer's own words on each piece of footage.

    A T1/T2/T3 reviewer reading a journal wants to know what somebody who
    actually watched the footage thought of it. Without this they would have to
    open the internal review to find out, which is a page most of them can't
    reach — so the description travels with the recording instead.

    The prefetch is load-bearing, not an optimisation: the description is hung
    on the session *objects*, and without a populated cache every later
    `journal.timelapses.all()` — the template's included — is a fresh query
    returning fresh objects that never saw it.

    The rest of the annotation is the same idea applied to time. Journal and
    Timelapse both expose tracked/removed/approved as properties that
    aggregate on read, which is one or two queries every time a template
    touches one; over a page that lists every entry and every recording under
    it that is hundreds. So the same numbers are computed once here, off the
    prefetched rows, under `review_` names the templates use instead.
    """
    if hasattr(journals, "prefetch_related"):
        journals = (
            journals
            .select_related("timelapse_review")
            .prefetch_related("timelapses", "timelapses__removals")
        )
    journals = list(journals)

    sessions = {}
    for journal in journals:
        for session in journal.timelapses.all():
            sessions[session.id] = session

    descriptions = dict(
        TimelapseAnnotation.objects
        .filter(session_id__in=sessions)
        .values_list("session_id", "description")
    ) if sessions else {}

    for journal in journals:
        tracked = removed = 0
        for session in journal.timelapses.all():
            session.review_description = descriptions.get(session.id, "")
            session.review_removed_seconds = sum(
                removal.duration_seconds for removal in session.removals.all()
            )
            session.review_approved_display = format_minutes(
                max((session.tracked_seconds or 0) - session.review_removed_seconds, 0) // 60
            )
            tracked += session.tracked_seconds or 0
            removed += session.review_removed_seconds

        journal.review_tracked_seconds = tracked
        journal.review_tracked_display = format_minutes(tracked // 60)
        journal.review_removed_seconds = removed
        journal.review_approved_minutes = max(tracked - removed, 0) // 60
        journal.review_approved_display = format_minutes(journal.review_approved_minutes)
    return journals


def preflight_checks(ship, subject, owner, has_make=None):
    """The handful of yes/no facts worth reading before a decision.

    Nothing here decides anything or blocks anything — it is the set of
    questions a careful reviewer asks every single time, answered once so they
    don't have to be asked by hand. `fail` means something is missing that a
    shippable project should have; `warn` means look closer, not stop.
    """
    checks = []

    def add(label, state, note=""):
        checks.append({"label": label, "state": state, "note": note})

    add(
        "Printables listing",
        "pass" if ship.project.printablesUrl else "fail",
        "" if ship.project.printablesUrl else "nothing published",
    )
    if has_make is not None:
        add(
            "Printables makes",
            "warn" if has_make else "pass",
            "someone has already made this model" if has_make else "no makes on the listing",
        )
    add(
        "Editor model",
        "pass" if ship.project.editor_model_url else "warn",
        "" if ship.project.editor_model_url else "no source file uploaded",
    )
    add(
        "Timelapse footage",
        "pass" if subject["recordings"] else "fail",
        f"{subject['recordings']} recording{'' if subject['recordings'] == 1 else 's'}"
        if subject["recordings"] else "no verifiable time at all",
    )
    if subject["removed"]:
        add("Time cut in lapse review", "warn", f"{format_minutes(subject['removed'])} removed")
    if subject["unreviewed_lapses"]:
        add(
            "Lapses awaiting review", "fail",
            f"{subject['unreviewed_lapses']} still unsigned",
        )
    if subject["attempts"] and subject["attempts"] > 1:
        add("Re-ship", "warn", f"attempt {subject['attempt']} of {subject['attempts']}")
    add(
        "Owner verified",
        "pass" if owner["verified"] else "fail",
        "" if owner["verified"] else "not YSWS-eligible with Hack Club",
    )
    if owner["rejected"]:
        add("Owner history", "warn", f"{owner['rejected']} ship{'' if owner['rejected'] == 1 else 's'} rejected before")
    if ship.project.locked:
        add("Project locked", "fail", "no decision can be recorded while locked")

    return {
        "checks": checks,
        "failed": sum(1 for check in checks if check["state"] == "fail"),
        "warned": sum(1 for check in checks if check["state"] == "warn"),
        "passed": sum(1 for check in checks if check["state"] == "pass"),
    }
