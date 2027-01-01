"""Count the projects whose owners haven't uploaded their Printables files yet,
and DM those owners a link to each project's upload box.

The figures are read from PrintablesListing, the files each Printables model
listed when last looked up in full. Every fresh lookup stores one (project
pages, uploads and reships included), and refresh_stale_listings, run on a
timer, looks up the open projects whose list is missing or over a day old, a
few at a time, so the figures show whenever staff open the page and move as
owners upload without asking Printables again.

An organizer can also start a check from the projects page, which looks every
open project up again now. Like the STEP check (step_sweep.py) it asks
Printables about one project at a time with a pause between lookups, on a
thread of its own with a heartbeat, so a check whose worker went away is
picked up where it stopped. Lookups delete uploads that no longer match the
listing (only after a complete answer).

Once a check has finished, the organizer can DM every owner with a project
still missing files, once per check, so reminders go out on fresh lists.
Finalized projects count towards the figures but are never in the DMs. A
project counts while its owner can still upload (not deleted and not locked)
and once it has been shipped.
"""

import logging
import threading
import time
import uuid
from datetime import timedelta

import requests
from django.conf import settings
from django.db import close_old_connections, connection, connections
from django.db.models import Q
from django.utils import timezone

from .models import AuditLog, PrintablesFileCheck, PrintablesListing, PrintablesUpload, Project, Ship
from .step_sweep import DM_RATE_LIMIT_RETRIES, RATE_LIMIT_TRIES, RATE_LIMIT_WAIT, STALE_AFTER
from .views import helpers

logger = logging.getLogger(__name__)

PROJECT_URL = "https://atlantis.hackclub.com/projects/{id}/#slip-printables"

REMINDER_TEXT = (
	"To help us review your project faster, download the STEP, STL and 3MF files from Printables and "
	"upload them here. The files should match the ones on the Printables page exactly, otherwise you "
	"won’t be able to upload them here - you should redownload the files from printables directly and "
	"upload them here or it might not be accepted. We will be prioritising projects with uploaded files "
	"as it helps us review faster.\n\nUpload them here:\n{links}"
)


def delay_seconds():
	"""The pause between two Printables lookups."""
	return getattr(settings, "PRINTABLES_CHECK_DELAY_SECONDS", 3)


def open_project_ids(project_ids=None):
	"""The projects whose owners can still upload files and that have been
	shipped at least once: not deleted or locked, with a Printables link and
	a ship. Projects never shipped aren't checked, counted or DM'd."""
	projects = (
		Project.objects.filter(deleted=False, locked=False, ships__isnull=False)
		.exclude(printablesUrl="").distinct()
	)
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
	failed = check.failed
	for index in range(check.processed, len(check.project_ids)):
		if index > check.processed:
			time.sleep(delay_seconds())
		if not connection.in_atomic_block:
			close_old_connections()
		project = Project.objects.filter(pk=check.project_ids[index]).first()
		for attempt in range(RATE_LIMIT_TRIES):
			outcome = look_up(project) if project else "ok"
			if outcome != "limited":
				break
			if attempt == RATE_LIMIT_TRIES - 1:
				outcome = "failed"
				break
			if not _still_mine(check_id, runner):
				return
			time.sleep(RATE_LIMIT_WAIT)
		if outcome == "failed":
			failed += 1
		if not _still_mine(check_id, runner, processed=index + 1, failed=failed):
			return
	_still_mine(check_id, runner, finished_at=timezone.now())


def look_up(project):
	"""Ask Printables about the project's model once: store its listing and
	delete uploads that no longer match it. Returns "ok", "failed", or
	"limited" when Printables rate limited the lookup."""
	model_id = helpers.printables_model_id(project.printablesUrl)
	if not model_id:
		return "ok"
	try:
		model = helpers.get_model_info(model_id, fresh=True)
	except helpers.PrintablesModelMissing:
		helpers.record_printables_listing(model_id, None)
		return "ok"
	except requests.HTTPError as exc:
		if exc.response is not None and exc.response.status_code == 429:
			return "limited"
		logger.warning("Couldn't look up Printables model %s: %s", model_id, exc)
		return "failed"
	except Exception as exc:
		logger.warning("Couldn't look up Printables model %s: %s", model_id, exc)
		return "failed"
	# get_model_info stores it too; said again here so this doesn't rest on that.
	helpers.record_printables_listing(model_id, model)
	# Copies of files since changed or removed on Printables go.
	helpers.prune_expired_uploads(project, model)
	return "ok"


# A listing older than this is due for the scheduled refresh.
LISTING_MAX_AGE = timedelta(hours=24)


