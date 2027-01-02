from django.contrib.admin.views.decorators import staff_member_required as django_staff_member_required
from django.contrib.auth.decorators import user_passes_test
from django.conf import settings
from django.contrib import messages
from django.core.cache import cache
from django.core.exceptions import TooManyFilesSent
from django.core.files.storage import default_storage
from django.db import connections
from django.db.models import Count, Exists, F, IntegerField, OuterRef, Q, Subquery, Sum
from django.db.models.functions import Coalesce
from django.contrib.auth import get_user_model
from django.http import HttpResponseRedirect, JsonResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.http import url_has_allowed_host_and_scheme
from django.views import defaults
from ..models import (
    AuditLog, InternalComment, Journal, PrintablesListing, PrintablesUpload, Project, Ship, T1, T2, T3, Timelapse, TimelapseRemoval,
    TimelapseReview,
    ALLOWED_URL_PORTS, MAX_URL_LENGTH, PAYOUT_MULTIPLIER_DEFAULT, PEARLS_PER_HOUR,
    detect_editor, is_editor_model_file, normalize_printables_url, printables_model_id
)
from ..hca import (
    AddressUnavailable, IdentityUnavailable, VERIFICATION_INELIGIBLE,
    VERIFICATION_PENDING, VERIFICATION_VERIFIED, fetch_addresses, refresh_verification
)

from decimal import Decimal, ROUND_HALF_EVEN
from functools import wraps

from slack_sdk.errors import SlackApiError
from slack_sdk import WebClient

from urllib.parse import urlparse, urljoin, urlunparse

from requests.adapters import HTTPAdapter

from PIL import Image

import os
import hashlib
import html
import re
import uuid
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
import requests
from sqids import Sqids
import socket
import ipaddress

ALLOWED_IMAGE_FORMATS = {
    "PNG": ".png",
    "JPEG": ".jpg",  
    "GIF": ".gif",
    "WEBP": ".webp",
}

slack_client = WebClient(token=settings.SLACK_TOKEN, timeout=5)

logger = logging.getLogger(__name__)

def staff_member_required(view_func):
    """Django's staff_member_required, bounced to our login rather than its own.

    Left to its default, a signed-out visitor lands on /admin/login/ — a
    username and password form for accounts that only ever sign in through
    HCA, so an expired session mid-review left a reviewer stuck on a page they
    had no way through.
    """
    return django_staff_member_required(view_func, login_url=settings.LOGIN_URL)

def check_perms(perms):
    return user_passes_test(lambda user: any(user.has_perm(p) for p in perms))

PRINTABLES_URL_MESSAGE = (
    "Printables URL must link to a model on printables.com, "
    "like https://www.printables.com/model/12345-name."
)

def is_valid_printables_url(value):
    """True when value links to a model on printables.com."""
    return printables_model_id(value) is not None

def layers_for_minutes(minutes, multiplier=PAYOUT_MULTIPLIER_DEFAULT):
    # PEARLS_PER_HOUR prorated over six-minute buckets, scaled by the T3
    # reviewer's multiplier. Decimal because every part of the rate is exact in
    # tenths, and half a bucket short of a pearl must not round its way up.
    tenths_of_hour = minutes // 6
    layers = (Decimal(tenths_of_hour) * PEARLS_PER_HOUR / 10) * Decimal(multiplier)
    return int(layers.quantize(Decimal("1"), rounding=ROUND_HALF_EVEN))

def tracked_seconds_for_journals(journals):
    return Timelapse.objects.filter(journal__in=journals).aggregate(
        total=Sum("tracked_seconds")
    )["total"] or 0

def tracked_minutes_for_journals(journals):
    return tracked_seconds_for_journals(journals) // 60

def removed_seconds_for_journals(journals):
    return TimelapseRemoval.objects.filter(review__journal__in=journals).aggregate(
        total=Sum(F("end_seconds") - F("start_seconds"), output_field=IntegerField())
    )["total"] or 0

def approved_seconds_for_journals(journals):
    return max(
        tracked_seconds_for_journals(journals) - removed_seconds_for_journals(journals),
        0,
    )

def approved_minutes_for_journals(journals):
    return approved_seconds_for_journals(journals) // 60

def approved_minutes_of_annotated(journals):
    """approved_minutes_for_journals for journals from annotate_recordings,
    read off what it already summed rather than asked again. The same sum:
    everything tracked less everything cut, floored once at the end."""
    tracked = sum(journal.review_tracked_seconds for journal in journals)
    removed = sum(journal.review_removed_seconds for journal in journals)
    return max(tracked - removed, 0) // 60

def approved_minutes_by_project(project_ids):
    """{project id: approved minutes over all its journals}, in two queries.

    approved_minutes_for_journals(project.journals.all()) for a whole page of
    projects at once.
    """
    project_ids = set(project_ids)
    tracked = dict(
        Timelapse.objects.filter(journal__project_id__in=project_ids)
        .values_list("journal__project_id")
        .order_by()
        .annotate(total=Sum("tracked_seconds"))
    )
    removed = dict(
        TimelapseRemoval.objects.filter(review__journal__project_id__in=project_ids)
        .values_list("review__journal__project_id")
        .order_by()
        .annotate(total=Sum(F("end_seconds") - F("start_seconds"), output_field=IntegerField()))
    )
    return {
        project_id: max((tracked.get(project_id) or 0) - (removed.get(project_id) or 0), 0) // 60
        for project_id in project_ids
    }

def payable_ships_for_ship(ship):
    """The ships whose journals this ship's payout covers: itself and every
    ship on its project since the last finalized one. See
    payable_journals_for_ship.

    The last finalized ship is found inside the same query, not ahead of it,
    so a page that asks for several figures about one payout doesn't look it
    up again for each.
    """
    last_paid_id = (
        Ship.objects
        .filter(project_id=ship.project_id, status=Ship.ShipStatus.FINALIZED, id__lt=ship.id)
        .order_by("-id")
        .values("id")[:1]
    )
    return Ship.objects.filter(project_id=ship.project_id, id__lte=ship.id).filter(
        id__gt=Coalesce(Subquery(last_paid_id), 0)
    )

def carried_deductions_for_ship(ship):
    """The minutes the last T2 pass over this payout's work deducted.

    A T2 deduction lives on its review row, and the latest pass's figure is
    the one T3 and Airtable read. A pass that returned the ship (to T1, or to
    its owner for changes) still made its call on the hours, so the next pass
    starts from it rather than from zero. Otherwise the time comes back the
    moment the ship does. Read across the payout's whole scope, so a reship
    after a rejection keeps what was deducted from the hours it carries.
    """
    latest = (
        T2.objects.filter(ship__in=payable_ships_for_ship(ship))
        .order_by("-reviewed_at", "-id")
        .first()
    )
    return latest.deductions if latest else 0

