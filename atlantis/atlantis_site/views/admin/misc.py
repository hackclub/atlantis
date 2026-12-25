from datetime import datetime, time, timedelta

from django.contrib import messages
from django.db import transaction
from django.shortcuts import redirect, render
from django.views.decorators.http import require_POST
from django.db.models import Count, Q
from django.core.paginator import Paginator
from django.utils.dateparse import parse_date

from django.contrib.auth.models import User

from ... import weeks
from ...models import AuditLog, Project, Ship, T1, T2, TimelapseReview
from ..helpers import (
    check_perms, display_name, format_minutes, run_in_background, send_slack_dm, staff_member_required,
)

# What a reviewer lead audits: the decisions reviewers make and what is said
# about them. The rest of the log (addresses viewed, users edited, orders) is
# not review work and stays organizer-only.
REVIEW_AUDIT_ACTIONS = [
    "t1_decision",
    "t1_rollback",
    "t2_decision",
    "t2_rollback",
    "t3_decision",
    "t3_undo",
    "internal_comment",
    "lock_project",
    "unlock_project",
    "timelapse_review",
    "edit_timelapse_review",
]

# How many of a user's lapse reviews the audit lists at once. Far more than one
# person's eight weeks of journals, so in practice it's all of them.
USER_LAPSE_REVIEW_LIMIT = 200

def _audit_page(request, logs, template_context, extra_filter=None):
    action_filter = request.GET.get("action", "").strip()
    actor_filter = request.GET.get("actor", "").strip()
    target_type_filter = request.GET.get("target_type", "").strip()

    # Worked out from the scoped entries, so a page never offers a filter
    # that leads outside its scope.
    actions = logs.order_by("action").values_list("action", flat=True).distinct()

    target_types = sorted({
        target.split(" ", 1)[0]
        for target in logs.exclude(target="").values_list("target", flat=True).distinct()
        if target
    })

    if action_filter:
        logs = logs.filter(action=action_filter)
    if actor_filter:
        logs = logs.filter(
            Q(actor__username__icontains=actor_filter)
            | Q(actor__first_name__icontains=actor_filter)
            | Q(actor__last_name__icontains=actor_filter)
        )
    if target_type_filter:
        logs = logs.filter(target__startswith=f"{target_type_filter} #")
    if extra_filter is not None:
        logs = logs.filter(extra_filter)

    paginator = Paginator(logs, 50)
    page = paginator.get_page(request.GET.get("page"))

    return render(request, "root/audit_log.html", {
        "page": page,
        "logs": page.object_list,
        "actions": actions,
        "action_filter": action_filter,
        "actor_filter": actor_filter,
        "target_types": target_types,
        "target_type_filter": target_type_filter,
        **template_context,
    })

@staff_member_required
@check_perms(["atlantis_site.organizer"])
def audit_log(request):
    return _audit_page(request, AuditLog.objects.select_related("actor", "actor__hackclub_profile").all(), {
        "heading": "Audit Log",
        "subheading": "A record of every admin action",
        "show_request": True,
    })

def _matching_users(query):
    """Users whose username or Slack handle contains `query`, @ optional."""
    query = query.lstrip("@")
    if not query:
        return User.objects.none()
    return User.objects.filter(
        Q(username__icontains=query) | Q(hackclub_profile__slack_username__icontains=query)
    )


def _about_users(users):
    """A filter for review entries about these users' work.

    Entries name what they acted on as "Project #id (...)" or "Ship #id (...)",
    so the user's projects and ships are matched by those prefixes. The space
    keeps Project #1 from also matching Project #12.
    """
    project_ids = list(Project.objects.filter(owner__in=users).values_list("id", flat=True))
    ship_ids = list(Ship.objects.filter(project__owner__in=users).values_list("id", flat=True))
    about = Q(pk__in=[])
    for project_id in project_ids:
        about |= Q(target__startswith=f"Project #{project_id} ")
    for ship_id in ship_ids:
        about |= Q(target__startswith=f"Ship #{ship_id} ")
    return about


