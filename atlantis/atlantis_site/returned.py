"""Approvals that a later tier sent back.

T2 can return a ship to T1, and T3 can return one to T2 or T1. Whoever approved
the ship just before is told why (views/admin/review.py's ping_returned_approver)
and can look all of theirs up at /root/review/returned/.

A T2 return answers to the T1 reviewer. A T3 return answers to the T2 reviewer
alone, even when it goes all the way back to T1: T2 was the last to pass it.

A request for changes is not a return. That goes to the shipper, not to a
reviewer.

Nothing is stored. Which approval a return overturned is worked out from the
review rows, so a rolled-back review drops out by itself.
"""

from django.db.models import CharField, OuterRef, Subquery, Value

from .models import T1, T2, T3

RETURNS = {
    "T2": T2.objects.filter(decision=T2.Decision.RETURN_T1),
    "T3": T3.objects.filter(decision__in=(T3.Decision.RETURN_T1, T3.Decision.RETURN_T2)),
}

# The approvals each tier's returns overturn, newest first.
APPROVALS = {
    "T2": T1.objects.filter(approved=True).order_by("-reviewed_at", "-id"),
    "T3": T2.objects.filter(decision=T2.Decision.APPROVE).order_by("-reviewed_at", "-id"),
}

# The tier whose approval a return overturns, by the tier that returned it.
APPROVED_AT = {"T2": "T1", "T3": "T2"}


def overturned_approval(review, tier):
    """The approval this T2 or T3 return overturned, or None.

    The latest one before the return: a ship that went round the loop has
    older ones, and those were answered for by the return that followed them.
    """
    return (
        APPROVALS[tier]
        .filter(ship=review.ship_id, reviewed_at__lte=review.reviewed_at)
        .select_related("reviewer", "reviewer__hackclub_profile")
        .first()
    )


def returns_of(user):
    """(tier, id, reviewed_at, approved_at) of every return that overturned one
    of `user`'s approvals, newest first, as one query a Paginator can cut into
    pages. approved_at is when they made the approval."""
    parts = []
    for tier, returns in RETURNS.items():
        approvals = APPROVALS[tier].filter(
            ship=OuterRef("ship"), reviewed_at__lte=OuterRef("reviewed_at"),
        )
        parts.append(
            returns
            .alias(approver=Subquery(approvals.values("reviewer_id")[:1]))
            .filter(approver=user.id)
            .annotate(
                tier=Value(tier, output_field=CharField()),
                approved_at=Subquery(approvals.values("reviewed_at")[:1]),
            )
            .values_list("tier", "id", "reviewed_at", "approved_at")
        )
    return parts[0].union(*parts[1:], all=True).order_by("-reviewed_at", "-id")


def return_reasons(review, tier):
    """Why a ship was returned, as (label, text) pairs: what the reviewer wrote,
    leaving out the fields they left blank."""
    if tier == "T2":
        reasons = [("Feedback", review.feedback), ("Justification", review.justification)]
    else:
        reasons = [("Internal notes", review.internal_notes), ("Note to the shipper", review.feedback)]
    return [(label, text.strip()) for label, text in reasons if text.strip()]
