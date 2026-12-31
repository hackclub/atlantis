"""Submitting a finalized ship to the YSWS Project Submission table.

This is the last step of the pipeline: once a T3 reviewer approves a ship, the
project it belongs to becomes one record in Hack Club HQ's Airtable, and that
record is what pays the shipper. It happens once per ship and never before
finalization.

Two things about it are worth knowing before changing anything here.

The override-hours justification is the whole audit trail. HQ reads Airtable's
"Automation - Unified Justification", which is defined as *our* override
justification whenever we set one — so if the internal timelapse review cut time
out of somebody's hours, the only place that ever becomes visible outside
Atlantis is this field. The T2 reviewer's own words open it, verbatim; the
timelapse reviewer's justification, the timelapse links, the removed ranges,
and the reason each range was removed are appended below them.

None of the shipper's personal data is stored. Their address and birthday come
from HCA at submission time, go straight into the request, and are not written
to our database — the same rule the rest of the app follows.
"""

import logging

from django.conf import settings
from django.core.files.storage import default_storage
from django.db.models import Q
from django.utils import timezone

from . import airtable
from .airtable import AirtableError, AirtableUnknownOutcome
from .hca import IdentityUnavailable, extract_addresses, extract_birthdate, fetch_userinfo, select_address
from .models import AirtableSubmission, Ship, T3

logger = logging.getLogger(__name__)

# The column names in the YSWS Project Submission table, keyed by what this app
# calls them. Airtable writes fail on an unknown field name, so a rename over
# there is a one-line fix here.
FIELDS = {
	"code": "Code URL",
	"demo": "Playable URL",
	"first_name": "First Name",
	"last_name": "Last Name",
	"email": "Email",
	"screenshot": "Screenshot",
	"description": "Description",
	"address_line_1": "Address (Line 1)",
	"address_line_2": "Address (Line 2)",
	"city": "City",
	"state": "State / Province",
	"country": "Country",
	"zip": "ZIP / Postal Code",
	"birthday": "Birthday",
	"override_hours": "Optional - Override Hours Spent",
	"override_justification": "Optional - Override Hours Spent Justification",
}

TIMELAPSE_HEADING = "[TIMELAPSE AUDIT]"

# What a review argument is when the caller hasn't looked it up. None can't say
# that, because it is the answer for a ship with no such review.
_LOOK_UP = object()


class NotFinalized(Exception):
	"""A ship was handed to the submitter before a T3 reviewer approved it."""


def _hours(minutes):
	"""Minutes as hours to one decimal place — the precision of the Airtable column."""
	return round((minutes or 0) / 60, 1)


def _display_hours(minutes):
	minutes = minutes or 0
	return f"{minutes // 60}h {minutes % 60}m"


def latest_t2(ship):
	return ship.t2_reviews.order_by("-id").first()


def airtable_screenshot(ship, t2, t3):
	"""The screenshot HQ gets: the one the approving T3 reviewer chose for
	Airtable, else the latest T2 reviewer's, else the project's own."""
	return (
		(t3.airtable_screenshot if t3 else "")
		or (t2.airtable_screenshot if t2 else "")
		or ship.project.image_url
	)


def approving_t3(ship):
	"""The T3 review that finalized the ship, which is where the hours to submit
	come from. Falls back to the most recent T3 so a ship finalized some other
	way still submits something rather than nothing."""
	return (
		ship.t3_reviews.filter(decision=T3.Decision.APPROVE).order_by("-id").first()
		or ship.t3_reviews.order_by("-id").first()
	)


def download_url(value):
	"""A URL Airtable's own fetcher can reach for one of our stored files.

	Uploads are object keys in a private R2 bucket with no public hostname, so
	the link has to be presigned. Anything already absolute — an Onshape share
	link, an externally hosted image — is passed through untouched.
	"""
	if not value:
		return ""
	if value.startswith(("http://", "https://")):
		return value
	try:
		return default_storage.url(value, expire=settings.AIRTABLE_URL_EXPIRE_SECONDS)
	except TypeError:
		# Backends other than S3 (the in-memory one the tests use) take no expiry.
		return default_storage.url(value)


