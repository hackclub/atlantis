"""Request changes on the T1 and T2 ships whose Printables page has no STEP file.

An organizer starts a sweep from the projects page. It works through the two
queues as they stood when it started, one Printables lookup at a time with a
pause between them so Printables doesn't take the burst for abuse, and sends
each ship without a STEP file back to its owner for changes, the way a reviewer
asking for changes does: the ship keeps its lapses, and resubmitting it puts it
back in the T1 queue. The owner is DM'd why. Nothing is posted in the review
checkpoint channel, and no review is recorded: the request is the organizer's,
written up as an internal comment on the ship and in the audit log.

Finalized ships and the T3 queue are never touched, nor are projects an
organizer has exempted, nor T1 ships still held for timelapse review.

The progress is a StepSweep row. A sweep runs on a thread of the web worker
that started it; if that worker goes away mid-sweep, the heartbeat goes stale
and the next look at the progress picks the sweep up where it stopped.
"""

import logging
import threading
import time
import uuid
from datetime import timedelta

import requests
from django.conf import settings
from django.db import close_old_connections, connection, connections, transaction
from django.db.models import Q
from django.utils import timezone

from .models import AuditLog, InternalComment, Ship, StepSweep
from .views import helpers

logger = logging.getLogger(__name__)

# The queues a sweep goes through. Nothing outside them is ever changed by it.
SWEPT_STATUSES = (Ship.ShipStatus.T1_QUEUE, Ship.ShipStatus.T2_QUEUE)
# How long a running sweep may go without a heartbeat before it counts as
# stopped and can be picked up again. Longer than any wait inside it, the
# longest being a DM waiting out Slack rate limits.
STALE_AFTER = timedelta(minutes=10)
# A rate-limited lookup waits this long and tries again, a few times, before
# the ship is counted as one that couldn't be checked.
RATE_LIMIT_WAIT = 60
RATE_LIMIT_TRIES = 3
# How many times a DM Slack rate limits is tried again, waiting as long as
# Slack asks each time. The lookups already space the DMs out, so this only
# matters when the rest of the site is busy on Slack at the same moment.
DM_RATE_LIMIT_RETRIES = 5


def delay_seconds():
	"""The pause between two Printables lookups."""
	return getattr(settings, "STEP_SWEEP_DELAY_SECONDS", 3)


def current():
	"""The sweep still running, or None."""
	return StepSweep.objects.filter(finished_at__isnull=True).first()


def latest():
	return StepSweep.objects.first()


def is_stale(sweep):
	return sweep.heartbeat_at is None or sweep.heartbeat_at < timezone.now() - STALE_AFTER


def progress(sweep):
	"""What the progress bar shows, as JSON-ready values."""
	if sweep is None:
		return {"running": False}
	return {
		"id": sweep.id,
		"running": sweep.finished_at is None,
		"cancelled": sweep.cancelled,
		"total": len(sweep.ship_ids),
		"processed": sweep.processed,
		"changes_requested": sweep.changes_requested,
		"kept": sweep.kept,
		"skipped": sweep.skipped,
		"failed": sweep.failed,
		"started_at": sweep.started_at.isoformat(),
		"finished_at": sweep.finished_at.isoformat() if sweep.finished_at else None,
	}


def queued_ship_ids():
	return list(
		Ship.objects.filter(status__in=SWEPT_STATUSES).order_by("id").values_list("id", flat=True)
	)


def start(organizer):
	"""Start a sweep over the queues as they are now, or return the one running."""
	with transaction.atomic():
		# One at a time: two sweeps would only ask Printables everything twice.
		running = StepSweep.objects.select_for_update().filter(finished_at__isnull=True).first()
		if running:
			return running, False
		sweep = StepSweep.objects.create(started_by=organizer, ship_ids=queued_ship_ids())
	resume(sweep)
	return sweep, True


def cancel(sweep):
	StepSweep.objects.filter(pk=sweep.pk, finished_at__isnull=True).update(
		finished_at=timezone.now(), cancelled=True
	)


def resume(sweep):
	"""Run the sweep on a thread of its own, unless something already is.

	Claiming it is one conditional update, so two requests that both find it
	stale can't both set it going.
	"""
	runner = uuid.uuid4().hex
	now = timezone.now()
	claimed = StepSweep.objects.filter(
		pk=sweep.pk, finished_at__isnull=True,
	).filter(
		# Never claimed yet, or its runner has gone quiet.
		Q(runner="") | Q(heartbeat_at__lt=now - STALE_AFTER)
	).update(runner=runner, heartbeat_at=now)
	if not claimed:
		return False
	if getattr(settings, "RUN_BACKGROUND_INLINE", False):
		run(sweep.pk, runner)
	else:
		# Its own thread rather than the background pool: a sweep takes minutes,
		# and the pool is what sends everyone's Slack DMs in the meantime.
		threading.Thread(target=_run_logged, args=(sweep.pk, runner), daemon=True).start()
	return True


def _run_logged(sweep_id, runner):
	try:
		run(sweep_id, runner)
	except Exception:
		logger.exception("STEP sweep %s crashed", sweep_id)
	finally:
		connections.close_all()


def _still_mine(sweep_id, runner, **changes):
	"""Write changes and a fresh heartbeat; False once the sweep isn't ours to run."""
	return bool(StepSweep.objects.filter(
		pk=sweep_id, runner=runner, finished_at__isnull=True,
	).update(heartbeat_at=timezone.now(), **changes))