def payable_journals_for_ship(ship):
    """Every journal this ship's payout has to cover.

    A journal stays attached to the ship it was shipped under, so a reship
    carries only the entries written since the last one went out. That is the
    right scope only when the last ship paid: a rejected ship pays nothing, and
    scoping its successor to its own journals would drop every hour the
    rejection covered — the first payout on a project would be for the last
    few minutes of it.

    So a payout covers the work shipped since the last ship that actually paid:
    this ship's journals, plus those of every ship after the most recent
    finalized one. On a project that has never been finalized that is the whole
    project; on an update it is only what the update added.

    Only shipped journals count. Anything logged since the ship went out, even
    once it has passed timelapse review, belongs to the next ship.
    """
    # Bounded above by this ship, which also leaves out the journals written
    # since it went out: they belong to the next ship, not this payout.
    return Journal.objects.filter(ship__in=payable_ships_for_ship(ship))

def payable_minutes_for_ship(ship):
    return approved_minutes_for_journals(payable_journals_for_ship(ship))

def payable_minutes_by_ship(ships):
    """{ship id: payable_minutes_for_ship(ship)} for a whole queryset of ships.

    Four queries however many ships there are, rather than three per ship, so
    a desk's worth of hours can be counted as often as its badge is. The scope
    is payable_journals_for_ship's — a ship's own journals plus those of every
    ship on its project since the last finalized one — worked out from each
    project's ship history here, over approved seconds summed per ship in SQL.
    """
    targets = list(ships.values_list("id", "project_id"))
    if not targets:
        return {}
    project_ids = {project_id for _ship_id, project_id in targets}

    history = {}
    for ship_id, project_id, status in (
        Ship.objects.filter(project_id__in=project_ids)
        .order_by("id")
        .values_list("id", "project_id", "status")
    ):
        history.setdefault(project_id, []).append((ship_id, status))
    tracked = dict(
        Timelapse.objects.filter(journal__ship__project_id__in=project_ids)
        .values_list("journal__ship_id")
        .order_by()
        .annotate(total=Sum("tracked_seconds"))
    )
    removed = dict(
        TimelapseRemoval.objects.filter(review__journal__ship__project_id__in=project_ids)
        .values_list("review__journal__ship_id")
        .order_by()
        .annotate(total=Sum(F("end_seconds") - F("start_seconds"), output_field=IntegerField()))
    )

    out = {}
    for ship_id, project_id in targets:
        # Every ship up to and including this one, restarting after each
        # finalized one: the last paid ship's journals were paid by it.
        covered = []
        for other_id, status in history[project_id]:
            if other_id == ship_id:
                covered.append(other_id)
                break
            covered = [] if status == Ship.ShipStatus.FINALIZED else covered + [other_id]
        seconds = (
            sum(tracked.get(i) or 0 for i in covered)
            - sum(removed.get(i) or 0 for i in covered)
        )
        out[ship_id] = max(seconds, 0) // 60
    return out


def ship_payout(ship, minutes, multiplier=PAYOUT_MULTIPLIER_DEFAULT, brackets=None):
    """What paying `minutes` on this ship is worth, split across its weeks.

    Returns (pearls, lines, drawn) — see challenge.payout_breakdown. `brackets`
    defaults to what the owner has already drawn, which is what both the
    reviewer's preview and the finalization itself want; the finalization
    passes its own locked copy.
    """
    from ..challenge import brackets_for, payout_breakdown

    journals = payable_journals_for_ship(ship)
    if brackets is None:
        brackets = brackets_for(ship.project.owner)
    return payout_breakdown(journals, minutes, multiplier, brackets)


def payout_buckets(ship, brackets=None):
    """The weights and rates the reviewer's live preview recomputes from.

    The pearls a payout is worth depend on which weeks its hours were recorded
    in, so the slider can't just multiply by a rate any more. This is that
    shape as plain JSON: one entry per week the ship touches, carrying the
    approved seconds that decide its share of the minutes and the rates that
    share will be priced at.
    """
    from ..challenge import (
        CHALLENGE_BASE_PEARLS_PER_HOUR, CHALLENGE_BONUS_PEARLS_PER_HOUR, PREP,
        _approved_seconds_by_week, brackets_for,
    )
    from .. import weeks as weeks_mod

    owner = ship.project.owner
    if brackets is None:
        brackets = brackets_for(owner)

    approved = _approved_seconds_by_week(payable_journals_for_ship(ship))
    out = []
    for key in sorted(approved, key=lambda k: -1 if k is PREP else k):
        prep = key is PREP
        out.append({
            "week": 0 if prep else key,
            "weight": approved[key],
            # How many of this bucket's minutes still price at the base rate.
            # Prep has no bracket: all of it is one flat rate.
            "room": 0 if prep else max(weeks_mod.WEEKLY_MINUTES - brackets.get(key, 0), 0),
            "base": float(PEARLS_PER_HOUR if prep else CHALLENGE_BASE_PEARLS_PER_HOUR),
            "bonus": float(PEARLS_PER_HOUR if prep else CHALLENGE_BONUS_PEARLS_PER_HOUR),
        })
    return out

def timelapse_cleared_ships(ships):
    # "No review" as its own NOT EXISTS rather than timelapse_review__isnull,
    # whose LEFT JOIN ... IS NULL Postgres estimates at one row: nested inside
    # this EXISTS that became a nested loop over every journal for every ship,
    # which every admin page paid for through the T1 nav badge.
    unreviewed = Journal.objects.filter(ship=OuterRef("pk")).exclude(
        Exists(TimelapseReview.objects.filter(journal=OuterRef("pk")))
    )
    return ships.exclude(Exists(unreviewed))

def format_minutes(minutes):
    minutes = int(minutes or 0)
    return f"{minutes // 60}h {minutes % 60}m"

def can_bypass_ship_requirements(user):
    return bool(settings.DEBUG and user.has_perm("atlantis_site.organizer"))


# The two doors HCA keeps for this: one to start (or redo) a verification, one
# to watch a submitted one.
HCA_VERIFY_URL = "https://auth.hackclub.com/verifications/new"
HCA_VERIFY_STATUS_URL = "https://auth.hackclub.com/verifications/status"

# How long a "not eligible" answer stands before we ask HCA again. Verification
# is approved asynchronously, so the answer stored at login goes stale while the
# user is still on the site — but only the blocked pay for the re-ask, and only
# this often.
VERIFICATION_REFRESH_AFTER = 60


def _ineligible_message(status, eligible):
    """The sentence a user who can't create or ship is owed, and where to go."""
    if status == VERIFICATION_VERIFIED and eligible is False:
        return (
            "Your Hack Club identity is verified, but it isn't eligible for YSWS "
            "programs, so you can't create projects or ship. If that looks wrong, "
            f"check {HCA_VERIFY_STATUS_URL}"
        )
    if status == VERIFICATION_PENDING:
        return (
            "Hack Club is still reviewing your identity. You can create projects "
            f"and ship once it's approved. Track it at {HCA_VERIFY_STATUS_URL}"
        )
    if status == VERIFICATION_INELIGIBLE:
        return (
            "Hack Club couldn't verify your identity, so you can't create projects "
            f"or ship. Take another run at it at {HCA_VERIFY_URL}"
        )
    # Nothing submitted, or HCA never told us anything at all.
    return (
        "Verify your identity with Hack Club before you create projects or ship: "
        f"{HCA_VERIFY_URL}"
    )


