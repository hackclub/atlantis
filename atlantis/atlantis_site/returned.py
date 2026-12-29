"""Approvals that a later tier sent back.

T2 can return a ship to T1, and T3 can return one to T2 or T1. Whoever approved
the ship just before is told why (views/admin/review.py's ping_returned_approver)
and can look all of theirs up at /root/review/returned/. Reviewer leads see
everybody's at /root/review/returned/all/.

A T2 return answers to the T1 reviewer. A T3 return answers to the T2 reviewer
alone, even when it goes all the way back to T1: T2 was the last to pass it.

A request for changes is not a return. That goes to the shipper, not to a
reviewer.

Nothing is stored. Which approval a return overturned is worked out from the
review rows, so a rolled-back review drops out by itself.
"""

from django.db.models import CharField, Count, OuterRef, Subquery, Value

from .models import Profile, T1, T2, T3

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


def return_dms_on(user_ids):
    """Which of `user_ids` would be DM'd about a returned approval: the DM is
    on and Slack knows who they are. Read as it stands now; the setting keeps
    no history."""
    return set(
        Profile.objects.filter(user__in=user_ids, return_dms=True)
        .exclude(slack_id="")
        .values_list("user_id", flat=True)
    )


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


def _answered_returns(tier):
    """One tier's returns, each with whose approval it overturned and when that
    was made. A return with no approval behind it answers to nobody and is left
    out."""
    approvals = APPROVALS[tier].filter(
        ship=OuterRef("ship"), reviewed_at__lte=OuterRef("reviewed_at"),
    )
    return RETURNS[tier].annotate(
        tier=Value(tier, output_field=CharField()),
        approver=Subquery(approvals.values("reviewer_id")[:1]),
        approved_at=Subquery(approvals.values("reviewed_at")[:1]),
    ).filter(approver__isnull=False)


def overturned_returns(approver_id=None):
    """(tier, id, reviewed_at, approved_at, approver) of every return that
    overturned an approval, newest first, as one query a Paginator can cut into
    pages. `approver_id` narrows it to one reviewer's approvals."""
    parts = []
    for tier in RETURNS:
        returns = _answered_returns(tier)
        if approver_id is not None:
            returns = returns.filter(approver=approver_id)
        parts.append(returns.values_list("tier", "id", "reviewed_at", "approved_at", "approver"))
    return parts[0].union(*parts[1:], all=True).order_by("-reviewed_at", "-id")


def return_counts():
    """{reviewer id: {"T1": n, "T2": n, "returned": n}} for everyone with an
    approval that was returned. T1 and T2 are where they made the approvals."""
    counts = {}
    for tier, approved_at in APPROVED_AT.items():
        rows = _answered_returns(tier).order_by().values("approver").annotate(n=Count("id"))
        for row in rows:
            entry = counts.setdefault(row["approver"], {"T1": 0, "T2": 0, "returned": 0})
            entry[approved_at] += row["n"]
            entry["returned"] += row["n"]
    return counts


def next_stage_results(tier):
    """{reviewer id: (passed, decided)} for the approvals that `tier` ("T2" or
    "T3") has ruled on: how many each reviewer of the tier before made, and how
    many of those it approved.

    Each approval counts once, by the last decision made on it before the ship
    was approved again. A request for changes is a decision that didn't pass
    it. An approval still waiting on the next tier isn't counted at all.
    """
    approvals = APPROVALS[tier].filter(
        ship=OuterRef("ship"), reviewed_at__lte=OuterRef("reviewed_at"),
    )
    decisions = (
        {"T2": T2, "T3": T3}[tier].objects
        .annotate(
            approval=Subquery(approvals.values("id")[:1]),
            approver=Subquery(approvals.values("reviewer_id")[:1]),
        )
        .filter(approval__isnull=False)
        .order_by("reviewed_at", "id")
        .values_list("approval", "approver", "decision")
    )
    # Oldest first, so the last decision on an approval is the one kept.
    latest = {approval: (approver, decision) for approval, approver, decision in decisions}
    results = {}
    for approver, decision in latest.values():
        passed, decided = results.get(approver, (0, 0))
        results[approver] = (passed + (decision == T2.Decision.APPROVE), decided + 1)
    return results


def return_reasons(review, tier):
    """Why a ship was returned, as (label, text) pairs: what the reviewer wrote,
    leaving out the fields they left blank."""
    if tier == "T2":
        reasons = [("Feedback", review.feedback), ("Justification", review.justification)]
    else:
        reasons = [("Internal notes", review.internal_notes), ("Note to the shipper", review.feedback)]
    return [(label, text.strip()) for label, text in reasons if text.strip()]
