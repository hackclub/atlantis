"""A reviewer's own approvals that a later tier returned (see returned.py)."""

from django.contrib import messages
from django.core.paginator import Paginator
from django.shortcuts import redirect, render
from django.views.decorators.http import require_POST

from ...models import Profile
from ...returned import APPROVED_AT, RETURNS, return_reasons, returns_of
from ..helpers import check_perms, display_name, staff_member_required
from .queue import QUEUES
from .review import T1_VIEW_PERMS

RETURNED_PER_PAGE = 25


def _rows(page):
    reviews = {
        tier: returns.select_related(
            "ship", "ship__project", "ship__project__owner",
            "ship__project__owner__hackclub_profile",
            "reviewer", "reviewer__hackclub_profile",
        ).in_bulk([review_id for row_tier, review_id, *_ in page if row_tier == tier])
        for tier, returns in RETURNS.items()
    }
    rows = []
    for tier, review_id, returned_at, approved_at in page:
        review = reviews[tier].get(review_id)
        # Rolled back between the two queries.
        if review is None:
            continue
        rows.append({
            "ship": review.ship,
            "owner": display_name(review.ship.project.owner),
            "approved_tier": APPROVED_AT[tier],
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
    page = Paginator(returns_of(request.user), RETURNED_PER_PAGE).get_page(request.GET.get("page"))
    profile = getattr(request.user, "hackclub_profile", None)
    return render(request, "root/returned_approvals.html", {
        "page": page,
        "rows": _rows(page),
        "dms_on": profile.return_dms if profile else True,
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