def ysws_block_reason(user):
    """Why this user may not create projects or ship, or "" if they may.

    The answer HCA gave at login is the starting point, but it is only as fresh
    as that login — someone approved an hour ago should not have to log out and
    back in to get moving. So when the stored answer is no, HCA is asked again
    (at most once a minute per user) before the user is turned away. If HCA
    can't be reached, the stored answer is the only one there is and it stands.
    """
    profile = getattr(user, "hackclub_profile", None)
    if profile is None:
        return _ineligible_message("", None)

    if profile.is_ysws_eligible:
        return ""

    if cache.add(f"idv-refresh:{user.id}", 1, timeout=VERIFICATION_REFRESH_AFTER):
        try:
            refresh_verification(profile)
        except IdentityUnavailable:
            pass  # HCA is unreachable; the stored answer is the only one there is.
        if profile.is_ysws_eligible:
            return ""

    return _ineligible_message(profile.verification_status, profile.ysws_eligible)

NO_ADDRESS_MESSAGE = "Add an address on HCA to ship"
ADDRESS_UNAVAILABLE_MESSAGE = (
    "Couldn't reach Hack Club to check your address. Try again in a moment."
)

# How long a "yes, there's an address" answer is trusted before HCA is asked
# again. Only the yes is cached: someone who has just added one should be able
# to go straight back and try again.
ADDRESS_CHECK_TTL = 10 * 60


def _is_usable_address(address):
    """An address we could actually put on a parcel."""
    street = address.get("line_1") or address.get("street_address")
    return bool(street and address.get("country"))


def address_block_reason(user):
    """Why this user may not create projects or ship for want of an address, or
    "" if HCA has a usable one on file.

    A project only exists to be shipped, and a ship only pays out in things
    that get mailed, so there is no point starting one without somewhere to
    send them. Addresses live on HCA, never here, so it is asked live.
    """
    cache_key = f"has-address:{user.id}"
    if cache.get(cache_key):
        return ""

    profile = getattr(user, "hackclub_profile", None)
    if profile is None:
        return NO_ADDRESS_MESSAGE

    try:
        addresses = fetch_addresses(profile)
    except AddressUnavailable:
        return ADDRESS_UNAVAILABLE_MESSAGE

    if not any(_is_usable_address(address) for address in addresses):
        return NO_ADDRESS_MESSAGE

    cache.set(cache_key, 1, timeout=ADDRESS_CHECK_TTL)
    return ""


def ship_block_reason(user):
    """Why this user may not create projects or ship, or "" if they may.

    Eligibility comes first: somebody HCA has turned down should hear that, not
    be sent off to add an address they can't use.
    """
    return ysws_block_reason(user) or address_block_reason(user)

def internal_comments_for_project(project):
    """Reviewer-only comments on every ship of a project, newest first."""
    return InternalComment.objects.filter(ship__project=project)

def build_review_history(ship):
    """Everything reviewers did to any ship of the project, oldest first.

    Earlier ships are part of the story: a reviewer deciding on this ship
    needs to see why the previous ones were returned or rejected.

    /root pages only: it carries internal notes the owner must never see.

    The people are looked up once at the end rather than joined to each query.
    It is less work, and Sentry redacts any SQL naming auth_user, so five
    joined queries in a row look like one query repeated: an N+1.
    """
    project = ship.project
    events = []
    for t1 in T1.objects.filter(ship__project=project):
        events.append({
            "type": "t1",
            "label": "T1 Review",
            "review": t1,
            # Older reviews have no link stored; the button looks the post up
            # when it is clicked, so the page never waits on Slack.
            "find_in_slack": not t1.checkpoint_permalink and bool(settings.REVIEW_CHECKPOINT_ID),
            "actor_id": t1.reviewer_id,
            "other_ship": t1.ship_id != ship.id,
            "ship_id": t1.ship_id,
            "at": t1.reviewed_at,
        })
    for t2 in T2.objects.filter(ship__project=project):
        events.append({
            "type": "t2",
            "label": "T2 Review",
            "review": t2,
            "find_in_slack": not t2.checkpoint_permalink and bool(settings.REVIEW_CHECKPOINT_ID),
            "actor_id": t2.reviewer_id,
            "other_ship": t2.ship_id != ship.id,
            "ship_id": t2.ship_id,
            "at": t2.reviewed_at,
        })
    # T3 sends ships back to T1 and T2, and its notes are the only word on
    # why: a reviewer picking a returned ship up again needs to read them.
    for t3 in T3.objects.filter(ship__project=project):
        events.append({
            "type": "t3",
            "label": "T3 Review",
            "review": t3,
            "actor_id": t3.reviewer_id,
            "other_ship": t3.ship_id != ship.id,
            "ship_id": t3.ship_id,
            "at": t3.reviewed_at,
        })
    # The notes a timelapse reviewer leaves on sign-off are written to every
    # lapse the pass covered, so one pass is one event here, not one per lapse.
    # A pass with no notes has nothing to tell the reviewers after it.
    passes = []
    for review in (
        TimelapseReview.objects.filter(journal__project=project)
        .exclude(internal_notes="")
        .select_related("journal")
        .order_by("reviewed_at")
    ):
        last = passes[-1] if passes else None
        if (
            last
            and last["reviewer_id"] == review.reviewer_id
            and last["notes"] == review.internal_notes
            and (review.reviewed_at - last["at"]).total_seconds() < 60
        ):
            last["ship_ids"].add(review.journal.ship_id)
            continue
        passes.append({
            "reviewer_id": review.reviewer_id,
            "notes": review.internal_notes,
            "at": review.reviewed_at,
            "ship_ids": {review.journal.ship_id},
        })
    for lookout in passes:
        on_this_ship = ship.id in lookout["ship_ids"]
        events.append({
            "type": "timelapse",
            "label": "Timelapse Review",
            "notes": lookout["notes"],
            "actor_id": lookout["reviewer_id"],
            "other_ship": not on_this_ship,
            "ship_id": ship.id if on_this_ship else next(
                (ship_id for ship_id in lookout["ship_ids"] if ship_id), None
            ),
            "at": lookout["at"],
        })
    for comment in internal_comments_for_project(project):
        events.append({
            "type": "comment",
            "label": "Internal comment",
            "comment": comment,
            "actor_id": comment.author_id,
            "other_ship": comment.ship_id != ship.id,
            "ship_id": comment.ship_id,
            "at": comment.created_at,
        })
    people = get_user_model().objects.select_related("hackclub_profile").in_bulk(
        {event["actor_id"] for event in events}
    )
    for event in events:
        event["actor"] = display_name(people.get(event["actor_id"]))
    events.sort(key=lambda e: e["at"])
    return events

