from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth.models import Group
from django.contrib.auth import get_user_model
from django.core.paginator import Paginator
from django.views.decorators.http import require_POST
from django.db.models import Count, Min, Q, Sum
from django.db import transaction
from django.contrib import messages
from django.conf import settings
from django.http import HttpResponse, JsonResponse
from django.utils import timezone

import csv
import os

from ... import airtable, challenge, impersonation, printables_check, step_sweep, weeks
from ...models import BoostCodeword, Journal, Permissions, Profile, Project, QueueBoost, Ship, Timelapse
from .shop import address_lookup
from ..helpers import check_perms, display_name, staff_member_required, invite_to_autojoin_channels_in_background, is_valid_image_url, record_audit, normalize_printables_url, PRINTABLES_URL_MESSAGE, is_valid_editor_model_url, format_minutes, INT_FIELD_MAX, INT_FIELD_MIN, field_max_length, too_long

# Rows per page on the admin's user and project tables. Big enough that a
# search usually lands on one page; small enough that the page isn't the
# whole database.
ADMIN_PAGE_SIZE = 100


@staff_member_required
@check_perms(["atlantis_site.organizer"])
def users(request):
    user_model = get_user_model()
    users = (
        user_model.objects.all()
        .select_related("hackclub_profile")
        .prefetch_related("groups")
        .order_by("id")
    )

    search_query = request.GET.get("q", "").strip()
    if search_query:
        users = users.filter(hackclub_profile__slack_username__icontains=search_query)

    role_codenames = [codename for codename, _ in Permissions._meta.permissions]
    role = request.GET.get("role", "")
    if role in role_codenames:
        users = users.filter(
            Q(groups__permissions__codename=role, groups__permissions__content_type__app_label="atlantis_site")
            | Q(user_permissions__codename=role, user_permissions__content_type__app_label="atlantis_site")
        ).distinct()
    else:
        role = ""

    # A page at a time: every row carries its groups and an edit button's
    # worth of data attributes, and the table is everyone who ever logged in.
    page = Paginator(users, ADMIN_PAGE_SIZE).get_page(request.GET.get("page"))

    default_pfp_url = os.environ["DEFAULT_PFP"]
    all_groups = Group.objects.all()

    return render(request, "root/users.html", {
        "users": page.object_list,
        "page": page,
        "default_pfp_url": default_pfp_url,
        "all_groups": all_groups,
        "search_query": search_query,
        "role": role,
    })

@staff_member_required
@require_POST
@check_perms(["atlantis_site.organizer"])
def view_user_address(request, user_id):
    """A user's primary address and contact details, live from HCA.

    The users page asks before it calls this, and every address handed out is
    audit-logged, the same as fulfillment's per-order lookup.
    """
    user = get_object_or_404(get_user_model(), id=user_id)
    status, body = address_lookup(user)

    if status == 200:
        record_audit(request, "view_user_address", target=f"User #{user.id}", metadata={
            "user_id": user.id,
            "username": user.username,
            "address_id": body["address"].get("id", ""),
        })
    return JsonResponse(body, status=status)

@staff_member_required
@require_POST
@check_perms(["atlantis_site.organizer"])
def backfill_emails(request):
    if not airtable.emails_configured():
        missing = ", ".join(airtable.missing_settings(airtable.EMAILS_REQUIRED_SETTINGS))
        messages.error(request, f"Airtable Emails table is not configured (missing {missing}).")
        return redirect("users")

    # One row per address: the upsert is keyed on Email, and Airtable refuses a
    # batch in which two records would land on the same row.
    people = {}
    for user in get_user_model().objects.order_by("id"):
        contact = airtable.email_contact(user)
        if contact:
            people.setdefault(contact[1].lower(), contact)

    airtable.upsert_emails_in_background(list(people.values()), "backfill")

    record_audit(request, "backfill_emails", target="Airtable Emails", metadata={
        "count": len(people),
    })
    messages.success(request, f"Sending {len(people)} user(s) to the Airtable Emails table in the background.")
    return redirect("users")

