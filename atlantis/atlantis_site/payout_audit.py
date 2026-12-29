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
from decimal import Decimal

from django.db.models import Count, Exists, F, IntegerField, OuterRef, Q, Sum

from . import weeks
from .challenge import (
    PREP, RESHIP_MIN_TRACKED_MINUTES, _pearl_minutes, brackets_for, payout_breakdown, round_pearls,
    split_payout_minutes, timeline_key,
)
from .models import (
    CHALLENGE_BASE_PEARLS_PER_HOUR, CHALLENGE_BONUS_PEARLS_PER_HOUR, PAYOUT_MULTIPLIER_DEFAULT,
    PEARLS_PER_HOUR, AuditLog, Journal, PearlBracket, Profile, Project, Ship, T2, T3, Timelapse,
    TimelapseRemoval, TimelapseReviewEdit,
)
from .views.helpers import (
    INT_FIELD_MAX, INT_FIELD_MIN, display_name, layers_for_minutes, payable_journals_for_ship,
    payable_ships_for_ship,
)

# The audit action a top-up of an underpaid payout is recorded under.
TOP_UP_ACTION = "payout_top_up"
FLAT_RATE = "flat rate"
SPLIT = "split"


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
        return round_pearls(_pearl_minutes(self.approved_minutes, CHALLENGE_BASE_PEARLS_PER_HOUR, self.multiplier))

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

    shares = split_payout_minutes(payout_minutes, weights)
    split = [
        (bucket_label(key), weights[key] // 60, shares.get(key, 0))
        for key in sorted(weights, key=timeline_key)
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
                value = _pearl_minutes(int(line["minutes"]), Decimal(str(line["rate"])), multiplier)
                total += value
                audit.recorded_lines.append(
                    PricedLine(line["week"], int(line["minutes"]), Decimal(str(line["rate"])), value / 60)
                )
            audit.recorded_total = total / 60
    else:
        # Not paid yet: price it against the allowance as it stands now.
        _pearls, lines, _drawn = payout_breakdown(journals, payout_minutes, multiplier, brackets_for(ship.project.owner))
        audit.recorded_lines = [PricedLine(l.label, l.minutes, l.rate, l.pearls) for l in lines]
        audit.recorded_total = sum(
            (_pearl_minutes(l.minutes, l.rate, multiplier) for l in lines), Decimal(0)
        ) / 60

    audit.no_allowance_pearls, _lines, _drawn = payout_breakdown(journals, payout_minutes, multiplier, {})
    base = min(payout_minutes, weeks.WEEKLY_MINUTES)
    audit.per_project_tier_pearls = round_pearls(
        _pearl_minutes(base, CHALLENGE_BASE_PEARLS_PER_HOUR, multiplier)
        + _pearl_minutes(payout_minutes - base, CHALLENGE_BONUS_PEARLS_PER_HOUR, multiplier)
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


# ---- payouts that missed time or pearls --------------------------------------

@dataclass
class UnattachedProject:
    """A project with lapses no ship has taken, which no payout covers yet."""
    project: Project
    owner_name: str
    journals: int
    unreviewed: int
    tracked_minutes: int
    approved_minutes: int
    has_finalized_ship: bool
    latest_ship_status: str

    @property
    def meets_reship_minimum(self):
        """Whether shipping them would clear ship_project's fresh-time gate."""
        return self.tracked_minutes >= RESHIP_MIN_TRACKED_MINUTES

    @property
    def reship_shortfall_minutes(self):
        return max(RESHIP_MIN_TRACKED_MINUTES - self.tracked_minutes, 0)


def unattached_projects():
    """Every live project with lapses not on any ship, most approved time first.

    A lapse is written with no ship and only shipping (or resubmitting a ship
    sent back for changes) attaches it, so these are lapses written since the
    project's last ship went out. Finalizing a ship doesn't sweep them up.
    """
    live = {"ship__isnull": True, "project__deleted": False}
    journals = dict(
        Journal.objects.filter(**live).values_list("project").order_by().annotate(n=Count("id"))
    )
    if not journals:
        return []
    unreviewed = dict(
        Journal.objects.filter(**live, timelapse_review__isnull=True)
        .values_list("project").order_by().annotate(n=Count("id"))
    )
    tracked = dict(
        Timelapse.objects.filter(journal__ship__isnull=True, journal__project__deleted=False)
        .values_list("journal__project").order_by().annotate(total=Sum("tracked_seconds"))
    )
    removed = dict(
        TimelapseRemoval.objects
        .filter(review__journal__ship__isnull=True, review__journal__project__deleted=False)
        .values_list("review__journal__project").order_by()
        .annotate(total=Sum(F("end_seconds") - F("start_seconds"), output_field=IntegerField()))
    )
    latest = {}
    for project_id, status in (
        Ship.objects.filter(project_id__in=journals).order_by("created_at", "id")
        .values_list("project_id", "status")
    ):
        latest[project_id] = status
    projects = (
        Project.objects.filter(id__in=journals)
        .select_related("owner", "owner__hackclub_profile")
        .annotate(has_finalized=Exists(
            Ship.objects.filter(project=OuterRef("pk"), status=Ship.ShipStatus.FINALIZED)
        ))
    )
    rows = []
    for project in projects:
        seconds = tracked.get(project.id) or 0
        rows.append(UnattachedProject(
            project=project,
            owner_name=display_name(project.owner),
            journals=journals[project.id],
            unreviewed=unreviewed.get(project.id, 0),
            tracked_minutes=seconds // 60,
            approved_minutes=max(seconds - (removed.get(project.id) or 0), 0) // 60,
            has_finalized_ship=project.has_finalized,
            latest_ship_status=(
                Ship.ShipStatus(latest[project.id]).label if project.id in latest else "never shipped"
            ),
        ))
    rows.sort(key=lambda row: (-row.approved_minutes, row.project.id))
    return rows


@dataclass
class Underpayment:
    t3: T3
    owner_name: str
    paid: int
    owed: int
    basis: str

    @property
    def short(self):
        return self.owed - self.paid


def underpaid_payouts():
    """(standing finalizations that paid less than exact pricing owes, how
    many couldn't be checked), most short first.

    Pricing used to drop each line's minutes past its last six-minute mark,
    and rounded a half pearl to the even one. What is owed is the same lines
    priced on exact minutes and rounded once, a half up. A payout from before
    the week split was flat-rate, and is checked the same way at that rate. A
    split payout whose breakdown wasn't recorded can't be rebuilt.

    A top-up counts as paid: on a split payout it is already in
    payout_layers, and on a flat-rate one, which has no payout_layers, it is
    read back from its audit entry.
    """
    latest = T3.objects.filter(
        decision=T3.Decision.APPROVE, ship__status=Ship.ShipStatus.FINALIZED,
    ).exclude(Exists(T3.objects.filter(ship=OuterRef("ship"), id__gt=OuterRef("id"))))
    breakdowns = {}
    for metadata in AuditLog.objects.filter(
        action="t3_decision", metadata__decision=T3.Decision.APPROVE,
    ).values_list("metadata", flat=True):
        if metadata.get("payout_breakdown") is not None:
            breakdowns[metadata.get("t3_id")] = metadata["payout_breakdown"]
    flat_top_ups = {}
    for metadata in AuditLog.objects.filter(
        action=TOP_UP_ACTION, metadata__basis=FLAT_RATE,
    ).values_list("metadata", flat=True):
        t3_id = metadata["t3_id"]
        flat_top_ups[t3_id] = flat_top_ups.get(t3_id, 0) + int(metadata["pearls"])

    rows, unchecked = [], 0
    for t3 in latest.select_related("ship__project__owner", "ship__project__owner__hackclub_profile"):
        multiplier = t3.payout_multiplier
        if t3.id in breakdowns:
            paid, basis = t3.payout_layers or 0, SPLIT
            owed = round_pearls(sum(
                (_pearl_minutes(int(line["minutes"]), Decimal(str(line["rate"])), multiplier)
                 for line in breakdowns[t3.id]),
                Decimal(0),
            ))
        elif t3.payout_layers is None:
            paid = layers_for_minutes(t3.payout_time, multiplier) + flat_top_ups.get(t3.id, 0)
            basis = FLAT_RATE
            owed = round_pearls(_pearl_minutes(t3.payout_time, PEARLS_PER_HOUR, multiplier))
        else:
            unchecked += 1
            continue
        if owed > paid:
            rows.append(Underpayment(t3, display_name(t3.ship.project.owner), paid, owed, basis))
    rows.sort(key=lambda row: (-row.short, row.t3.id))
    return rows, unchecked


def pay_underpaid(actor):
    """Pay every underpaid payout what it is short. Returns what was paid.

    Call it inside a transaction. The ships are locked first, as t3_decision
    and t3_undo lock them, and the list is read again under the lock, so a
    second press or an undo racing this one sees what the first did and
    nothing is paid twice.

    A split payout's payout_layers is raised to what it is owed, so it stops
    being listed and undoing the ship takes the whole of it back. A flat-rate
    payout has no payout_layers to raise and can't be undone; its audit entry
    is what marks it paid. Each top-up gets its own audit entry either way.
    """
    rows, _ = underpaid_payouts()
    if not rows:
        return []
    locked = set(
        Ship.objects.select_for_update()
        .filter(id__in={row.t3.ship_id for row in rows}).order_by("id")
        .values_list("id", flat=True)
    )
    rows, _ = underpaid_payouts()
    rows = [row for row in rows if row.t3.ship_id in locked]

    # Everyone's balance locked together, in one order, so two of these can't
    # each hold a row the other is waiting for. Someone with no profile yet
    # gets one first. An owner with several rows has one object in here, which
    # each of them adds to.
    owner_ids = {row.t3.ship.project.owner_id for row in rows}
    Profile.objects.bulk_create(
        [
            Profile(user_id=owner_id) for owner_id in
            owner_ids - set(Profile.objects.filter(user__in=owner_ids).values_list("user_id", flat=True))
        ],
        ignore_conflicts=True,
    )
    profiles = {
        profile.user_id: profile
        for profile in Profile.objects.select_for_update().filter(user__in=owner_ids).order_by("pk")
    }

    paid, raised, entries = [], [], []
    for row in rows:
        t3 = row.t3
        owner = t3.ship.project.owner
        profile = profiles[owner.id]
        if not INT_FIELD_MIN <= profile.layers + row.short <= INT_FIELD_MAX:
            continue
        balance_before = profile.layers
        profile.layers += row.short
        if row.basis == SPLIT:
            t3.payout_layers = row.owed
            raised.append(t3)
        entries.append(AuditLog(
            actor=actor,
            action=TOP_UP_ACTION,
            target=f"Ship #{t3.ship_id} ({t3.ship.project.title})"[:255],
            metadata={
                "ship_id": t3.ship_id,
                "t3_id": t3.id,
                "project": t3.ship.project.title,
                "owner": owner.username,
                "basis": row.basis,
                "paid_before": row.paid,
                "owed": row.owed,
                "pearls": row.short,
                "balance_before": balance_before,
                "balance_after": profile.layers,
            },
        ))
        paid.append(row)
    Profile.objects.bulk_update(profiles.values(), ["layers"])
    T3.objects.bulk_update(raised, ["payout_layers"])
    AuditLog.objects.bulk_create(entries)
    return paid