def build_journal_timeline(journals, ships):
    events = []
    for journal in journals:
        events.append({
            "type": "journal",
            "journal": journal,
            "sort_key": journal.created_at,
        })
    journals = list(journals)
    # A review page hands over every journal of the project, annotated, so
    # each ship's total is a sum over the ones it owns rather than two
    # queries a ship. Anything else is asked of the database as before.
    by_ship = None
    if journals and all(hasattr(journal, "review_tracked_seconds") for journal in journals):
        by_ship = {}
        for journal in journals:
            by_ship.setdefault(journal.ship_id, []).append(journal)
    for ship in ships:
        if by_ship is None:
            total_time = approved_minutes_for_journals(ship.journals.all())
        else:
            total_time = approved_minutes_of_annotated(by_ship.get(ship.id, []))
        events.append({
            "type": "ship",
            "ship": ship,
            "time_spent": total_time,
            "time_display": format_minutes(total_time),
            "feedback": getattr(ship, "latest_feedback", ""),
            "sort_key": ship.created_at,
        })
    events.sort(key=lambda e: e["sort_key"], reverse=True)
    return events

def get_client_ip(request):
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.META.get("REMOTE_ADDR", "")

RATE_LIMIT_MESSAGE = "You're doing that too fast. Please wait a moment and try again."


def _rate_limit_key(request, scope):
    if request.user.is_authenticated:
        actor = f"user:{request.user.id}"
    else:
        actor = f"ip:{get_client_ip(request)}"
    return f"ratelimit:{scope}:{actor}"


