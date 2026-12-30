"""Find the projects whose owners haven't uploaded their Printables files yet,
and DM those owners a link to each project's upload box.

An organizer starts a check from the projects page. Like the STEP check
(step_sweep.py) it asks Printables about one project at a time with a pause
between lookups, on a thread of its own with a heartbeat, so a check whose
worker went away is picked up where it stopped. It records which STEP, STL
and 3MF files each project's Printables page lists, and deletes uploads that
no longer match one of them (only after a complete answer); what is uploaded
is compared against that whenever the page is drawn, so the figures move as
owners upload without asking Printables again.

Once a check has finished, the organizer can DM every owner with a project
still missing files, once per check. Finalized projects count towards the
figures but are never in the DMs. A project counts while its owner can
still upload: not deleted and not locked.
"""

import logging
import threading
import time
import uuid

import requests
from django.conf import settings
from django.db import close_old_connections, connection, connections
from django.db.models import Q
from django.utils import timezone

from .models import AuditLog, PrintablesFileCheck, PrintablesUpload, Project, Ship
from .step_sweep import DM_RATE_LIMIT_RETRIES, RATE_LIMIT_TRIES, RATE_LIMIT_WAIT, STALE_AFTER
from .views import helpers

logger = logging.getLogger(__name__)

PROJECT_URL = "https://atlantis.hackclub.com/projects/{id}/#slip-printables"

REMINDER_TEXT = (
	"To help us review your project faster, download the STEP and printable files from Printables and "
	"upload them to Atlantis. The files should match the ones on the Printables page exactly, otherwise you "
	"won't be able to upload them. We will be prioritising projects with uploaded files as it helps us "
	"review faster.\n\nUpload them here:\n{links}"
)


def delay_seconds():
	"""The pause between two Printables lookups."""
	return getattr(settings, "PRINTABLES_CHECK_DELAY_SECONDS", 3)


def open_project_ids(project_ids=None):
	"""The projects whose owners can still upload files: not deleted or
	locked, with a Printables link."""
	projects = Project.objects.filter(deleted=False, locked=False).exclude(printablesUrl="")
	if project_ids is not None:
		projects = projects.filter(id__in=project_ids)
	return set(projects.values_list("id", flat=True))


def latest():
	return PrintablesFileCheck.objects.first()


def current():
	return PrintablesFileCheck.objects.filter(finished_at__isnull=True).first()


def start(organizer):
	"""Start a check, or return the one already running."""
	running = current()
	if running:
		return running, False
	check = PrintablesFileCheck.objects.create(started_by=organizer, project_ids=sorted(open_project_ids()))
	resume(check)
	return check, True


def cancel(check):
	PrintablesFileCheck.objects.filter(pk=check.pk, finished_at__isnull=True).update(
		finished_at=timezone.now(), cancelled=True
	)


def resume(check):
	"""Run the check on a thread of its own, unless something already is."""
	runner = uuid.uuid4().hex
	now = timezone.now()
	claimed = PrintablesFileCheck.objects.filter(pk=check.pk, finished_at__isnull=True).filter(
		Q(runner="") | Q(heartbeat_at__lt=now - STALE_AFTER)
	).update(runner=runner, heartbeat_at=now)
	if not claimed:
		return False
	_start_thread(run, check.pk, runner)
	return True


def resume_if_stale(check):
	"""Set going again whatever the check's worker left half done: the
	lookups, or the reminder DMs."""
	if not check:
		return check
	stale = timezone.now() - STALE_AFTER
	if check.finished_at is None and (check.heartbeat_at is None or check.heartbeat_at < stale):
		resume(check)
		check.refresh_from_db()
	if check.reminded_at and check.reminders_finished_at is None and (
		check.reminder_heartbeat_at is None or check.reminder_heartbeat_at < stale
	):
		resume_reminders(check)
		check.refresh_from_db()
	return check


def _start_thread(target, *args):
	if getattr(settings, "RUN_BACKGROUND_INLINE", False):
		target(*args)
		return

	def logged():
		try:
			target(*args)
		except Exception:
			logger.exception("Printables file check job %s crashed", target.__name__)
		finally:
			connections.close_all()

	threading.Thread(target=logged, daemon=True).start()


