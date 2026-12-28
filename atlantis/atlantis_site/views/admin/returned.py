"""Approvals that a later tier returned (see returned.py): a reviewer's own, and
everybody's for a reviewer lead."""

from django.contrib import messages
from django.contrib.auth.models import User
from django.core.paginator import Paginator
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from ...models import Profile
from ...returned import APPROVED_AT, RETURNS, overturned_returns, return_counts, return_reasons
from ..helpers import add_bars, check_perms, display_name, staff_member_required
from .queue import QUEUES
from .review import ROLLBACK_PERMS, T1_VIEW_PERMS

RETURNED_PER_PAGE = 25
# Bars in each chart on the leads' page.
RETURNS_CHART_LIMIT = 10
# Fewer approvals than this and one return makes a rate that means nothing.
RETURN_RATE_MIN_APPROVALS = 5


def _rows(page, names=None):
    """The table's rows for one page of overturned_returns. `names` maps
    reviewer ids to names, on the page that says whose approval each was."""
    reviews = {
        tier: returns.select_related(
            "ship", "ship__project", "ship__project__owner",
            "ship__project__owner__hackclub_profile",
            "reviewer", "reviewer__hackclub_profile",
        ).in_bulk([review_id for row_tier, review_id, *_ in page if row_tier == tier])
        for tier, returns in RETURNS.items()
    }
    rows = []
    for tier, review_id, returned_at, approved_at, approver in page:
        review = reviews[tier].get(review_id)
        # Rolled back between the two queries.
        if review is None:
            continue
        rows.append({
            "ship": review.ship,
            "owner": display_name(review.ship.project.owner),
            "approved_tier": APPROVED_AT[tier],
            "approved_by": (names or {}).get(approver, ""),
            "approved_at": approved_at,
            "tier": tier,
            "returned_to": review.decision,
            "returned_by": display_name(review.reviewer),
            "returned_at": returned_at,
            "reasons": return_reasons(review, tier),
            # The desk they approved it from, which they can open, and whose
            # page has the ship's whole review history on it.
            "url": QUEUES[APPROVED_AT[tier].lower()].detail_url(review.ship_id),
        })
    return rows


@staff_member_required
@check_perms(T1_VIEW_PERMS)
def returned_approvals(request):
    page = Paginator(overturned_returns(request.user.id), RETURNED_PER_PAGE).get_page(request.GET.get("page"))
    profile = getattr(request.user, "hackclub_profile", None)
    return render(request, "root/returned_approvals.html", {
        "page": page,
        "rows": _rows(page),
        "dms_on": profile.return_dms if profile else True,
    })


def _return_charts(counts, names):
    """Who has had the most approvals returned, and the largest share of them.

    Both, because the count alone mostly says who reviews the most. Each bar's
    name narrows the table to that reviewer.
    """
    def bar(reviewer_id, **row):
        return {
            "label": names[reviewer_id],
            "url": f"{reverse('all_returns')}?reviewer={reviewer_id}#returns",
            **row,
        }

    most = sorted(counts.items(), key=lambda item: (-item[1]["returned"], names[item[0]].lower()))
    rated = [
        (reviewer_id, n, 100 * n["returned"] / n["approved"])
        for reviewer_id, n in counts.items() if n["approved"] >= RETURN_RATE_MIN_APPROVALS
    ]
    rated.sort(key=lambda item: (-item[2], names[item[0]].lower()))
    return {
        "most": add_bars([
            bar(reviewer_id, value=n["returned"], sub=f"({n['T1']} T1, {n['T2']} T2)")
            for reviewer_id, n in most[:RETURNS_CHART_LIMIT]
        ]),
        # Drawn against 100%, not against the longest bar.
        "rate": [
            bar(reviewer_id, value=f"{rate:.0f}%", bar=round(rate, 1), sub=f"({n['returned']} of {n['approved']})")
            for reviewer_id, n, rate in rated[:RETURNS_CHART_LIMIT]
        ],
    }


@staff_member_required
@check_perms(ROLLBACK_PERMS)
def all_returns(request):
    """Every returned approval, whose they were, and who has the most."""
    counts = return_counts()
    names = {
        user.id: display_name(user)
        for user in User.objects.filter(id__in=counts).select_related("hackclub_profile")
    }
    # Only somebody the picker offers; anything else shows everyone.
    reviewer = {str(user_id): user_id for user_id in counts}.get(request.GET.get("reviewer"))

    page = Paginator(overturned_returns(reviewer), RETURNED_PER_PAGE).get_page(request.GET.get("page"))
    return render(request, "root/all_returns.html", {
        "page": page,
        "rows": _rows(page, names),
        "charts": _return_charts(counts, names),
        "rate_min_label": f"{RETURN_RATE_MIN_APPROVALS}+ approvals",
        "reviewer": reviewer,
        "reviewer_options": sorted(
            ({"id": user_id, "name": name, "count": counts[user_id]["returned"]} for user_id, name in names.items()),
            key=lambda option: option["name"].lower(),
        ),
    })


@require_POST
@staff_member_required
@check_perms(T1_VIEW_PERMS)
def set_return_dms(request):
    """Turn the DM about a returned approval on or off, for yourself."""
    enabled = request.POST.get("enabled") == "1"
    Profile.objects.update_or_create(user=request.user, defaults={"return_dms": enabled})
    messages.success(
        request,
        "You'll get a DM when a project you approved is returned." if enabled
        else "You won't get DMs about returned projects any more. They're still listed here.",
    )
    return redirect("returned_approvals")