def safe_redirect_back(request):
    referer = request.META.get("HTTP_REFERER", "")
    if referer and url_has_allowed_host_and_scheme(
        referer,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return redirect(referer)
    return redirect("/")


def wants_json(request):
    """True when the page's own script is asking (atlantis.js sends the
    header on every fetch and upload) rather than the browser navigating."""
    return request.headers.get("X-Requested-With") == "XMLHttpRequest"


def fetch_aware(view):
    """Let a form view answer atlantis.js in JSON without changing its body.

    These views all speak the same way: queue a message, then redirect. A
    browser navigating gets exactly that, as before. A form sent by script —
    an upload with a progress bar, a toggle that shouldn't reload the page —
    gets the same answer as JSON instead:

      - something went wrong (an error was queued): {"ok": false, "messages":
        [...]}. The page stays put with the reader's input still in it, and
        the messages are spent here so they don't turn up again on whatever
        page loads next.
      - otherwise: {"ok": true, "redirect": url}. The script goes there, and
        the messages are left queued for that page to show, as they would
        have been.

    Anything that isn't a redirect (a 404, a JsonResponse the view built
    itself) goes back untouched. Put it outermost, above login_required and
    rate_limit, so their redirects are translated too.
    """
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        response = view(request, *args, **kwargs)
        if not wants_json(request) or not isinstance(response, HttpResponseRedirect):
            return response

        storage = messages.get_messages(request)
        queued = list(storage)
        failed = any(message.level >= messages.ERROR for message in queued)
        if failed:
            return JsonResponse(
                {
                    "ok": False,
                    "messages": [
                        {"level": message.level_tag, "text": str(message)}
                        for message in queued
                    ],
                },
                status=400,
            )
        # Reading them marked them shown; they haven't been yet.
        storage.used = False
        return JsonResponse({"ok": True, "redirect": response.url})
    return wrapped


def bad_request(request, exception):
    """The site's 400 page (handler400 in atlantis/urls.py).

    A post with more files than DATA_UPLOAD_MAX_NUMBER_FILES is refused while
    Django reads the form, before any view runs, so the view's own limit and
    message never come into it. Say it the way fetch_aware views do instead
    of a bare 400: in JSON to the page's script, and as a message on the
    page the form was on to a browser. Every other bad request gets Django's
    page as before.
    """
    if not isinstance(exception, TooManyFilesSent):
        return defaults.bad_request(request, exception)
    text = "That's too many files to upload at once. Upload them in smaller batches."
    if wants_json(request):
        return JsonResponse({"ok": False, "messages": [{"level": "error", "text": text}]}, status=400)
    messages.error(request, text)
    return safe_redirect_back(request)


def rate_limit(scope, seconds, methods=("POST",), json=False):
    def decorator(view):
        @wraps(view)
        def wrapped(request, *args, **kwargs):
            if request.method in methods:
                key = _rate_limit_key(request, scope)

                if not cache.add(key, 1, timeout=seconds):
                    if json or wants_json(request):
                        return JsonResponse(
                            {
                                "ok": False,
                                "error": "rate_limited",
                                "messages": [{"level": "error", "text": RATE_LIMIT_MESSAGE}],
                            },
                            status=429,
                        )
                    messages.error(request, RATE_LIMIT_MESSAGE)
                    return safe_redirect_back(request)
            return view(request, *args, **kwargs)
        return wrapped
    return decorator


def record_audit(request, action, target="", metadata=None):
    record_audits(request, action, [(target, metadata)])


def record_audits(request, action, entries):
    """record_audit for an action that did the same thing to several targets:
    one row per (target, metadata) pair, written in one query."""
    form_data = {
        key: request.POST.getlist(key) if len(request.POST.getlist(key)) > 1 else value
        for key, value in request.POST.items()
        if key != "csrfmiddlewaretoken"
    }
    if request.FILES:
        form_data["_uploaded_files"] = {
            field: [f.name for f in request.FILES.getlist(field)]
            for field in request.FILES
        }

    # Done as somebody by an organizer impersonating them (impersonation.py):
    # the entry is the user's, like what it records, but says who it really was.
    impersonator = getattr(request, "impersonator", None)
    stamp = {"impersonated_by": impersonator.id} if impersonator else {}

    try:
        AuditLog.objects.bulk_create([
            AuditLog(
                actor=request.user if request.user.is_authenticated else None,
                action=action,
                target=str(target)[:255],
                path=request.path,
                method=request.method,
                ip_address=get_client_ip(request),
                form_data=form_data,
                metadata={**(metadata or {}), **stamp},
            )
            for target, metadata in entries
        ])
    except Exception as e:
        messages.error(request, f"Failed to log audit: {e}")

def _is_public_ip(ip):
    return not (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
    )

def _validated_public_ip(hostname):
    if not hostname:
        return None
    try:
        addr_info = socket.getaddrinfo(hostname, None)
    except socket.gaierror:
        return None
    chosen = None
    for *_, sockaddr in addr_info:
        try:
            ip = ipaddress.ip_address(sockaddr[0])
        except ValueError:
            return None
        if getattr(ip, "ipv4_mapped", None):
            ip = ip.ipv4_mapped
        if not _is_public_ip(ip):
            return None
        if chosen is None:
            chosen = str(ip)
    return chosen

def _host_resolves_to_public(hostname):
    return _validated_public_ip(hostname) is not None

def _authority(host, port):
    bracketed = f"[{host}]" if ":" in host else host
    return f"{bracketed}:{port}" if port else bracketed

class _PinnedIPAdapter(HTTPAdapter):
    def __init__(self, dest_ip, **kwargs):
        self._dest_ip = dest_ip
        super().__init__(**kwargs)

    def send(self, request, **kwargs):
        parsed = urlparse(request.url)
        hostname = parsed.hostname
        request.headers["Host"] = _authority(hostname, parsed.port)
        request.url = urlunparse(
            parsed._replace(netloc=_authority(self._dest_ip, parsed.port))
        )
        pool_kw = self.poolmanager.connection_pool_kw
        if parsed.scheme == "https":
            pool_kw["server_hostname"] = hostname
            pool_kw["assert_hostname"] = hostname
        else:
            pool_kw.pop("server_hostname", None)
            pool_kw.pop("assert_hostname", None)
        return super().send(request, **kwargs)

def _pinned_head(url, dest_ip, timeout=5):
    parsed = urlparse(url)
    session = requests.Session()
    session.mount(f"{parsed.scheme}://{parsed.netloc}", _PinnedIPAdapter(dest_ip))
    try:
        return session.head(url, allow_redirects=False, timeout=timeout)
    finally:
        session.close()

def _safe_head(url, max_redirects=5):
    """HEAD a caller-supplied URL without letting it reach anything internal.

    Guarded per hop, because a redirect is as attacker-controlled as the
    original URL: reject non-http(s) schemes and off-default ports, refuse the
    host unless every address it resolves to is public, then pin _pinned_head
    to the address we vetted so it cannot be re-resolved (DNS rebinding).
    """
    for _ in range(max_redirects + 1):
        if not url or len(url) > MAX_URL_LENGTH:
            return None
        try:
            result = urlparse(url)
        except ValueError:
            return None
        if result.scheme not in ('http', 'https') or not result.netloc:
            return None
        # No legitimate image or model URL is served off-port, and allowing one
        # turns this into a port prober for any public host.
        try:
            port = result.port
        except ValueError:
            return None
        if port not in (None, ALLOWED_URL_PORTS[result.scheme]):
            return None
        dest_ip = _validated_public_ip(result.hostname)
        if dest_ip is None:
            return None
        response = _pinned_head(url, dest_ip)
        if response.is_redirect or response.is_permanent_redirect:
            location = response.headers.get('Location')
            if not location:
                return response
            url = urljoin(url, location)
            continue
        return response
    return None

def is_valid_image_url(url):
    try:
        response = _safe_head(url)
        if response is None:
            return False
        content_type = response.headers.get('Content-Type', '')
        return content_type.startswith('image/')
    except Exception:
        return False

def is_valid_stl_url(url):
    try:
        response = _safe_head(url)
        if response is None:
            return False
        content_type = response.headers.get('Content-Type', '')
        stl_content_types = ('model/stl', 'model/x.stl-ascii', 'model/x.stl-binary', 'application/sla')
        if any(content_type.startswith(ct) for ct in stl_content_types):
            return True
        if content_type.startswith('application/octet-stream') or not content_type:
            return urlparse(url).path.lower().endswith('.stl')
        return False
    except Exception:
        return False

# How long a Printables answer is reused. Nothing read off it (the makes count,
# the license, the file list) is needed to the minute, and without this every
# load of a project page or a review waited on a round trip to Printables.
MODEL_INFO_TTL = 15 * 60
# How long a failed lookup is remembered, so a Printables outage costs one
# timeout a minute per model rather than one on every page view.
MODEL_INFO_FAILURE_TTL = 60
_MODEL_INFO_FAILED = "failed"


class PrintablesModelMissing(ValueError):
    """Printables answered, and has no model under that ID."""


def get_model_info(model_id: str, fresh: bool = False) -> dict:
    """The Printables model behind model_id, cached; raises when it can't be had.

    fresh skips the cached copy and asks Printables again, for a decision
    that has to see a file added a minute ago. The answer is cached either way.
    """
    cache_key = f"printables-model:{model_id}"
    cached = None if fresh else cache.get(cache_key)
    if cached == _MODEL_INFO_FAILED:
        raise ValueError(f"Printables lookup for {model_id} failed recently")
    if cached is not None:
        return cached

    try:
        info = _fetch_model_info(model_id)
    except Exception:
        cache.set(cache_key, _MODEL_INFO_FAILED, MODEL_INFO_FAILURE_TTL)
        raise
    cache.set(cache_key, info, MODEL_INFO_TTL)
    record_printables_listing(model_id, info)
    return info


def record_printables_listing(model_id: str, model) -> None:
    """Store the uploadable files a lookup of model_id found, for the
    organizers' figures. model None means Printables has no such model.
    A partial answer is never stored, and a failure to store is logged
    rather than breaking the page that looked it up."""
    if model is not None and not printables_listing_complete(model):
        return
    files = [] if model is None else [[file["id"], file["etag"]] for file in printables_required_files(model)]
    try:
        PrintablesListing.objects.update_or_create(
            model_id=str(model_id), defaults={"files": files, "fetched_at": timezone.now()},
        )
        forget_printables_complete()
    except Exception:
        logger.warning("Couldn't store the Printables listing for %s", model_id, exc_info=True)


def _fetch_model_info(model_id: str) -> dict:
    PRINTABLES_GRAPHQL_URL = os.environ['PRINTABLES_GRAPHQL_URL']
    QUERY = """
    query GetModelInfo($id: ID!) {
    print(id: $id) {
        id
        name
        slug
        makesCount
        modified
        license {
        id
        name
        disallowRemixing
        content
        }
        stls { id name folder modified fileSize etag }
        gcodes { id name folder modified fileSize etag }
        slas { id name folder modified fileSize etag }
        otherFiles { id name folder modified fileSize etag }
    }
    }
    """

    payload = {
        "operationName": "GetModelInfo",
        "variables": {"id": model_id},
        "query": QUERY,
    }

    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Origin": "https://www.printables.com",
        "Referer": "https://www.printables.com/",
        "User-Agent": "Mozilla/5.0 (compatible; Atlantis/1.0)",
    }
    response = requests.post(PRINTABLES_GRAPHQL_URL, json=payload, headers=headers, timeout=5)
    response.raise_for_status()

    data = response.json()

    if "errors" in data:
        raise ValueError(f"GraphQL API errors: {data['errors']}")

    # An ID Printables has no model for comes back as a null print, not an error.
    model = data["data"]["print"]
    if not model:
        raise PrintablesModelMissing(f"Printables has no model {model_id}")
    return model

