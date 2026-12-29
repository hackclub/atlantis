"""What each reviewer decided, and what they wrote when they didn't approve.

The rates here are of a reviewer's own decisions. How their approvals fared at
the next tier is all_returns' question (returned.py). A rolled-back review is
deleted, so it never counts.
"""

import csv
from datetime import datetime, time, timedelta

from django.contrib.auth.models import User
from django.core.paginator import Paginator
from django.db.models import Case, CharField, Count, F, Value, When
from django.http import HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone

from ... import weeks
from ...models import T1, T2, T3
from ...returned import return_dms_on
from ..helpers import check_perms, display_name, record_audit, staff_member_required
from .misc import _parse_day
from .queue import QUEUES
from .review import ROLLBACK_PERMS

REASONS_PER_PAGE = 25

APPROVED, CHANGES, REJECTED, RETURNED = "approved", "changes", "rejected", "returned"

OUTCOME_LABELS = {
    APPROVED: "Approved",
    CHANGES: "Changes requested",
    REJECTED: "Rejected",
    RETURNED: "Returned",
}

# The outcomes each tier can reach, in the order its table lists them. Only T1
# can reject a ship outright, and T3 can't ask for changes.
TIER_OUTCOMES = {
    "T1": (APPROVED, CHANGES, REJECTED),
    "T2": (APPROVED, CHANGES, RETURNED),
    "T3": (APPROVED, RETURNED),
}


def _outcome(*whens, default):
    return Case(*whens, default=Value(default), output_field=CharField())


# Each tier's reviews with an `outcome`, and `notes`: what was written for the
# team rather than the shipper.
REVIEWS = {
    "T1": T1.objects.annotate(
        outcome=_outcome(
            When(approved=True, then=Value(APPROVED)),
            When(changes_requested=True, then=Value(CHANGES)),
            default=REJECTED,
        ),
        notes=F("internal_notes"),
    ),
    "T2": T2.objects.annotate(
        outcome=_outcome(
            When(decision=T2.Decision.APPROVE, then=Value(APPROVED)),
            When(decision=T2.Decision.CHANGES, then=Value(CHANGES)),
            default=RETURNED,
        ),
        notes=F("justification"),
    ),
    "T3": T3.objects.annotate(
        outcome=_outcome(When(decision=T3.Decision.APPROVE, then=Value(APPROVED)), default=RETURNED),
        notes=F("internal_notes"),
    ),
}


def _date_range(request):
    """(filter, error) for ?start= and ?end=: YYYY-MM-DD days in the program's
    timezone, both counted in full. Either can be left blank for no limit."""
    days = {}
    for name in ("start", "end"):
        raw = request.GET.get(name, "").strip()
        days[name] = _parse_day(raw) if raw else None
        if raw and days[name] is None:
            return {}, "Give dates as YYYY-MM-DD."
    start, end = days["start"], days["end"]
    if start and end and start > end:
        return {}, "The start date is after the end date."

    window = {}
    if start:
        window["reviewed_at__gte"] = datetime.combine(start, time.min, tzinfo=weeks.zone())
    if end:
        # The end day's last instant, so all of it counts.
        window["reviewed_at__lte"] = datetime.combine(end, time.max, tzinfo=weeks.zone())
    return window, None


def _chosen_outcome(request):
    """The ?outcome= the reasons are narrowed to, or "" for every one."""
    outcome = request.GET.get("outcome", "")
    return outcome if outcome in (CHANGES, REJECTED, RETURNED) else ""


def _counts(window):
    """{tier: {reviewer id: {outcome: n}}} for the reviews in `window`."""
    counts = {}
    for tier, reviews in REVIEWS.items():
        by_reviewer = counts[tier] = {}
        rows = reviews.filter(**window).order_by().values("reviewer_id", "outcome").annotate(n=Count("id"))
        for row in rows:
            by_reviewer.setdefault(row["reviewer_id"], {})[row["outcome"]] = row["n"]
    return counts


def _names(user_ids):
    return {
        user.id: display_name(user)
        for user in User.objects.filter(id__in=user_ids).select_related("hackclub_profile")
    }


def _table_row(name, outcomes, by_outcome, dms_on=None):
    total = sum(by_outcome.values())
    cells = []
    for outcome in outcomes:
        n = by_outcome.get(outcome, 0)
        cells.append({"n": n, "rate": f"{100 * n / total:.1f}%"})
    return {"name": name, "total": total, "cells": cells, "dms_on": dms_on}