def _lapse_reviews_for(users):
    """The lapse reviews of these users' journals, newest first, ready to list."""
    reviews = list(
        TimelapseReview.objects
        .filter(journal__project__owner__in=users)
        .select_related(
            "reviewer", "reviewer__hackclub_profile", "journal", "journal__project",
            "journal__project__owner", "journal__project__owner__hackclub_profile",
        )
        .prefetch_related("removals", "edits", "journal__timelapses")
        [:USER_LAPSE_REVIEW_LIMIT]
    )
    for review in reviews:
        removed = sum(r.duration_seconds for r in review.removals.all())
        tracked = sum(t.tracked_seconds or 0 for t in review.journal.timelapses.all())
        review.owner_name = display_name(review.journal.project.owner)
        review.reviewer_name = display_name(review.reviewer)
        review.removed_total_display = format_minutes(removed // 60)
        review.tracked_total_display = format_minutes(tracked // 60)
        review.cut_count = len(review.removals.all())
        review.edit_count = len(review.edits.all())
    return reviews


@staff_member_required
@check_perms(["atlantis_site.reviewer_lead", "atlantis_site.organizer"])
def review_audit(request):
    """Review decisions, narrowable to the work of one user.

    `?user=` matches the person whose work was reviewed, not the reviewer
    (Actor already does that). It narrows the log to entries about their
    projects and ships, and lists their lapse reviews so each can be opened
    and corrected.
    """
    logs = AuditLog.objects.select_related("actor", "actor__hackclub_profile").filter(action__in=REVIEW_AUDIT_ACTIONS)
    user_filter = request.GET.get("user", "").strip()
    users = _matching_users(user_filter)
    extra_filter = _about_users(users) if user_filter else None
    return _audit_page(request, logs, {
        "heading": "Review Audit",
        "subheading": "Every review decision, rollback and internal comment",
        # A reviewer's IP address is not something auditing their reviews needs.
        "show_request": False,
        "show_user_filter": True,
        "user_filter": user_filter,
        "lapse_reviews": _lapse_reviews_for(users) if user_filter else None,
        "lapse_review_limit": USER_LAPSE_REVIEW_LIMIT,
    }, extra_filter=extra_filter)


@staff_member_required
@check_perms(["atlantis_site.reviewer_lead", "atlantis_site.organizer"])
def payout_audit(request):
    """How a project's pearl payouts were worked out, read-only.

    `?q=` is a project title or ID; `?ship=` a ship ID. Several matching
    projects list for picking one; exactly one shows every payout on it.
    """
    from ... import payout_audit as audit

    query = request.GET.get("q", "").strip()
    ship_raw = request.GET.get("ship", "").strip()
    ship_id = int(ship_raw) if ship_raw.isdigit() else None

    if ship_id:
        projects = list(Project.objects.filter(ships__id=ship_id).select_related("owner"))
    else:
        projects = list(audit.find_projects(query)[:50])

    project = projects[0] if len(projects) == 1 else None
    payouts, brackets, finalizations = [], [], []
    if project:
        payouts = audit.project_payouts(project, ship_id)
        brackets, finalizations = audit.owner_brackets(project.owner)

    return render(request, "root/payout_audit.html", {
        "query": query,
        "ship_query": ship_raw,
        "searched": bool(query or ship_raw),
        "projects": projects,
        "project": project,
        "payouts": payouts,
        "brackets": brackets,
        "finalizations": finalizations,
        "weekly_minutes": audit.weeks.WEEKLY_MINUTES,
    })


@staff_member_required
@check_perms(["atlantis_site.reviewer_lead", "atlantis_site.organizer"])
def payout_gaps(request):
    """Projects with lapses no ship has taken, and finalized payouts that
    paid less than exact pricing owes. Read-only."""
    from ... import payout_audit as audit

    underpaid, unchecked = audit.underpaid_payouts()
    return render(request, "root/payout_gaps.html", {
        "unattached": audit.unattached_projects(),
        "reship_minimum": audit.RESHIP_MIN_TRACKED_MINUTES,
        "underpaid": underpaid,
        "underpaid_total": sum(row.short for row in underpaid),
        "unchecked": unchecked,
        "can_pay": request.user.has_perm("atlantis_site.organizer"),
    })


def top_up_dms(paid):
    """[(slack id, DM)] telling each shipper what their top-ups added: one DM
    a shipper, however many of their payouts were short."""
    by_owner = {}
    for row in paid:
        by_owner.setdefault(row.t3.ship.project.owner_id, []).append(row)
    dms = []
    for rows in by_owner.values():
        owner = rows[0].t3.ship.project.owner
        profile = getattr(owner, "hackclub_profile", None)
        if not profile or not profile.slack_id:
            continue

        def ref(row):
            project = row.t3.ship.project
            return f"<https://atlantis.hackclub.com/projects/{project.id}|{project.title}>"

        total = sum(row.short for row in rows)
        pearls = f"{total} more pearl{'s' if total != 1 else ''}"
        if len(rows) == 1:
            dm = (
                f"Your payout for {ref(rows[0])} was rounded down by mistake, "
                f"so you've just received {pearls} for it!"
            )
        else:
            parts = ", ".join(f"{row.short} for {ref(row)}" for row in rows)
            dm = (
                f"Some of your payouts were rounded down by mistake, "
                f"so you've just received {pearls}: {parts}!"
            )
        dms.append((profile.slack_id, dm))
    return dms


@require_POST
@staff_member_required
@check_perms(["atlantis_site.organizer"])
def payout_gaps_pay(request):
    """Pay every underpaid payout on the gaps page what it is short."""
    from ... import payout_audit as audit

    with transaction.atomic():
        paid = audit.pay_underpaid(request.user)
    # Only once the pearls are committed, so nobody is told about a top-up
    # that rolled back.
    for slack_id, dm in top_up_dms(paid):
        run_in_background(send_slack_dm, dm, slack_id)
    if paid:
        pearls = sum(row.short for row in paid)
        owners = len({row.t3.ship.project.owner_id for row in paid})
        messages.success(
            request,
            f"Paid {pearls} pearl{'s' if pearls != 1 else ''} across {len(paid)} "
            f"payout{'s' if len(paid) != 1 else ''} to {owners} shipper{'s' if owners != 1 else ''}.",
        )
    remaining, _ = audit.underpaid_payouts()
    if not paid and not remaining:
        messages.info(request, "Nothing was underpaid, so nothing was paid.")
    if remaining:
        messages.error(
            request,
            f"{len(remaining)} payout{'s' if len(remaining) != 1 else ''} couldn't be paid; "
            "they're still listed below.",
        )
    return redirect("payout_gaps")


# The grants that put someone on the T1 or T2 desk, so they can be picked on
# the review counts page before they have written anything.
REVIEW_COUNT_PERMS = ["t1_review", "t2_review", "baller"]


def _review_count_candidates():
    """Everyone who can write T1 or T2 reviews, or has written one."""
    return (
        User.objects.filter(
            Q(user_permissions__codename__in=REVIEW_COUNT_PERMS)
            | Q(groups__permissions__codename__in=REVIEW_COUNT_PERMS)
            | Q(t1_reviews__isnull=False)
            | Q(t2_reviews__isnull=False)
        )
        .distinct()
        .select_related("hackclub_profile")
    )


def _parse_day(raw):
    try:
        return parse_date(raw)
    except ValueError:
        return None


def _counts_by_reviewer(model, reviewer_ids, since, until):
    return dict(
        model.objects.filter(reviewer_id__in=reviewer_ids, reviewed_at__gte=since, reviewed_at__lt=until)
        .values("reviewer_id")
        .annotate(n=Count("id"))
        .values_list("reviewer_id", "n")
    )


@staff_member_required
@check_perms(["atlantis_site.organizer"])
def review_counts(request):
    """How many T1 and T2 reviews the chosen reviewers did between two dates.

    `?reviewer=` (repeated) is a user ID; `?start=` and `?end=` are
    YYYY-MM-DD days in the program's timezone, the one the weeks and the
    reviewer boards are cut in, and both days count in full. A rolled-back
    review is deleted, so it never counts.
    """
    raw_ids = request.GET.getlist("reviewer")
    chosen_ids = {int(r) for r in raw_ids if r.isdigit()}
    start_raw = request.GET.get("start", "").strip()
    end_raw = request.GET.get("end", "").strip()

    candidates = sorted(_review_count_candidates(), key=lambda u: display_name(u).lower())
    for user in candidates:
        user.name = display_name(user)
        user.chosen = user.pk in chosen_ids

    error = None
    rows = None
    totals = None
    if raw_ids or start_raw or end_raw:
        start, end = _parse_day(start_raw), _parse_day(end_raw)
        if not chosen_ids:
            error = "Pick at least one reviewer."
        elif start is None or end is None:
            error = "Give a start and an end date as YYYY-MM-DD."
        elif start > end:
            error = "The start date is after the end date."
        else:
            zone = weeks.zone()
            since = datetime.combine(start, time.min, tzinfo=zone)
            # Midnight after the end day, so all of the end day counts.
            until = datetime.combine(end + timedelta(days=1), time.min, tzinfo=zone)
            t1 = _counts_by_reviewer(T1, chosen_ids, since, until)
            t2 = _counts_by_reviewer(T2, chosen_ids, since, until)
            rows = [
                {
                    "reviewer": user,
                    "t1": t1.get(user.pk, 0),
                    "t2": t2.get(user.pk, 0),
                    "total": t1.get(user.pk, 0) + t2.get(user.pk, 0),
                }
                for user in candidates
                if user.chosen
            ]
            totals = {
                "t1": sum(r["t1"] for r in rows),
                "t2": sum(r["t2"] for r in rows),
                "total": sum(r["total"] for r in rows),
            }

    return render(request, "root/review_counts.html", {
        "candidates": candidates,
        "start": start_raw,
        "end": end_raw,
        "error": error,
        "rows": rows,
        "totals": totals,
        "zone_name": weeks.zone().key,
    })


@staff_member_required
@check_perms(["atlantis_site.organizer"])
def sentry_debug(request):
    """Raises on purpose, so an organizer can check that errors reach Sentry."""
    1 / 0