# Printables sorts a model's files into these four lists by kind, and a file in
# a folder sits in the same list as the rest, with its folder's name set.
PRINTABLES_FILE_LISTS = ("stls", "gcodes", "slas", "otherFiles")
# The token in a file's preview link (#preview.file.u0bgT) is its ID encoded
# with Sqids' default alphabet, the way the Printables site builds it.
_printables_file_ids = Sqids()


def printables_files(model: dict) -> list:
    """Every file on a Printables model, folder contents included, top level first.

    Each is a dict of name, folder ("" at the top level), type (the extension,
    such as STEP or STL) and url, which opens that file's preview on Printables.
    """
    found = [file for kind in PRINTABLES_FILE_LISTS for file in model.get(kind) or []]
    if not found:
        return []
    listing = f"https://www.printables.com/model/{model['id']}-{model.get('slug') or 'model'}/files"
    files = []
    for file in found:
        name = file["name"]
        files.append({
            "name": name,
            "folder": file.get("folder") or "",
            "type": name.rsplit(".", 1)[1].upper() if "." in name else "",
            "url": f"{listing}#preview.file.{_printables_file_ids.encode([int(file['id'])])}",
        })
    files.sort(key=lambda file: (file["folder"].lower(), file["name"].lower()))
    return files


# The extensions a STEP export is saved under.
STEP_FILE_TYPES = ("STEP", "STP")


def printables_has_step(model: dict) -> bool:
    """Whether any file on a Printables model, in a folder or not, is a STEP file."""
    return bool(printables_files_of_type(model, STEP_FILE_TYPES))


# The Printables files an owner can upload a copy of: the CAD export and what
# can be printed straight from it.
UPLOADABLE_FILE_TYPES = (*STEP_FILE_TYPES, "STL", "3MF")


def printables_files_of_type(model: dict, types) -> list:
    """The files on a Printables model whose extension is one of types,
    folder contents included, as Printables lists them (id, name, folder,
    fileSize, etag). Printables puts STEP, STL and 3MF files in stls, but
    any list is read."""
    return [
        file for kind in PRINTABLES_FILE_LISTS for file in model.get(kind) or []
        if "." in file["name"] and file["name"].rsplit(".", 1)[1].upper() in types
    ]


# Printables stores files in S3 uploaded in parts of this size, and gives each
# file's S3 ETag. The size isn't published: it is the only one that gives the
# part count of every ETag sampled from Printables against its file size.
PRINTABLES_ETAG_PART_SIZE = 8 * 1024 * 1024


def multipart_etag(file) -> str:
    """The S3 multipart ETag of an uploaded file, the way Printables reports it:
    the MD5 of the MD5 digests of each part, then "-" and the part count, which
    is "-1" for a file that fits in one part."""
    digests = []
    file.seek(0)
    while part := file.read(PRINTABLES_ETAG_PART_SIZE):
        digests.append(hashlib.md5(part).digest())
    file.seek(0)
    return f"{hashlib.md5(b''.join(digests)).hexdigest()}-{len(digests)}"


def printables_listing_complete(model: dict) -> bool:
    """Whether a Printables answer lists every file list in full, so that a
    file missing from it really is gone. Nothing is deleted on less."""
    return all(isinstance(model.get(kind), list) for kind in PRINTABLES_FILE_LISTS) and all(
        file.get("id") and file.get("name")
        for kind in PRINTABLES_FILE_LISTS for file in model[kind]
    )


def printables_required_files(model: dict) -> list:
    """The files on a Printables model an owner has to have uploaded: the
    STEP, STL and 3MF files, each with the ETag an upload is matched by."""
    return [file for file in printables_files_of_type(model, UPLOADABLE_FILE_TYPES) if file.get("etag")]


def prune_expired_uploads(project, model: dict) -> list:
    """Delete the project's uploads that are no longer a file on its
    Printables page as it is now: the file was changed (a new ETag) or
    removed. Only on a complete listing; returns the names deleted.

    model has to come from a lookup that succeeded, so a failed or rate
    limited one never gets here.
    """
    if not printables_listing_complete(model):
        return []
    current = {(file["id"], file["etag"]) for file in printables_required_files(model)}
    expired = [
        upload for upload in project.printables_uploads.all()
        if (upload.printables_file_id, upload.etag) not in current
    ]
    if not expired:
        return []
    PrintablesUpload.objects.filter(pk__in=[upload.pk for upload in expired]).delete()
    forget_printables_complete()
    for upload in expired:
        try:
            default_storage.delete(upload.storage_key)
        except Exception:
            logger.warning("Couldn't delete expired upload %s", upload.storage_key, exc_info=True)
    return [upload.name for upload in expired]


def printables_missing_uploads(project, model: dict) -> list:
    """The files on the project's Printables page whose current version
    hasn't been uploaded, as Printables lists them."""
    held = set(project.printables_uploads.values_list("printables_file_id", "etag"))
    return [file for file in printables_required_files(model) if (file["id"], file["etag"]) not in held]


# The review queues read printables_upload_progress on every build of a desk,
# and a page can build one several times, so the answer is kept this long.
# Uploads and new listings forget it at once.
PRINTABLES_COMPLETE_TTL = 30
PRINTABLES_COMPLETE_CACHE_KEY = "printables-upload-progress"


def printables_upload_progress() -> dict:
    """How far each project has got uploading the files on its stored
    Printables listing (PrintablesListing), in their current versions:
    "complete" holds the ids of the projects with every file uploaded, and
    "partial" those with at least one but not all. A copy of a file since
    changed on Printables doesn't count. A project with no stored listing,
    or a listing with nothing to upload, is in neither. Only a project with
    an upload can be, so only those are read."""
    cached = cache.get(PRINTABLES_COMPLETE_CACHE_KEY)
    if cached is not None:
        return {key: set(ids) for key, ids in cached.items()}
    held = {}
    for project_id, file_id, etag in PrintablesUpload.objects.values_list("project_id", "printables_file_id", "etag"):
        held.setdefault(project_id, set()).add((file_id, etag))
    model_of = {}
    for project_id, url in Project.objects.filter(id__in=held, deleted=False).values_list("id", "printablesUrl"):
        model_id = printables_model_id(url)
        if model_id:
            model_of[project_id] = model_id
    listed = dict(
        PrintablesListing.objects.filter(model_id__in=set(model_of.values())).values_list("model_id", "files")
    )
    progress = {"complete": set(), "partial": set()}
    for project_id, model_id in model_of.items():
        wanted = {tuple(pair) for pair in listed.get(model_id) or []}
        have = wanted & held[project_id]
        if wanted and have == wanted:
            progress["complete"].add(project_id)
        elif have:
            progress["partial"].add(project_id)
    cache.set(PRINTABLES_COMPLETE_CACHE_KEY, {key: sorted(ids) for key, ids in progress.items()}, PRINTABLES_COMPLETE_TTL)
    return progress