@staff_member_required
@require_POST
@check_perms(["atlantis_site.organizer"])
def invite_to_channels(request):
    if not settings.SLACK_AUTOJOIN_CHANNEL_IDS:
        messages.error(request, "No autojoin channels are configured (missing SLACK_AUTOJOIN_CHANNEL_IDS).")
        return redirect("users")

    slack_ids = list(
        Profile.objects.exclude(slack_id="")
        .order_by("user_id")
        .values_list("slack_id", flat=True)
        .distinct()
    )
    invite_to_autojoin_channels_in_background(slack_ids, "backfill")

    channel_count = len(settings.SLACK_AUTOJOIN_CHANNEL_IDS)
    record_audit(request, "invite_to_channels", target=", ".join(settings.SLACK_AUTOJOIN_CHANNEL_IDS), metadata={
        "count": len(slack_ids),
    })
    messages.success(
        request,
        f"Inviting {len(slack_ids)} Slack-linked user(s) to {channel_count} channel(s) in the background.",
    )
    return redirect("users")

@staff_member_required
@check_perms(["atlantis_site.organizer"])
def unfinished_hours_csv(request):
    """Everyone still in who hasn't filled this week's bar, for the mass-DM script.

    Slack-linked, not banned, not already out, has tracked some time, and is
    short of the week in progress (for a grace pair, the pair's ten).
    """
    now = timezone.now()
    index = weeks.current_week(now)

    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = (
        f'attachment; filename="unfinished_hours_week_{index or "none"}.csv"'
    )
    writer = csv.writer(response)
    writer.writerow(["slack_id", "username", "user_id", "week", "progress", "left"])

    if index is None:
        return response

    # standings() only covers people who have logged time or hold a saver;
    # anyone who never started isn't someone to chase about finishing.
    standings = challenge.standings(now)
    count = 0
    profiles = (
        Profile.objects.select_related("user")
        .exclude(slack_id="")
        .filter(banned=False, user_id__in=standings.keys())
        .order_by("user_id")
    )
    for profile in profiles:
        state = standings[profile.user_id]
        week = state.current
        tracked = state.prep_minutes + sum(w.tracked_minutes for w in state.weeks)
        if week is None or state.eliminated or week.done or not tracked:
            continue
        count += 1
        writer.writerow([
            profile.slack_id,
            profile.slack_username,
            profile.user_id,
            week.index,
            week.progress_display,
            week.left_display,
        ])

    record_audit(request, "export_unfinished_hours", target=f"week {index}", metadata={
        "count": count,
    })
    return response