def _still_mine(check_id, runner, **changes):
	return bool(PrintablesFileCheck.objects.filter(
		pk=check_id, runner=runner, finished_at__isnull=True,
	).update(heartbeat_at=timezone.now(), **changes))


def run(check_id, runner):
	check = PrintablesFileCheck.objects.get(pk=check_id)
	files, failed = dict(check.files), check.failed
	for index in range(check.processed, len(check.project_ids)):
		if index > check.processed:
			time.sleep(delay_seconds())
		if not connection.in_atomic_block:
			close_old_connections()
		project_id = check.project_ids[index]
		listed = _listed_files(project_id, check_id, runner)
		if listed is None:
			return
		if listed is False:
			failed += 1
		elif listed:
			files[str(project_id)] = listed
		if not _still_mine(check_id, runner, processed=index + 1, files=files, failed=failed):
			return
	_still_mine(check_id, runner, finished_at=timezone.now())


def _listed_files(project_id, check_id, runner):
	"""The [file id, etag] pairs of the uploadable files on the project's
	Printables page; False when Printables couldn't be asked, and None when
	the check was cancelled or taken over meanwhile."""
	project = Project.objects.filter(pk=project_id).first()
	model_id = project and helpers.printables_model_id(project.printablesUrl)
	if not model_id:
		return []
	for attempt in range(RATE_LIMIT_TRIES):
		try:
			model = helpers.get_model_info(model_id, fresh=True)
			break
		except helpers.PrintablesModelMissing:
			return []
		except requests.HTTPError as exc:
			limited = exc.response is not None and exc.response.status_code == 429
			if not limited or attempt == RATE_LIMIT_TRIES - 1:
				logger.warning("Printables file check couldn't look up project %s: %s", project_id, exc)
				return False
			if not _still_mine(check_id, runner):
				return None
			time.sleep(RATE_LIMIT_WAIT)
		except Exception as exc:
			logger.warning("Printables file check couldn't look up project %s: %s", project_id, exc)
			return False
	# Copies of files since changed or removed on Printables go, so the
	# figures count only what matches the page now.
	helpers.prune_expired_uploads(project, model)
	return [[file["id"], file["etag"]] for file in helpers.printables_required_files(model)]


def finalized_project_ids(project_ids):
	"""The projects among project_ids whose latest ship is finalized."""
	latest_status = {}
	for project_id, status in (
		Ship.objects.filter(project_id__in=project_ids).order_by("project_id", "-created_at")
		.values_list("project_id", "status")
	):
		latest_status.setdefault(project_id, status)
	return {pid for pid, status in latest_status.items() if status == Ship.ShipStatus.FINALIZED}


def summary(check):
	"""Where the projects in a finished check stand now.

	Counts only projects that can still upload and have files to upload.
	complete is how many have every listed file uploaded; missing maps each
	owner with a project short of files to those projects, oldest first.
	Finalized projects (latest ship finalized) count towards the figures but
	are left out of missing, so their owners aren't DM'd about them.
	"""
	if check is None or check.finished_at is None:
		return None
	listed = {int(pid): {tuple(pair) for pair in pairs} for pid, pairs in check.files.items()}
	counted = open_project_ids(listed)
	held = {}
	for project_id, file_id, etag in PrintablesUpload.objects.filter(project_id__in=counted).values_list(
		"project_id", "printables_file_id", "etag"
	):
		held.setdefault(project_id, set()).add((file_id, etag))
	short = sorted(pid for pid in counted if listed[pid] - held.get(pid, set()))
	finalized = finalized_project_ids(short)
	missing = {}
	for project in (
		Project.objects.filter(id__in=short).exclude(id__in=finalized)
		.select_related("owner__hackclub_profile").order_by("id")
	):
		missing.setdefault(project.owner, []).append(project)
	reachable = [owner for owner in missing if _slack_id(owner)]
	total = len(counted)
	return {
		"total": total,
		"complete": total - len(short),
		"percent": round(100 * (total - len(short)) / total) if total else None,
		"missing_projects": len(short),
		"missing_finalized": len(finalized),
		"missing": missing,
		"people": len(reachable),
		"people_without_slack": len(missing) - len(reachable),
	}


def _slack_id(user):
	profile = getattr(user, "hackclub_profile", None)
	return profile.slack_id if profile else ""