def _tables(counts, names, dms_on):
    """One table per tier, whoever reviewed most first, and everyone's total.
    `dms_on` is who gets the Slack DM about a returned approval."""
    tables = []
    for tier, outcomes in TIER_OUTCOMES.items():
        rows = [
            _table_row(names[user_id], outcomes, n, dms_on=user_id in dms_on)
            for user_id, n in counts[tier].items()
        ]
        rows.sort(key=lambda row: (-row["total"], row["name"].lower()))
        everyone = {
            outcome: sum(n.get(outcome, 0) for n in counts[tier].values()) for outcome in outcomes
        }
        tables.append({
            "tier": tier,
            "headings": [OUTCOME_LABELS[outcome] for outcome in outcomes],
            "rows": rows,
            "everyone": _table_row("Everyone", outcomes, everyone) if len(rows) > 1 else None,
        })
    return tables


def _reasons(window, outcome=""):
    """Every review in `window` that didn't approve, newest first, as one query
    of dicts. `outcome` narrows it to one kind."""
    parts = []
    for tier, reviews in REVIEWS.items():
        reviews = reviews.filter(**window)
        reviews = reviews.filter(outcome=outcome) if outcome else reviews.exclude(outcome=APPROVED)
        parts.append(
            reviews.order_by()
            .annotate(tier=Value(tier, output_field=CharField()), project=F("ship__project__title"))
            .values("tier", "id", "reviewed_at", "outcome", "reviewer_id", "ship_id", "project", "feedback", "notes")
        )
    return parts[0].union(*parts[1:], all=True).order_by("-reviewed_at", "tier", "-id")


def _ship_url(row):
    return QUEUES[row["tier"].lower()].detail_url(row["ship_id"])


@staff_member_required
@check_perms(ROLLBACK_PERMS)
def review_decisions(request):
    """Approval and rejection rates by reviewer between two dates, and the
    reasons given for everything that wasn't approved."""
    window, error = _date_range(request)
    outcome = _chosen_outcome(request)
    context = {
        "start": request.GET.get("start", "").strip(),
        "end": request.GET.get("end", "").strip(),
        "outcome": outcome,
        "outcome_options": [(key, OUTCOME_LABELS[key]) for key in (REJECTED, CHANGES, RETURNED)],
        "error": error,
        "zone_name": weeks.zone().key,
    }
    if not error:
        today = timezone.localdate(timezone=weeks.zone())
        counts = _counts(window)
        reviewer_ids = {user_id for by_reviewer in counts.values() for user_id in by_reviewer}
        names = _names(reviewer_ids)
        page = Paginator(_reasons(window, outcome), REASONS_PER_PAGE).get_page(request.GET.get("page"))
        context.update({
            "tables": _tables(counts, names, return_dms_on(reviewer_ids)),
            "page": page,
            "reasons": [
                {
                    **row,
                    "url": _ship_url(row),
                    "label": OUTCOME_LABELS[row["outcome"]],
                    "reviewer": names.get(row["reviewer_id"], ""),
                }
                for row in page
            ],
            "presets": [
                {"label": f"Last {days} days", "start": (today - timedelta(days=days - 1)).isoformat()}
                for days in (7, 30)
            ],
        })
    # |date in the template then names the same days the range is cut in.
    with timezone.override(weeks.zone()):
        return render(request, "root/review_decisions.html", context)


def _csv_text(value):
    """Text somebody typed, kept from running as a formula in a spreadsheet."""
    return f"'{value}" if value.startswith(("=", "+", "-", "@", "\t", "\r")) else value


@staff_member_required
@check_perms(ROLLBACK_PERMS)
def rejection_reasons_csv(request):
    """The reasons review_decisions lists, all of them, under the same dates and
    outcome."""
    window, error = _date_range(request)
    if error:
        # The page says what's wrong with the dates.
        return redirect(f"{reverse('review_decisions')}?{request.GET.urlencode()}")

    outcome = _chosen_outcome(request)
    rows = list(_reasons(window, outcome))
    names = _names({row["reviewer_id"] for row in rows})

    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = 'attachment; filename="rejection_reasons.csv"'
    # Excel reads a CSV as UTF-8 only when it starts with this.
    response.write("\ufeff")
    writer = csv.writer(response)
    writer.writerow([
        "date", "tier", "outcome", "project", "ship_id", "reviewer", "feedback", "internal_notes", "url",
    ])
    for row in rows:
        writer.writerow([
            row["reviewed_at"].astimezone(weeks.zone()).date().isoformat(),
            row["tier"],
            OUTCOME_LABELS[row["outcome"]],
            _csv_text(row["project"]),
            row["ship_id"],
            _csv_text(names.get(row["reviewer_id"], "")),
            _csv_text(row["feedback"].strip()),
            _csv_text(row["notes"].strip()),
            request.build_absolute_uri(_ship_url(row)),
        ])

    record_audit(request, "export_rejection_reasons", metadata={
        "count": len(rows),
        "start": request.GET.get("start", ""),
        "end": request.GET.get("end", ""),
        "outcome": outcome,
    })
    return response