@staff_member_required
@require_POST
@check_perms(["atlantis_site.organizer"])
def edit_user(request, user_id):
    user_model = get_user_model()
    targetUser = get_object_or_404(user_model, id=user_id)
    targetProfile = targetUser.hackclub_profile

    previous = {
        "username": targetUser.username,
        "email": targetUser.email,
        "first_name": targetUser.first_name,
        "last_name": targetUser.last_name,
        "slack_username": targetProfile.slack_username,
        "slack_id": targetProfile.slack_id,
        "slack_pfp_url": targetProfile.slack_pfp_url,
        "layers": targetProfile.layers,
        "groups": list(targetUser.groups.values_list("name", flat=True)),
    }

    new = {
        "username": (request.POST.get("editSub") or "").strip(),
        "email": (request.POST.get("editEmail") or "").strip(),
        "first_name": (request.POST.get("editFirstName") or "").strip(),
        "last_name": (request.POST.get("editLastName") or "").strip(),
        "slack_username": (request.POST.get("editUsername") or "").strip(),
        "slack_id": (request.POST.get("editSlackId") or "").strip(),
        "slack_pfp_url": (request.POST.get("editSlackPfpUrl") or "").strip(),
        "layers": (request.POST.get("editLayers") or "").strip(),
        "groups": request.POST.getlist("groups")
    }

    # Every one of these is a required field landing in a NOT NULL column, so
    # the complaint has to end the request. Reporting it and writing the row
    # anyway put a None into `username` and answered the form with a 500.
    unrequired_items = ["slack_pfp_url", "groups"]
    for key, value in new.items():
        if not value and key not in unrequired_items:
            messages.error(request, f"{key.capitalize()} is required!")
            return redirect("users")

    # Widths, for the same reason: Postgres answers an over-long value with a
    # DataError, and the reviewer gets a 500 instead of the field to shorten.
    for key, model, field in (
        ("username", user_model, "username"),
        ("email", user_model, "email"),
        ("first_name", user_model, "first_name"),
        ("last_name", user_model, "last_name"),
        ("slack_username", Profile, "slack_username"),
        ("slack_id", Profile, "slack_id"),
    ):
        if too_long(new[key], model, field):
            messages.error(request, f"{key.capitalize()} too long (max {field_max_length(model, field)} chars)!")
            return redirect("users")

    # `username` is unique, and a collision is an IntegrityError — a 500 on
    # what is really just a name somebody else already has.
    if user_model.objects.filter(username=new["username"]).exclude(id=targetUser.id).exists():
        messages.error(request, f'Another user already has the username "{new["username"]}".')
        return redirect("users")

    try:
        new_layers = int(new["layers"])
    except (ValueError, TypeError):
        messages.error(request, "Layers must be a whole number!")
        return redirect("users")

    if not INT_FIELD_MIN <= new_layers <= INT_FIELD_MAX:
        messages.error(request, f"Layers must be between {INT_FIELD_MIN} and {INT_FIELD_MAX}.")
        return redirect("users")

    targetUser.username = new["username"]
    targetUser.email = new["email"]
    targetUser.first_name = new["first_name"]
    targetUser.last_name = new["last_name"]
    targetProfile.slack_username = new["slack_username"]
    targetProfile.slack_id = new["slack_id"]
    targetProfile.layers = new_layers

    new_pfp = new["slack_pfp_url"]
    keep_pfp = (
        too_long(new_pfp, Profile, "slack_pfp_url")
        or not is_valid_image_url(new_pfp)
    )
    targetProfile.slack_pfp_url = targetProfile.slack_pfp_url if keep_pfp else new_pfp

    # Resolved to rows rather than handed to set() as raw strings: a posted id
    # that isn't a number is a ValueError and one that names no group is an
    # IntegrityError on the through table, and both are 500s.
    new_groups = list(Group.objects.filter(id__in=[
        gid for gid in new["groups"] if gid.isdigit()
    ]))
    targetUser.groups.set(new_groups)
    # Groups are the only thing this form edits, so they are the only thing
    # allowed to take staff away. A superuser, or someone holding permissions
    # granted directly rather than through a group, keeps the access the form
    # never showed them.
    targetUser.is_staff = (
        targetUser.is_superuser
        or targetUser.groups.exists()
        or targetUser.user_permissions.exists()
    )

    targetProfile.save()
    targetUser.save()

    record_audit(request, "edit_user", target=f"User #{targetUser.id} ({targetUser.hackclub_profile.slack_username})", metadata={
        "user_id": targetUser.id,
        "previous": previous,
        "new": new
    })

    return redirect("users")

@staff_member_required
@require_POST
@check_perms(["atlantis_site.organizer"])
def set_user_ban(request, user_id):
    targetUser = get_object_or_404(get_user_model(), id=user_id)
    targetProfile = get_object_or_404(Profile, user=targetUser)
    banned = request.POST.get("banned") == "1"
    name = targetProfile.slack_username or f"User #{targetUser.id}"

    # Staff are shut out by taking away their groups instead: a banned
    # organizer could not reach this page to lift a mistaken ban.
    if banned and (targetUser.is_staff or targetUser.is_superuser):
        messages.error(request, f"{name} is a staff member. Remove their groups before banning them.")
        return redirect("users")

    if targetProfile.banned != banned:
        Profile.objects.filter(pk=targetProfile.pk).update(banned=banned)
        record_audit(request, "ban_user" if banned else "unban_user", target=f"User #{targetUser.id} ({targetProfile.slack_username})", metadata={
            "user_id": targetUser.id,
        })

    messages.success(request, f"{name} has been {'banned' if banned else 'unbanned'}.")
    return redirect("users")

