"""How a project's pearl payouts were worked out, for the payout audit page.

Read-only. Everything a T3 approval priced is rebuilt from the rows it read
(recordings, timelapse cuts, T2 deductions, the T3 row) and the breakdown its
audit entry recorded, so a payout that looks wrong can be traced to the step
that changed it: minutes lost before pricing (cuts, the T2 deduction, the T3
reviewer's payout time), or the rate each week's share was priced at.

Approved time is recomputed live, like everywhere else. A reviewer lead's
correction to a timelapse review after the payout moves it today without
moving what was paid, so those corrections are listed against the payout.
"""

from dataclasses import dataclass, field
from decimal import ROUND_HALF_EVEN, Decimal

from django.db.models import Q

from . import weeks
from .challenge import PREP, _apportion, brackets_for, payout_breakdown
from .models import (
    CHALLENGE_BASE_PEARLS_PER_HOUR, CHALLENGE_BONUS_PEARLS_PER_HOUR, PAYOUT_MULTIPLIER_DEFAULT,
    AuditLog, PearlBracket, Project, Ship, T2, T3, Timelapse, TimelapseRemoval, TimelapseReviewEdit,
)
from .views.helpers import payable_journals_for_ship, payable_ships_for_ship


def _price(minutes, rate, multiplier):
    return Decimal(int(minutes) // 6) * Decimal(str(rate)) / 10 * Decimal(multiplier)


def _round(total):
    return int(total.quantize(Decimal("1"), rounding=ROUND_HALF_EVEN))


def bucket_label(key):
    return "Prep weeks" if key is PREP else f"Week {key}"


@dataclass
class Recording:
    id: int
    journal_id: int
    ship_id: int
    at: object
    bucket: str
    tracked_minutes: int
    cut_minutes: int
    approved_minutes: int


@dataclass
class PricedLine:
    week: str
    minutes: int
    rate: Decimal
    pearls: Decimal


@dataclass
class PayoutAudit:
    """One T3 approval, or what an unfinalized ship would pay now."""
    ship: Ship
    t3: object  # T3 or None
    scope_ship_ids: list
    recordings: list
    tracked_minutes: int
    cut_minutes: int
    approved_minutes: int
    t2_reviews: list
    deduction: int
    prefill_minutes: int
    review_edits: list
    payout_minutes: int
    multiplier: Decimal
    split: list  # (label, weight minutes, minutes)
    recorded_lines: list = field(default_factory=list)  # PricedLine, from the audit entry
    recorded_total: Decimal = None
    audit_entry: object = None
    no_allowance_pearls: int = 0
    per_project_tier_pearls: int = 0

    @property
    def lost_minutes(self):
        """Approved minutes that never reached pricing."""
        return self.approved_minutes - self.payout_minutes

    @property
    def reviewer_change_minutes(self):
        """How far the T3 reviewer moved payout_time down from the prefill."""
        return self.prefill_minutes - self.payout_minutes

    @property
    def flat_base_pearls(self):
        """Every approved minute at the base rate, the floor pricing can't go
        under: no week split, bracket or rate pays less than this."""
        return _round(_price(self.approved_minutes, CHALLENGE_BASE_PEARLS_PER_HOUR, self.multiplier))

    @property
    def paid_pearls(self):
        return self.t3.payout_layers if self.t3 else None

    @property
    def effective_rate(self):
        """Pearls per payout hour before the multiplier."""
        if not self.t3 or not self.t3.payout_layers or not self.payout_minutes:
            return None
        return Decimal(self.t3.payout_layers) / self.multiplier / Decimal(self.payout_minutes) * 60

    @property
    def edits_after_payout(self):
        return [edit for edit in self.review_edits if edit["after_payout"]]


def find_projects(query):
    """Projects matching a ship ID ("ship 12" or "#12" isn't needed: pass
    ship_id), a project ID, or a title substring."""
    query = (query or "").strip()
    if not query:
        return Project.objects.none()
    match = Q(title__icontains=query)
    if query.isdigit():
        match |= Q(id=int(query))
    return Project.objects.filter(match).select_related("owner").order_by("id")


def _audit_for(ship, t3):
    scope = list(payable_ships_for_ship(ship).values_list("id", flat=True))
    journals = payable_journals_for_ship(ship)

    removed = {}
    for session_id, start, end in TimelapseRemoval.objects.filter(
        review__journal__in=journals
    ).values_list("session_id", "start_seconds", "end_seconds"):
        removed[session_id] = removed.get(session_id, 0) + (end - start)

    recordings, weights = [], {}
    tracked_total = cut_total = 0
    for t in Timelapse.objects.filter(journal__in=journals).select_related("journal").order_by("recorded_at", "id"):
        at = t.recorded_at or t.journal.created_at
        key = PREP if weeks.is_prep(at) else weeks.week_for(at)
        tracked = t.tracked_seconds or 0
        cut = removed.get(t.id, 0)
        approved = max(tracked - cut, 0)
        tracked_total += tracked
        cut_total += cut
        if approved:
            weights[key] = weights.get(key, 0) + approved
        recordings.append(Recording(
            t.id, t.journal_id, t.journal.ship_id, at, bucket_label(key),
            tracked // 60, cut // 60, approved // 60,
        ))
    approved_minutes = max(tracked_total - cut_total, 0) // 60

    # The T3 page prefills payout_time from this ship's latest T2 only.
    latest_t2 = ship.t2_reviews.order_by("-id").first()
    deduction = latest_t2.deductions if latest_t2 else 0
    prefill = max(approved_minutes - deduction, 0)

    edits = []
    for edit in TimelapseReviewEdit.objects.filter(review__journal__in=journals).order_by("edited_at"):
        edits.append({
            "edited_at": edit.edited_at,
            "note": edit.note,
            "cut_before": (edit.changes.get("removed_seconds_before") or 0) // 60,
            "cut_after": (edit.changes.get("removed_seconds_after") or 0) // 60,
            "after_payout": bool(t3 and edit.edited_at > t3.reviewed_at),
        })

    if t3:
        payout_minutes, multiplier = t3.payout_time, t3.payout_multiplier
    else:
        payout_minutes, multiplier = prefill, PAYOUT_MULTIPLIER_DEFAULT

    shares = _apportion(int(payout_minutes), weights)
    split = [
        (bucket_label(key), weights[key] // 60, shares.get(key, 0))
        for key in sorted(weights, key=lambda k: -1 if k is PREP else k)
    ]

    audit = PayoutAudit(
        ship=ship, t3=t3, scope_ship_ids=scope, recordings=recordings,
        tracked_minutes=tracked_total // 60, cut_minutes=cut_total // 60,
        approved_minutes=approved_minutes,
        t2_reviews=list(T2.objects.filter(ship__in=scope).select_related("reviewer").order_by("id")),
        deduction=deduction, prefill_minutes=prefill, review_edits=edits,
        payout_minutes=payout_minutes, multiplier=multiplier, split=split,
    )

    if t3:
        entry = (
            AuditLog.objects.filter(action="t3_decision", metadata__t3_id=t3.id)
            .order_by("-created_at").first()
        )
        audit.audit_entry = entry
        if entry and entry.metadata.get("payout_breakdown") is not None:
            total = Decimal(0)
            for line in entry.metadata["payout_breakdown"]:
                pearls = _price(line["minutes"], line["rate"], multiplier)
                total += pearls
                audit.recorded_lines.append(
                    PricedLine(line["week"], int(line["minutes"]), Decimal(str(line["rate"])), pearls)
                )
            audit.recorded_total = total
    else:
        # Not paid yet: price it against the allowance as it stands now.
        _pearls, lines, _drawn = payout_breakdown(journals, payout_minutes, multiplier, brackets_for(ship.project.owner))
        audit.recorded_lines = [PricedLine(l.label, l.minutes, l.rate, l.pearls) for l in lines]
        audit.recorded_total = sum((l.pearls for l in lines), Decimal(0))

    audit.no_allowance_pearls, _lines, _drawn = payout_breakdown(journals, payout_minutes, multiplier, {})
    base = min(payout_minutes, weeks.WEEKLY_MINUTES)
    audit.per_project_tier_pearls = _round(
        _price(base, CHALLENGE_BASE_PEARLS_PER_HOUR, multiplier)
        + _price(payout_minutes - base, CHALLENGE_BONUS_PEARLS_PER_HOUR, multiplier)
    )
    return audit


def project_payouts(project, ship_id=None):
    """A PayoutAudit for every T3 approval on the project, plus one for any
    ship still on its way, oldest first. `ship_id` narrows it to one ship."""
    ships = project.ships.order_by("id")
    if ship_id:
        ships = ships.filter(id=ship_id)
    out = []
    for ship in ships:
        approvals = list(ship.t3_reviews.filter(decision=T3.Decision.APPROVE).order_by("id"))
        for t3 in approvals:
            out.append(_audit_for(ship, t3))
        if ship.status not in (Ship.ShipStatus.FINALIZED, Ship.ShipStatus.REJECTED) and not approvals:
            out.append(_audit_for(ship, None))
    return out


def owner_brackets(owner):
    """The owner's base-rate allowance per week, and every payout of theirs
    that drew on it, as the audit log recorded them."""
    rows = list(PearlBracket.objects.filter(user=owner).order_by("week_index"))
    ship_ids = list(Ship.objects.filter(project__owner=owner).values_list("id", flat=True))
    entries = []
    for entry in (
        AuditLog.objects.filter(action__in=["t3_decision", "t3_undo"], metadata__ship_id__in=ship_ids)
        .order_by("created_at")
    ):
        m = entry.metadata
        if entry.action == "t3_decision" and m.get("decision") != T3.Decision.APPROVE:
            continue
        entries.append({
            "at": entry.created_at,
            "action": entry.action,
            "ship_id": m.get("ship_id"),
            "project": m.get("project"),
            "payout_time": m.get("payout_time"),
            "multiplier": m.get("payout_multiplier"),
            "pearls": m.get("payout_layers"),
            "lines": m.get("payout_breakdown") or [],
        })
    return rows, entries