def reminder_delay_seconds():
	"""The pause between two reminder DMs. Each is a chat.postMessage to a
	new DM, and Slack allows about one post a second to any channel with
	bursts above that workspace-wide; 1.2 s keeps a run near 50 a minute.
	A DM Slack still rate limits waits as long as its Retry-After asks."""
	return getattr(settings, "PRINTABLES_REMINDER_DELAY_SECONDS", 1.2)


def remind(check, organizer, expected_people):
	"""Start DMing every reachable owner still missing files, once per check.

	expected_people is the count the organizer confirmed; when it no longer
	holds, nothing is sent and the error says to look again. Claiming the
	check is one conditional update, so a double click or two organizers at
	once start one run. Returns an error message, or "" once it has started.
	"""
	state = summary(check)
	if state is None:
		return "Wait for the check to finish first."
	if state["people"] != expected_people:
		return "The number of people to DM has changed since the page loaded. Reload and confirm again."
	if not state["people"]:
		return "Nobody needs a reminder."
	recipients = [
		[owner.id, _slack_id(owner), [[project.id, project.title] for project in projects]]
		for owner, projects in state["missing"].items() if _slack_id(owner)
	]
	claimed = PrintablesFileCheck.objects.filter(pk=check.pk, reminded_at__isnull=True).update(
		reminded_at=timezone.now(), reminded_by=organizer, reminded_people=len(recipients),
		reminder_recipients=recipients,
	)
	if not claimed:
		return "Those owners have already been reminded for this check. Run a new check to remind them again."
	check.refresh_from_db()
	resume_reminders(check)
	return ""


def resume_reminders(check):
	"""Send the check's reminders on a thread of their own, unless something
	already is; a run whose heartbeat has gone stale is taken over."""
	runner = uuid.uuid4().hex
	now = timezone.now()
	claimed = PrintablesFileCheck.objects.filter(
		pk=check.pk, reminded_at__isnull=False, reminders_finished_at__isnull=True,
	).filter(
		Q(reminder_runner="") | Q(reminder_heartbeat_at__lt=now - STALE_AFTER)
	).update(reminder_runner=runner, reminder_heartbeat_at=now)
	if claimed:
		_start_thread(send_reminders, check.pk, runner)
	return bool(claimed)


def _reminders_mine(check_id, runner, **changes):
	return bool(PrintablesFileCheck.objects.filter(
		pk=check_id, reminder_runner=runner, reminders_finished_at__isnull=True,
	).update(reminder_heartbeat_at=timezone.now(), **changes))


def send_reminders(check_id, runner):
	"""Send each reminder in turn, paced, waiting out Slack rate limits. One
	that still doesn't go is counted and left in the audit log."""
	check = PrintablesFileCheck.objects.get(pk=check_id)
	failed = check.reminders_failed
	for index in range(check.reminders_sent, len(check.reminder_recipients)):
		if index > check.reminders_sent:
			time.sleep(reminder_delay_seconds())
		if not connection.in_atomic_block:
			close_old_connections()
		# Past this person before the DM goes, and only if still ours.
		moved = PrintablesFileCheck.objects.filter(
			pk=check_id, reminder_runner=runner, reminders_finished_at__isnull=True, reminders_sent=index,
		).update(reminders_sent=index + 1, reminder_heartbeat_at=timezone.now())
		if not moved:
			return
		owner_id, slack_id, projects = check.reminder_recipients[index]
		links = "\n".join(f"• <{PROJECT_URL.format(id=pid)}|{title}>" for pid, title in projects)
		sent = helpers.send_slack_dm(
			REMINDER_TEXT.format(links=links), slack_id, rate_limit_retries=DM_RATE_LIMIT_RETRIES,
		)
		if not sent:
			failed += 1
			logger.error("Printables file check %s couldn't DM user %s", check_id, owner_id)
			AuditLog.objects.create(
				actor_id=check.reminded_by_id,
				action="printables_reminder_dm_failed",
				target=f"User #{owner_id}",
				metadata={"check_id": check_id, "user_id": owner_id, "project_ids": [pid for pid, _ in projects]},
			)
		if not _reminders_mine(check_id, runner, reminders_failed=failed):
			return
	_reminders_mine(check_id, runner, reminders_finished_at=timezone.now())