@staff_member_required
@require_POST
@check_perms(["atlantis_site.organizer"])
def start_impersonation(request, user_id):
    """Act on the site as this user, for the reason given. See
    atlantis_site/impersonation.py."""
    target = get_object_or_404(get_user_model(), id=user_id)
    reason = (request.POST.get("reason") or "").strip()
    name = getattr(getattr(target, "hackclub_profile", None), "slack_username", "") or f"User #{target.id}"
    # Set when already acting as an organizer and switching to someone else:
    # judged, and logged, as the real organizer.
    impersonator = getattr(request, "impersonator", None)

    problem = impersonation.refusal(impersonator or request.user, target)
    if not problem and not reason:
        problem = "Give a reason for impersonating them."
    if not problem and len(reason) > impersonation.REASON_MAX_LENGTH:
        problem = f"Keep the reason under {impersonation.REASON_MAX_LENGTH} characters."
    if problem:
        messages.error(request, problem)
        return redirect("users")

    if impersonator:
        request.user = impersonator
        impersonation.end(request, "switched")
    record_audit(request, "start_impersonation", target=f"User #{target.id} ({name})", metadata={
        "user_id": target.id,
        "reason": reason,
    })
    impersonation.start(request, target, reason)
    messages.info(request, f"You're now acting as {name}. Everything you do is done as them until you stop.")
    return redirect("dashboard")