def run(sweep_id, runner):
	sweep = StepSweep.objects.select_related("started_by").get(pk=sweep_id)
	organizer = sweep.started_by
	counts = {"changes_requested": sweep.changes_requested, "kept": sweep.kept, "skipped": sweep.skipped, "failed": sweep.failed}
	first = True
	for index in range(sweep.processed, len(sweep.ship_ids)):
		if not first:
			time.sleep(delay_seconds())
		first = False
		# A sweep runs for minutes, so a connection the database dropped meanwhile
		# is replaced. Not inside a transaction, which is only ever a test's.
		if not connection.in_atomic_block:
			close_old_connections()
		outcome = check_ship(sweep.ship_ids[index], organizer, sweep_id, runner)
		if outcome is None:
			return
		counts[outcome] += 1
		if not _still_mine(sweep_id, runner, processed=index + 1, **counts):
			return
	_still_mine(sweep_id, runner, finished_at=timezone.now())
	if counts["changes_requested"]:
		from .views.admin.queue import forget_pending_counts
		forget_pending_counts()


def sweepable(ship):
	"""Whether the sweep may send this ship back as it stands now."""
	if ship.status not in SWEPT_STATUSES or ship.project.step_exempt:
		return False
	# Held out of the T1 queue until its lapses are reviewed, and the models
	# refuse to move it out of T1 before then.
	return ship.status != Ship.ShipStatus.T1_QUEUE or ship.timelapse_cleared


def check_ship(ship_id, organizer, sweep_id, runner):
	"""Look one ship up and request changes on it if it has no STEP file.

	Returns "changes_requested", "kept" (checked, and it has one), "skipped"
	(passed over without a check) or "failed", or None when the sweep was
	cancelled or taken over while this waited on Printables.
	"""
	ship = Ship.objects.select_related("project", "project__owner__hackclub_profile").filter(pk=ship_id).first()
	if ship is None or not sweepable(ship):
		return "skipped"

	model_id = helpers.printables_model_id(ship.project.printablesUrl)
	if model_id:
		for attempt in range(RATE_LIMIT_TRIES):
			try:
				has_step = helpers.printables_has_step(helpers.get_model_info(model_id, fresh=True))
				break
			except helpers.PrintablesModelMissing:
				has_step = False
				break
			except requests.HTTPError as exc:
				limited = exc.response is not None and exc.response.status_code == 429
				if not limited or attempt == RATE_LIMIT_TRIES - 1:
					logger.warning("STEP sweep couldn't look up ship %s: %s", ship_id, exc)
					return "failed"
				if not _still_mine(sweep_id, runner):
					return None
				time.sleep(RATE_LIMIT_WAIT)
			except Exception as exc:
				logger.warning("STEP sweep couldn't look up ship %s: %s", ship_id, exc)
				return "failed"
	else:
		has_step = False

	if has_step:
		return "kept"

	with transaction.atomic():
		# Checked again under the lock: a reviewer may have decided it, or an
		# organizer exempted it, while Printables was being asked.
		ship = Ship.objects.select_for_update().select_related("project").get(pk=ship_id)
		if not sweepable(ship):
			return "skipped"
		# Cancelled while this ship was being looked up: decide nothing more.
		if not StepSweep.objects.filter(pk=sweep_id, runner=runner, finished_at__isnull=True).exists():
			return None
		previous_status = ship.status
		ship.status = Ship.ShipStatus.CHANGES_REQUESTED
		ship.save(update_fields=["status"])
		InternalComment.objects.create(
			ship=ship,
			author=organizer,
			text="Changes requested automatically: no STEP file on the Printables page.",
		)
		AuditLog.objects.create(
			actor=organizer,
			action="step_sweep_changes",
			target=f"Ship #{ship.id} ({ship.project.title})"[:255],
			metadata={
				"sweep_id": sweep_id,
				"ship_id": ship.id,
				"project_id": ship.project_id,
				"previous_status": previous_status,
				"printables_model_id": model_id or "",
			},
		)

	dm_owner(ship.project, organizer, sweep_id)
	return "changes_requested"


def dm_owner(project, organizer, sweep_id):
	"""DM the owner why their ship was sent back.

	Sent here on the sweep's thread rather than the background pool, so a
	rate limit can be waited out. One that still doesn't go is logged and left
	in the audit log, so whoever ran the check can tell the owner another way.
	"""
	profile = getattr(project.owner, "hackclub_profile", None)
	slack_id = profile.slack_id if profile else ""
	sent = slack_id and helpers.send_slack_dm(
		f"Changes have been requested on your project <https://atlantis.hackclub.com/projects/{project.id}|{project.title}> "
		"because its Printables page doesn't have a STEP file. It hasn't been rejected: every Atlantis project needs "
		"a .step export on Printables so the model can be opened in any CAD program. Add one to your Printables "
		"page, then resubmit the project from its page and it'll go back into the T1 queue.",
		slack_id,
		rate_limit_retries=DM_RATE_LIMIT_RETRIES,
	)
	if sent:
		return
	logger.error("STEP sweep %s couldn't DM the owner of project %s", sweep_id, project.id)
	AuditLog.objects.create(
		actor=organizer,
		action="step_sweep_dm_failed",
		target=f"Project #{project.id} ({project.title})"[:255],
		metadata={
			"sweep_id": sweep_id,
			"project_id": project.id,
			"reason": "no Slack account" if not slack_id else "Slack refused the DM",
		},
	)