def build_timelapse_audit(ship):
	"""The internal timelapse review of this ship, written out for HQ, with
	what T2 review deducted from its payout (see split_t2_deductions).

	The journals covered are every one the payout covers, not only the ones
	shipped under this ship: a rejected ship pays nothing, so the lapses it
	carried roll forward into the next payout, and HQ needs their evidence next
	to the hours they add. That is every lapse shipped since the project's last
	finalized ship — see payable_journals_for_ship.

	One block per journal: the reviewer's notes on the pass if they left any,
	then every recording attached to it — what the reviewer said that recording
	showed, and the ranges they refused to pay for with the reason for each.
	Recordings with nothing removed are listed too: the links and the reviewer's
	account of them are part of the evidence for the hours whether or not
	anything was cut.

	The links are permalinks: a Lapse timelapse's page, and for the legacy
	Lookout footage the compiled video, which is all that service ever offered.
	A Lapse `playbackUrl` deliberately does not go in here — it is a signed
	redirect that stops working, and this field is read by HQ long after the
	ship is closed.
	"""
	# Imported here: views.admin.review imports this module, so a top-level
	# import of the views package would be circular.
	from .views.helpers import payable_journals_for_ship, t2_deductions_for_ship

	journals = list(
		payable_journals_for_ship(ship).order_by("created_at")
		.select_related("timelapse_review").prefetch_related(
			"timelapses", "timelapses__removals", "timelapse_review__annotations"
		)
	)

	tracked = 0
	removed = 0
	blocks = []
	for journal in journals:
		sessions = list(journal.timelapses.all())
		# Off the prefetched recordings: journal.tracked_display asks again.
		journal_minutes = sum(session.tracked_seconds or 0 for session in sessions) // 60
		lines = [f'"{journal.title}": {_display_hours(journal_minutes)} tracked']
		review = journal.timelapse_review_or_none
		if review and review.internal_notes:
			lines.append(f"  reviewer's notes: {review.internal_notes}")
		descriptions = {
			annotation.session_id: annotation.description
			for annotation in (review.annotations.all() if review else ())
		}
		if not sessions:
			lines.append("  no timelapse attached")
		for session in sessions:
			tracked += session.tracked_seconds or 0
			lines.append(
				f"  [{session.get_source_display()}] {session.watch_url} "
				f"({session.tracked_display} tracked)"
			)
			# What the reviewer said this recording showed. The removals below
			# say what they took off it; this says what they watched.
			if descriptions.get(session.id):
				lines.append(f"    reviewer: {descriptions[session.id]}")
			removals = sorted(session.removals.all(), key=lambda r: r.start_seconds)
			if not removals:
				lines.append("    nothing removed")
			for removal in removals:
				removed += removal.duration_seconds
				# Both timelines: the video range is where to scrub to on the
				# link above, the tracked range is what it cost.
				lines.append(
					f"    removed {removal.video_range_display} on the video "
					f"= {removal.range_display} tracked "
					f"({removal.duration_display}): {removal.reason}"
				)
		blocks.append("\n".join(lines))

	deductions = sum(t2_deductions_for_ship(ship))

	# No "Submitted hours" here: this is the text the T3 reviewer edits before
	# they've set the hours, so build_override_justification adds that line at
	# send time instead.
	summary = [
		f"Tracked by timelapse: {_display_hours(tracked // 60)}",
		f"Removed in internal timelapse review: {_display_hours(removed // 60)}",
		f"Deducted by T2 review: {_display_hours(deductions)}",
	]

	return "\n".join([TIMELAPSE_HEADING, *summary, "", *blocks]).strip()