def forget_printables_complete():
    cache.delete(PRINTABLES_COMPLETE_CACHE_KEY)


def printables_files_updated(model: dict):
    """When the newest change to any file on a Printables model landed, or None.

    Printables can't say when a file was deleted, so this is the latest upload
    or edit among the files still listed.
    """
    stamps = [
        parse_datetime(file["modified"])
        for kind in PRINTABLES_FILE_LISTS for file in model.get(kind) or []
        if file.get("modified")
    ]
    return max(stamps, default=None)


def printables_file_tree(files: list) -> dict:
    """printables_files arranged as folders of files, for a collapsible tree.

    A node is {"folders", "files", "count"}; a folder adds its "name", and
    "count" is every file under it. A "/" in a folder name nests it.
    """
    root = {"folders": {}, "files": [], "count": 0}
    for file in files:
        node = root
        node["count"] += 1
        for part in filter(None, (part.strip() for part in file["folder"].split("/"))):
            node = node["folders"].setdefault(part, {"name": part, "folders": {}, "files": [], "count": 0})
            node["count"] += 1
        node["files"].append(file)

    def settle(node):
        node["folders"] = [settle(child) for _, child in sorted(node["folders"].items(), key=lambda item: item[0].lower())]
        return node

    return settle(root)


# Printables has no fields for what a license allows; its summary is only in
# the license's HTML, one line per term: a ✔, ✖ or ℹ (in a coloured span, or
# bare between &nbsp;s for ℹ), then "|" and the term.
_LICENSE_TERM = re.compile(r"([✔✖ℹ])(?:\s|&nbsp;?|</span>)*\|([^\n]*)")
_LICENSE_MARKS = {"✔": "yes", "✖": "no", "ℹ": "info"}


def printables_license_terms(content: str) -> list:
    """The ✔/✖/ℹ summary of a Printables license, as dicts of mark and text.

    mark is "yes", "no" or "info" (a note such as "Share under the same license").
    """
    terms = []
    for match in _LICENSE_TERM.finditer(content or ""):
        text = " ".join(html.unescape(re.sub(r"<[^>]+>", "", match.group(2))).split())
        if text:
            terms.append({"mark": _LICENSE_MARKS[match.group(1)], "text": text})
    return terms


# The longest a rate-limited post waits before trying again, whatever Slack's
# Retry-After asks for, so one answer can't park a thread for an hour.
SLACK_RETRY_AFTER_MAX = 60


def send_slack_message(content, channel, rate_limit_retries=0):
    """Post to a channel or DM. Returns the post's ts, or "" if Slack refused it.

    The ts is truthy, so callers that only want to know it went out can treat
    the result as a bool; slack_permalink turns it into a link to the post.

    A rate-limited post is refused like any other unless rate_limit_retries
    is set: then it waits as long as Slack's Retry-After says and tries again,
    up to that many times. Only for callers already off the request, since
    the wait blocks the thread.
    """
    if settings.DEBUG:
        content = f"[DEBUG/LOCAL DEV] {content}"
    for attempt in range(rate_limit_retries + 1):
        try:
            response = slack_client.chat_postMessage(
                channel=channel,
                text=content
            )
            return response["ts"]
        except SlackApiError as exc:
            limited = getattr(exc.response, "status_code", None) == 429
            if not limited or attempt == rate_limit_retries:
                if limited:
                    logger.warning("Slack kept rate limiting a post to %s; gave up", channel)
                return ""
            time.sleep(min(_retry_after(exc.response), SLACK_RETRY_AFTER_MAX))
    return ""


def _retry_after(response):
    """Seconds Slack asked a rate-limited caller to wait, or 1 if it didn't say."""
    for name, value in (getattr(response, "headers", None) or {}).items():
        if name.lower() == "retry-after":
            value = value[0] if isinstance(value, (list, tuple)) else value
            try:
                return max(int(value), 1)
            except (TypeError, ValueError):
                break
    return 1

def slack_permalink(channel, ts):
    """The https link to one Slack message, or "" if Slack won't give one."""
    try:
        return slack_client.chat_getPermalink(channel=channel, message_ts=ts)["permalink"]
    except SlackApiError:
        return ""

def find_slack_message(channel, around, window, matches):
    """The ts of the message in channel posted closest to `around`, at most
    `window` either side of it, whose text passes matches(text).

    "" when there is none, or Slack won't let the bot read the channel.
    """
    try:
        response = slack_client.conversations_history(
            channel=channel,
            oldest=f"{(around - window).timestamp():.6f}",
            latest=f"{(around + window).timestamp():.6f}",
            inclusive=True,
            limit=200,
        )
    except SlackApiError:
        return ""
    found = [message["ts"] for message in response["messages"] if matches(message.get("text", ""))]
    return min(found, key=lambda ts: abs(float(ts) - around.timestamp()), default="")

def send_slack_dm(content, user, rate_limit_retries=0):
    # A DM is the same API call as a channel post, addressed to a Slack ID.
    return send_slack_message(content, user, rate_limit_retries=rate_limit_retries)

# Most users conversations.invite takes in one call.
SLACK_INVITE_BATCH = 1000

def invite_to_channel(channel, slack_ids):
    """Invite these Slack users to one channel; returns how many joined.

    force=True so one deactivated account or bad id doesn't sink the rest of
    its batch. Anybody already in the channel is reported back as an error,
    which is expected on a re-run and not worth a line in the log.
    """
    ids = list(dict.fromkeys(slack_id for slack_id in slack_ids if slack_id))
    if not channel or not ids:
        return 0

    invited = 0
    for start in range(0, len(ids), SLACK_INVITE_BATCH):
        batch = ids[start:start + SLACK_INVITE_BATCH]
        try:
            response = slack_client.conversations_invite(channel=channel, users=batch, force=True)
        except SlackApiError as exc:
            # Nobody in the batch joined. A single-user batch names its reason
            # in `error`; a larger one lists them per user in `errors`.
            _log_invite_errors(channel, exc.response.get("errors") or [
                {"user": ",".join(batch), "error": exc.response.get("error")}
            ])
            continue
        errors = response.get("errors") or []
        _log_invite_errors(channel, errors)
        invited += len(batch) - len(errors)
    return invited

def _log_invite_errors(channel, errors):
    for error in errors:
        if error.get("error") != "already_in_channel":
            logger.warning("Invite to %s skipped %s: %s", channel, error.get("user"), error.get("error"))

def invite_to_autojoin_channels(slack_ids):
    """Invite these Slack users to every channel new signups auto-join.

    Every channel gets the full list independently, so one channel rejecting a
    batch (wrong permissions, a bad id) doesn't stop the others.
    """
    slack_ids = list(slack_ids)
    return sum(
        invite_to_channel(channel, slack_ids)
        for channel in settings.SLACK_AUTOJOIN_CHANNEL_IDS
    )