def refresh_stale_listings(limit, max_age=LISTING_MAX_AGE, log=lambda text: None):
	"""Look up the open projects whose listing is missing or older than
	max_age, missing ones first then oldest, at most limit lookups, paced
	like the check. Stops at the first rate limit and leaves the rest for
	the next run. Returns how many were looked up."""
	model_ids = _open_model_ids()
	fetched = dict(PrintablesListing.objects.filter(model_id__in=model_ids).values_list("model_id", "fetched_at"))
	cutoff = timezone.now() - max_age
	due = sorted(
		(model_id for model_id in model_ids if fetched.get(model_id) is None or fetched[model_id] < cutoff),
		key=lambda model_id: (fetched.get(model_id) is not None, fetched.get(model_id) or cutoff),
	)[:limit]
	done = 0
	for index, model_id in enumerate(due):
		if index:
			time.sleep(delay_seconds())
		if not connection.in_atomic_block:
			close_old_connections()
		outcome = "ok"
		for project in Project.objects.filter(id__in=model_ids[model_id]):
			outcome = look_up(project)
			if outcome != "ok":
				break
		if outcome == "limited":
			log(f"Printables rate limited the refresh after {done} lookup(s); the rest wait for the next run.")
			break
		done += 1
	return done


def _open_model_ids():
	"""Printables model id to the ids of the open projects linking it."""
	model_ids = {}
	for project_id, url in Project.objects.filter(id__in=open_project_ids()).values_list("id", "printablesUrl"):
		model_id = helpers.printables_model_id(url)
		if model_id:
			model_ids.setdefault(model_id, []).append(project_id)
	return model_ids


def finalized_project_ids(project_ids):
	"""The projects among project_ids whose latest ship is finalized."""
	latest_status = {}
	for project_id, status in (
		Ship.objects.filter(project_id__in=project_ids).order_by("project_id", "-created_at")
		.values_list("project_id", "status")
	):
		latest_status.setdefault(project_id, status)
	return {pid for pid, status in latest_status.items() if status == Ship.ShipStatus.FINALIZED}


def summary():
	"""Where the open projects stand now, from their stored listings.

	Counts the projects whose listing has files to upload; complete is how
	many have every listed file uploaded in that version, and started how
	many have at least one. The owners_ figures count a person once all
	their counted projects are complete, and owners_started once any one of
	them has a file uploaded.
	missing maps each owner with a project short of files to those projects,
	oldest first. Finalized projects (latest ship finalized) count towards
	the figures but are left out of missing, so their owners aren't DM'd.
	"""
	model_ids = _open_model_ids()
	listings = {
		listing.model_id: listing for listing in PrintablesListing.objects.filter(model_id__in=model_ids)
	}
	listed, unlisted = {}, 0
	for model_id, project_ids in model_ids.items():
		listing = listings.get(model_id)
		if listing is None:
			unlisted += len(project_ids)
		elif listing.files:
			for project_id in project_ids:
				listed[project_id] = {tuple(pair) for pair in listing.files}
	counted = set(listed)
	held = {}
	for project_id, file_id, etag in PrintablesUpload.objects.filter(project_id__in=counted).values_list(
		"project_id", "printables_file_id", "etag"
	):
		held.setdefault(project_id, set()).add((file_id, etag))
	short = sorted(pid for pid in counted if listed[pid] - held.get(pid, set()))
	# At least one listed file uploaded in its current version, all of them
	# included.
	started = {pid for pid in counted if listed[pid] & held.get(pid, set())}
	finalized = finalized_project_ids(short)
	missing = {}
	for project in (
		Project.objects.filter(id__in=short).exclude(id__in=finalized)
		.select_related("owner__hackclub_profile").order_by("id")
	):
		missing.setdefault(project.owner, []).append(project)
	reachable = [owner for owner in missing if _slack_id(owner)]
	# Per person, over the same projects, Slack or not, finalized included:
	# an owner counts once every one of their counted projects is complete.
	owners = dict(Project.objects.filter(id__in=counted).values_list("id", "owner_id"))
	owners_short = {owners[pid] for pid in short}
	owner_total = len(set(owners.values()))
	owners_complete = owner_total - len(owners_short)
	# And once any one of them has some of its files uploaded.
	owners_started = len({owners[pid] for pid in started})
	used = [listings[model_id].fetched_at for model_id in model_ids if model_id in listings]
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
		"owners_total": owner_total,
		"owners_complete": owners_complete,
		"owners_percent": round(100 * owners_complete / owner_total) if owner_total else None,
		"started": len(started),
		"started_percent": round(100 * len(started) / total) if total else None,
		"owners_started": owners_started,
		"owners_started_percent": round(100 * owners_started / owner_total) if owner_total else None,
		"not_looked_up": unlisted,
		"oldest_listing": min(used, default=None),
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
	if check is None or check.finished_at is None:
		return "Wait for the check to finish first."
	# A stopped check looked up only some projects, so the DMs would go out
	# on stale lists for the rest.
	if check.cancelled:
		return "That check was stopped before it finished. Run a new check to remind owners."
	state = summary()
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
