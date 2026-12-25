from unittest.mock import patch

from django.db import IntegrityError, connection, transaction
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from ..models import (
	AuditLog, Journal, Timelapse, Ship, TimelapseAnnotation,
	TimelapseRemoval, TimelapseReview, first_overlap, format_timecode,
	parse_timecode, tracked_to_video, video_to_tracked,
)
from ..views.admin.timelapse_review import _locked_pending_lapses
from .base import (
	BaseTestCase,
	approve_timelapse,
	grant_perms,
	make_journal,
	make_project,
	make_ship,
	make_lookout,
	make_timelapse,
	make_user,
	message_texts,
	ship_checklist,
	t1_checklist,
)


def describe_all(project, text="watched it, the time is real"):
	"""A description for every Lookout the project has waiting.

	Every recording in a pass needs one before the view will take the pass, so
	a test about ranges would otherwise be a test about descriptions. This says
	"all of them are described" in one line, and the tests that are *about*
	descriptions override or drop entries from it.
	"""
	sessions = Timelapse.objects.filter(
		journal__project=project, journal__timelapse_review__isnull=True
	)
	return {f"description_{session.id}": text for session in sessions}


class TimecodeTests(BaseTestCase):
	def test_parses_the_formats_reviewers_type(self):
		cases = {
			"0:05": 5,
			"0:30": 30,
			"1:05": 65,
			"90:00": 5400,
			"1:30:00": 5400,
			"  2:00  ": 120,
			"45": 45,
		}
		for raw, expected in cases.items():
			with self.subTest(raw=raw):
				self.assertEqual(parse_timecode(raw), expected)

	def test_rejects_unreadable_ranges(self):
		for raw in ("", "abc", "1:90", "1:2:3:4", "-1:00", "1:-5", "٣:٠٠", "1.5", None):
			with self.subTest(raw=raw):
				self.assertIsNone(parse_timecode(raw))

	def test_formats_with_hours_only_when_needed(self):
		self.assertEqual(format_timecode(5), "0:05")
		self.assertEqual(format_timecode(65), "1:05")
		self.assertEqual(format_timecode(5400), "1:30:00")

	def test_video_offsets_convert_to_the_minutes_they_stand_for(self):
		# One second of compiled video is one recorded minute, so the range a
		# reviewer reads off the player is sixty times shorter than its cost.
		self.assertEqual(video_to_tracked(1), 60)
		self.assertEqual(video_to_tracked(parse_timecode("1:11")) - video_to_tracked(
			parse_timecode("0:56")
		), 15 * 60)

	def test_tracked_seconds_convert_back_rounding_up(self):
		self.assertEqual(tracked_to_video(3600), 60)
		# A part-minute still occupies a whole second of footage.
		self.assertEqual(tracked_to_video(3540 + 1), 60)
		self.assertEqual(tracked_to_video(0), 0)
		self.assertEqual(tracked_to_video(-5), 0)

	def test_first_overlap_ignores_adjacent_ranges(self):
		self.assertIsNone(first_overlap([(0, 30), (30, 60)]))
		self.assertIsNone(first_overlap([]))
		self.assertEqual(first_overlap([(0, 40), (30, 60)]), (30, 60))
		# Order of the input doesn't matter.
		self.assertEqual(first_overlap([(30, 60), (0, 40)]), (30, 60))


class VideoLengthTests(BaseTestCase):
	"""How long the page says a compiled video runs.

	The reviewer reads this against the clock in the player, so anything it
	claims that the player contradicts is a bug — and a length short of the
	real one also puts the tail of the footage out of reach of a cut.
	"""

	def setUp(self):
		super().setUp()
		self.project = make_project(make_user("author"), shippable=True)

	def test_length_comes_from_the_screenshots_not_the_credited_time(self):
		"""One shot is one second of video, credited or not."""
		session = make_lookout(self.project, minutes=65, screenshot_count=71)
		self.assertEqual(session.video_seconds, 71)
		self.assertEqual(session.video_duration_display, "1:11")

	def test_a_session_whose_count_never_synced_falls_back_to_tracked_time(self):
		session = make_lookout(self.project, minutes=65, screenshot_count=0)
		self.assertEqual(session.video_seconds, 65)

	def test_a_measured_length_beats_both_estimates(self):
		"""Once something has read the file, the estimate stops being used."""
		session = make_lookout(self.project, minutes=65, screenshot_count=71)
		session.measured_video_seconds = 70
		session.save(update_fields=["measured_video_seconds"])

		self.assertEqual(session.video_seconds, 70)
		self.assertEqual(session.video_duration_display, "1:10")

	def test_a_shorter_measurement_is_still_the_one_that_counts(self):
		"""The file is the authority, even when it undercuts both estimates."""
		session = make_lookout(self.project, minutes=65, screenshot_count=71)
		session.measured_video_seconds = 12
		session.save(update_fields=["measured_video_seconds"])

		self.assertEqual(session.video_seconds, 12)


class TimelapseReviewAccessControlTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		self.project = make_project(make_user("author"))
		self.journal = make_journal(self.project)

	def _urls(self):
		return [
			reverse("timelapse_review_dash"),
			reverse("timelapse_review_project", args=[self.project.id]),
		]

	def test_anonymous_redirected(self):
		for url in self._urls():
			with self.subTest(url=url):
				self.assertEqual(self.client.get(url).status_code, 302)

	def test_regular_user_redirected(self):
		self.client.force_login(make_user("pleb"))
		for url in self._urls():
			with self.subTest(url=url):
				self.assertEqual(self.client.get(url).status_code, 302)

	def test_staff_without_perms_redirected(self):
		staff = make_user("staffonly")
		staff.is_staff = True
		staff.save()
		self.client.force_login(staff)
		for url in self._urls():
			with self.subTest(url=url):
				self.assertEqual(self.client.get(url).status_code, 302)

	def test_project_reviewers_do_not_inherit_it(self):
		"""The whole point of a separate permission — a T1/T2/T3 reviewer is not
		a timelapse reviewer unless somebody says so."""
		for codename in ("t1_review", "t2_review", "t3_review"):
			with self.subTest(codename=codename):
				self.client.force_login(grant_perms(make_user(f"{codename}-only"), codename))
				for url in self._urls():
					self.assertEqual(self.client.get(url).status_code, 302)

	def test_timelapse_reviewer_cannot_reach_the_project_queues(self):
		ship = make_ship(make_project(make_user("shipper"), shippable=True))
		self.client.force_login(grant_perms(make_user("tlonly"), "timelapse_review"))
		for url in (
			reverse("review_dash"),
			reverse("ysws_review_dash"),
			reverse("fraud_review_dash"),
			reverse("review_project", args=[ship.id]),
		):
			with self.subTest(url=url):
				self.assertEqual(self.client.get(url).status_code, 302)

	def test_timelapse_reviewer_allowed(self):
		self.client.force_login(grant_perms(make_user("tlrev"), "timelapse_review"))
		for url in self._urls():
			with self.subTest(url=url):
				self.assertEqual(self.client.get(url).status_code, 200)

	def test_timelapse_reviewer_can_reach_the_admin_home(self):
		self.client.force_login(grant_perms(make_user("tlrev2"), "timelapse_review"))
		self.assertEqual(self.client.get(reverse("admin_dash")).status_code, 200)

	def test_organizer_allowed(self):
		self.client.force_login(grant_perms(make_user("organizer"), "organizer"))
		for url in self._urls():
			with self.subTest(url=url):
				self.assertEqual(self.client.get(url).status_code, 200)

	def test_decision_rejects_get(self):
		self.client.force_login(grant_perms(make_user("tlrev3"), "timelapse_review"))
		response = self.client.get(reverse("timelapse_decision", args=[self.project.id]))
		self.assertEqual(response.status_code, 405)

	def test_decision_needs_the_permission(self):
		self.client.force_login(grant_perms(make_user("t1only"), "t1_review"))
		self.client.post(reverse("timelapse_decision", args=[self.project.id]), {})
		self.assertFalse(TimelapseReview.objects.exists())


class TimelapseReviewQueueTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		self.reviewer = grant_perms(make_user("tlrev"), "timelapse_review")
		self.client.force_login(self.reviewer)
		self.project = make_project(make_user("author"), shippable=True)

	def test_a_project_enters_the_queue_once_carrying_all_its_lapses(self):
		first = make_journal(self.project)
		second = make_journal(self.project)
		response = self.client.get(reverse("timelapse_review_dash") + "?filter=all")

		self.assertEqual([p.id for p in response.context["projects"]], [self.project.id])
		self.assertEqual(
			response.context["projects"][0].lapse_ids,
			[first.id, second.id],
		)

	def test_a_project_stays_queued_while_any_lapse_is_unreviewed(self):
		reviewed = make_journal(self.project)
		pending = make_journal(self.project)
		approve_timelapse(reviewed, reviewer=self.reviewer)

		response = self.client.get(reverse("timelapse_review_dash") + "?filter=all")
		self.assertEqual([p.id for p in response.context["projects"]], [self.project.id])
		self.assertEqual(
			response.context["projects"][0].lapse_ids, [pending.id]
		)
		# The one already signed off moves to the desk's decided table.
		self.assertEqual(
			[row["id"] for row in response.context["all_reviews"]],
			[reviewed.timelapse_review.id],
		)

	def test_signed_off_lapses_show_their_cuts_without_a_query_each(self):
		make_journal(self.project)  # keeps the project on the desk
		url = reverse("timelapse_review_project", args=[self.project.id])

		def reviewed(minutes, cut):
			journal = make_journal(self.project, time_spent=minutes)
			session = journal.timelapses.get()
			approve_timelapse(journal, reviewer=self.reviewer, removals=[(session, 0, cut)])

		reviewed(60, 600)
		self.client.get(url)  # warm the claim, session and caches
		with CaptureQueriesContext(connection) as one:
			self.client.get(url)
		for minutes, cut in ((90, 1500), (120, 3900), (30, 60)):
			reviewed(minutes, cut)
		with CaptureQueriesContext(connection) as four:
			body = self.client.get(url).content.decode()
		for display in ("&minus;0h 10m", "&minus;0h 25m", "&minus;1h 5m", "&minus;0h 1m"):
			self.assertIn(display, body)
		self.assertEqual(len(four), len(one))

	def test_a_fully_reviewed_project_leaves_the_queue(self):
		approve_timelapse(make_journal(self.project), reviewer=self.reviewer)
		response = self.client.get(reverse("timelapse_review_dash") + "?filter=all")
		self.assertEqual(list(response.context["projects"]), [])

	def test_deleted_projects_are_not_queued(self):
		make_journal(make_project(make_user("gone"), deleted=True))
		response = self.client.get(reverse("timelapse_review_dash") + "?filter=all")
		self.assertEqual(list(response.context["projects"]), [])

	def test_the_shipped_filter_keeps_only_projects_holding_a_ship(self):
		make_journal(self.project)
		shipped = make_project(make_user("shipper"), shippable=True)
		make_ship(shipped, timelapse_approved=False)

		everything = self.client.get(reverse("timelapse_review_dash") + "?filter=all")
		self.assertEqual(
			{p.id for p in everything.context["projects"]}, {self.project.id, shipped.id}
		)

		response = self.client.get(reverse("timelapse_review_dash") + "?shipped=1")
		self.assertEqual([p.id for p in response.context["projects"]], [shipped.id])
		self.assertEqual(response.context["pending_count"], 1)

	def test_the_desk_opens_on_the_shipped_tab(self):
		make_journal(self.project)
		shipped = make_project(make_user("shipper"), shippable=True)
		make_ship(shipped, timelapse_approved=False)

		response = self.client.get(reverse("timelapse_review_dash"))
		self.assertEqual([p.id for p in response.context["projects"]], [shipped.id])
		options = {option["key"]: option for option in response.context["filter_options"]}
		self.assertTrue(options["shipped"]["active"])
		self.assertEqual(options["shipped"]["href"], "?")
		self.assertEqual(options[""]["href"], "?filter=all")
		self.assertFalse(response.context["clearable"])