def invite_to_autojoin_channels_in_background(slack_ids, label):
    """invite_to_autojoin_channels off the request thread; the outcome goes to the log."""
    slack_ids = list(slack_ids)

    def run():
        try:
            invited = invite_to_autojoin_channels(slack_ids)
        except Exception:
            logger.exception("Autojoin invite %s crashed", label)
        else:
            logger.info("Autojoin invite %s added %s membership(s)", label, invited)

    _start_thread(run)

def _start_thread(target):
    threading.Thread(target=target, daemon=True).start()

# Threads per gunicorn worker for work a request sets off but doesn't wait on,
# which today is Slack: a DM or a checkpoint post is up to five seconds of
# someone else's API that the person who clicked has no reason to sit through.
# A pool rather than a thread per job, so a burst of them queues instead of
# piling up threads, and so whatever is still queued when gunicorn recycles
# a worker gets sent before the process exits instead of being dropped.
BACKGROUND_WORKERS = 4
_background = ThreadPoolExecutor(max_workers=BACKGROUND_WORKERS, thread_name_prefix="atlantis-bg")


def run_in_background(fn, *args, **kwargs):
    """Call fn(*args, **kwargs) on the background pool and return at once.

    Fire and forget: nothing comes back, and an exception is logged rather
    than raised. Build anything that needs the database *before* calling
    this — pass the finished strings and ids in — so the job is only the
    network call and never sees a half-committed request.

    With settings.RUN_BACKGROUND_INLINE (the test runner sets it) the call
    runs right here instead, so a test can assert on what it did.
    """
    if getattr(settings, "RUN_BACKGROUND_INLINE", False):
        _run_logged(fn, args, kwargs, close_connections=False)
    else:
        _background.submit(_run_logged, fn, args, kwargs)


def _run_logged(fn, args, kwargs, close_connections=True):
    try:
        fn(*args, **kwargs)
    except Exception:
        logger.exception("Background job %s failed", getattr(fn, "__name__", fn))
    finally:
        # A pool thread lives as long as the worker, so a job that did touch
        # the database mustn't leave a connection held open behind it.
        if close_connections:
            connections.close_all()

def slack_mention(user):
    profile = getattr(user, "hackclub_profile", None)
    slack_id = profile.slack_id if profile else ""
    return f"<@{slack_id}>" if slack_id else display_name(user)

def notify_followers(request, project, message):
    """DM everyone following this project. Returns before any DM is sent.

    The followers are read here, on the request's thread; only the Slack calls,
    one per follower, go to the background, so shipping a popular project
    doesn't hold the page for a round trip to Slack per follower.
    """
    url = request.build_absolute_uri(reverse("project_detail", args=[project.id]))
    content = f"{message} {url}"
    slack_ids = [
        follower.hackclub_profile.slack_id
        for follower in project.followers.exclude(id=project.owner_id).select_related("hackclub_profile")
        if getattr(follower, "hackclub_profile", None) and follower.hackclub_profile.slack_id
    ]
    if not slack_ids:
        return

    def send_all():
        for slack_id in slack_ids:
            send_slack_dm(content, slack_id)

    run_in_background(send_all)
    
def is_valid_editor_model_url(value):
    # An archive names no editor, so detect_editor can't vouch for it — but a
    # .zip upload is still a source file we accept.
    return detect_editor(value) is not None or is_editor_model_file(value)

# What Postgres will take in an `integer` column. Anything past it comes back
# as NumericValueOutOfRange from the driver — a 500 on a form the user could
# have been told about — so views that build a number out of POST data check
# the range themselves first.
INT_FIELD_MAX = 2**31 - 1
INT_FIELD_MIN = -(2**31)


def field_max_length(model, field_name):
    """How long a posted value may be before its column refuses it.

    Read off the model rather than written down in each view. Postgres answers
    an over-long CharField with a DataError, which surfaces as a 500 rather
    than the sentence the user should have got, and a hardcoded number goes
    stale the first time a migration widens the column.
    """
    return model._meta.get_field(field_name).max_length


def too_long(value, model, field_name):
    """True when `value` wouldn't fit `model.field_name`."""
    limit = field_max_length(model, field_name)
    return limit is not None and len(value or "") > limit


def fit(value, model, field_name):
    """`value` trimmed to what `model.field_name` will hold.

    For values we don't control and can't bounce a form over — what an upstream
    identity provider calls someone, say. Losing the tail of a display name is
    a worse name; failing the write is a 500.
    """
    limit = field_max_length(model, field_name)
    value = value or ""
    return value[:limit] if limit is not None else value


def validate_file_size(file, max_mb):
    return file.size <= max_mb * 1024 * 1024

def sniff_image_extension(file):
    try:
        file.seek(0)
        image = Image.open(file)
        image_format = image.format
        image.verify()
    except Exception:
        return None
    finally:
        file.seek(0)
    return ALLOWED_IMAGE_FORMATS.get(image_format)

def random_storage_key(prefix, extension):
    return f"{prefix}/{uuid.uuid4().hex}{extension}"

def display_name(user):
    if user is None:
        return "deleted user"
    profile = getattr(user, "hackclub_profile", None)
    if profile and profile.slack_username:
        return profile.slack_username
    return user.username


def add_bars(rows, value_key="value"):
    top = max((r[value_key] for r in rows), default=0) or 1
    for r in rows:
        r["bar"] = round(r[value_key] / top * 100, 1)
    return rows


def reviewer_leaderboard(relation, limit=10, since=None, hours=False):
    """The top reviewers on one desk, as bar-chart rows.

    By default each reviewer scores the reviews they've written. `hours=True`
    scores the timelapse desk by footage instead: the tracked time on every
    lapse they signed off, before anything they cut, since that is what they
    sat through. `since` counts only reviews written from then on.
    """
    User = get_user_model()
    when = Q(**{f"{relation}__reviewed_at__gte": since}) if since else Q()
    if hours:
        score = Sum(f"{relation}__journal__timelapses__tracked_seconds", filter=when)
    else:
        score = Count(relation, filter=when)
    rows = (
        User.objects.annotate(n=score)
        .filter(n__gt=0)
        .select_related("hackclub_profile")
        .order_by("-n")[:limit]
    )
    if hours:
        return add_bars([
            {"label": display_name(u), "value": format_minutes(u.n // 60), "minutes": u.n // 60}
            for u in rows
        ], value_key="minutes")
    return add_bars([{"label": display_name(u), "value": u.n} for u in rows])


def reviewer_leaderboards(relation, hours=False):
    """All-time and this-week boards for one desk, for _rv_leaderboard.html."""
    from .. import weeks as weeks_mod
    week_start, _ = weeks_mod.current_week_bounds()
    return {
        "all": reviewer_leaderboard(relation, hours=hours),
        "week": reviewer_leaderboard(relation, since=week_start, hours=hours),
        "unit": "Hours reviewed" if hours else "Reviews",
    }