@staff_member_required
@check_perms(["atlantis_site.organizer"])
def manage_projects(request):
    projects = Project.objects.select_related("owner", "owner__hackclub_profile").order_by("id")

    search_query = request.GET.get("q", "").strip()
    if search_query:
        projects = projects.filter(
            Q(title__icontains=search_query)
            | Q(owner__hackclub_profile__slack_username__icontains=search_query)
        )

    # The week a project was first shipped in: when its earliest ship was
    # made, cut into weeks the same way the challenge cuts them. "prep" is
    # before week 1 opens; "post" is anything after the last week closes.
    week_options = [("prep", "Prep (before week 1)")]
    week_options += [(str(index), weeks.week_label(index)) for index in range(1, weeks.week_count() + 1)]
    week_options.append(("post", "After the program"))
    shipped_week = request.GET.get("week", "")
    if shipped_week not in dict(week_options):
        shipped_week = ""
    if shipped_week:
        projects = projects.annotate(first_shipped_at=Min("ships__created_at"))
        if shipped_week == "prep":
            projects = projects.filter(first_shipped_at__lt=weeks.starts_at())
        elif shipped_week == "post":
            projects = projects.filter(first_shipped_at__gte=weeks.ends_at())
        else:
            opens, closes = weeks.week_bounds(int(shipped_week))
            projects = projects.filter(first_shipped_at__gte=opens, first_shipped_at__lt=closes)

    # Per-project figures as three grouped queries for the page rather than
    # three per row — and for this page only, not every project there is.
    page = Paginator(projects, ADMIN_PAGE_SIZE).get_page(request.GET.get("page"))
    projects = list(page.object_list)
    project_ids = [project.id for project in projects]
    tracked = dict(
        Timelapse.objects.filter(journal__project_id__in=project_ids)
        .values_list("journal__project_id")
        .order_by()
        .annotate(total=Sum("tracked_seconds"))
    )
    journal_counts = dict(
        Journal.objects.filter(project_id__in=project_ids)
        .values_list("project_id")
        .order_by()
        .annotate(n=Count("id"))
    )
    # Newest first, so the first status seen for a project is its latest ship's.
    latest_status = {}
    for project_id, status in (
        Ship.objects.filter(project_id__in=project_ids)
        .order_by("project_id", "-created_at")
        .values_list("project_id", "status")
    ):
        latest_status.setdefault(project_id, status)
    status_labels = dict(Ship.ShipStatus.choices)

    for project in projects:
        project.time_spent_display = format_minutes((tracked.get(project.id) or 0) // 60)
        project.journal_count = journal_counts.get(project.id, 0)
        status = latest_status.get(project.id)
        project.status_display = status_labels.get(status, status) if status else "No ships yet"

    default_pfp_url = os.environ["DEFAULT_PFP"]
    file_check = printables_check.resume_if_stale(printables_check.latest())

    return render(request, "root/manage_projects.html", {
        "step_sweep": sweep_progress(),
        "file_check": file_check,
        "file_check_progress": file_check_progress(file_check),
        "file_check_summary": printables_check.summary(),
        "projects": projects,
        "page": page,
        "default_pfp_url": default_pfp_url,
        "search_query": search_query,
        "week_options": week_options,
        "shipped_week": shipped_week,
    })

@staff_member_required
@require_POST
@check_perms(["atlantis_site.organizer"])
def admin_edit_project(request, project_id):
    project = get_object_or_404(Project, id=project_id)

    previous = {
        "title": project.title,
        "description": project.description,
        "printablesUrl": project.printablesUrl,
        "editor_model_url": project.editor_model_url,
        "deleted": project.deleted,
        "step_exempt": project.step_exempt,
    }

    title = request.POST.get("editTitle", "").strip()
    description = request.POST.get("editDescription", "").strip()
    printablesUrl = request.POST.get("editPrintablesUrl", "").strip()
    editor_model_url = request.POST.get("editEditorModelUrl", "").strip()
    deleted = request.POST.get("editDeleted") == "1"
    step_exempt = request.POST.get("editStepExempt") == "1"

    if len(title) > 60:
        messages.error(request, "Title too long (max 60 chars)")
        return redirect("manage_projects")
    
    if len(description) > 1000:
        messages.error(request, "Description too long (max 1000 chars)")
        return redirect("manage_projects")
    
    if printablesUrl:
        printablesUrl = normalize_printables_url(printablesUrl)
        if not printablesUrl:
            messages.error(request, PRINTABLES_URL_MESSAGE)
            return redirect("manage_projects")
    
    if not is_valid_editor_model_url(editor_model_url) and editor_model_url:
        messages.error(request, "Invalid editor model URL")
        return redirect("manage_projects")

    # The editor model validator vouches for strings wider than the column that
    # holds them, so the overflow would land as a DataError rather than a message.
    if too_long(editor_model_url, Project, "editor_model_url"):
        messages.error(request, f"Editor model URL too long (max {field_max_length(Project, 'editor_model_url')} chars)")
        return redirect("manage_projects")

    project.title = title
    project.description = description
    project.printablesUrl = printablesUrl
    project.editor_model_url = editor_model_url
    project.deleted = deleted
    project.step_exempt = step_exempt

    project.save()

    record_audit(request, "edit_project", target=f"Project #{project.id} ({project.title})", metadata={
        "project_id": project.id,
        "previous": previous,
        "new": {
            "title": project.title,
            "description": project.description,
            "printablesUrl": project.printablesUrl,
            "editor_model_url": project.editor_model_url,
            "deleted": project.deleted,
            "step_exempt": project.step_exempt,
        },
    })

    return redirect("manage_projects")


def sweep_progress():
    """The latest STEP sweep's progress, setting a stalled one going again.

    A sweep runs on a thread of the worker that started it. If that worker was
    recycled or redeployed mid-sweep, its heartbeat stops, and whoever looks
    at the progress next picks it up from the last ship it finished.
    """
    sweep = step_sweep.latest()
    if sweep and sweep.finished_at is None and step_sweep.is_stale(sweep):
        step_sweep.resume(sweep)
        sweep.refresh_from_db()
    return step_sweep.progress(sweep)


@staff_member_required
@require_POST
@check_perms(["atlantis_site.organizer"])
def start_step_sweep(request):
    sweep, started = step_sweep.start(request.user)
    if started:
        record_audit(request, "start_step_sweep", target=f"STEP sweep #{sweep.id}", metadata={
            "sweep_id": sweep.id,
            "ships": len(sweep.ship_ids),
        })
        messages.success(
            request,
            f"Checking {len(sweep.ship_ids)} T1 and T2 ship(s) for STEP files. "
            "Ships without one are sent back for changes and their owners DM'd.",
        )
    else:
        messages.error(request, "A STEP check is already running.")
    return redirect("manage_projects")


@staff_member_required
@require_POST
@check_perms(["atlantis_site.organizer"])
def cancel_step_sweep(request):
    sweep = step_sweep.current()
    if sweep:
        step_sweep.cancel(sweep)
        record_audit(request, "cancel_step_sweep", target=f"STEP sweep #{sweep.id}", metadata={
            "sweep_id": sweep.id,
            "processed": sweep.processed,
        })
        messages.success(request, "Stopped the STEP check. Ships it already sent back stay waiting on changes.")
    return redirect("manage_projects")


@staff_member_required
@check_perms(["atlantis_site.organizer"])
def step_sweep_status(request):
    return JsonResponse(sweep_progress())

def file_check_progress(check):
    if check is None:
        return {"running": False}
    return {
        "id": check.id,
        "running": check.finished_at is None,
        "total": len(check.project_ids),
        "processed": check.processed,
        "failed": check.failed,
        "reminding": bool(check.reminded_at) and check.reminders_finished_at is None,
        "reminders_total": len(check.reminder_recipients),
        "reminders_sent": check.reminders_sent,
        "reminders_failed": check.reminders_failed,
        "reminders_done": bool(check.reminders_finished_at),
    }


@staff_member_required
@require_POST
@check_perms(["atlantis_site.organizer"])
def start_printables_check(request):
    check, started = printables_check.start(request.user)
    if started:
        record_audit(request, "start_printables_check", target=f"Printables file check #{check.id}", metadata={
            "check_id": check.id,
            "projects": len(check.project_ids),
        })
        messages.success(request, f"Checking {len(check.project_ids)} project(s) for Printables files.")
    else:
        messages.error(request, "A Printables file check is already running.")
    return redirect("manage_projects")


@staff_member_required
@require_POST
@check_perms(["atlantis_site.organizer"])
def cancel_printables_check(request):
    check = printables_check.current()
    if check:
        printables_check.cancel(check)
        record_audit(request, "cancel_printables_check", target=f"Printables file check #{check.id}", metadata={
            "check_id": check.id,
            "processed": check.processed,
        })
        messages.success(request, "Stopped the Printables file check.")
    return redirect("manage_projects")


@staff_member_required
@check_perms(["atlantis_site.organizer"])
def printables_check_status(request):
    return JsonResponse(file_check_progress(printables_check.resume_if_stale(printables_check.latest())))


@staff_member_required
@require_POST
@check_perms(["atlantis_site.organizer"])
def remind_printables_uploads(request):
    check = printables_check.latest()
    try:
        expected = int(request.POST.get("people", ""))
    except ValueError:
        expected = -1
    error = printables_check.remind(check, request.user, expected) if check else "Run a check first."
    if error:
        messages.error(request, error)
    else:
        record_audit(request, "remind_printables_uploads", target=f"Printables file check #{check.id}", metadata={
            "check_id": check.id,
            "people": expected,
        })
        messages.success(request, f"DMing {expected} people to upload their Printables files. The bar shows how far it has got.")
    return redirect("manage_projects")

def _purge_project(project):
    """Hard-delete a project with its journals and ships. Returns audit metadata."""
    metadata = {
        "project_id": project.id,
        "title": project.title,
        "owner_id": project.owner_id,
        "owner_username": project.owner.username,
        "journals_deleted": project.journals.count(),
        "ships_deleted": project.ships.count(),
    }

    with transaction.atomic():
        project.journals.all().delete()
        project.ships.all().delete()
        project.delete()

    return metadata

@staff_member_required
@check_perms(["atlantis_site.organizer"])
@require_POST
def db_delete_project(request, project_id):
    project = get_object_or_404(Project, id=project_id)
    title = project.title

    try:
        metadata = _purge_project(project)
    except Exception as e:
        messages.error(request, f"DB delete failed, {e}")
        return redirect("manage_projects")

    record_audit(request, "db_delete_project", target=f"Project #{project_id} ({title})", metadata={
        **metadata,
        "bulk": False,
    })

    messages.success(request, f"Removed {title} from the DB")
    return redirect("manage_projects")

@staff_member_required
@check_perms(["atlantis_site.organizer"])
@require_POST
def db_delete_projects(request):
    project_ids = []
    for raw_id in request.POST.getlist("project_ids"):
        try:
            project_ids.append(int(raw_id))
        except (ValueError, TypeError):
            continue

    if not project_ids:
        messages.error(request, "No projects selected")
        return redirect("manage_projects")

    projects = Project.objects.filter(id__in=project_ids).select_related("owner").order_by("id")
    if not projects:
        messages.error(request, "None of the selected projects exist")
        return redirect("manage_projects")

    # A project at a time on purpose, each in its own transaction, so one that
    # can't be deleted doesn't keep the rest.
    deleted = 0
    for project in projects:
        title = project.title

        try:
            metadata = _purge_project(project)
        except Exception as e:
            messages.error(request, f"DB delete failed for {title}, {e}")
            continue

        # One entry per project, same action as a single delete, so the audit log
        # stays filterable by project regardless of how the delete was triggered.
        record_audit(request, "db_delete_project", target=f"Project #{metadata['project_id']} ({title})", metadata={
            **metadata,
            "bulk": True,
            "batch_ids": project_ids,
        })
        deleted += 1

    if deleted:
        messages.success(request, f"Removed {deleted} project(s) from the DB")

    return redirect("manage_projects")

@staff_member_required
@check_perms(["atlantis_site.organizer"])
@require_POST
def db_delete_journal(request, journal_id):
    """Hard-delete one lapse so the timelapses on it can go onto another.

    The recordings themselves stay on the project, unattached (Timelapse.journal
    is SET_NULL); the lapse's timelapse review goes with it, so whatever lapse
    they land on next is reviewed afresh. A lapse on a finalized ship has been
    paid for, and pulling it out would leave a payout nothing backs any more.
    """
    journal = get_object_or_404(Journal.objects.select_related("project__owner", "ship"), id=journal_id)
    project = journal.project
    back = redirect("manage_projects") if project.deleted else redirect("project_detail", project_id=project.id)

    if journal.ship is not None and journal.ship.status == Ship.ShipStatus.FINALIZED:
        messages.error(request, "This lapse is on a finalized ship and has been paid out; it can't be deleted.")
        return back

    review = journal.timelapse_review_or_none
    metadata = {
        "journal_id": journal.id,
        "title": journal.title,
        "project_id": project.id,
        "project_title": project.title,
        "owner_id": project.owner_id,
        "owner_username": project.owner.username,
        "ship_id": journal.ship_id,
        "ship_status": journal.ship.status if journal.ship else None,
        "timelapses_unlinked": list(journal.timelapses.values_list("id", flat=True)),
        "timelapse_review_id": review.id if review else None,
    }

    try:
        with transaction.atomic():
            journal.delete()
    except Exception as e:
        messages.error(request, f"DB delete failed, {e}")
        return back

    record_audit(request, "db_delete_journal", target=f"Journal #{metadata['journal_id']} ({metadata['title']})", metadata=metadata)

    unlinked = len(metadata["timelapses_unlinked"])
    messages.success(request, f"Deleted {metadata['title']}; {unlinked} timelapse(s) are free to attach again")
    return back


@staff_member_required
@check_perms(["atlantis_site.organizer"])
def boost_codeword(request):
    """The codeword the dashboard's monocle asks for, and the form to change
    it. Changing it leaves every QueueBoost already made as it is."""
    current = BoostCodeword.objects.first() or BoostCodeword(pk=1)
    if request.method == "POST":
        word = request.POST.get("word", "").strip()
        if too_long(word, BoostCodeword, "word"):
            messages.error(request, "That codeword is too long.")
            return redirect("boost_codeword")
        current.word = word
        current.save()
        record_audit(request, "boost_codeword_edit")
        messages.success(request, "Codeword saved." if word else "Codeword cleared. Nothing works until you set one.")
        return redirect("boost_codeword")
    return render(request, "root/boost_codeword.html", {
        "word": current.word,
        "max_length": field_max_length(BoostCodeword, "word"),
        "boosts": QueueBoost.objects.select_related("user__hackclub_profile").order_by("-created_at", "-id"),
    })


@staff_member_required
@check_perms(["atlantis_site.organizer"])
@require_POST
def undo_boost(request, user_id):
    """Forget that one user ever used the codeword: any boost goes, the
    monocle is back, and it works for them again."""
    boost = get_object_or_404(QueueBoost.objects.select_related("user__hackclub_profile"), user_id=user_id)
    name = display_name(boost.user)
    boost.delete()
    record_audit(request, "boost_undo", target=f"User #{user_id} ({name})")
    messages.success(request, f"{name} has no boost now, and can use the codeword again.")
    return redirect("boost_codeword")


@staff_member_required
@check_perms(["atlantis_site.organizer"])
@require_POST
def remove_boost(request, user_id):
    """Take one user's boost away and keep the record that they used the
    codeword, so they can't use it again."""
    boost = get_object_or_404(
        QueueBoost.objects.select_related("user__hackclub_profile"), user_id=user_id, removed_at=None,
    )
    name = display_name(boost.user)
    boost.removed_at = timezone.now()
    boost.save(update_fields=["removed_at"])
    record_audit(request, "boost_remove", target=f"User #{user_id} ({name})")
    messages.success(request, f"{name} has no boost now, and can't use the codeword again.")
    return redirect("boost_codeword")