def build_generated_justification(ship, t2=_LOOK_UP):
	"""The justification as the earlier reviews wrote it, before T3 edits it.

	The T2 reviewer's justification comes first and is copied character for
	character: it is their account of the hours, and nothing here may edit or
	replace it. The timelapse audit is appended below it. This is what the T3
	page starts the reviewer off with; only they can change it.

	The latest T2 review is the one quoted — it is the decision that stands, and
	the same one whose deductions the T3 page shows. Superseded T2 passes stay
	where they already are, in the review history. `t2` is that review, for a
	caller that has already read it.
	"""
	if t2 is _LOOK_UP:
		t2 = latest_t2(ship)
	original = (t2.justification if t2 else "").strip()
	audit = build_timelapse_audit(ship)
	return "\n\n".join(part for part in (original, audit) if part)


def build_override_justification(ship, t2=_LOOK_UP, t3=_LOOK_UP, generated=None):
	"""The full "Optional - Override Hours Spent Justification" for a ship.

	HQ reads this field as the unified justification. It is whatever the
	approving T3 reviewer signed off on, word for word; a ship approved before
	that could be edited sends the generated text instead. Either way the hours
	actually submitted close it, read from the T3 row so they can't disagree
	with the hours column.

	The rest is for a caller that already has it: the reviews latest_t2 and
	approving_t3 return, and build_generated_justification's text.
	"""
	if t3 is _LOOK_UP:
		t3 = approving_t3(ship)
	edited = (t3.justification if t3 else "").strip()
	body = edited or generated
	if body is None:
		body = build_generated_justification(ship, t2)
	if not t3:
		return body
	return "\n\n".join(part for part in (body, f"Submitted hours: {_hours(t3.airtable_time)}") if part)


def build_fields(ship, notes=None):
	"""The Airtable payload for a finalized ship.

	Anything HCA can't tell us (no token on file, identity service down) is left
	out and explained in `notes` rather than blocking the submission: a record
	that exists with a gap in it can be chased, one that was never created
	can't.
	"""
	notes = notes if notes is not None else []
	project = ship.project
	owner = project.owner
	profile = getattr(owner, "hackclub_profile", None)

	# One userinfo call for both claims — the address and the birthday come out
	# of the same response.
	userinfo = {}
	if profile is None:
		notes.append("No Hack Club profile on file: no address or birthday submitted.")
	else:
		try:
			userinfo = fetch_userinfo(profile)
		except IdentityUnavailable as exc:
			notes.append(f"Hack Club Auth unavailable ({exc}): no address or birthday submitted.")

	address = select_address(extract_addresses(userinfo)) or {}
	if userinfo and not address:
		notes.append("Hack Club Auth returned no address for this user.")

	birthday = extract_birthdate(userinfo)
	if userinfo and not birthday:
		# Every token issued before `birthdate` joined HCA_SCOPE lacks the claim,
		# so this clears itself the next time the shipper logs in.
		notes.append(
			"No birthdate from Hack Club Auth. The shipper may need to log in "
			"again to grant the birthdate scope."
		)

	first_name = address.get("first_name") or owner.first_name
	last_name = address.get("last_name") or owner.last_name
	t2, t3 = latest_t2(ship), approving_t3(ship)
	screenshot = download_url(airtable_screenshot(ship, t2, t3))

	fields = {
		FIELDS["code"]: project.printables_canonical_url,
		FIELDS["demo"]: download_url(project.editor_model_url),
		FIELDS["first_name"]: first_name,
		FIELDS["last_name"]: last_name,
		FIELDS["email"]: owner.email,
		FIELDS["screenshot"]: [{"url": screenshot}] if screenshot else [],
		FIELDS["description"]: project.description,
		FIELDS["address_line_1"]: address.get("line_1") or address.get("street_address") or "",
		FIELDS["address_line_2"]: address.get("line_2") or "",
		FIELDS["city"]: address.get("city") or address.get("locality") or "",
		FIELDS["state"]: address.get("state") or address.get("region") or "",
		FIELDS["country"]: address.get("country") or "",
		FIELDS["zip"]: address.get("postal_code") or "",
		FIELDS["birthday"]: birthday,
		FIELDS["override_hours"]: _hours(t3.airtable_time if t3 else 0),
		FIELDS["override_justification"]: build_override_justification(ship, t2, t3),
	}

	# Empty values are dropped rather than sent as "": Airtable's date and
	# attachment columns reject an empty string, and a field we have nothing for
	# is better left untouched than written blank.
	return {
		name: value for name, value in fields.items()
		if value or isinstance(value, (int, float))
	}


