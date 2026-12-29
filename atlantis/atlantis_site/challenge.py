"""Streaks, savers, elimination and what an hour is worth.

weeks.py says when a week runs; this says what happened inside one. Nothing in
here is a cached verdict — a user's standing is recomputed from timelapses and
saver credits every time it is asked for, so a saver bought ten minutes ago
counts and no scheduled job has to have run for a page to be right.
WeekOutcome rows record that a week closed (and that its DM went out); they are
never consulted for whether it was met, only for an organizer's override.

Three numbers come out of here and they are deliberately different things:

  credited hours   tracked time plus saver hours, against the weekly five. What
                   the streak and elimination are judged on, and it uses
                   *tracked* time because internal timelapse review runs days
                   behind and a week has to settle on Sunday night. Weeks 1
                   and 2 are the exception: ten across the pair will do. Time
                   in the two hours after a week closes (weeks.buffer_bounds)
                   goes to that week if it closed short, else to the next.
                   Time a reviewer cuts doesn't come back off the week it was
                   logged in. Instead it is owed as *makeup* on top of the
                   five in the week the cut was made, once that week's cuts
                   pass an hour — or in the week after, if the owner chose
                   that (MakeupDeferral; see makeup_minutes_by_week).
  printer hours    five per week survived, and no more however long you worked.
                   Forty of them is exactly every week. That bar is on logged
                   time; what the end of the program judges is *shipped* and
                   *finalized* time recorded inside the weeks (see
                   shipped_ledger), as one total however it's spread across
                   them: all forty shipped to pass, all forty finalized, with
                   the streak kept, to claim a printer.
  pearls           paid at T3 finalization off *approved* time, split across
                   the weeks the work was done in. Nothing to do with either
                   bar; see payout_breakdown.
"""

from dataclasses import dataclass, field
from decimal import Decimal, ROUND_HALF_UP

from django.db import transaction
from django.db.models import Count, F, IntegerField, Sum
from django.db.models.functions import Coalesce
from django.utils import timezone

from . import weeks
from .models import (
	CHALLENGE_BASE_PEARLS_PER_HOUR, CHALLENGE_BONUS_PEARLS_PER_HOUR,
	PAYOUT_MULTIPLIER_DEFAULT, PEARLS_PER_HOUR, HourRemoval, Item, MakeupDeferral, PearlBracket,
	FinalWeekExtension, PrepWeeksExtension, SaverCredit, Ship, Timelapse, TimelapseRemoval, WeekOutcome,
)


# The key the prep bucket goes under in every {week: minutes} map here. None,
# not 0: a week index is 1-based and "no week" has to be unmistakable.
PREP = None

# Cuts adding up to an hour or less in a week are forgiven. Past that, the
# whole amount is owed on top of the week's five, and the owner is told.
MAKEUP_THRESHOLD_MINUTES = 60

# A life preserver (streak saver) can be bought on credit by someone with this
# much time through lapse review, owing at most LOAN_MAX_SAVERS of them at once.
LOAN_MIN_APPROVED_MINUTES = 20 * 60
LOAN_MAX_SAVERS = 5

# Fresh tracked time a reship needs on lapses no ship has taken yet: two hours,
# less a minute of grace, since tracked time is floored to the minute and
# 119.5 minutes already reads as "2h" on the project page.
RESHIP_MIN_TRACKED_MINUTES = 119


def _logged_timelapses(user):
	"""Every recording of this user's that counts as logged work.

	Attached to a journal, because taping it into the book is what logging is —
	a Lookout session that was recorded and abandoned is not work anyone
	claimed. On a project that still exists, so hours can't be banked and the
	evidence then deleted.

	`at` is when the work happened: recorded_at, falling back to when the
	journal was written for legacy Lookout rows that never recorded one.
	"""
	return _all_logged_timelapses().filter(owner=user)


def _all_logged_timelapses():
	"""_logged_timelapses, for everyone at once."""
	return (
		Timelapse.objects
		.filter(journal__isnull=False, journal__project__deleted=False)
		.annotate(at=Coalesce("recorded_at", "journal__created_at"))
	)


def extension_days(user):
	"""Days an organizer added to this user's last week, or 0."""
	return (
		FinalWeekExtension.objects.filter(user=user).values_list("days", flat=True).first() or 0
	)


def prep_extension_days(user):
	"""Days an organizer added to this user's prep weeks after the program, or 0."""
	return (
		PrepWeeksExtension.objects.filter(user=user).values_list("days", flat=True).first() or 0
	)


def shipping_closes_at(user):
	"""When shipping closes for this user, both their extensions counted."""
	return weeks.shipping_closes_at(extension_days(user), prep_extension_days(user))


def extension_days_by_user():
	"""{user id: days} for everyone with an extension on the last week."""
	return dict(FinalWeekExtension.objects.values_list("user", "days"))


def tracked_seconds_by_week(user, extra=None):
	"""_bucket_by_week over everything this user logged.

	Bucketed in Python rather than SQL so that weeks.week_for stays the single
	answer to which week a moment is in — the boundaries are local midnights in
	a zone the database isn't told about, and a second implementation of that
	in SQL is a second thing to get wrong across the DST change. `extra` is
	their extension_days, looked up if not given.
	"""
	if extra is None:
		extra = extension_days(user)
	return _bucket_by_week(_logged_timelapses(user).values_list("at", "tracked_seconds"), extra)


def _all_shipped_timelapses():
	"""Logged recordings on a ship that wasn't rejected, for everyone.

	A rejected ship keeps its journals, so its time can never be shipped
	again; everything else on a ship — in review, sent back for changes or
	finalized — counts as shipped.
	"""
	return (
		_all_logged_timelapses()
		.filter(journal__ship__isnull=False)
		.exclude(journal__ship__status=Ship.ShipStatus.REJECTED)
		# A locked project is one a reviewer shut down; what's on it counts
		# towards the streak like any logged time, but not towards a printer.
		.exclude(journal__project__locked=True)
	)


def shipped_ledger(user=None, extensions=None):
	"""{user id: ({week: shipped seconds}, {week: finalized seconds})}.

	What the end of the program is judged on: time on shipped journals, by
	the challenge week it was recorded in, less what a timelapse reviewer cut
	from it — unless that week's cuts come to an hour or less, which are
	forgiven, as the streak forgives them (_cut_forgiven). Prep time, before week 1 or after the last week, is in
	no week and so counts for nothing here, however much of it there is. Time
	in the buffer after a week goes to that week, since a session that ran
	past midnight was that week's work. Nothing on a locked project counts
	(_all_shipped_timelapses). Someone with an extension has their last week
	cut at their own end. `user` narrows it to one person. `extensions` is
	extension_days_by_user(), for a caller that has already read it.
	"""
	timelapses = _all_shipped_timelapses()
	if user is not None:
		timelapses = timelapses.filter(owner=user)
	if extensions is not None:
		extra = extensions
	else:
		rows = FinalWeekExtension.objects.all()
		if user is not None:
			rows = rows.filter(user=user)
		extra = dict(rows.values_list("user", "days"))
	removed = _removed_seconds(timelapses)
	# {owner: {week: [shipped tracked, shipped cut, finalized tracked, finalized cut]}}
	sums = {}
	rows = timelapses.values_list("pk", "owner", "at", "tracked_seconds", "journal__ship__status")
	for pk, owner, at, seconds, status in rows:
		days = extra.get(owner, 0)
		index = weeks.buffer_week(at, days) or weeks.week_for(at, days)
		if index is None:
			continue
		seconds = seconds or 0
		cut = min(removed.get(pk, 0), seconds)
		week = sums.setdefault(owner, {}).setdefault(index, [0, 0, 0, 0])
		week[0] += seconds
		week[1] += cut
		if status == Ship.ShipStatus.FINALIZED:
			week[2] += seconds
			week[3] += cut
	out = {}
	for owner, by_week in sums.items():
		shipped, finalized = out.setdefault(owner, ({}, {}))
		for index, (tracked, cut, final_tracked, final_cut) in by_week.items():
			# Judged on everything shipped from the week, so finalizing some of
			# it can't change whether its cuts are forgiven.
			forgiven = _cut_forgiven(cut)
			shipped[index] = tracked - (0 if forgiven else cut)
			finalized[index] = final_tracked - (0 if forgiven else final_cut)
	return out