class LockedReadTests(BaseTestCase):
	"""The sign-off re-reads its lapses under FOR UPDATE. That read has to be lockable.

	Postgres refuses to lock the nullable side of an outer join, so filtering on
	`timelapse_review__isnull=True` — which joins — blew up every real pass with
	"FOR UPDATE cannot be applied to the nullable side of an outer join". Sqlite
	discards FOR UPDATE entirely, so no amount of exercising the view catches it
	here; the shape of the compiled query is what the suite can actually check.
	"""

	def setUp(self):
		super().setUp()
		self.project = make_project(make_user("author"), shippable=True)
		self.journal = make_journal(self.project, time_spent=60)

	def test_the_locked_read_joins_nothing(self):
		sql = str(_locked_pending_lapses(self.project).query).upper()
		self.assertNotIn("JOIN", sql)

	def test_the_locked_read_finds_the_unreviewed_lapses(self):
		lapse = make_journal(self.project, time_spent=30)
		approve_timelapse(lapse)
		waiting = make_journal(self.project, time_spent=30)
		self.assertEqual(
			{j.id for j in _locked_pending_lapses(self.project)},
			{self.journal.id, waiting.id},
		)


class TimelapseDecisionTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		self.reviewer = grant_perms(make_user("tlrev"), "timelapse_review")
		self.client.force_login(self.reviewer)
		self.author = make_user("author", slack_id="U0AUTHOR")
		self.project = make_project(self.author, shippable=True)
		self.journal = make_journal(self.project, time_spent=60)
		self.session = self.journal.timelapses.get()

	def _decide(self, project=None, ranges=(), **extra):
		"""POST a pass. `ranges` is (session, start, end, reason) tuples."""
		project = project or self.project
		data = {
			"internal_notes": "reviewed",
			"removal_session": [str(getattr(r[0], "id", r[0])) for r in ranges],
			"removal_start": [r[1] for r in ranges],
			"removal_end": [r[2] for r in ranges],
			"removal_reason": [r[3] for r in ranges],
			**describe_all(project),
		}
		data.update(extra)
		return self.client.post(reverse("timelapse_decision", args=[project.id]), data)

	def test_approve_with_no_removals(self):
		self._decide(internal_notes="looks real")

		review = TimelapseReview.objects.get()
		self.assertEqual(review.journal, self.journal)
		self.assertEqual(review.reviewer, self.reviewer)
		self.assertEqual(review.internal_notes, "looks real")
		self.assertFalse(review.removals.exists())
		self.assertEqual(self.journal.approved_seconds, self.journal.tracked_seconds)

	def test_removing_a_range_reduces_approved_time(self):
		# 0:05-0:30 on the player is 25 minutes of the hour it was stitched from.
		self._decide(ranges=[(self.session, "0:05", "0:30", "idle, no model changes")])

		removal = TimelapseRemoval.objects.get()
		self.assertEqual(removal.start_seconds, 300)
		self.assertEqual(removal.end_seconds, 1800)
		self.assertEqual(removal.duration_seconds, 1500)
		self.assertEqual(self.journal.tracked_seconds, 3600)
		self.assertEqual(self.journal.removed_seconds, 1500)
		self.assertEqual(self.journal.approved_seconds, 2100)
		self.assertEqual(self.journal.approved_display, "0h 35m")

	def test_a_range_costs_the_time_it_covers_in_the_video(self):
		"""15 seconds of footage is 15 minutes of somebody's afternoon."""
		journal = make_journal(self.project, time_spent=120)
		session = journal.timelapses.get()
		self.assertEqual(session.video_seconds, 120)

		self._decide(ranges=[(session, "0:56", "1:11", "afk")])

		removal = TimelapseRemoval.objects.get()
		self.assertEqual(removal.duration_seconds, 15 * 60)
		self.assertEqual(removal.duration_display, "15:00")
		self.assertEqual(journal.removed_seconds, 15 * 60)
		self.assertEqual(journal.approved_seconds, (120 - 15) * 60)

	def test_multiple_ranges_across_multiple_lookouts(self):
		second = make_timelapse(self.project, journal=self.journal, minutes=30)
		self._decide(ranges=[
			(self.session, "0:05", "0:30", "afk"),
			(self.session, "0:40", "0:42", "watching a video"),
			(second, "0:01", "0:02", "unrelated tab"),
		])

		self.assertEqual(TimelapseRemoval.objects.count(), 3)
		self.assertEqual(self.journal.removed_seconds, (25 + 2 + 1) * 60)
		self.assertEqual(self.journal.approved_seconds, 5400 - 28 * 60)
		self.assertEqual(self.session.removed_seconds, 27 * 60)
		self.assertEqual(second.removed_seconds, 60)

	def test_each_removed_range_keeps_its_own_reason(self):
		self._decide(ranges=[
			(self.session, "0:05", "0:30", "afk"),
			(self.session, "0:40", "0:42", "watching a video"),
		])
		self.assertEqual(
			[r.reason for r in TimelapseRemoval.objects.order_by("start_seconds")],
			["afk", "watching a video"],
		)

	def test_audit_history_survives_the_decision(self):
		self._decide(ranges=[(self.session, "0:05", "0:30", "afk")])

		review = TimelapseReview.objects.get()
		removal = review.removals.get()
		self.assertEqual(review.reviewer, self.reviewer)
		self.assertIsNotNone(review.reviewed_at)
		# Stored as the tracked time it cost, shown back as the range on the
		# player the reviewer typed.
		self.assertEqual(removal.range_display, "5:00-30:00")
		self.assertEqual(removal.video_range_display, "0:05-0:30")
		self.assertEqual(removal.reason, "afk")

		log = AuditLog.objects.get(action="timelapse_review")
		self.assertEqual(log.actor, self.reviewer)
		self.assertEqual(log.metadata["project_id"], self.project.id)
		self.assertEqual(log.metadata["journal_ids"], [self.journal.id])
		self.assertEqual(log.metadata["removed_seconds"], 1500)
		self.assertEqual(log.metadata["removals"][0]["reason"], "afk")

	def test_blank_rows_are_ignored(self):
		self.client.post(reverse("timelapse_decision", args=[self.project.id]), {
			"internal_notes": "reviewed",
			"removal_session": [str(self.session.id)],
			"removal_start": [""],
			"removal_end": [""],
			"removal_reason": [""],
			**describe_all(self.project),
		})
		self.assertTrue(TimelapseReview.objects.exists())
		self.assertFalse(TimelapseRemoval.objects.exists())

	def test_one_pass_signs_off_every_waiting_lapse_on_the_project(self):
		second = make_journal(self.project, time_spent=30)
		self._decide(internal_notes="watched both")

		self.assertEqual(TimelapseReview.objects.count(), 2)
		self.assertEqual(
			sorted(TimelapseReview.objects.values_list("journal_id", flat=True)),
			sorted([self.journal.id, second.id]),
		)
		# One pass, one justification, recorded against each lapse it covered.
		self.assertEqual(
			{r.internal_notes for r in TimelapseReview.objects.all()}, {"watched both"}
		)

	def test_a_lapse_is_only_reviewed_once(self):
		self._decide()
		response = self._decide(ranges=[(self.session, "0:05", "0:30", "afk")])

		self.assertEqual(TimelapseReview.objects.count(), 1)
		self.assertFalse(TimelapseRemoval.objects.exists())
		self.assertIn(
			"already been reviewed", " ".join(message_texts(response))
		)

	def test_a_lapse_added_after_the_pass_queues_the_project_again(self):
		self._decide()
		later = make_journal(self.project, time_spent=45)

		response = self.client.get(reverse("timelapse_review_dash") + "?filter=all")
		self.assertEqual([p.id for p in response.context["projects"]], [self.project.id])
		self.assertEqual(
			response.context["projects"][0].lapse_ids, [later.id]
		)

	def test_notes_on_the_pass_are_optional(self):
		"""The per-Lookout descriptions carry the account; these are extra."""
		self._decide(internal_notes="")

		review = TimelapseReview.objects.get()
		self.assertEqual(review.internal_notes, "")
		self.assertEqual(review.annotations.count(), 1)

	def test_every_lookout_needs_a_description(self):
		response = self.client.post(
			reverse("timelapse_decision", args=[self.project.id]),
			{"internal_notes": "reviewed"},
		)
		self.assertIn(
			"needs a description", " ".join(message_texts(response))
		)
		self.assertFalse(TimelapseReview.objects.exists())

	def test_a_blank_description_is_not_a_description(self):
		response = self._decide(**{f"description_{self.session.id}": "   "})
		self.assertIn("needs a description", " ".join(message_texts(response)))
		self.assertFalse(TimelapseReview.objects.exists())

	def test_descriptions_are_kept_against_the_recording_they_describe(self):
		second = make_timelapse(self.project, journal=self.journal, minutes=30)
		self._decide(**{
			f"description_{self.session.id}": "modelled the bracket throughout",
			f"description_{second.id}": "same session, second half",
		})

		review = TimelapseReview.objects.get()
		self.assertEqual(
			{a.session_id: a.description for a in review.annotations.all()},
			{
				self.session.id: "modelled the bracket throughout",
				second.id: "same session, second half",
			},
		)

	def test_an_over_long_description_is_refused(self):
		response = self._decide(**{f"description_{self.session.id}": "x" * 501})
		# Named by the entry it is on, which is what the reviewer is looking at.
		self.assertIn(
			f'description on "{self.journal.title}" is too long',
			" ".join(message_texts(response)),
		)
		self.assertFalse(TimelapseReview.objects.exists())

	def test_a_lapse_with_no_footage_needs_no_description(self):
		"""There is nothing to describe, and nothing to pay for either."""
		bare = make_journal(self.project, time_spent=0)
		bare.timelapses.all().delete()

		self._decide()

		self.assertEqual(
			set(TimelapseReview.objects.values_list("journal_id", flat=True)),
			{self.journal.id, bare.id},
		)
		self.assertEqual(TimelapseAnnotation.objects.count(), 1)

	def test_approving_moves_on_to_a_project_holding_a_ship_first(self):
		# Queued ahead of the shipped one, so plain queue order would pick it.
		unshipped = make_project(make_user("unshipped"), shippable=True)
		make_journal(unshipped)
		shipped = make_project(make_user("shipper"), shippable=True)
		make_ship(shipped, timelapse_approved=False)

		response = self._decide()
		self.assertEqual(
			response["Location"],
			reverse("timelapse_review_project", args=[shipped.id]) + f"?skip={self.project.id}",
		)

	def test_approving_falls_back_to_queue_order_with_no_held_ships(self):
		unshipped = make_project(make_user("unshipped"), shippable=True)
		make_journal(unshipped)

		response = self._decide()
		self.assertEqual(
			response["Location"],
			reverse("timelapse_review_project", args=[unshipped.id]) + f"?skip={self.project.id}",
		)

	def test_a_lapse_that_arrived_mid_pass_is_left_for_the_next_one(self):
		"""The form has no description for it, and an undescribed sign-off sticks.

		The queue re-offers what it hasn't seen; nothing re-offers a review that
		was already written. So a lapse journalled after the page was rendered
		stays queued rather than being signed off blind.
		"""
		from ..views.admin import timelapse_review as view

		latecomer = make_journal(self.project, time_spent=30)
		locked = view._locked_pending_lapses(self.project)
		with patch.object(view, "_pending_lapses", return_value=[self.journal]), \
				patch.object(view, "_locked_pending_lapses", return_value=locked):
			self._decide()

		self.assertEqual(
			list(TimelapseReview.objects.values_list("journal_id", flat=True)),
			[self.journal.id],
		)
		self.assertFalse(latecomer.timelapse_reviewed)

	def test_descriptions_reach_the_audit_log(self):
		self._decide(**{f"description_{self.session.id}": "real work, no gaps"})
		log = AuditLog.objects.get(action="timelapse_review")
		self.assertEqual(
			log.metadata["descriptions"][str(self.session.id)], "real work, no gaps"
		)

	def test_nothing_is_sent_to_the_shipper(self):
		with patch("atlantis_site.views.helpers.send_slack_dm") as dm:
			self._decide(ranges=[(self.session, "0:05", "0:30", "afk")])
		dm.assert_not_called()
		for mock in self.slack_dm_mocks.values():
			mock.assert_not_called()


class TimelapseRemovalValidationTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		self.reviewer = grant_perms(make_user("tlrev"), "timelapse_review")
		self.client.force_login(self.reviewer)
		self.project = make_project(make_user("author"), shippable=True)
		self.journal = make_journal(self.project, time_spent=60)
		self.session = self.journal.timelapses.get()

	def _post(self, ranges, project=None):
		project = project or self.project
		return self.client.post(reverse("timelapse_decision", args=[project.id]), {
			"internal_notes": "reviewed",
			"removal_session": [str(getattr(r[0], "id", r[0])) for r in ranges],
			"removal_start": [r[1] for r in ranges],
			"removal_end": [r[2] for r in ranges],
			"removal_reason": [r[3] for r in ranges],
			**describe_all(project),
		})

	def _assert_rejected(self, response, fragment):
		self.assertIn(fragment, " ".join(message_texts(response)))
		self.assertFalse(TimelapseReview.objects.exists())
		self.assertFalse(TimelapseRemoval.objects.exists())

	def test_reason_is_required_for_every_range(self):
		response = self._post([
			(self.session, "0:05", "0:30", "afk"),
			(self.session, "0:40", "0:42", "   "),
		])
		self._assert_rejected(response, "needs a justification")

	def test_overlapping_ranges_rejected(self):
		response = self._post([
			(self.session, "0:00", "0:10", "afk"),
			(self.session, "0:05", "0:12", "still afk"),
		])
		self._assert_rejected(response, "overlaps another removed range")

	def test_overlap_is_reported_in_the_typed_timecodes(self):
		response = self._post([
			(self.session, "0:00", "0:10", "afk"),
			(self.session, "0:05", "0:12", "still afk"),
		])
		self.assertIn("0:05-0:12 overlaps", " ".join(message_texts(response)))

	def test_ranges_touching_at_the_edge_are_allowed(self):
		self._post([
			(self.session, "0:00", "0:10", "afk"),
			(self.session, "0:10", "0:12", "still afk"),
		])
		self.assertEqual(TimelapseRemoval.objects.count(), 2)

	def test_same_range_on_different_lookouts_is_not_an_overlap(self):
		second = make_timelapse(self.project, journal=self.journal, minutes=30)
		self._post([
			(self.session, "0:00", "0:10", "afk"),
			(second, "0:00", "0:10", "afk"),
		])
		self.assertEqual(TimelapseRemoval.objects.count(), 2)

	def test_range_past_the_end_of_the_video_rejected(self):
		"""The guard against a negative adjusted duration.

		An hour of tracking compiles to a minute of video, so 1:30 on the
		player is footage this Lookout doesn't have.
		"""
		response = self._post([(self.session, "0:00", "1:30", "everything")])
		self._assert_rejected(response, "runs past the end of that recording's video")

	def test_whole_lookout_may_be_removed(self):
		self._post([(self.session, "0:00", "1:00", "screen recording of someone else")])
		self.assertEqual(self.journal.approved_seconds, 0)

	def test_a_cut_may_reach_the_end_of_footage_lookout_never_credited(self):
		"""The video is as long as the screenshots, not as the credited time.

		A session can hold shots it was never credited for, and every one of
		them is still a second of footage. Working the length out from tracked
		time alone put the tail of the video past the end of the timeline, and
		a cut a reviewer could see was refused as running past the end.
		"""
		journal = make_journal(self.project, time_spent=0)
		session = make_lookout(self.project, journal=journal, minutes=65)
		session.screenshot_count = 71
		session.save(update_fields=["screenshot_count"])

		self.assertEqual(session.video_seconds, 71)
		self._post([(session, "1:00", "1:10", "screensaver")])

		removal = TimelapseRemoval.objects.get()
		self.assertEqual(removal.start_seconds, 60 * 60)
		# Nothing past the credited time comes off the shipper, though: the end
		# is clamped, so ten seconds of footage costs the five minutes that are
		# left rather than the ten it would claim.
		self.assertEqual(removal.end_seconds, 65 * 60)
		self.assertEqual(removal.duration_seconds, 5 * 60)

	def test_the_last_second_of_video_cannot_remove_untracked_time(self):
		"""A session's tracked time is whole minutes minus its first bucket.

		9 minutes of tracking still fills 9 seconds of video, so cutting all
		of it must clamp to the 9 minutes rather than claim 10.
		"""
		journal = make_journal(self.project, time_spent=0)
		session = make_timelapse(self.project, journal=journal, minutes=0)
		session.tracked_seconds = 9 * 60
		session.save(update_fields=["tracked_seconds"])

		self.assertEqual(session.video_seconds, 9)
		self._post([(session, "0:00", "0:09", "nothing on screen")])

		removal = TimelapseRemoval.objects.get()
		self.assertEqual(removal.end_seconds, 9 * 60)
		self.assertEqual(journal.removed_seconds, 9 * 60)
		self.assertEqual(journal.approved_seconds, 0)

	def test_a_cut_on_a_lapse_credited_no_time_is_refused(self):
		"""A 0h0m lapse has footage and no time behind it, and 500'd the pass.

		Lapse reports a `duration` of 0 for a recording it credited nothing to,
		and the activity check still measures a real length off the compiled
		video — so the editor drew a timeline the reviewer could draw a range
		on, while the tracked time the end clamps to was zero. Every range over
		one of those stored as ending before it started, which the removal's
		own check constraint refused, and the reviewer got a 500 instead of a
		sentence.
		"""
		journal = make_journal(self.project, time_spent=0)
		session = make_timelapse(self.project, journal=journal, minutes=0)
		session.measured_video_seconds = 12
		session.save(update_fields=["measured_video_seconds"])

		self.assertEqual(session.video_seconds, 12)
		response = self._post([(session, "0:00", "0:12", "nothing on screen")])

		self._assert_rejected(response, "is past the end of the time that recording tracked")
		self.assertFalse(TimelapseRemoval.objects.exists())

	def test_a_cut_starting_past_the_credited_time_is_refused(self):
		"""The same fault wherever the video outruns what it was credited for.

		9 minutes of tracking fills 9 seconds of video, but the measured file
		runs 20 — so 0:12-0:20 is footage the reviewer can watch and time
		nobody was paid for. Cutting inside the credited stretch still clamps
		(see above); cutting wholly outside it has nothing to take.
		"""
		journal = make_journal(self.project, time_spent=0)
		session = make_timelapse(self.project, journal=journal, minutes=0)
		session.tracked_seconds = 9 * 60
		session.measured_video_seconds = 20
		session.save(update_fields=["tracked_seconds", "measured_video_seconds"])

		response = self._post([(session, "0:12", "0:20", "unrelated browsing")])

		self._assert_rejected(response, "is past the end of the time that recording tracked")
		self.assertFalse(TimelapseRemoval.objects.exists())

	def test_backwards_range_rejected(self):
		response = self._post([(self.session, "30:00", "5:00", "afk")])
		self._assert_rejected(response, "has to end after it starts")

	def test_empty_range_rejected(self):
		response = self._post([(self.session, "5:00", "5:00", "afk")])
		self._assert_rejected(response, "has to end after it starts")

	def test_unreadable_timecode_rejected(self):
		response = self._post([(self.session, "five minutes", "0:30", "afk")])
		self._assert_rejected(response, "couldn't read that range")

	def test_a_lookout_on_a_sibling_lapse_is_part_of_the_same_pass(self):
		"""The pass covers the project, so its other waiting lapses are in scope."""
		other = make_journal(self.project, time_spent=60)
		self._post([(other.timelapses.get(), "0:05", "0:30", "afk")])
		self.assertEqual(TimelapseRemoval.objects.get().review.journal, other)

	def test_lookout_from_another_project_rejected(self):
		elsewhere = make_journal(make_project(make_user("stranger")), time_spent=60)
		response = self._post([(elsewhere.timelapses.get(), "0:05", "0:30", "afk")])
		self._assert_rejected(response, "isn't on a recording attached to this project")

	def test_mismatched_row_lengths_rejected(self):
		response = self.client.post(reverse("timelapse_decision", args=[self.project.id]), {
			"internal_notes": "reviewed",
			"removal_session": [str(self.session.id), str(self.session.id)],
			"removal_start": ["0:05"],
			"removal_end": ["0:30"],
			"removal_reason": ["afk"],
		})
		self._assert_rejected(response, "didn't come through cleanly")

	def test_over_long_reason_rejected(self):
		response = self._post([(self.session, "0:05", "0:30", "x" * 1001)])
		self._assert_rejected(response, "justification is too long")

	def test_over_long_internal_notes_rejected(self):
		response = self.client.post(
			reverse("timelapse_decision", args=[self.project.id]),
			{"internal_notes": "x" * 1001},
		)
		self._assert_rejected(response, "Internal notes too long")

	def test_database_refuses_a_backwards_range(self):
		review = approve_timelapse(self.journal, reviewer=self.reviewer)
		with self.assertRaises(IntegrityError), transaction.atomic():
			TimelapseRemoval.objects.create(
				review=review, session=self.session,
				start_seconds=60, end_seconds=30, reason="afk",
			)

	def test_database_refuses_an_unjustified_range(self):
		review = approve_timelapse(self.journal, reviewer=self.reviewer)
		with self.assertRaises(IntegrityError), transaction.atomic():
			TimelapseRemoval.objects.create(
				review=review, session=self.session,
				start_seconds=0, end_seconds=30, reason="",
			)


class RegularQueueGatingTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		self.t1 = grant_perms(make_user("t1rev"), "t1_review")
		self.author = make_user("author", slack_id="U0AUTHOR")
		self.project = make_project(self.author, shippable=True)

	def test_ship_is_held_out_of_t1_until_its_timelapses_clear(self):
		ship = make_ship(self.project, timelapse_approved=False)
		self.client.force_login(self.t1)

		self.assertEqual(list(self.client.get(reverse("review_dash")).context["ships"]), [])

		for journal in ship.journals.all():
			approve_timelapse(journal)

		self.assertEqual(list(self.client.get(reverse("review_dash")).context["ships"]), [ship])

	def test_one_unreviewed_journal_holds_the_whole_ship(self):
		ship = make_ship(self.project, timelapse_approved=False)
		approve_timelapse(ship.journals.first())
		self.client.force_login(self.t1)
		self.assertEqual(list(self.client.get(reverse("review_dash")).context["ships"]), [])

	def test_review_project_page_refuses_a_held_ship(self):
		ship = make_ship(self.project, timelapse_approved=False)
		self.client.force_login(self.t1)

		response = self.client.get(reverse("review_project", args=[ship.id]), follow=True)
		self.assertIn("timelapses haven't finished internal review", " ".join(message_texts(response)))

	def test_t1_decision_refuses_a_held_ship(self):
		ship = make_ship(self.project, timelapse_approved=False)
		self.client.force_login(self.t1)

		self.client.post(reverse("t1_decision", args=[ship.id]), {
			"feedback": "nice", "internal_notes": "ok", "approved": "approved",
			**t1_checklist(),
		})

		ship.refresh_from_db()
		self.assertEqual(ship.status, Ship.ShipStatus.T1_QUEUE)
		self.assertFalse(ship.t1_reviews.exists())

	def test_ship_with_no_journals_is_not_held(self):
		"""The DEBUG-only ship bypass makes these; there's no footage to review."""
		ship = Ship.objects.create(project=self.project, status=Ship.ShipStatus.T1_QUEUE)
		self.client.force_login(self.t1)
		self.assertEqual(list(self.client.get(reverse("review_dash")).context["ships"]), [ship])

	def test_t1_decision_goes_through_once_cleared(self):
		ship = make_ship(self.project)
		self.client.force_login(self.t1)

		self.client.post(reverse("t1_decision", args=[ship.id]), {
			"feedback": "nice", "internal_notes": "ok", "approved": "approved",
			**t1_checklist(),
		})

		ship.refresh_from_db()
		self.assertEqual(ship.status, Ship.ShipStatus.T2_QUEUE)


class ShippingIsUnaffectedTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		self.author = make_user("author", slack_id="U0AUTHOR")
		self.project = make_project(self.author, shippable=True)
		self.client.force_login(self.author)

	def test_can_ship_while_timelapse_review_is_pending(self):
		make_journal(self.project, time_spent=200)

		self.client.post(reverse("ship_project", args=[self.project.id]), ship_checklist())

		self.assertEqual(self.project.ships.count(), 1)
		self.assertEqual(self.project.ships.get().status, Ship.ShipStatus.T1_QUEUE)

	def test_removed_time_does_not_move_the_ship_gate(self):
		"""Ship gates run on tracked time. A removal the shipper can't see must
		not silently take their ability to ship away."""
		journal = make_journal(self.project, time_spent=200)
		approve_timelapse(journal, removals=[(journal.timelapses.get(), 0, 3600, "afk")])

		self.client.post(reverse("ship_project", args=[self.project.id]), ship_checklist())

		self.assertEqual(self.project.ships.count(), 1)


class InternalOnlyTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		self.author = make_user("author", slack_id="U0AUTHOR")
		self.project = make_project(self.author, shippable=True)
		self.journal = make_journal(self.project, time_spent=60, title="My lapse")
		approve_timelapse(
			self.journal,
			removals=[(self.journal.timelapses.get(), 300, 1800, "clearly afk here")],
		)

	def test_owner_sees_tracked_time_and_no_reviewer_reasons(self):
		self.client.force_login(self.author)
		response = self.client.get(reverse("project_detail", args=[self.project.id]))
		body = response.content.decode()

		self.assertEqual(response.context["time_spent"], "1h 0m")
		self.assertNotIn("clearly afk here", body)
		self.assertNotIn("timelapse review", body.lower())

	def test_a_visitors_copy_shows_nothing_either(self):
		self.client.force_login(make_user("onlooker"))
		response = self.client.get(reverse("project_detail", args=[self.project.id]))
		body = response.content.decode()

		self.assertEqual(response.context["time_spent"], "1h 0m")
		self.assertNotIn("clearly afk here", body)

	def test_reviewers_see_the_adjusted_figure(self):
		ship = Ship.objects.create(project=self.project, status=Ship.ShipStatus.T1_QUEUE)
		Journal.objects.filter(id=self.journal.id).update(ship=ship)
		self.client.force_login(grant_perms(make_user("t1rev"), "t1_review"))

		response = self.client.get(reverse("review_dash"))
		self.assertEqual(response.context["ships"][0].time_spent_display, "0h 35m")


class ApprovedTimeInDownstreamReviewTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		self.author = make_user("author", slack_id="U0AUTHOR")
		self.project = make_project(self.author, shippable=True)
		self.ship = make_ship(
			self.project, status=Ship.ShipStatus.T2_QUEUE, journal_minutes=(120,)
		)
		self.journal = self.ship.journals.get()

	def _remove(self, seconds):
		review = self.journal.timelapse_review
		TimelapseRemoval.objects.create(
			review=review,
			session=self.journal.timelapses.get(),
			start_seconds=0,
			end_seconds=seconds,
			reason="afk",
		)

	def test_t2_deduction_is_measured_against_approved_time(self):
		self._remove(60 * 60)  # 120 tracked minutes -> 60 approved
		self.client.force_login(grant_perms(make_user("t2rev"), "t2_review"))

		response = self.client.post(reverse("t2_decision", args=[self.ship.id]), {
			"decision": "A", "deductions": "90", "feedback": "hm", "justification": "x",
		}, follow=True)

		self.ship.refresh_from_db()
		self.assertEqual(self.ship.status, Ship.ShipStatus.T2_QUEUE)
		self.assertIn("Deduction too large", " ".join(message_texts(response)))

	def test_t3_payout_page_shows_approved_time(self):
		self._remove(30 * 60)
		self.ship.status = Ship.ShipStatus.T3_QUEUE
		self.ship.save()
		self.client.force_login(grant_perms(make_user("t3rev"), "t3_review"))

		response = self.client.get(reverse("fraud_review_project", args=[self.ship.id]))
		self.assertEqual(response.context["logged_time"], 90)