def _record_failure(submission, exc, notes):
	"""Mark a submission that definitely created nothing, so it can be retried."""
	submission.status = AirtableSubmission.Status.FAILED
	submission.error = str(exc)
	submission.notes = "\n".join(notes)
	submission.save(
		update_fields=["status", "attempts", "error", "notes", "updated_at"]
	)
	return submission


def submit_ship(ship):
	"""Create the Airtable record for a finalized ship, at most once.

	Safe to call again after a failure and safe to call twice by accident. The
	AirtableSubmission row is the lock: a single conditional UPDATE moves it into
	`sending`, and only the caller that wins that UPDATE sends anything. A ship
	that already has a record_id is never submitted again, which is what stops a
	retried finalization from putting a second copy of the project in front of
	HQ.

	Always returns the submission row — read its status rather than expecting an
	exception. The one exception raised is NotFinalized, which is a programming
	error at the call site.
	"""
	if ship.status != Ship.ShipStatus.FINALIZED:
		raise NotFinalized(
			f"Ship {ship.id} is {ship.get_status_display().lower()}, not finalized"
		)

	Status = AirtableSubmission.Status
	submission, _ = AirtableSubmission.objects.get_or_create(ship=ship)

	# The claim. One UPDATE, so exactly one of two concurrent finalizations of
	# the same ship gets to send the record; the loser reads back what the
	# winner did.
	claimed = AirtableSubmission.objects.filter(
		pk=submission.pk, record_id="", status__in=(Status.PENDING, Status.FAILED)
	).update(status=Status.SENDING, error="", notes="")
	submission.refresh_from_db()
	if not claimed:
		return submission

	submission.attempts += 1
	notes = []
	try:
		record_id = airtable.create_record(build_fields(ship, notes))
	except AirtableUnknownOutcome as exc:
		# Deliberately left in `sending`: we don't know whether the record
		# landed, and retrying is exactly how a duplicate gets made. needs_retry
		# is False for this state, so a person has to look in Airtable.
		logger.error("Airtable submission for ship %s is unresolved: %s", ship.id, exc)
		submission.error = str(exc)
		submission.notes = "\n".join(notes)
		submission.save(update_fields=["attempts", "error", "notes", "updated_at"])
		return submission
	except AirtableError as exc:
		# Missing credentials, or a 4xx/5xx that created nothing. Expected
		# enough not to want a traceback; retryable either way.
		logger.error("Airtable submission for ship %s failed: %s", ship.id, exc)
		return _record_failure(submission, exc, notes)
	except Exception as exc:
		# A bug on our side — the payload couldn't even be built. Nothing was
		# sent, so it stays retryable, but it wants the traceback.
		logger.exception("Airtable submission for ship %s could not be built", ship.id)
		return _record_failure(submission, exc, notes)

	submission.status = Status.SUBMITTED
	submission.record_id = record_id
	submission.error = ""
	submission.notes = "\n".join(notes)
	submission.submitted_at = timezone.now()
	submission.save(update_fields=[
		"status", "record_id", "attempts", "error", "notes", "submitted_at",
		"updated_at",
	])
	return submission


def pending_ships():
	"""Finalized ships that still owe HQ a record — never submitted, or a
	previous attempt failed in a way that is safe to repeat.

	Mirrors AirtableSubmission.needs_retry, so a submission stuck in `sending`
	is left out: nobody knows whether that one landed.
	"""
	Status = AirtableSubmission.Status
	return (
		Ship.objects.filter(status=Ship.ShipStatus.FINALIZED)
		.filter(
			Q(airtable_submission__isnull=True)
			| Q(
				airtable_submission__record_id="",
				airtable_submission__status__in=(Status.PENDING, Status.FAILED),
			)
		)
		.select_related("project", "project__owner", "project__owner__hackclub_profile")
		.order_by("id")
	)