def _cut_forgiven(cut_seconds):
	"""Whether a week's lapse review cuts are let go: an hour or less of them,
	the same grace the streak gives before any makeup is owed. Past that, all
	of it counts, as all of it is owed there."""
	return cut_seconds // 60 <= MAKEUP_THRESHOLD_MINUTES


@dataclass
class ShippedRecording:
	"""One recording on one of a user's ships, and whether it counts towards
	the forty: what an organizer reads to square someone's own sum with the
	shipped panel. Organizer-only, since it shows review cuts."""
	timelapse_id: int
	at: object
	project: str
	ship_id: int
	ship_status: str
	week: object  # index, or None
	tracked_seconds: int
	cut_seconds: int
	# Empty when it counts, else why it doesn't.
	excluded: str
	dated_by_journal: bool
	# Its week's cuts came to an hour or less, so this one's is let go.
	cut_forgiven: bool = False

	@property
	def counted_seconds(self):
		if self.excluded:
			return 0
		return self.tracked_seconds - (0 if self.cut_forgiven else self.cut_seconds)

	@property
	def at_display(self):
		return _local_display(self.at, "%a %b %-d, %-I:%M %p")

	@property
	def tracked_display(self):
		return format_minutes(self.tracked_seconds // 60)

	@property
	def cut_display(self):
		return format_minutes(self.cut_seconds // 60)

	@property
	def counted_display(self):
		return format_minutes(self.counted_seconds // 60)


def shipped_recordings(user, extra=None):
	"""(rows, totals) for every recording on this user's ships, oldest first.

	Rows are ShippedRecording. Totals, in seconds: "tracked" (what adding up
	their shipped journals gives them), "counted" (what shipped_ledger counts
	before savers, removals and the cap), "cut" (cuts that count against
	them), "cut forgiven" (cuts let go under the hour-a-week grace), and one
	"not counted: ..." entry per reason. Deleted projects are left out, as
	they are everywhere. `extra` is their extension_days, looked up if not
	given.
	"""
	if extra is None:
		extra = extension_days(user)
	timelapses = (
		_logged_timelapses(user)
		.filter(journal__ship__isnull=False)
		.select_related("journal__ship", "journal__project")
		.order_by("at", "pk")
	)
	cuts = _removed_seconds(timelapses)
	rows, totals = [], {"tracked": 0, "counted": 0, "cut": 0, "cut forgiven": 0}
	for t in timelapses:
		ship, project = t.journal.ship, t.journal.project
		seconds = t.tracked_seconds or 0
		cut = min(cuts.get(t.pk, 0), seconds)
		week = weeks.buffer_week(t.at, extra) or weeks.week_for(t.at, extra)
		if ship.status == Ship.ShipStatus.REJECTED:
			excluded = "rejected ship"
		elif project.locked:
			excluded = "locked project"
		elif week is None:
			excluded = "recorded before week 1" if weeks.is_prep(t.at) else f"recorded after week {weeks.week_count()}"
		else:
			excluded = ""
		row = ShippedRecording(
			timelapse_id=t.pk, at=t.at, project=project.title, ship_id=ship.id,
			ship_status=ship.get_status_display(), week=week, tracked_seconds=seconds,
			cut_seconds=0 if excluded else cut, excluded=excluded,
			dated_by_journal=t.recorded_at is None,
		)
		rows.append(row)
	# The grace is per week, so it can only be decided once every row is in.
	week_cuts = {}
	for row in rows:
		if not row.excluded:
			week_cuts[row.week] = week_cuts.get(row.week, 0) + row.cut_seconds
	for row in rows:
		row.cut_forgiven = not row.excluded and _cut_forgiven(week_cuts[row.week])
		totals["tracked"] += row.tracked_seconds
		if row.excluded:
			key = f"not counted: {row.excluded}"
			totals[key] = totals.get(key, 0) + row.tracked_seconds
		else:
			totals["cut forgiven" if row.cut_forgiven else "cut"] += row.cut_seconds
			totals["counted"] += row.counted_seconds
	return rows, totals


def unshipped_minutes(user, extra=None):
	"""Minutes from inside the weeks this user has logged and not shipped:
	what shipping now would add to the forty, before the cap. `extra` is their
	extension_days, looked up if not given."""
	return sum(unshipped_seconds_by_week(user, extra).values()) // 60


def unshipped_seconds_by_week(user, extra=None):
	"""{week: seconds} of this user's time from inside the weeks that no ship
	has taken yet — what shipping now would add to shipped_ledger.

	Counted the way shipped_ledger counts it: approved time, by the week it was
	recorded in, buffer time to the week just closed, and the last week cut at
	this person's own end. Only journals with no ship: one on a rejected ship
	stays there and can't be shipped again, and a locked project can't be
	shipped at all.
	"""
	timelapses = (
		_logged_timelapses(user)
		.filter(journal__ship__isnull=True)
		.exclude(journal__project__locked=True)
	)
	if extra is None:
		extra = extension_days(user)
	removed = _removed_seconds(timelapses)
	out = {}
	for pk, at, seconds in timelapses.values_list("pk", "at", "tracked_seconds"):
		index = weeks.buffer_week(at, extra) or weeks.week_for(at, extra)
		if index is None:
			continue
		out[index] = out.get(index, 0) + max((seconds or 0) - removed.get(pk, 0), 0)
	return out


def _removed_seconds(timelapses):
	"""{timelapse id: seconds a timelapse reviewer cut from it}, over `timelapses`."""
	return dict(
		TimelapseRemoval.objects
		.filter(session__in=timelapses.values("pk"))
		.values_list("session")
		.order_by()
		.annotate(total=Sum(F("end_seconds") - F("start_seconds"), output_field=IntegerField()))
	)


def _bucket_by_week(rows, extra=0):
	"""({week index or PREP: seconds}, {week index: seconds in its buffer})
	from (moment, seconds) pairs, for someone with `extra` days on the last
	week.

	Buffer time is kept apart because which week it belongs to depends on the
	hours, not the clock; _settle_buffers hands it out. Seconds rather than
	minutes so that split doesn't round a minute away.
	"""
	totals, buffered = {}, {}
	for at, seconds in rows:
		index = weeks.buffer_week(at, extra)
		if index is not None:
			buffered[index] = buffered.get(index, 0) + (seconds or 0)
			continue
		key = PREP if weeks.is_prep(at) else weeks.week_for(at, extra)
		totals[key] = totals.get(key, 0) + (seconds or 0)
	return totals, buffered


def _credited(tracked_minutes, saver_hours, removed_hours):
	"""Minutes a week is judged on: logged plus saved, less what an organizer
	took off it, and never below nothing."""
	return max(tracked_minutes + (saver_hours - removed_hours) * 60, 0)


def _settle_buffers(tracked, savers, overrides, buffer=True, makeup=None, removed=None, extra=0):
	"""{week index or PREP: tracked minutes}, each week's buffer handed out.

	`tracked` is _bucket_by_week's pair. A buffer goes to the week that just
	closed if, without it, that week was short of its own five — so a session
	that ran past midnight can still save it — and to the week after if it
	wasn't. Oldest first, since a buffer that went forward counts towards the
	next week's five when its own buffer is decided.

	A grace week is judged on its own five here, not the pair's ten: either way
	the time stays inside the pair, so the pair's total is the same.

	buffer=False puts every buffer where the calendar does, as though there
	were none — what rescued_by_buffer compares against.

	`makeup` is makeup_minutes_by_week's map: a week owing makeup is short
	until its five *and* the makeup are in. `removed` is
	removed_hours_by_week's.
	"""
	makeup = makeup or {}
	removed = removed or {}
	seconds, buffered = tracked
	seconds = dict(seconds)
	for index in sorted(buffered):
		credited = _credited(seconds.get(index, 0) // 60, savers.get(index, 0), removed.get(index, 0))
		override = overrides.get(index, "")
		met = override == WeekOutcome.Override.PASS or (
			override != WeekOutcome.Override.FAIL
			and credited >= weeks.WEEKLY_MINUTES + makeup.get(index, 0)
		)
		if buffer and not met:
			target = index
		elif index < weeks.week_count():
			target = index + 1
		else:
			# After the last week: wherever the calendar puts it, as it would
			# have without a buffer.
			target = weeks.week_for(weeks.buffer_bounds(index, extra)[0], extra)
		seconds[target] = seconds.get(target, 0) + buffered[index]
	return {key: total // 60 for key, total in seconds.items()}


def saver_hours_by_week(user):
	"""{week index: hours} credited by savers, bought or granted.

	One row is one hour, so this is a count and not a sum of quantities.
	"""
	return dict(
		SaverCredit.objects.filter(user=user)
		.values_list("week_index")
		.order_by()
		.annotate(hours=Count("id"))
	)


def removed_hours_by_week(user):
	"""{week index: hours} organizers took off this user's weeks."""
	return dict(
		HourRemoval.objects.filter(user=user)
		.values_list("week_index")
		.order_by()
		.annotate(hours=Sum("hours"))
	)


def _makeup_week(moment):
	"""The week a cut made at `moment` is owed in, or None.

	The week it was made in. A cut made in prep is owed in week 1, the first
	week there is. One made after the last week is owed nowhere, since there
	is no week left to make it up in.
	"""
	if weeks.is_prep(moment):
		return 1
	return weeks.week_for(moment)


def _makeup_rows():
	"""Removals that count toward makeup, on recordings that still count as logged.

	A cut on a project that was deleted afterwards isn't owed: the time it was
	cut from no longer counts for anything either.
	"""
	return TimelapseRemoval.objects.filter(
		counts_toward_makeup=True,
		session__journal__isnull=False,
		session__journal__project__deleted=False,
	)


def _bucket_makeup(rows):
	"""{week index: makeup minutes} from (created_at, seconds) pairs.

	A week whose cuts add up to MAKEUP_THRESHOLD_MINUTES or less owes nothing.
	"""
	seconds = {}
	for created_at, removed in rows:
		index = _makeup_week(created_at)
		if index is not None:
			seconds[index] = seconds.get(index, 0) + (removed or 0)
	return {
		index: total // 60
		for index, total in seconds.items()
		if total // 60 > MAKEUP_THRESHOLD_MINUTES
	}


def _defer_makeup(cut, deferred, credited):
	"""(owed, moved) from {week cut in: minutes}, the weeks moved on and
	{week index: credited minutes}.

	`owed` is {week index: minutes owed on top of its five}; `moved` is
	{week index: minutes of its own cuts it handed to the week after}. A
	deferral on the last week moves nothing, since there's no week after it.

	Only what the week hasn't already made up moves. Whatever was credited in
	it past its five and anything carried into it counts against its own
	makeup first, so someone who did the makeup before choosing to move it
	(or before an organizer moved it for them) isn't asked for it twice. That
	is judged live, so the amount moved shrinks as the week fills up.
	"""
	owed, moved = {}, {}
	for index in sorted(cut):
		minutes = cut[index]
		if index in deferred and index < weeks.week_count():
			carried = moved.get(index - 1, 0)
			surplus = max(credited.get(index, 0) - weeks.WEEKLY_MINUTES - carried, 0)
			kept = min(minutes, surplus)
			if minutes > kept:
				moved[index] = minutes - kept
				owed[index + 1] = owed.get(index + 1, 0) + minutes - kept
			minutes = kept
		if minutes:
			owed[index] = owed.get(index, 0) + minutes
	return owed, moved


def _makeup(user):
	"""This user's (makeup_cut_by_week, deferred_makeup_weeks) pair, which
	_build_standing settles with _defer_makeup once it knows the hours."""
	return makeup_cut_by_week(user), deferred_makeup_weeks(user)


def makeup_cut_by_week(user):
	"""{week index: minutes} of makeup made by cuts in that week.

	Where it's owed is up to the owner (makeup_minutes_by_week); this is what
	the week's deflations came to, whichever week ends up paying for them.
	"""
	return _bucket_makeup(
		_makeup_rows().filter(session__owner=user).values_list(
			"created_at", F("end_seconds") - F("start_seconds"),
		)
	)


def deferred_makeup_weeks(user):
	"""The weeks whose makeup this user chose to make up in the week after."""
	return set(MakeupDeferral.objects.filter(user=user).values_list("week_index", flat=True))


def makeup_minutes_by_week(user):
	"""{week index: minutes} this user owes on top of that week's five.

	Only weeks over the threshold appear, moved on a week where the owner
	chose that. This is recomputed live like everything else here, so a cut a
	reviewer lead later removes stops being owed straight away.
	"""
	return {
		week.index: week.makeup_minutes
		for week in standing(user).weeks
		if week.makeup_minutes
	}


def _overrides(user):
	return {
		row.week_index: row
		for row in WeekOutcome.objects.filter(user=user)
	}


@dataclass
class Week:
	"""One week's standing, as a page would show it."""
	index: int
	tracked_minutes: int = 0
	saver_hours: int = 0
	removed_hours: int = 0
	closed: bool = False
	current: bool = False
	# Closed, but its buffer hasn't: what's recorded now can still meet it.
	buffer_open: bool = False
	override: str = ""
	# Weeks 1 and 2, and 7 and 8, are judged as pairs (weeks.GRACE_PAIRS).
	# For a week in a pair, grace_minutes is what the whole pair has credited
	# and grace_open says one of them hasn't closed yet.
	grace: bool = False
	grace_minutes: int = 0
	grace_open: bool = False
	# Cut time owed on top of the five, and for a grace week what the whole
	# pair owes between them (makeup_minutes_by_week).
	makeup_minutes: int = 0
	grace_makeup_minutes: int = 0
	# This week's own makeup the owner moved to next week, and last week's
	# they moved into this one (MakeupDeferral). The carried part is already
	# inside makeup_minutes; the deferred part is in next week's.
	deferred_makeup_minutes: int = 0
	carried_makeup_minutes: int = 0
	# Whether the owner chose next week for this week's makeup, which holds
	# even once the week has made it all up and nothing is left to move.
	makeup_deferred: bool = False
	# Days an organizer added to this person's last week. Carried on every
	# week, but weeks.py only ever moves the last one with it.
	extension_days: int = 0

	@property
	def saver_minutes(self):
		return self.saver_hours * 60

	@property
	def credited_minutes(self):
		"""Time logged plus time bought, less what an organizer removed, which
		is what the five is judged on."""
		return _credited(self.tracked_minutes, self.saver_hours, self.removed_hours)

	@property
	def own_required_minutes(self):
		"""This week's five plus whatever it owes in makeup."""
		return weeks.WEEKLY_MINUTES + self.makeup_minutes

	@property
	def grace_required_minutes(self):
		"""The pair's ten plus whatever the pair owes in makeup."""
		return weeks.grace_minutes(self.index) + self.grace_makeup_minutes

	@property
	def required_minutes(self):
		"""What the bar is out of: the pair's ten for a grace week, else five,
		plus any makeup owed."""
		return self.grace_required_minutes if self.grace else self.own_required_minutes

	@property
	def bar_makeup_minutes(self):
		"""The makeup inside required_minutes: the pair's for a grace week."""
		return self.grace_makeup_minutes if self.grace else self.makeup_minutes

	@property
	def makeup_display(self):
		return format_minutes(self.makeup_minutes)

	@property
	def bar_makeup_display(self):
		return format_minutes(self.bar_makeup_minutes)

	@property
	def own_makeup_minutes(self):
		"""Makeup from this week's own cuts, wherever the owner put it."""
		return self.makeup_minutes - self.carried_makeup_minutes + self.deferred_makeup_minutes

	@property
	def own_makeup_display(self):
		return format_minutes(self.own_makeup_minutes)

	@property
	def deferred_makeup_display(self):
		return format_minutes(self.deferred_makeup_minutes)

	@property
	def carried_makeup_display(self):
		return format_minutes(self.carried_makeup_minutes)

	@property
	def can_defer_makeup(self):
		"""Whether the owner can still choose which week this week's makeup is
		owed in: only while it's running, and not in the last week."""
		return (
			self.current and self.index < weeks.week_count()
			and bool(self.own_makeup_minutes)
		)

	@property
	def progress_minutes(self):
		"""What the bar is filled with, against required_minutes."""
		return self.grace_minutes if self.grace else self.credited_minutes

	@property
	def met(self):
		"""Whether the hours are there — an organizer's word beats the sum.

		Five in the week always does it. A grace week is also met once the
		pair has its ten between them, so a light week 1 is carried by a heavy
		week 2 and the other way round.
		"""
		if self.override == WeekOutcome.Override.PASS:
			return True
		if self.override == WeekOutcome.Override.FAIL:
			return False
		if self.credited_minutes >= self.own_required_minutes:
			return True
		return self.grace and self.grace_minutes >= self.grace_required_minutes

	@property
	def missed(self):
		"""Only a week that is over can be missed; a live one is just unfinished.

		Nor is one whose buffer is still open, which can still fill it. A grace
		week isn't missed until the whole pair has closed: week 1 short is
		still recoverable all through week 2.
		"""
		return (
			self.closed and not self.met and not self.buffer_open
			and not (self.grace and self.grace_open)
		)

	@property
	def pending(self):
		"""Closed short, but waiting on its buffer or the rest of its grace pair."""
		return self.closed and not self.met and not self.missed

	@property
	def shortfall_minutes(self):
		"""Minutes that would make this week met.

		For a grace week that's whichever is nearer — its own five, or the
		pair's ten — so a saver is never sold for an hour the pair didn't need.
		"""
		if self.met:
			return 0
		short = self.own_required_minutes - self.credited_minutes
		if self.grace:
			short = min(short, self.grace_required_minutes - self.grace_minutes)
		return max(short, 0)

	@property
	def left_minutes(self):
		"""What the bar still needs, which is what a page says is "to go"."""
		return max(self.required_minutes - self.progress_minutes, 0)

	@property
	def done(self):
		"""The bar is full. For a grace week that's the pair's ten, not met."""
		if self.override:
			return self.met
		return self.progress_minutes >= self.required_minutes

	@property
	def shortfall_hours(self):
		"""Saver hours needed to rescue this week, rounding a part-hour up."""
		return -(-self.shortfall_minutes // 60)

	@property
	def percent(self):
		"""How full the weekly bar is, 0-100 and never over."""
		return min(round(self.progress_minutes / self.required_minutes * 100), 100)

	@property
	def progress_display(self):
		return format_minutes(self.progress_minutes)

	@property
	def left_display(self):
		return format_minutes(self.left_minutes)

	@property
	def required_hours(self):
		return self.required_minutes // 60

	@property
	def base_required_hours(self):
		"""The bar before makeup: the pair's ten for a grace week, else five."""
		return (weeks.grace_minutes(self.index) if self.grace else weeks.WEEKLY_MINUTES) // 60

	@property
	def required_display(self):
		"""The bar's total, worded: "5 hours", or "6h 30m" once makeup is owed."""
		if self.required_minutes % 60:
			return format_minutes(self.required_minutes)
		hours = self.required_hours
		return f"{hours} hour{'' if hours == 1 else 's'}"

	@property
	def grace_due_later(self):
		"""A grace week before the last: its countdown isn't when the ten are due."""
		return self.grace and self.index != weeks.grace_pair(self.index)[-1]

	@property
	def grace_deadline(self):
		"""When the pair's ten are actually due — the last grace week's end."""
		return weeks.deadline(weeks.grace_pair(self.index)[-1], self.extension_days)

	@property
	def grace_deadline_display(self):
		return _local_display(self.grace_deadline, "%a %b %-d, %-I:%M %p")

	@property
	def grace_label(self):
		""""weeks 7 and 8", the way a sentence names the pair."""
		return "weeks " + " and ".join(str(i) for i in weeks.grace_pair(self.index))

	@property
	def credited_display(self):
		return format_minutes(self.credited_minutes)

	@property
	def shortfall_display(self):
		return format_minutes(self.shortfall_minutes)

	@property
	def tracked_display(self):
		return format_minutes(self.tracked_minutes)

	@property
	def label(self):
		return weeks.week_label(self.index, self.extension_days)

	@property
	def deadline(self):
		return weeks.deadline(self.index, self.extension_days)

	@property
	def extended(self):
		"""This person's own deadline on it is later than everyone else's."""
		return self.deadline != weeks.deadline(self.index)

	@property
	def deadline_display(self):
		""""Sun 11:59 PM", in the program's zone — TIME_ZONE is UTC, so a
		template's |date would print Monday morning."""
		return _local_display(self.deadline, "%a %-I:%M %p")

	@property
	def deadline_day(self):
		""""Sunday", or whichever day an extended week closes on."""
		return _local_display(self.deadline, "%A")


@dataclass
class Standing:
	"""Everything about where one user is in the program."""
	weeks: list = field(default_factory=list)
	prep_minutes: int = 0
	started: bool = False
	ended: bool = False
	# Ended, and the buffer after the last week has closed too, so no week
	# can still be met or missed (weeks.settled_at).
	settled: bool = False
	# Days an organizer added to this person's last week (FinalWeekExtension).
	extension_days: int = 0
	# shipped_ledger's pair for this user, in seconds by week.
	shipped_seconds: dict = field(default_factory=dict)
	finalized_seconds: dict = field(default_factory=dict)

	@property
	def current(self):
		return next((w for w in self.weeks if w.current), None)

	@property
	def missed(self):
		"""Closed weeks that weren't met, oldest first."""
		return [w for w in self.weeks if w.missed]

	@property
	def earliest_missed(self):
		return self.missed[0] if self.missed else None

	@property
	def eliminated(self):
		"""Out of the program: any week has closed without its five hours.

		Derived, never stored. Buying enough savers for every missed week puts
		this back to False the instant the last one is paid for.
		"""
		return bool(self.missed)

	@property
	def survived(self):
		"""Closed weeks that were met — each one worth five printer hours."""
		return [w for w in self.weeks if w.closed and w.met]

	@property
	def printer_minutes(self):
		"""Progress towards the printer: five hours a week, capped at the total.

		A week credits its five whether it was met with logged time or rescued
		with savers, and credits no more than five however much was really
		logged. The week in progress counts what's in it so far so the bar
		moves with the work — but not while eliminated, when nothing banks
		until the missed weeks are paid for.
		"""
		banked = len(self.survived) * weeks.WEEKLY_MINUTES
		if not self.eliminated:
			# A grace week waiting on its pair counts what it has, like the
			# live one does, so week 1's bar doesn't empty at midnight.
			for week in self.weeks:
				if week.current or week.pending:
					banked += min(week.credited_minutes, weeks.WEEKLY_MINUTES)
		return min(banked, weeks.printer_hours() * 60)

	@property
	def printer_hours(self):
		return self.printer_minutes // 60

	@property
	def printer_percent(self):
		return min(round(self.printer_minutes / (weeks.printer_hours() * 60) * 100), 100)

	def _counted_minutes(self, seconds):
		"""Printer minutes from {week: seconds} of shipped or finalized time.

		One total across the weeks, however it's spread: ten hours shipped from
		week 3 and none from week 4 is ten hours, the same as five and five. The
		streak is what asks for five a week, and it's judged on logged time
		separately. Only the total is capped, at the forty.

		Saver hours count, and hours an organizer removed come off, each on its
		own week before anything is added up. A week an organizer passed counts
		at least its five, shipped or not.
		"""
		# In seconds until the end, so the total is rounded down to the minute
		# once rather than once a week.
		total = 0
		for week in self.weeks:
			credited = max(
				seconds.get(week.index, 0) + (week.saver_hours - week.removed_hours) * 3600, 0
			)
			if week.override == WeekOutcome.Override.PASS:
				credited = max(credited, weeks.WEEKLY_MINUTES * 60)
			total += credited
		return min(total // 60, weeks.printer_hours() * 60)

	@property
	def shipped_printer_minutes(self):
		return self._counted_minutes(self.shipped_seconds)

	@property
	def finalized_printer_minutes(self):
		return self._counted_minutes(self.finalized_seconds)

	@property
	def shipped_printer_hours(self):
		return self.shipped_printer_minutes // 60

	@property
	def finalized_printer_hours(self):
		return self.finalized_printer_minutes // 60

	@property
	def prep_display(self):
		"""Time logged in the prep weeks, before week 1 and after the last
		week alike — the same bucket the flat rate pays on."""
		return format_minutes(self.prep_minutes)

	@property
	def shipped_printer_display(self):
		return format_minutes(self.shipped_printer_minutes)

	@property
	def finalized_printer_display(self):
		return format_minutes(self.finalized_printer_minutes)

	@property
	def shipped_left_display(self):
		return format_minutes(weeks.printer_hours() * 60 - self.shipped_printer_minutes)

	@property
	def shipped_percent(self):
		return min(round(self.shipped_printer_minutes / (weeks.printer_hours() * 60) * 100), 100)

	@property
	def all_shipped(self):
		return self.shipped_printer_minutes >= weeks.printer_hours() * 60

	@property
	def all_finalized(self):
		return self.finalized_printer_minutes >= weeks.printer_hours() * 60

	@property
	def passed(self):
		"""Passed the program: every week is settled, the streak held, and all
		forty hours from inside the weeks are shipped.

		Settled rather than merely ended: in the two hours of buffer after the
		last week, someone short on it isn't out *yet*, and would read as
		passed until 2am.
		"""
		return self.settled and not self.eliminated and self.all_shipped

	@property
	def printer_unlocked(self):
		"""Still in the program with all forty hours from inside the weeks
		finalized — what a printer needs, once the program is over."""
		return not self.eliminated and self.all_finalized

	@property
	def can_claim_printer(self):
		"""Buying opens once every week is settled (weeks.settled_at) and every
		hour is finalized. Not at the end of the program itself: until the
		last buffer closes, someone who is about to be out still isn't."""
		return self.settled and self.printer_unlocked

	@property
	def saver_hours_needed(self):
		"""Savers needed to rescue the earliest missed week and get back in.

		When that's a grace week, the pair missed together and is rescued
		together, so it's what both need — that pair's, not any other's.
		"""
		week = self.earliest_missed
		if week is None:
			return 0
		if week.grace:
			pair = weeks.grace_pair(week.index)
			return sum(w.shortfall_hours for w in self.missed if w.index in pair)
		return week.shortfall_hours

	@property
	def saver_hours_outstanding(self):
		"""Savers that would rescue every missed week — the most worth buying.

		Past this, a missed-week saver has nowhere to go, so the shop refuses
		the order rather than taking pearls for hours that can't be applied.
		"""
		return sum(week.shortfall_hours for week in self.missed)


def standing(user, now=None):
	"""Where `user` stands right now — the one entry point everything reads."""
	return _build_standing(now=now or timezone.now(), **_standing_inputs(user))


def _standing_inputs(user):
	"""Everything _build_standing needs to know about one user, by argument
	name: all of standing()'s queries and none of its arithmetic."""
	extra = extension_days(user)
	return {
		"tracked": tracked_seconds_by_week(user, extra),
		"savers": saver_hours_by_week(user),
		"overrides": {index: row.override for index, row in _overrides(user).items()},
		"makeup": _makeup(user),
		"removed": removed_hours_by_week(user),
		"shipped": shipped_ledger(user, {user.pk: extra}).get(user.pk),
		"extra": extra,
	}


def standings(now=None):
	"""{user id: Standing} for everyone who has logged time or held a saver.

	The same answer standing() gives, in three queries rather than three per
	user, for the pages that need the whole field at once. Anyone who has done
	neither is left out: they have no hours to judge, and counting every
	account that ever signed in would have every week "missed" by people who
	never started.
	"""
	tracked, savers, overrides, makeup, removed, extensions = _ledger()
	return _standings_for(
		tracked.keys() | savers.keys(), tracked, savers, overrides, makeup, removed, extensions, now,
	)


def standings_for(user_ids, now=None):
	"""{user id: Standing} for exactly these users, in three queries.

	Unlike standings(), someone who has logged nothing still gets a row — the
	empty one standing() would have given them.
	"""
	tracked, savers, overrides, makeup, removed, extensions = _ledger()
	return _standings_for(user_ids, tracked, savers, overrides, makeup, removed, extensions, now)


def rescued_by_buffer(now=None):
	"""{user id: (standing, without)} for everyone the buffer keeps in.

	`standing` is where they are; `without` is where they'd be had every
	buffer gone by the calendar, which has them out. The weeks it saved are
	the ones `without` has missed and `standing` doesn't.

	A buffer still open is judged on what's in it so far, as though it had
	closed now. Left open, every week that closed short would be pending
	rather than missed, and so read as saved by a buffer with nothing in it.
	"""
	now = now or timezone.now()
	tracked, savers, overrides, makeup, removed, extensions = _ledger()
	calendars = _Calendars(now)
	rescued = {}
	for owner in tracked.keys() | savers.keys():
		extra = extensions.get(owner, 0)
		args = (
			tracked.get(owner, ({}, {})), savers.get(owner, {}), overrides.get(owner, {}),
			now, {**calendars[extra], "buffering": None},
		)
		owed = makeup.get(owner)
		taken = removed.get(owner)
		state = _build_standing(*args, makeup=owed, removed=taken, extra=extra)
		if state.eliminated:
			continue
		without = _build_standing(*args, buffer=False, makeup=owed, removed=taken, extra=extra)
		if without.eliminated:
			rescued[owner] = (state, without)
	return rescued


def _ledger():
	"""Everyone's (_bucket_by_week pair, {week: saver hours}, {week: override},
	_makeup's (cut, deferred) pair, {week: removed hours}), each keyed by user
	id, and {user id: extension days}."""
	extensions = extension_days_by_user()
	rows = {}
	for owner, at, seconds in _all_logged_timelapses().values_list("owner", "at", "tracked_seconds"):
		rows.setdefault(owner, []).append((at, seconds))
	tracked = {
		owner: _bucket_by_week(pairs, extensions.get(owner, 0)) for owner, pairs in rows.items()
	}

	savers = {}
	for owner, index, hours in (
		SaverCredit.objects.values_list("user", "week_index")
		.order_by()
		.annotate(hours=Count("id"))
	):
		savers.setdefault(owner, {})[index] = hours

	taken = {}
	for owner, index, hours in (
		HourRemoval.objects.values_list("user", "week_index")
		.order_by()
		.annotate(hours=Sum("hours"))
	):
		taken.setdefault(owner, {})[index] = hours

	overrides = {}
	for owner, index, value in WeekOutcome.objects.values_list("user", "week_index", "override"):
		overrides.setdefault(owner, {})[index] = value

	cuts = {}
	for owner, created_at, removed in _makeup_rows().values_list(
		"session__owner", "created_at", F("end_seconds") - F("start_seconds"),
	):
		cuts.setdefault(owner, []).append((created_at, removed))
	deferred = {}
	for owner, index in MakeupDeferral.objects.values_list("user", "week_index"):
		deferred.setdefault(owner, set()).add(index)
	makeup = {
		owner: (_bucket_makeup(rows), deferred.get(owner, set()))
		for owner, rows in cuts.items()
	}

	return tracked, savers, overrides, makeup, taken, extensions


def _standings_for(user_ids, tracked, savers, overrides, makeup, removed, extensions, now):
	now = now or timezone.now()
	calendars = _Calendars(now)
	shipped = shipped_ledger(extensions=extensions)
	return {
		owner: _build_standing(
			tracked.get(owner, ({}, {})), savers.get(owner, {}), overrides.get(owner, {}), now,
			calendars[extensions.get(owner, 0)], makeup=makeup.get(owner),
			removed=removed.get(owner), shipped=shipped.get(owner),
			extra=extensions.get(owner, 0),
		)
		for owner in user_ids
	}


def _calendar(now, extra=0):
	"""The parts of a Standing that are the same for everyone at `now` with
	`extra` days on their last week.

	Worked out once per page rather than once per user: on the pages that
	build the whole field, recomputing the week boundaries for every row was
	most of the time spent.
	"""
	return {
		"closed": set(weeks.closed_weeks(now, extra)),
		"live": weeks.current_week(now, extra),
		"buffering": weeks.buffer_week(now, extra),
		"grace": weeks.grace_pairs(),
		"started": weeks.has_started(now),
		"ended": weeks.has_ended(now, extra),
		"settled": weeks.has_settled(now, extra),
	}


class _Calendars(dict):
	"""_calendar at one `now`, by extension days, each worked out once: the
	whole field shares a handful, almost everyone the one with no extension."""

	def __init__(self, now):
		super().__init__()
		self.now = now

	def __missing__(self, extra):
		self[extra] = _calendar(self.now, extra)
		return self[extra]


def _build_standing(
	tracked, savers, overrides, now, calendar=None, buffer=True, makeup=None, removed=None,
	shipped=None, extra=0,
):
	"""A Standing from one user's _bucket_by_week pair, {week: saver hours},
	{week: override}, _makeup's (cut, deferred) pair, {week: removed hours},
	shipped_ledger pair and extension days. buffer=False judges it as though
	there were no buffer after each week. `calendar` has to be the one for
	`extra`."""
	shipped_seconds, finalized_seconds = shipped or ({}, {})
	cut, deferred = makeup or ({}, set())
	removed = removed or {}
	# What each week has credited by the calendar, before any buffer is
	# handed out: a buffer is placed by what the week owes, so it can't also
	# decide how much of the makeup moves.
	credited = {
		index: _credited(tracked[0].get(index, 0) // 60, savers.get(index, 0), removed.get(index, 0))
		for index in cut
	}
	makeup, moved = _defer_makeup(cut, deferred, credited)
	calendar = calendar or _calendar(now, extra)
	closed = calendar["closed"]
	live = calendar["live"]
	buffering = calendar["buffering"] if buffer else None
	tracked = _settle_buffers(tracked, savers, overrides, buffer, makeup, removed, extra)
	# Each grace pair's totals, keyed by every week in it, as Week fields.
	# A week in no pair gets none of them and keeps the defaults.
	grace = {}
	for pair in calendar["grace"]:
		pool = {
			"grace": True,
			"grace_minutes": sum(
				_credited(tracked.get(i, 0), savers.get(i, 0), removed.get(i, 0)) for i in pair
			),
			"grace_makeup_minutes": sum(makeup.get(i, 0) for i in pair),
			"grace_open": any(i not in closed or i == buffering for i in pair),
		}
		grace.update(dict.fromkeys(pair, pool))

	return Standing(
		weeks=[
			Week(
				index=index,
				tracked_minutes=tracked.get(index, 0),
				saver_hours=savers.get(index, 0),
				removed_hours=removed.get(index, 0),
				closed=index in closed,
				current=index == live,
				buffer_open=index == buffering,
				override=overrides.get(index, ""),
				makeup_minutes=makeup.get(index, 0),
				**grace.get(index, {}),
				deferred_makeup_minutes=moved.get(index, 0),
				carried_makeup_minutes=moved.get(index - 1, 0),
				makeup_deferred=index in deferred and index < weeks.week_count(),
				extension_days=extra,
			)
			for index in range(1, weeks.week_count() + 1)
		],
		prep_minutes=tracked.get(PREP, 0),
		started=calendar["started"],
		ended=calendar["ended"],
		settled=calendar["settled"],
		extension_days=extra,
		shipped_seconds=shipped_seconds,
		finalized_seconds=finalized_seconds,
	)


# ---- gates ---------------------------------------------------------------

# What someone who's been dropped is told, wherever the deck or the shop says so.
def elimination_reason(user, now=None, state=None):
	"""Why this user is out of the program, or "" if they aren't. `state` is
	their standing, for a caller that has already worked it out.

	Being out is a status, not a wall: journaling and shipping stay open so the
	pearls for the savers can still be earned. Empty before the program opens,
	when nothing can have been missed yet.
	"""
	state = state or standing(user, now)
	if not state.started or not state.eliminated:
		return ""

	week = state.earliest_missed
	hours = state.saver_hours_needed
	if week.grace:
		closed = (
			f"{week.grace_label} ended at {format_minutes(week.grace_minutes)} "
			f"of {weeks.grace_minutes(week.index) // 60}h"
		)
	else:
		closed = (
			f"{week.label.lower()} ended at {format_minutes(week.credited_minutes)} "
			f"of {weeks.WEEKLY_HOURS}h"
		)
	return (
		f"You're out of the program: {closed}. {hours} missed-week "
		f"saver{'s' if hours != 1 else ''} get{'' if hours != 1 else 's'} you back in, "
		"and you can still journal and ship to earn them."
	)


def shipping_blocked_reason(user, now=None, resubmitting=False):
	"""Why shipping is closed to this user, or "".

	Only the end of the prep weeks after the program closes it
	(weeks.shipping_closes_at), later for someone an organizer gave more prep
	weeks or whose last week an organizer extended past it. Being out doesn't: shipping is the only way to
	earn pearls, and savers cost pearls, so blocking it would leave someone
	with an empty wallet no way back in.

	Nor does it close for `resubmitting`, a ship a reviewer sent back for
	changes: that's work shipped in time, waiting on a fix, and closing the
	door on it would strand its hours short of finalized for good.
	"""
	if resubmitting:
		return ""
	if weeks.has_started(now) and (now or timezone.now()) >= shipping_closes_at(user):
		return (
			"The eight weeks and the prep weeks after them are over, so shipping "
			"is closed. A ship sent back for changes can still be resubmitted."
		)
	return ""


def project_creation_blocked_reason(user, now=None):
	"""Why this user can't start a project now, or "": not once shipping has
	closed for them, since a new one could never be shipped."""
	if weeks.has_started(now) and (now or timezone.now()) >= shipping_closes_at(user):
		return "Atlantis is over, so new projects can't be started."
	return ""


def _local_display(moment, fmt):
	return moment.astimezone(weeks.zone()).strftime(fmt)


def format_minutes(minutes):
	minutes = int(minutes or 0)
	return f"{minutes // 60}h {minutes % 60}m"


# ---- savers --------------------------------------------------------------

class SaverError(Exception):
	"""A saver can't be applied, with a sentence saying why."""


def target_week(user, kind, now=None, state=None):
	"""Which week a saver of `kind` would land on, or raise SaverError.

	The current-week saver wants a week in progress; the missed-week saver
	wants the oldest week that closed short. Neither invents one. `state` is
	the user's standing, for a caller that has already worked it out.
	"""
	state = state or standing(user, now)
	if kind == Item.Kind.SAVER_CURRENT:
		live = state.current
		if live is None:
			if not state.started:
				raise SaverError("The challenge weeks haven't started yet.")
			raise SaverError("The challenge weeks are over.")
		return live.index
	if kind == Item.Kind.SAVER_PAST:
		week = state.earliest_missed
		if week is None:
			raise SaverError("You haven't missed a week, so there's nothing to restore.")
		return week.index
	raise SaverError("That item isn't a streak saver.")


@transaction.atomic
def apply_saver(user, kind, hours=1, order=None, now=None):
	"""Credit `hours` saver hours and return the week index each one landed on.

	The missed-week saver re-picks its target for every hour: rescuing a week
	that was three short with five savers spends three on it and rolls the
	other two onto the next missed week, which is what someone buying five at
	once plainly means. The current-week saver stays on the live week
	throughout.
	"""
	if hours < 1:
		raise SaverError("Quantity must be at least one.")

	# Read once, then each hour is added to what was read and the weeks judged
	# again, rather than asking the database to hand back what was just written.
	now = now or timezone.now()
	inputs = _standing_inputs(user)
	savers = inputs["savers"]
	applied = []
	for _ in range(hours):
		index = target_week(user, kind, state=_build_standing(now=now, **inputs))
		savers[index] = savers.get(index, 0) + 1
		applied.append(index)

	SaverCredit.objects.bulk_create([
		SaverCredit(
			user=user,
			week_index=index,
			source=SaverCredit.Source.PURCHASE,
			order=order,
		)
		for index in applied
	])
	return applied


def grant_saver_hours(user, week_index, hours, granted_by, note=""):
	"""An organizer putting hours on a week by hand."""
	SaverCredit.objects.bulk_create([
		SaverCredit(
			user=user,
			week_index=week_index,
			source=SaverCredit.Source.ADMIN,
			granted_by=granted_by,
			note=note,
		)
		for _ in range(hours)
	])


def remove_hours(user, week_index, hours, removed_by, note=""):
	"""An organizer taking hours off a week by hand."""
	return HourRemoval.objects.create(
		user=user,
		week_index=week_index,
		hours=hours,
		removed_by=removed_by,
		note=note,
	)


# ---- loans ---------------------------------------------------------------

def approved_minutes(user):
	"""Minutes of this user's logged time that lapse review has signed off.

	Tracked time on reviewed recordings, minus what the reviewer cut. A
	recording still waiting in the queue counts for nothing here: loan
	eligibility is a matter of trust, and this is the time that has been checked.
	"""
	reviewed = _logged_timelapses(user).filter(journal__timelapse_review__isnull=False)
	tracked = reviewed.aggregate(total=Sum("tracked_seconds"))["total"] or 0
	removed = TimelapseRemoval.objects.filter(session__in=reviewed).aggregate(
		total=Sum(F("end_seconds") - F("start_seconds"), output_field=IntegerField())
	)["total"] or 0
	return max(tracked - removed, 0) // 60


def loan_eligible(user):
	return approved_minutes(user) >= LOAN_MIN_APPROVED_MINUTES


def loan_limit(user, item):
	"""How far below zero `user` may take their balance to buy `item`.

	Only life preservers can be bought on credit, and at most LOAN_MAX_SAVERS
	of them can be owed at once. A balance already below zero has used up part
	of that, which the caller covers by comparing against the balance after
	the purchase.
	"""
	if not item.is_saver or not loan_eligible(user):
		return 0
	return LOAN_MAX_SAVERS * item.cost


# ---- pearls --------------------------------------------------------------

def _approved_seconds_by_week(journals):
	"""{week or PREP: approved seconds} for a set of journals.

	Approved, not tracked: this feeds pearls, and time a timelapse reviewer cut
	is not paid for. Removals hang off a review's individual recordings, so each
	recording's approved time is its own — which is what lets the total be split
	by *when each recording was made* rather than smeared over the journal.
	"""
	removed = dict(
		TimelapseRemoval.objects
		.filter(review__journal__in=journals)
		.values_list("session")
		.order_by()
		.annotate(total=Sum(F("end_seconds") - F("start_seconds"), output_field=IntegerField()))
	)

	totals = {}
	rows = (
		Timelapse.objects.filter(journal__in=journals)
		.annotate(at=Coalesce("recorded_at", "journal__created_at"))
		.values_list("id", "at", "tracked_seconds")
	)
	for pk, at, seconds in rows:
		approved = max((seconds or 0) - removed.get(pk, 0), 0)
		if not approved:
			continue
		key = PREP if weeks.is_prep(at) else weeks.week_for(at)
		totals[key] = totals.get(key, 0) + approved
	return totals


def _apportion(total, shares):
	"""Split `total` across `shares` in proportion, losing nothing.

	Largest remainder: floor every share, then hand the leftover out to whoever
	was rounded down hardest. Without it a payout would quietly shrink by a few
	minutes each time it was split. A tie goes to the key that comes first in
	`shares`, as it does in the review page's preview.
	"""
	weight = sum(shares.values())
	if not weight or total <= 0:
		return {}

	exact = {key: total * value / weight for key, value in shares.items()}
	out = {key: int(value) for key, value in exact.items()}
	left = total - sum(out.values())
	for key in sorted(exact, key=lambda k: exact[k] - out[k], reverse=True)[:left]:
		out[key] += 1
	return out


def timeline_key(key):
	"""Sort key putting prep first, then the weeks in order."""
	return -1 if key is PREP else key


def split_payout_minutes(payout_minutes, approved):
	"""{week or PREP: minutes} of a payout, in proportion to `approved`.

	The buckets go in timeline order so a tie in the split lands on the same
	bucket whichever order the recordings were read in, and on the one the
	review page's preview gives it to.
	"""
	ordered = {key: approved[key] for key in sorted(approved, key=timeline_key)}
	return _apportion(int(payout_minutes), ordered)


def _pearl_minutes(minutes, rate, multiplier):
	"""Pearl-minutes: what `minutes` at `rate` per hour is worth, times 60.

	Exact, since rates and the multiplier are exact decimals. Pricing adds
	these up and divides by 60 once, so no line loses the minutes past its
	last six-minute mark and a half pearl lands exactly on .5.
	"""
	return Decimal(minutes) * Decimal(rate) * Decimal(multiplier)


def round_pearls(pearl_minutes):
	"""A payout's pearl-minutes as whole pearls: to the nearest, a half up."""
	return int((pearl_minutes / 60).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


@dataclass
class PayoutLine:
	"""One row of the breakdown a reviewer sees before they finalize."""
	week: object  # a week index, or PREP
	minutes: int
	rate: Decimal
	pearls: Decimal

	@property
	def label(self):
		if self.week is PREP:
			return "Prep weeks"
		return f"Week {self.week}"

	@property
	def is_prep(self):
		return self.week is PREP


def payout_breakdown(journals, payout_minutes, multiplier=PAYOUT_MULTIPLIER_DEFAULT, brackets=None):
	"""What `payout_minutes` of work on `journals` is worth, and why.

	The reviewer types one number for a whole ship, and that ship can cover work
	from the prep weeks and several challenge weeks at three different rates. So
	the minutes are handed out across the weeks the work was actually recorded
	in, in proportion to each week's approved time, and each week's share is
	then priced on its own terms:

	  prep            the flat rate, as it always was
	  first five      whatever is left of that week's base-rate allowance
	  everything else the bonus rate

	`brackets` is {week: minutes already paid at base rate}; leaving it out
	prices the ship as though nothing had been paid yet, which is what the
	preview on an unfinalized ship wants. Returns (pearls, lines, drawn), where
	`drawn` is the base-rate minutes this payout would consume per week — what
	the caller writes back to PearlBracket when it commits.
	"""
	brackets = brackets or {}
	approved = _approved_seconds_by_week(journals)
	if not approved:
		return 0, [], {}

	split = split_payout_minutes(payout_minutes, approved)

	total = Decimal(0)
	lines = []
	drawn = {}

	# Prep first, then weeks in order: the breakdown reads as a timeline.
	for key in sorted(split, key=lambda k: -1 if k is PREP else k):
		minutes = split[key]
		if minutes <= 0:
			continue

		if key is PREP:
			value = _pearl_minutes(minutes, PEARLS_PER_HOUR, multiplier)
			total += value
			pearls = value / 60
			lines.append(PayoutLine(PREP, minutes, PEARLS_PER_HOUR, pearls))
			continue

		room = max(weeks.WEEKLY_MINUTES - brackets.get(key, 0), 0)
		base_minutes = min(minutes, room)
		bonus_minutes = minutes - base_minutes
		if base_minutes:
			drawn[key] = base_minutes

		for rate, part in (
			(CHALLENGE_BASE_PEARLS_PER_HOUR, base_minutes),
			(CHALLENGE_BONUS_PEARLS_PER_HOUR, bonus_minutes),
		):
			if not part:
				continue
			value = _pearl_minutes(part, rate, multiplier)
			total += value
			pearls = value / 60
			lines.append(PayoutLine(key, part, rate, pearls))

	# Every line is priced on its exact minutes and the total is rounded once,
	# so splitting a payout across weeks and rates can't cost the shipper
	# anything: it pays what the whole is worth, to the nearest pearl.
	return round_pearls(total), lines, drawn


def brackets_for(user):
	"""{week: minutes already paid at the base rate} for this user."""
	return dict(
		PearlBracket.objects.filter(user=user).values_list("week_index", "minutes_paid")
	)


def draw_brackets(user, drawn):
	"""Record base-rate minutes a finalized payout just consumed.

	Called inside the finalization transaction; the rows are locked by the same
	select_for_update that holds the profile, so two ships finalizing at once
	can't both spend the same allowance.
	"""
	# Weeks nobody has drawn from yet get their row first, so that every one of
	# them is there to be locked below.
	PearlBracket.objects.bulk_create(
		[PearlBracket(user=user, week_index=index) for index in sorted(drawn)],
		ignore_conflicts=True,
	)
	rows = _locked_brackets(user, drawn)
	for row in rows:
		row.minutes_paid = min(row.minutes_paid + drawn[row.week_index], weeks.WEEKLY_MINUTES)
	PearlBracket.objects.bulk_update(rows, ["minutes_paid"])


def _locked_brackets(user, drawn):
	"""This user's rows for the weeks in `drawn`, locked, in week order."""
	return list(
		PearlBracket.objects.select_for_update()
		.filter(user=user, week_index__in=list(drawn)).order_by("week_index")
	)


def release_brackets(user, drawn):
	"""Give back base-rate minutes a finalization drew (see draw_brackets),
	for a finalization that has been undone.

	Ships finalized since keep the rate they were paid at: they were priced
	against the allowance as it stood, and repricing them would move pearls
	nobody is undoing.
	"""
	rows = _locked_brackets(user, drawn)
	for row in rows:
		row.minutes_paid = max(row.minutes_paid - drawn[row.week_index], 0)
	PearlBracket.objects.bulk_update(rows, ["minutes_paid"])


def drawn_from_breakdown(breakdown):
	"""{week: base-rate minutes} a finalization drew, rebuilt from the payout
	breakdown its audit entry recorded (PayoutLine as {"week": label,
	"minutes", "rate"}).

	The base-rate lines of a breakdown are exactly what payout_breakdown
	returned as `drawn`; prep lines draw on no allowance.
	"""
	drawn = {}
	for line in breakdown:
		label = str(line.get("week", ""))
		if not label.startswith("Week ") or Decimal(str(line.get("rate"))) != CHALLENGE_BASE_PEARLS_PER_HOUR:
			continue
		index = int(label.removeprefix("Week "))
		drawn[index] = drawn.get(index, 0) + int(line.get("minutes", 0))
	return drawn
