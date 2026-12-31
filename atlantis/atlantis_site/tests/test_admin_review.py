import re
from decimal import Decimal
from unittest.mock import patch

from django.core.cache import cache
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils.html import escape

from .. import challenge
from ..models import (
	REVIEW_FEEDBACK_MAX_LENGTH, AuditLog, InternalComment, Project, Ship, T1, T2, T3,
	TimelapseAnnotation, TimelapseReview,
)
from ..checklists import T1_CHECKLIST, T3_CHECKLIST
from ..views.helpers import payable_minutes_for_ship
from ..views.admin import review as review_views
from .base import (
	TEST_SLACK_TS,
	BaseTestCase,
	fake_slack_permalink,
	approve_timelapse,
	during_week,
	grant_perms,
	image_upload,
	make_journal,
	make_project,
	make_ship,
	make_user,
	message_texts,
	t1_checklist,
	t3_checklist,
)


class ReviewAccessControlTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		self.ship = make_ship(make_project(make_user("author"), shippable=True))

	def _urls(self):
		sid = self.ship.id
		return [
			reverse("review_dash"),
			reverse("review_project", args=[sid]),
			reverse("ysws_review_dash"),
			reverse("ysws_review_project", args=[sid]),
			reverse("fraud_review_dash"),
			reverse("fraud_review_project", args=[sid]),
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

	def test_t1_reviewer_cannot_access_higher_tiers(self):
		t1_reviewer = grant_perms(make_user("t1only"), "t1_review")
		self.client.force_login(t1_reviewer)
		self.assertEqual(self.client.get(reverse("review_dash")).status_code, 200)
		self.assertEqual(self.client.get(reverse("ysws_review_dash")).status_code, 302)
		self.assertEqual(self.client.get(reverse("fraud_review_dash")).status_code, 302)

	def test_t2_reviewer_cannot_access_fraud_review(self):
		t2_reviewer = grant_perms(make_user("t2only"), "t2_review")
		self.client.force_login(t2_reviewer)
		self.assertEqual(self.client.get(reverse("ysws_review_dash")).status_code, 200)
		self.assertEqual(self.client.get(reverse("fraud_review_dash")).status_code, 302)

	def test_baller_gets_t1_t2_and_timelapse_but_nothing_else(self):
		self.client.force_login(grant_perms(make_user("baller"), "baller"))
		self.assertEqual(self.client.get(reverse("review_dash")).status_code, 200)
		self.assertEqual(self.client.get(reverse("ysws_review_dash")).status_code, 200)
		self.assertEqual(self.client.get(reverse("timelapse_review_dash")).status_code, 200)
		self.assertEqual(self.client.get(reverse("fraud_review_dash")).status_code, 302)
		self.assertEqual(self.client.get(reverse("reviewer_shop_dash")).status_code, 302)

	def test_organizer_can_access_everything(self):
		organizer = grant_perms(make_user("organizer"), "organizer")
		self.client.force_login(organizer)
		for url in self._urls():
			with self.subTest(url=url):
				self.assertEqual(self.client.get(url).status_code, 200)


class ReviewDashTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		self.reviewer = grant_perms(make_user("t1rev"), "t1_review")
		self.client.force_login(self.reviewer)
		self.project = make_project(make_user("author"), shippable=True)

	def test_lists_only_t1_queue_ships(self):
		t1_ship = make_ship(self.project, status=Ship.ShipStatus.T1_QUEUE)
		make_ship(self.project, status=Ship.ShipStatus.T2_QUEUE)
		make_ship(self.project, status=Ship.ShipStatus.FINALIZED)

		response = self.client.get(reverse("review_dash"))
		self.assertEqual(list(response.context["ships"]), [t1_ship])

	def test_time_spent_display_annotated(self):
		make_ship(self.project, status=Ship.ShipStatus.T1_QUEUE, journal_minutes=(90, 40))
		response = self.client.get(reverse("review_dash"))
		self.assertEqual(response.context["ships"][0].time_spent_display, "2h 10m")


class T1DecisionTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		self.reviewer = grant_perms(make_user("t1rev"), "t1_review")
		self.client.force_login(self.reviewer)
		self.author = make_user("author", slack_id="U0AUTHOR")
		self.project = make_project(self.author, shippable=True)
		self.ship = make_ship(self.project)

	def _decide(self, ship=None, **overrides):
		data = {
			"feedback": "nice", "internal_notes": "ok", "approved": "approved",
			**t1_checklist(),
		}
		data.update(overrides)
		data = {k: v for k, v in data.items() if v is not None}
		ship = ship or self.ship
		return self.client.post(reverse("t1_decision", args=[ship.id]), data)

	def test_get_not_allowed(self):
		self.assertEqual(
			self.client.get(reverse("t1_decision", args=[self.ship.id])).status_code, 405
		)

	def test_approve_goes_to_t2(self):
		self._decide()
		self.ship.refresh_from_db()
		self.assertEqual(self.ship.status, Ship.ShipStatus.T2_QUEUE)

		t1 = T1.objects.get()
		self.assertTrue(t1.approved)
		self.assertEqual(t1.reviewer, self.reviewer)
		self.assertEqual(t1.feedback, "nice")

	def test_deny_rejects_ship(self):
		self._decide(approved="denied")
		self.ship.refresh_from_db()
		self.assertEqual(self.ship.status, Ship.ShipStatus.REJECTED)
		self.assertFalse(T1.objects.get().approved)

	def test_request_changes_holds_ship_for_the_shipper(self):
		self._decide(approved="changes", feedback="add a scale reference")
		self.ship.refresh_from_db()
		self.assertEqual(self.ship.status, Ship.ShipStatus.CHANGES_REQUESTED)
		t1 = T1.objects.get()
		self.assertFalse(t1.approved)
		self.assertTrue(t1.changes_requested)
		self.assertEqual(t1.verdict, "changes requested")

	def test_request_changes_needs_feedback(self):
		response = self._decide(approved="changes", feedback="")
		self.ship.refresh_from_db()
		self.assertEqual(self.ship.status, Ship.ShipStatus.T1_QUEUE)
		self.assertEqual(T1.objects.count(), 0)
		self.assertIn(
			"Say what needs changing in the feedback before requesting changes.",
			message_texts(response),
		)

	def test_request_changes_is_not_held_to_the_checklist(self):
		data = {"feedback": "fix the tolerances", "internal_notes": "tolerances too tight", "approved": "changes"}
		self.client.post(reverse("t1_decision", args=[self.ship.id]), data)
		self.ship.refresh_from_db()
		self.assertEqual(self.ship.status, Ship.ShipStatus.CHANGES_REQUESTED)

	@override_settings(REVIEW_CHECKPOINT_ID="C0CHECK")
	def test_request_changes_pings_checkpoint_channel(self):
		self._decide(approved="changes", feedback="add a scale reference")
		self.slack_dm_mocks["review"].assert_not_called()
		content, channel = self.slack_message_mocks["review"].call_args.args
		self.assertEqual(channel, "C0CHECK")
		self.assertIn("<@U0AUTHOR>", content)
		self.assertIn(f"<@{self.reviewer.hackclub_profile.slack_id}>", content)
		self.assertIn("requested changes", content)
		self.assertIn("hasn't been rejected", content)
		self.assertIn("add a scale reference", content)
		self.assertEqual(T1.objects.get().checkpoint_permalink, fake_slack_permalink("C0CHECK", TEST_SLACK_TS))

	def test_request_changes_leaves_the_streak_alone(self):
		with during_week(1):
			before = challenge.standing(self.author)
			self._decide(approved="changes", feedback="add a scale reference")
			after = challenge.standing(self.author)
			self.assertEqual(
				[week.credited_minutes for week in after.weeks],
				[week.credited_minutes for week in before.weeks],
			)
			self.assertEqual(challenge.shipping_blocked_reason(self.author), "")

	def test_request_changes_audited(self):
		self._decide(approved="changes", feedback="add a scale reference")
		log = AuditLog.objects.get(action="t1_decision")
		self.assertFalse(log.metadata["approved"])
		self.assertTrue(log.metadata["changes_requested"])
		self.assertEqual(log.metadata["new_ship_status"], Ship.ShipStatus.CHANGES_REQUESTED)

	def test_invalid_approved_value_rejected(self):
		self._decide(approved="maybe")
		self.ship.refresh_from_db()
		self.assertEqual(self.ship.status, Ship.ShipStatus.T1_QUEUE)
		self.assertEqual(T1.objects.count(), 0)

	def test_missing_approved_value_rejected(self):
		self._decide(approved=None)
		self.assertEqual(T1.objects.count(), 0)

	def test_internal_notes_length_limit(self):
		self._decide(internal_notes="x" * 1001)
		self.assertEqual(T1.objects.count(), 0)

	def test_approval_needs_no_internal_notes(self):
		self._decide(internal_notes="")
		self.ship.refresh_from_db()
		self.assertEqual(self.ship.status, Ship.ShipStatus.T2_QUEUE)
		self.assertEqual(T1.objects.get().internal_notes, "")

	def test_other_verdicts_need_internal_notes(self):
		for verdict in ("denied", "changes"):
			with self.subTest(verdict=verdict):
				response = self._decide(approved=verdict, feedback="needs work", internal_notes="  ")
				self.ship.refresh_from_db()
				self.assertEqual(self.ship.status, Ship.ShipStatus.T1_QUEUE)
				self.assertEqual(T1.objects.count(), 0)
				self.assertIn(
					"Write internal notes before rejecting or requesting changes.",
					message_texts(response),
				)

	def test_feedback_length_limit(self):
		# Long enough for a thorough write-up, short enough for one Slack message.
		self._decide(feedback="x" * 39001)
		self.assertEqual(T1.objects.count(), 0)
		self._decide(feedback="x" * 39000)
		self.assertEqual(T1.objects.get().feedback, "x" * 39000)

	def test_ship_must_be_in_t1_queue(self):
		for status in (Ship.ShipStatus.T2_QUEUE, Ship.ShipStatus.T3_QUEUE,
					   Ship.ShipStatus.FINALIZED, Ship.ShipStatus.REJECTED,
					   Ship.ShipStatus.CHANGES_REQUESTED):
			with self.subTest(status=status):
				ship = make_ship(self.project, status=status, journal_minutes=())
				response = self._decide(ship=ship)
				ship.refresh_from_db()
				self.assertEqual(ship.status, status)
				self.assertIn("ship not in T1 queue", message_texts(response))

	@override_settings(REVIEW_CHECKPOINT_ID="C0CHECK")
	def test_owner_is_never_dmed(self):
		for approved in ("approved", "denied"):
			with self.subTest(approved=approved):
				ship = make_ship(self.project)
				self._decide(ship=ship, approved=approved)
				self.slack_dm_mocks["review"].assert_not_called()

	@override_settings(REVIEW_CHECKPOINT_ID="C0CHECK")
	def test_owner_falls_back_to_a_name_when_they_have_no_slack_id(self):
		profile = self.author.hackclub_profile
		profile.slack_id = ""
		profile.save()
		self._decide()
		content, _ = self.slack_message_mocks["review"].call_args.args
		self.assertNotIn("<@>", content)

	@override_settings(REVIEW_CHECKPOINT_ID="C0CHECK")
	def test_rejection_pings_checkpoint_channel_instead_of_dm(self):
		self._decide(approved="denied", feedback="needs more detail")
		self.slack_dm_mocks["review"].assert_not_called()
		content, channel = self.slack_message_mocks["review"].call_args.args
		self.assertEqual(channel, "C0CHECK")
		self.assertIn("<@U0AUTHOR>", content)
		self.assertIn(f"<@{self.reviewer.hackclub_profile.slack_id}>", content)
		self.assertIn("rejected", content)
		self.assertIn("needs more detail", content)

	@override_settings(REVIEW_CHECKPOINT_ID="C0CHECK")
	def test_approval_pings_checkpoint_channel_too(self):
		self._decide(feedback="clean prints")
		self.slack_dm_mocks["review"].assert_not_called()
		content, channel = self.slack_message_mocks["review"].call_args.args
		self.assertEqual(channel, "C0CHECK")
		self.assertIn("<@U0AUTHOR>", content)
		self.assertIn(f"<@{self.reviewer.hackclub_profile.slack_id}>", content)
		self.assertIn("approved", content)
		self.assertIn("clean prints", content)
		# So the review pages can open the post.
		self.assertEqual(T1.objects.get().checkpoint_permalink, fake_slack_permalink("C0CHECK", TEST_SLACK_TS))

	@override_settings(REVIEW_CHECKPOINT_ID="C0CHECK")
	def test_a_post_slack_refused_leaves_no_link(self):
		self.slack_message_mocks["review"].return_value = ""
		self._decide()
		self.slack_permalink_mock.assert_not_called()
		self.assertEqual(T1.objects.get().checkpoint_permalink, "")

	@override_settings(REVIEW_CHECKPOINT_ID="")
	def test_without_checkpoint_channel_nobody_is_notified(self):
		for approved in ("approved", "denied"):
			with self.subTest(approved=approved):
				ship = make_ship(self.project)
				self._decide(ship=ship, approved=approved)
				self.slack_dm_mocks["review"].assert_not_called()
				self.slack_message_mocks["review"].assert_not_called()
				self.assertEqual(T1.objects.get(ship=ship).checkpoint_permalink, "")

	def test_audit_log_recorded(self):
		self._decide()
		log = AuditLog.objects.get(action="t1_decision")
		self.assertEqual(log.actor, self.reviewer)
		self.assertEqual(log.metadata["ship_id"], self.ship.id)
		self.assertTrue(log.metadata["approved"])

	def test_unknown_ship_404(self):
		response = self.client.post(
			reverse("t1_decision", args=[99999]),
			{"feedback": "", "internal_notes": "", "approved": "approved"},
		)
		self.assertEqual(response.status_code, 404)


class T1ChecklistTests(BaseTestCase):
	"""The eight things a T1 reviewer has to confirm before an approval sticks.

	The page disables Approve until they're ticked; this is the same gate for a
	post that didn't come from the page.
	"""

	def setUp(self):
		super().setUp()
		self.reviewer = grant_perms(make_user("t1rev"), "t1_review")
		self.client.force_login(self.reviewer)
		self.project = make_project(make_user("author", slack_id="U0AUTHOR"), shippable=True)
		self.ship = make_ship(self.project)

	def _decide(self, **overrides):
		data = {"feedback": "nice", "internal_notes": "ok", "approved": "approved"}
		data.update(overrides)
		return self.client.post(reverse("t1_decision", args=[self.ship.id]), data)

	def test_approval_without_the_checklist_is_refused(self):
		response = self._decide()
		self.ship.refresh_from_db()
		self.assertEqual(self.ship.status, Ship.ShipStatus.T1_QUEUE)
		self.assertFalse(T1.objects.exists())
		self.assertIn(
			"Work through the review checklist before approving",
			" ".join(message_texts(response)),
		)

	def test_a_half_ticked_checklist_is_refused_and_names_the_rest(self):
		half = [item["key"] for item in T1_CHECKLIST[:4]]
		response = self._decide(checklist=half)
		self.assertFalse(T1.objects.exists())
		text = " ".join(message_texts(response))
		for item in T1_CHECKLIST[4:]:
			self.assertIn(item["label"], text)

	def test_an_unrecognised_tick_is_not_a_tick(self):
		self._decide(checklist=["made_it_up"])
		self.assertFalse(T1.objects.exists())

	def test_a_full_checklist_approves(self):
		self._decide(**t1_checklist())
		self.ship.refresh_from_db()
		self.assertEqual(self.ship.status, Ship.ShipStatus.T2_QUEUE)
		self.assertTrue(T1.objects.get().approved)

	def test_rejection_is_never_gated_by_it(self):
		"""A rejection already says something is wrong."""
		self._decide(approved="denied")
		self.ship.refresh_from_db()
		self.assertEqual(self.ship.status, Ship.ShipStatus.REJECTED)
		self.assertFalse(T1.objects.get().approved)

	def test_a_ship_out_of_the_queue_is_told_that_not_the_checklist(self):
		"""The checklist is the last gate, so it never masks a real refusal."""
		Ship.objects.filter(pk=self.ship.pk).update(status=Ship.ShipStatus.T2_QUEUE)
		response = self._decide()
		self.assertIn("ship not in T1 queue", message_texts(response))

	def test_what_was_ticked_is_audited(self):
		self._decide(**t1_checklist())
		log = AuditLog.objects.get(action="t1_decision")
		self.assertEqual(log.metadata["checklist"], [item["key"] for item in T1_CHECKLIST])

	def test_a_rejection_audits_only_what_was_ticked(self):
		self._decide(approved="denied", checklist=[T1_CHECKLIST[0]["key"], "made_it_up"])
		log = AuditLog.objects.get(action="t1_decision")
		self.assertEqual(log.metadata["checklist"], [T1_CHECKLIST[0]["key"]])

	def test_the_checklist_is_on_the_review_page(self):
		response = self.client.get(reverse("review_project", args=[self.ship.id]))
		self.assertEqual(response.context["t1_checklist"], T1_CHECKLIST)
		for item in T1_CHECKLIST:
			self.assertContains(response, escape(item["label"]))


class T2DecisionTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		self.reviewer = grant_perms(make_user("t2rev"), "t2_review")
		self.client.force_login(self.reviewer)
		self.author = make_user("author", slack_id="U0AUTHOR")
		self.project = make_project(self.author, shippable=True)
		self.ship = make_ship(self.project, status=Ship.ShipStatus.T2_QUEUE)

	def _decide(self, ship=None, **overrides):
		data = {
			"decision": T2.Decision.APPROVE,
			"deductions": "0",
			"feedback": "good",
			"justification": "solid work",
		}
		data.update(overrides)
		ship = ship or self.ship
		return self.client.post(reverse("t2_decision", args=[ship.id]), data)

	def test_approve_moves_to_t3_queue(self):
		self._decide()
		self.ship.refresh_from_db()
		self.assertEqual(self.ship.status, Ship.ShipStatus.T3_QUEUE)

		t2 = T2.objects.get()
		self.assertEqual(t2.decision, T2.Decision.APPROVE)
		self.assertEqual(t2.reviewer, self.reviewer)

	def test_return_to_t1(self):
		self._decide(decision=T2.Decision.RETURN_T1)
		self.ship.refresh_from_db()
		self.assertEqual(self.ship.status, Ship.ShipStatus.T1_QUEUE)

	@override_settings(REVIEW_CHECKPOINT_ID="C0CHECK")
	def test_return_to_t1_pings_checkpoint_channel_instead_of_dm(self):
		self._decide(decision=T2.Decision.RETURN_T1, feedback="fix the seams")
		self.slack_dm_mocks["review"].assert_not_called()
		content, channel = self.slack_message_mocks["review"].call_args.args
		self.assertEqual(channel, "C0CHECK")
		self.assertIn("<@U0AUTHOR>", content)
		self.assertIn(f"<@{self.reviewer.hackclub_profile.slack_id}>", content)
		self.assertIn("returned to T1 reviewers", content)
		self.assertIn("fix the seams", content)

	@override_settings(REVIEW_CHECKPOINT_ID="C0CHECK")
	def test_approval_pings_checkpoint_channel_too(self):
		self._decide(feedback="great fit")
		self.slack_dm_mocks["review"].assert_not_called()
		content, channel = self.slack_message_mocks["review"].call_args.args
		self.assertEqual(channel, "C0CHECK")
		self.assertIn("<@U0AUTHOR>", content)
		self.assertIn(f"<@{self.reviewer.hackclub_profile.slack_id}>", content)
		self.assertIn("approved", content)
		self.assertIn("great fit", content)
		self.assertEqual(T2.objects.get().checkpoint_permalink, fake_slack_permalink("C0CHECK", TEST_SLACK_TS))

	def test_invalid_decision_rejected(self):
		self._decide(decision="X")
		self.ship.refresh_from_db()
		self.assertEqual(self.ship.status, Ship.ShipStatus.T2_QUEUE)
		self.assertEqual(T2.objects.count(), 0)

	def test_deductions_recorded(self):
		self._decide(deductions="30")
		self.assertEqual(T2.objects.get().deductions, 30)

	def test_negative_deductions_rejected(self):
		self._decide(deductions="-5")
		self.assertEqual(T2.objects.count(), 0)

	def test_non_integer_deductions_rejected(self):
		self._decide(deductions="lots")
		self.assertEqual(T2.objects.count(), 0)

	def test_blank_deductions_default_to_zero(self):
		self._decide(deductions="")
		self.assertEqual(T2.objects.get().deductions, 0)

	def test_deductions_cannot_exceed_logged_time(self):
		# Deducting all of it is allowed: a ship can be passed on at zero hours.
		response = self._decide(deductions="241")
		self.assertEqual(T2.objects.count(), 0)
		self.assertTrue(any("Deduction too large" in m for m in message_texts(response)))
		self._decide(deductions="240")
		self.assertEqual(T2.objects.count(), 1)

	def test_justification_length_limit(self):
		self._decide(justification="x" * 1001)
		self.assertEqual(T2.objects.count(), 0)

	def test_feedback_length_limit(self):
		# Long enough for a thorough write-up, short enough for one Slack message.
		self._decide(feedback="x" * 39001)
		self.assertEqual(T2.objects.count(), 0)
		self._decide(feedback="x" * 39000)
		self.assertEqual(T2.objects.get().feedback, "x" * 39000)

	def test_ship_must_be_in_t2_queue(self):
		ship = make_ship(self.project, status=Ship.ShipStatus.T1_QUEUE)
		response = self._decide(ship=ship)
		ship.refresh_from_db()
		self.assertEqual(ship.status, Ship.ShipStatus.T1_QUEUE)
		self.assertIn("ship not in T2 queue", message_texts(response))

	def test_audit_log_recorded(self):
		self._decide(deductions="15")
		log = AuditLog.objects.get(action="t2_decision")
		self.assertEqual(log.metadata["deductions"], 15)
		self.assertEqual(log.metadata["new_ship_status"], Ship.ShipStatus.T3_QUEUE)

	def test_approving_with_no_screenshot_leaves_the_projects(self):
		self._decide()
		self.assertEqual(T2.objects.get().airtable_screenshot, "")

	def test_an_uploaded_airtable_screenshot_is_stored_on_the_review_only(self):
		original = self.project.image_url
		self._decide(airtable_screenshot_file=image_upload("cover.png"))
		stored = T2.objects.get().airtable_screenshot
		self.assertTrue(stored.startswith("images/"))
		self.assertTrue(stored.endswith(".png"))
		self.project.refresh_from_db()
		self.assertEqual(self.project.image_url, original)

	def test_a_pasted_airtable_screenshot_link_is_stored(self):
		with patch.object(review_views, "is_valid_image_url", return_value=True):
			self._decide(airtable_screenshot_url="https://example.com/shot.png")
		self.assertEqual(T2.objects.get().airtable_screenshot, "https://example.com/shot.png")

	def test_a_link_that_isnt_an_image_bounces(self):
		with patch.object(review_views, "is_valid_image_url", return_value=False):
			response = self._decide(airtable_screenshot_url="https://example.com/page")
		self.assertFalse(T2.objects.exists())
		self.ship.refresh_from_db()
		self.assertEqual(self.ship.status, Ship.ShipStatus.T2_QUEUE)
		self.assertIn("reachable image URL", " ".join(message_texts(response)))

	def test_a_link_that_isnt_http_is_refused_without_fetching(self):
		with patch.object(review_views, "is_valid_image_url") as check:
			self._decide(airtable_screenshot_url="file:///etc/passwd")
		check.assert_not_called()
		self.assertFalse(T2.objects.exists())

	def test_an_upload_that_isnt_an_image_bounces(self):
		from django.core.files.uploadedfile import SimpleUploadedFile
		self._decide(airtable_screenshot_file=SimpleUploadedFile("x.png", b"not an image"))
		self.assertFalse(T2.objects.exists())

	def test_both_an_upload_and_a_link_bounces(self):
		self._decide(
			airtable_screenshot_file=image_upload(),
			airtable_screenshot_url="https://example.com/shot.png",
		)
		self.assertFalse(T2.objects.exists())

	def test_a_screenshot_is_ignored_when_not_approving(self):
		self._decide(
			decision=T2.Decision.RETURN_T1, feedback="redo",
			airtable_screenshot_file=image_upload(),
		)
		self.assertEqual(T2.objects.get().airtable_screenshot, "")

	def test_the_review_page_has_the_screenshot_picker(self):
		response = self.client.get(reverse("ysws_review_project", args=[self.ship.id]))
		self.assertContains(response, 'enctype="multipart/form-data"')
		self.assertContains(response, 'name="airtable_screenshot_file"')
		self.assertContains(response, 'name="airtable_screenshot_url"')


class T3ChecklistTests(BaseTestCase):
	"""HQ's submission guidelines, shown beside the T3 verdict.

	They guide the reviewer but don't gate Approve; what was ticked is audited.
	"""

	def setUp(self):
		super().setUp()
		self.reviewer = grant_perms(make_user("t3rev"), "t3_review")
		self.client.force_login(self.reviewer)
		self.author = make_user("author", slack_id="U0AUTHOR", layers=10)
		self.ship = make_ship(make_project(self.author, shippable=True), status=Ship.ShipStatus.T3_QUEUE)

	def _decide(self, **overrides):
		data = {
			"decision": T3.Decision.APPROVE,
			"internal_notes": "clean",
			"payout_time": "120",
			"airtable_time": "120",
			"justification": "Hours match the journals.",
		}
		data.update(overrides)
		return self.client.post(reverse("t3_decision", args=[self.ship.id]), data)

	def test_approval_without_the_checklist_finalizes(self):
		self._decide()
		self.ship.refresh_from_db()
		self.assertEqual(self.ship.status, Ship.ShipStatus.FINALIZED)
		self.assertTrue(T3.objects.filter(decision=T3.Decision.APPROVE).exists())
		log = AuditLog.objects.get(action="t3_decision")
		self.assertEqual(log.metadata["checklist"], [])

	def test_a_partly_ticked_checklist_approves_and_audits_only_the_ticks(self):
		half = [item["key"] for item in T3_CHECKLIST[:4]]
		self._decide(checklist=[*half, "made_it_up"])
		self.ship.refresh_from_db()
		self.assertEqual(self.ship.status, Ship.ShipStatus.FINALIZED)
		log = AuditLog.objects.get(action="t3_decision")
		self.assertEqual(log.metadata["checklist"], half)

	def test_a_full_checklist_approves(self):
		self._decide(**t3_checklist())
		self.ship.refresh_from_db()
		self.assertEqual(self.ship.status, Ship.ShipStatus.FINALIZED)

	def test_returns_are_never_gated_by_it(self):
		self._decide(decision=T3.Decision.RETURN_T2)
		self.ship.refresh_from_db()
		self.assertEqual(self.ship.status, Ship.ShipStatus.T2_QUEUE)

	def test_a_ship_out_of_the_queue_is_told_that_not_the_checklist(self):
		Ship.objects.filter(pk=self.ship.pk).update(status=Ship.ShipStatus.T2_QUEUE)
		response = self._decide()
		self.assertIn("ship not in T3 queue", message_texts(response))

	def test_what_was_ticked_is_audited(self):
		self._decide(**t3_checklist())
		log = AuditLog.objects.get(action="t3_decision")
		self.assertEqual(log.metadata["checklist"], [item["key"] for item in T3_CHECKLIST])

	def test_the_checklist_is_on_the_review_page(self):
		response = self.client.get(reverse("fraud_review_project", args=[self.ship.id]))
		self.assertEqual(response.context["t3_checklist"], T3_CHECKLIST)
		for item in T3_CHECKLIST:
			self.assertContains(response, escape(item["label"]))


class T3DecisionTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		self.reviewer = grant_perms(make_user("t3rev"), "t3_review")
		self.client.force_login(self.reviewer)
		self.author = make_user("author", slack_id="U0AUTHOR", layers=10)
		self.project = make_project(self.author, shippable=True)
		self.ship = make_ship(self.project, status=Ship.ShipStatus.T3_QUEUE)

	def _decide(self, ship=None, **overrides):
		data = {
			"decision": T3.Decision.APPROVE,
			"internal_notes": "clean",
			"payout_time": "120",
			"airtable_time": "120",
			"justification": "Hours match the journals.",
			**t3_checklist(),
		}
		data.update(overrides)
		ship = ship or self.ship
		return self.client.post(reverse("t3_decision", args=[ship.id]), data)

	def _author_layers(self):
		self.author.hackclub_profile.refresh_from_db()
		return self.author.hackclub_profile.layers

	def test_approval_needs_no_internal_notes(self):
		self._decide(internal_notes="")
		self.ship.refresh_from_db()
		self.assertEqual(self.ship.status, Ship.ShipStatus.FINALIZED)
		self.assertEqual(T3.objects.get().internal_notes, "")

	def test_returns_need_internal_notes(self):
		for decision in (T3.Decision.RETURN_T1, T3.Decision.RETURN_T2):
			with self.subTest(decision=decision):
				response = self._decide(decision=decision, internal_notes="  ")
				self.ship.refresh_from_db()
				self.assertEqual(self.ship.status, Ship.ShipStatus.T3_QUEUE)
				self.assertFalse(T3.objects.exists())
				self.assertIn("Write internal notes before returning this ship.", message_texts(response))

	def test_approve_finalizes_and_pays_out(self):
		self._decide(payout_time="120")
		self.ship.refresh_from_db()
		self.assertEqual(self.ship.status, Ship.ShipStatus.FINALIZED)
		self.assertEqual(self._author_layers(), 26)

		t3 = T3.objects.get()
		self.assertEqual(t3.payout_time, 120)
		self.assertEqual(t3.airtable_time, 120)
		self.assertEqual(t3.reviewer, self.reviewer)

	def test_approval_leaves_lapses_logged_since_the_ship_for_the_next_one(self):
		# Signed off or not, a lapse that wasn't shipped isn't this ship's to pay.
		reviewed = make_journal(self.project, time_spent=60)
		approve_timelapse(reviewed)
		unreviewed = make_journal(self.project, time_spent=60)
		self.assertEqual(payable_minutes_for_ship(self.ship), 240)

		self._decide(payout_time="240", airtable_time="240")
		reviewed.refresh_from_db()
		unreviewed.refresh_from_db()
		self.assertIsNone(reviewed.ship)
		self.assertIsNone(unreviewed.ship)
		self.assertNotIn("claimed_journal_ids", AuditLog.objects.get(action="t3_decision").metadata)

		# Shipped next time, they're paid by that ship.
		next_ship = Ship.objects.create(project=self.project, status=Ship.ShipStatus.T3_QUEUE)
		self.project.journals.filter(ship__isnull=True).update(ship=next_ship)
		approve_timelapse(unreviewed)
		self.assertEqual(payable_minutes_for_ship(next_ship), 120)

	def test_returns_leave_lapses_logged_since_the_ship_unshipped(self):
		reviewed = make_journal(self.project, time_spent=60)
		approve_timelapse(reviewed)
		self._decide(decision=T3.Decision.RETURN_T2)
		reviewed.refresh_from_db()
		self.assertIsNone(reviewed.ship)

	def test_returns_do_not_pay_out(self):
		cases = {
			T3.Decision.RETURN_T1: Ship.ShipStatus.T1_QUEUE,
			T3.Decision.RETURN_T2: Ship.ShipStatus.T2_QUEUE,
		}
		for decision, expected_status in cases.items():
			with self.subTest(decision=decision):
				ship = make_ship(self.project, status=Ship.ShipStatus.T3_QUEUE, journal_minutes=())
				self._decide(ship=ship, decision=decision)
				ship.refresh_from_db()
				self.assertEqual(ship.status, expected_status)
		self.assertEqual(self._author_layers(), 10)

	def test_invalid_decision_rejected(self):
		self._decide(decision="??")
		self.ship.refresh_from_db()
		self.assertEqual(self.ship.status, Ship.ShipStatus.T3_QUEUE)
		self.assertEqual(T3.objects.count(), 0)
		self.assertEqual(self._author_layers(), 10)

	def test_non_integer_times_rejected(self):
		for overrides in ({"payout_time": "abc"}, {"airtable_time": "abc"}):
			with self.subTest(**overrides):
				self._decide(**overrides)
				self.assertEqual(T3.objects.count(), 0)

	def test_ship_must_be_in_t3_queue(self):
		ship = make_ship(self.project, status=Ship.ShipStatus.T2_QUEUE, journal_minutes=())
		response = self._decide(ship=ship)
		ship.refresh_from_db()
		self.assertEqual(ship.status, Ship.ShipStatus.T2_QUEUE)
		self.assertIn("ship not in T3 queue", message_texts(response))

	def test_a_ship_t3_sent_back_can_be_approved_where_it_waits(self):
		for decision, waiting in (
			(T3.Decision.RETURN_T1, Ship.ShipStatus.T1_QUEUE),
			(T3.Decision.RETURN_T2, Ship.ShipStatus.T2_QUEUE),
		):
			with self.subTest(decision=decision):
				# A shipper of its own each time, so the week's base-rate
				# allowance is untouched and the payout is the full 16.
				author = make_user(f"author-{decision}", layers=10)
				ship = make_ship(make_project(author, shippable=True), status=Ship.ShipStatus.T3_QUEUE)
				self._decide(ship=ship, decision=decision)
				ship.refresh_from_db()
				self.assertEqual(ship.status, waiting)

				self._decide(ship=ship, payout_time="120")
				ship.refresh_from_db()
				self.assertEqual(ship.status, Ship.ShipStatus.FINALIZED)
				author.hackclub_profile.refresh_from_db()
				self.assertEqual(author.hackclub_profile.layers, 26)
				log = AuditLog.objects.filter(action="t3_decision").latest("id")
				self.assertEqual(log.metadata["previous_ship_status"], waiting)

	def test_a_ship_t3_sent_back_cannot_be_sent_back_again_from_t3(self):
		self._decide(decision=T3.Decision.RETURN_T2)
		response = self._decide(decision=T3.Decision.RETURN_T1)
		self.ship.refresh_from_db()
		self.assertEqual(self.ship.status, Ship.ShipStatus.T2_QUEUE)
		self.assertEqual(T3.objects.count(), 1)
		self.assertIn(
			"This ship isn't in the T3 queue, so it can only be approved from here.",
			message_texts(response),
		)

	def test_the_return_is_overridable_only_while_the_ship_still_waits_on_it(self):
		# T2 has since sent it to the shipper for changes: the T3 return is no
		# longer what it waits on, so T3 can't finalize it from there.
		self._decide(decision=T3.Decision.RETURN_T2)
		T2.objects.create(
			ship=self.ship, reviewer=self.reviewer, decision=T2.Decision.CHANGES,
			feedback="", justification="",
		)
		Ship.objects.filter(pk=self.ship.pk).update(status=Ship.ShipStatus.CHANGES_REQUESTED)
		response = self._decide()
		self.ship.refresh_from_db()
		self.assertEqual(self.ship.status, Ship.ShipStatus.CHANGES_REQUESTED)
		self.assertIn("ship not in T3 queue", message_texts(response))

	def test_a_returned_ship_with_unreviewed_lapses_is_refused_not_raised(self):
		ship = make_ship(self.project, status=Ship.ShipStatus.T3_QUEUE, journal_minutes=())
		self._decide(ship=ship, decision=T3.Decision.RETURN_T1)
		make_journal(self.project, ship=ship, time_spent=60)
		response = self._decide(ship=ship)
		ship.refresh_from_db()
		self.assertEqual(ship.status, Ship.ShipStatus.T1_QUEUE)
		self.assertIn(
			"This ship has lapses that haven't passed timelapse review yet.",
			message_texts(response),
		)

	def test_the_page_warns_a_returned_ship_is_not_in_t3(self):
		self._decide(decision=T3.Decision.RETURN_T2)
		response = self.client.get(reverse("fraud_review_project", args=[self.ship.id]))
		self.assertContains(response, "data-t3-return-warning")
		self.assertContains(response, "sent it back to T2")
		self.assertContains(response, "under T2 review now")

		in_queue = make_ship(self.project, status=Ship.ShipStatus.T3_QUEUE, journal_minutes=())
		response = self.client.get(reverse("fraud_review_project", args=[in_queue.id]))
		self.assertNotContains(response, "data-t3-return-warning")

	def test_multiplier_defaults_to_one_when_absent(self):
		self._decide()
		self.assertEqual(T3.objects.get().payout_multiplier, Decimal("1.0"))

	def test_payout_scaled_by_multiplier(self):
		# 120 minutes is 16 pearls flat; at 2.5x it is 40, on top of the 10 the
		# author already had.
		self._decide(payout_time="120", payout_multiplier="2.5")
		self.assertEqual(self._author_layers(), 50)
		self.assertEqual(T3.objects.get().payout_multiplier, Decimal("2.5"))

	def test_payout_can_be_scaled_down(self):
		self._decide(payout_time="120", payout_multiplier="0.5")
		self.assertEqual(self._author_layers(), 18)

	def test_multiplier_accepts_range_bounds(self):
		for raw in ("0.5", "3.0"):
			with self.subTest(multiplier=raw):
				# A fresh ship each time: approving one finalizes it, so
				# reusing it would be rejected on the second pass.
				T3.objects.all().delete()
				ship = make_ship(self.project, status=Ship.ShipStatus.T3_QUEUE, journal_minutes=())
				self._decide(ship=ship, payout_time="120", payout_multiplier=raw)
				self.assertEqual(T3.objects.get().payout_multiplier, Decimal(raw))

	def test_multiplier_snapped_to_step(self):
		# A value between two slider stops is rounded to one of them rather
		# than stored at a precision the form can't produce.
		self._decide(payout_multiplier="1.27")
		self.assertEqual(T3.objects.get().payout_multiplier, Decimal("1.3"))

	def test_multiplier_out_of_range_rejected(self):
		for raw in ("0.4", "3.1", "-1", "0"):
			with self.subTest(multiplier=raw):
				response = self._decide(payout_multiplier=raw)
				self.assertEqual(T3.objects.count(), 0)
				self.assertEqual(self._author_layers(), 10)
				self.assertTrue(
					any("Pearl multiplier must be between" in m for m in message_texts(response))
				)

	def test_non_numeric_multiplier_rejected(self):
		# "NaN" and "Infinity" are valid Decimal literals, so they get past the
		# parse and have to be caught on their own.
		for raw in ("lots", "NaN", "Infinity", "-Infinity"):
			with self.subTest(multiplier=raw):
				response = self._decide(payout_multiplier=raw)
				self.assertEqual(T3.objects.count(), 0)
				self.assertTrue(
					any("pearl multiplier" in m for m in message_texts(response))
				)

	def test_multiplier_does_not_change_recorded_times(self):
		# The multiplier moves pearls only — Airtable is still told how long
		# the work actually took.
		self._decide(payout_time="120", airtable_time="120", payout_multiplier="3.0")
		t3 = T3.objects.get()
		self.assertEqual(t3.payout_time, 120)
		self.assertEqual(t3.airtable_time, 120)

	def test_t2_no_longer_sets_the_multiplier(self):
		# A multiplier on the T2 review is history now: only the value posted
		# with this form counts.
		T2.objects.create(
			ship=self.ship, reviewer=self.reviewer, decision=T2.Decision.APPROVE,
			deductions=0, feedback="ok", justification="ok",
		)
		self._decide(payout_time="120", payout_multiplier="2.0")
		self.assertEqual(self._author_layers(), 42)

	def test_audit_log_records_payout(self):
		self._decide(payout_time="60")
		log = AuditLog.objects.get(action="t3_decision")
		self.assertEqual(log.metadata["payout_layers"], 8)
		self.assertEqual(log.metadata["payout_multiplier"], "1.0")

	def test_audit_log_records_multiplied_payout(self):
		self._decide(payout_time="60", payout_multiplier="2.0")
		log = AuditLog.objects.get(action="t3_decision")
		self.assertEqual(log.metadata["payout_layers"], 16)
		self.assertEqual(log.metadata["payout_multiplier"], "2.0")

	def test_slack_dm_sent(self):
		self._decide()
		self.slack_dm_mocks["review"].assert_called_once()

	def test_a_return_dms_the_note_to_the_shipper(self):
		for decision in (T3.Decision.RETURN_T1, T3.Decision.RETURN_T2):
			with self.subTest(decision=decision):
				ship = make_ship(self.project, status=Ship.ShipStatus.T3_QUEUE)
				self.slack_dm_mocks["review"].reset_mock()
				self._decide(ship=ship, decision=decision, feedback="Add a photo\r\nof the print.")
				self.assertEqual(T3.objects.get(ship=ship).feedback, "Add a photo\nof the print.")
				text, slack_id = self.slack_dm_mocks["review"].call_args.args
				self.assertEqual(slack_id, "U0AUTHOR")
				self.assertTrue(text.endswith(">>> Add a photo\nof the print."))

	def test_a_return_without_a_note_dms_as_before(self):
		self._decide(decision=T3.Decision.RETURN_T2)
		text, _ = self.slack_dm_mocks["review"].call_args.args
		self.assertTrue(text.endswith("has been returned to T2 reviewers!"))

	def test_an_approval_never_sends_or_keeps_the_note(self):
		self._decide(feedback="this should go nowhere")
		self.assertEqual(T3.objects.get().feedback, "")
		text, _ = self.slack_dm_mocks["review"].call_args.args
		self.assertIn("has been finalized", text)
		self.assertNotIn("this should go nowhere", text)

	def test_an_overlong_note_is_refused(self):
		self._decide(decision=T3.Decision.RETURN_T2, feedback="x" * (REVIEW_FEEDBACK_MAX_LENGTH + 1))
		self.assertFalse(T3.objects.exists())
		self.slack_dm_mocks["review"].assert_not_called()

	def test_the_return_note_shows_on_the_owners_project_page(self):
		self._decide(decision=T3.Decision.RETURN_T1, feedback="Thicker walls, please.")
		self.client.force_login(self.author)
		response = self.client.get(reverse("project_detail", args=[self.project.id]))
		self.assertEqual(response.context["ships"][0].latest_feedback, "Thicker walls, please.")

	def test_an_uploaded_airtable_screenshot_is_stored_on_the_review_only(self):
		original = self.project.image_url
		self._decide(airtable_screenshot_file=image_upload("cover.png"))
		stored = T3.objects.get().airtable_screenshot
		self.assertTrue(stored.startswith("images/"))
		self.assertTrue(stored.endswith(".png"))
		self.project.refresh_from_db()
		self.assertEqual(self.project.image_url, original)
		self.assertTrue(AuditLog.objects.get(action="t3_decision").metadata["custom_airtable_screenshot"])

	def test_a_pasted_airtable_screenshot_link_is_stored(self):
		with patch.object(review_views, "is_valid_image_url", return_value=True):
			self._decide(airtable_screenshot_url="https://example.com/shot.png")
		self.assertEqual(T3.objects.get().airtable_screenshot, "https://example.com/shot.png")

	def test_a_bad_airtable_screenshot_bounces_without_finalizing(self):
		with patch.object(review_views, "is_valid_image_url", return_value=False):
			response = self._decide(airtable_screenshot_url="https://example.com/page")
		self.assertFalse(T3.objects.exists())
		self.ship.refresh_from_db()
		self.assertEqual(self.ship.status, Ship.ShipStatus.T3_QUEUE)
		self.assertEqual(self._author_layers(), 10)
		self.assertIn("reachable image URL", " ".join(message_texts(response)))

	def test_a_screenshot_is_ignored_when_returning(self):
		self._decide(decision=T3.Decision.RETURN_T2, airtable_screenshot_file=image_upload())
		self.assertEqual(T3.objects.get().airtable_screenshot, "")


class FraudReviewProjectTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		self.reviewer = grant_perms(make_user("t3rev"), "t3_review")
		self.client.force_login(self.reviewer)
		self.project = make_project(make_user("author"), shippable=True)

	def test_deductions_subtracted_from_logged_time(self):
		ship = make_ship(self.project, status=Ship.ShipStatus.T3_QUEUE, journal_minutes=(100, 100))
		T2.objects.create(
			ship=ship, reviewer=self.reviewer, decision=T2.Decision.APPROVE,
			deductions=50, feedback="", justification="",
		)
		response = self.client.get(reverse("fraud_review_project", args=[ship.id]))
		self.assertEqual(response.context["logged_time"], 200)
		self.assertEqual(response.context["deductions"], 50)
		self.assertEqual(response.context["total_time"], 150)

	def test_latest_t2_deductions_used(self):
		ship = make_ship(self.project, status=Ship.ShipStatus.T3_QUEUE, journal_minutes=(100,))
		for deductions in (10, 30):
			T2.objects.create(
				ship=ship, reviewer=self.reviewer, decision=T2.Decision.APPROVE,
				deductions=deductions, feedback="", justification="",
			)
		response = self.client.get(reverse("fraud_review_project", args=[ship.id]))
		self.assertEqual(response.context["deductions"], 30)

	def test_total_time_clamped_at_zero(self):
		ship = make_ship(self.project, status=Ship.ShipStatus.T3_QUEUE, journal_minutes=(30,))
		T2.objects.create(
			ship=ship, reviewer=self.reviewer, decision=T2.Decision.APPROVE,
			deductions=100, feedback="", justification="",
		)
		response = self.client.get(reverse("fraud_review_project", args=[ship.id]))
		self.assertEqual(response.context["total_time"], 0)

	def test_the_screenshot_picker_starts_from_the_t2_choice(self):
		ship = make_ship(self.project, status=Ship.ShipStatus.T3_QUEUE, journal_minutes=(30,))
		response = self.client.get(reverse("fraud_review_project", args=[ship.id]))
		self.assertContains(response, 'enctype="multipart/form-data"')
		self.assertContains(response, 'name="airtable_screenshot_file"')
		self.assertContains(response, 'name="airtable_screenshot_url"')
		self.assertContains(response, "Defaults to the project screenshot.")

		T2.objects.create(
			ship=ship, reviewer=self.reviewer, decision=T2.Decision.APPROVE,
			deductions=0, feedback="", justification="",
			airtable_screenshot="https://example.com/t2.png",
		)
		response = self.client.get(reverse("fraud_review_project", args=[ship.id]))
		self.assertContains(response, 'src="https://example.com/t2.png"')
		self.assertContains(response, "Defaults to the screenshot the T2 reviewer chose.")


class PrintablesListingTests(BaseTestCase):
	"""Every review tier shows the listing's license and files."""

	def test_each_tier_shows_license_and_files(self):
		reviewer = grant_perms(make_user("rev"), "t1_review", "t2_review", "t3_review")
		self.client.force_login(reviewer)
		project = make_project(make_user("author"), shippable=True)
		for mock in self.model_info_mocks:
			mock.return_value = {
				"id": "12345", "slug": "cool-thing", "makesCount": 0,
				"license": {"id": "7", "name": "Creative Commons — Public Domain", "content": (
					'<div><span>✖ </span> | Sharing without <b>ATTRIBUTION</b></div>'
				)},
				"modified": "2026-03-02T10:00:00+00:00",
				"stls": [
					{"id": "7819259", "name": "bracket.step", "folder": "Parts", "modified": "2025-11-20T09:00:00+00:00"},
					{"id": "7819260", "name": "old.stl", "folder": "", "modified": "2024-05-01T09:00:00+00:00"},
				],
				"gcodes": [], "slas": [],
				"otherFiles": [{"id": "7819261", "name": "notes.txt", "folder": "", "modified": "2026-01-15T09:00:00+00:00"}],
			}
		pages = (
			("review_project", Ship.ShipStatus.T1_QUEUE),
			("ysws_review_project", Ship.ShipStatus.T2_QUEUE),
			("fraud_review_project", Ship.ShipStatus.T3_QUEUE),
		)
		for name, status in pages:
			with self.subTest(name):
				ship = make_ship(project, status=status, journal_minutes=(60,))
				response = self.client.get(reverse(name, args=[ship.id]))
				self.assertContains(response, "Creative Commons — Public Domain")
				self.assertContains(response, "Sharing without ATTRIBUTION")
				self.assertContains(response, '<span class="rv-file-folder-name">Parts</span>')
				self.assertContains(response, "bracket.step")
				self.assertContains(
					response,
					'href="https://www.printables.com/model/12345-cool-thing/files#preview.file.u0bgT"',
				)
				self.assertContains(response, "Page last updated Mar 2, 2026")
				self.assertContains(response, "Files last updated Jan 15, 2026")

	def test_model_id_is_read_from_any_page_of_the_model(self):
		# A link saved before links were normalised can point at a sub-page,
		# such as the edit page, and still names the same model.
		reviewer = grant_perms(make_user("rev"), "t1_review")
		self.client.force_login(reviewer)
		project = make_project(make_user("author"), shippable=True,
			printablesUrl="https://www.printables.com/model/1939421/edit")
		ship = make_ship(project, status=Ship.ShipStatus.T1_QUEUE, journal_minutes=(60,))
		response = self.client.get(reverse("review_project", args=[ship.id]))
		self.assertEqual(response.status_code, 200)
		review_lookup = self.model_info_mocks[
			self.MODEL_INFO_TARGETS.index("atlantis_site.views.admin.review.get_model_info")
		]
		review_lookup.assert_called_with("1939421", fresh=True)

	def test_link_is_shown_in_canonical_form(self):
		# Links stored before saving normalised them are shown, and copied, as
		# the model's own page on every review tier.
		reviewer = grant_perms(make_user("rev"), "t1_review", "t2_review", "t3_review")
		self.client.force_login(reviewer)
		project = make_project(make_user("author"), shippable=True,
			printablesUrl="http://printables.com/cs/model/1939421-cool-thing/files?x=1#top")
		pages = (
			("review_project", Ship.ShipStatus.T1_QUEUE),
			("ysws_review_project", Ship.ShipStatus.T2_QUEUE),
			("fraud_review_project", Ship.ShipStatus.T3_QUEUE),
		)
		for name, status in pages:
			with self.subTest(name):
				ship = make_ship(project, status=status, journal_minutes=(60,))
				response = self.client.get(reverse(name, args=[ship.id]))
				canonical = "https://www.printables.com/model/1939421-cool-thing"
				self.assertContains(response, f'href="{canonical}"')
				self.assertContains(response, f'data-copy="{canonical}"')
				self.assertContains(response, f">{canonical}</a>")
				self.assertNotContains(response, "/cs/model/")

	def test_unreachable_printables_says_so(self):
		reviewer = grant_perms(make_user("rev"), "t2_review")
		self.client.force_login(reviewer)
		ship = make_ship(make_project(make_user("author"), shippable=True),
			status=Ship.ShipStatus.T2_QUEUE, journal_minutes=(60,))
		for mock in self.model_info_mocks:
			mock.side_effect = ValueError("down")
		response = self.client.get(reverse("ysws_review_project", args=[ship.id]))
		self.assertContains(response, "Couldn't reach Printables for the license and files")


class PayoutScopeTests(BaseTestCase):
	"""Which journals a ship's payout covers.

	Journals stay on the ship they went out under, so a reship holds only what
	was logged after the last one. A rejected ship pays nothing, so its hours
	are still owed and belong to whichever ship finally pays.
	"""

	def setUp(self):
		super().setUp()
		self.reviewer = grant_perms(make_user("rev"), "t2_review", "t3_review")
		self.client.force_login(self.reviewer)
		self.project = make_project(make_user("author"), shippable=True)

	def _t2_page(self, ship):
		return self.client.get(reverse("ysws_review_project", args=[ship.id]))

	def _t3_page(self, ship):
		return self.client.get(reverse("fraud_review_project", args=[ship.id]))

	def test_rejected_ships_hours_carry_to_the_reship(self):
		make_ship(self.project, status=Ship.ShipStatus.REJECTED, journal_minutes=(180,))
		reship = make_ship(self.project, status=Ship.ShipStatus.T2_QUEUE, journal_minutes=(30,))
		self.assertEqual(self._t2_page(reship).context["logged_time"], 210)

		reship.status = Ship.ShipStatus.T3_QUEUE
		reship.save()
		self.assertEqual(self._t3_page(reship).context["logged_time"], 210)

	def test_every_rejection_since_the_last_payout_carries(self):
		for _ in range(2):
			make_ship(self.project, status=Ship.ShipStatus.REJECTED, journal_minutes=(60,))
		reship = make_ship(self.project, status=Ship.ShipStatus.T2_QUEUE, journal_minutes=(60,))
		self.assertEqual(self._t2_page(reship).context["logged_time"], 180)

	def test_finalized_ships_hours_are_not_paid_twice(self):
		make_ship(self.project, status=Ship.ShipStatus.FINALIZED, journal_minutes=(180,))
		update = make_ship(self.project, status=Ship.ShipStatus.T2_QUEUE, journal_minutes=(60,))
		self.assertEqual(self._t2_page(update).context["logged_time"], 60)

	def test_only_rejections_after_the_last_payout_carry(self):
		make_ship(self.project, status=Ship.ShipStatus.REJECTED, journal_minutes=(90,))
		make_ship(self.project, status=Ship.ShipStatus.FINALIZED, journal_minutes=(90,))
		make_ship(self.project, status=Ship.ShipStatus.REJECTED, journal_minutes=(30,))
		reship = make_ship(self.project, status=Ship.ShipStatus.T2_QUEUE, journal_minutes=(30,))
		self.assertEqual(self._t2_page(reship).context["logged_time"], 60)

	def test_the_last_payout_is_not_looked_up_once_per_figure(self):
		"""The T2 page reads several figures off one payout scope. The last
		finalized ship bounding it is part of each figure's query, not a
		lookup of its own ahead of every one."""
		make_ship(self.project, status=Ship.ShipStatus.FINALIZED, journal_minutes=(90,))
		update = make_ship(self.project, status=Ship.ShipStatus.T2_QUEUE, journal_minutes=(30,))
		with CaptureQueriesContext(connection) as queries:
			self.assertEqual(self._t2_page(update).context["logged_time"], 30)
		standalone = [
			q["sql"] for q in queries
			if q["sql"].startswith('SELECT "atlantis_site_ship"."id" AS "id" FROM "atlantis_site_ship" WHERE')
			and '"atlantis_site_ship"."id" <' in q["sql"]
		]
		self.assertEqual(standalone, [])

	def test_reviewers_are_looked_up_once_for_the_whole_page(self):
		"""Each tier, the timelapse notes and the comments all name people. One
		query fetches them all, however many there are."""
		ship = make_ship(self.project, status=Ship.ShipStatus.T2_QUEUE, journal_minutes=(30,))
		lookout, first, second, third, commenter = (
			make_user(name) for name in ("lookout", "first", "second", "third", "commenter")
		)
		TimelapseReview.objects.filter(journal__ship=ship).update(
			reviewer=lookout, internal_notes="blank screen",
		)
		T1.objects.create(ship=ship, reviewer=first, feedback="ok", internal_notes="ok", approved=True)
		T2.objects.create(ship=ship, reviewer=second, feedback="ok", justification="ok")
		T3.objects.create(
			ship=ship, reviewer=third, decision=T3.Decision.RETURN_T2,
			internal_notes="gaps", payout_time=0, airtable_time=0,
		)
		InternalComment.objects.create(ship=ship, author=commenter, text="remix?")

		with CaptureQueriesContext(connection) as queries:
			response = self._t2_page(ship)

		self.assertEqual(
			{e["actor"] for e in response.context["review_history"]},
			{"lookout", "first", "second", "third", "commenter"},
		)
		self.assertEqual(
			[tier["reviewer"] for tier in response.context["siblings"]],
			["first", "second", "third"],
		)
		people = [first.id, second.id, third.id, lookout.id, commenter.id]
		lookups = [
			q["sql"] for q in queries
			if '"auth_user"."id" IN (' in q["sql"]
			or any(
				re.search(rf'"(auth_user"\."id|atlantis_site_profile"\."user_id)" = {pk}\b', q["sql"])
				for pk in people
			)
		]
		self.assertEqual(len(lookups), 1, lookups)
		joined = [
			q["sql"] for q in queries
			if re.match(r'SELECT "atlantis_site_(t1|t2|t3|timelapsereview|internalcomment)"', q["sql"])
			and 'JOIN "auth_user"' in q["sql"]
		]
		self.assertEqual(joined, [])

	def test_unshipped_journals_are_not_paid_for(self):
		# Reviewed or not: only what was shipped counts.
		ship = make_ship(self.project, status=Ship.ShipStatus.T2_QUEUE, journal_minutes=(60,))
		approve_timelapse(make_journal(self.project, time_spent=120))
		make_journal(self.project, time_spent=45)
		self.assertEqual(self._t2_page(ship).context["logged_time"], 60)

	def test_deduction_ceiling_covers_the_carried_hours(self):
		make_ship(self.project, status=Ship.ShipStatus.REJECTED, journal_minutes=(180,))
		reship = make_ship(self.project, status=Ship.ShipStatus.T2_QUEUE, journal_minutes=(30,))

		self.client.post(reverse("t2_decision", args=[reship.id]), {
			"decision": T2.Decision.APPROVE, "deductions": "200",
			"feedback": "good", "justification": "solid work",
		})

		reship.refresh_from_db()
		self.assertEqual(reship.status, Ship.ShipStatus.T3_QUEUE)
		self.assertEqual(T2.objects.get(ship=reship).deductions, 200)

	def _t2_decide(self, ship, decision, deductions):
		self.client.post(reverse("t2_decision", args=[ship.id]), {
			"decision": decision, "deductions": str(deductions),
			"feedback": "fix it", "justification": "checked the hours",
		})
		ship.refresh_from_db()

	def test_a_returning_passs_deduction_stays_deducted(self):
		# Deducted while sending the ship back, the time stays off: the next
		# pass reviews what's left, and its own deduction comes off on top.
		ship = make_ship(self.project, status=Ship.ShipStatus.T2_QUEUE, journal_minutes=(180,))
		self._t2_decide(ship, T2.Decision.RETURN_T1, 60)
		self.assertEqual(ship.status, Ship.ShipStatus.T1_QUEUE)
		Ship.objects.filter(id=ship.id).update(status=Ship.ShipStatus.T2_QUEUE)

		response = self._t2_page(ship)
		self.assertEqual(response.context["kept_deductions"], 60)
		self.assertEqual(response.context["carried_deductions"], 0)
		self.assertEqual(response.context["logged_time"], 120)
		self.assertNotContains(response, 'value="60"')

		# The ceiling is what's left, not the whole.
		self._t2_decide(ship, T2.Decision.APPROVE, 121)
		self.assertEqual(ship.status, Ship.ShipStatus.T2_QUEUE)
		self._t2_decide(ship, T2.Decision.APPROVE, 15)
		self.assertEqual(ship.status, Ship.ShipStatus.T3_QUEUE)

		response = self._t3_page(ship)
		self.assertEqual(response.context["deductions"], 75)
		self.assertEqual(response.context["total_time"], 105)

	def test_each_returning_pass_adds_to_the_deduction(self):
		ship = make_ship(self.project, status=Ship.ShipStatus.T2_QUEUE, journal_minutes=(180,))
		self._t2_decide(ship, T2.Decision.CHANGES, 30)
		Ship.objects.filter(id=ship.id).update(status=Ship.ShipStatus.T2_QUEUE)
		self._t2_decide(ship, T2.Decision.RETURN_T1, 20)
		Ship.objects.filter(id=ship.id).update(status=Ship.ShipStatus.T2_QUEUE)
		self._t2_decide(ship, T2.Decision.APPROVE, 0)

		self.assertEqual(self._t3_page(ship).context["deductions"], 50)

	def test_an_earlier_returns_deduction_is_not_applied_again(self):
		# Returns recorded before deductions were kept count as they did: a
		# later pass that deducted the same time again replaces them, so the
		# time comes off once.
		ship = make_ship(self.project, status=Ship.ShipStatus.T3_QUEUE, journal_minutes=(180,))
		for decision in (T2.Decision.RETURN_T1, T2.Decision.APPROVE):
			T2.objects.create(
				ship=ship, reviewer=self.reviewer, decision=decision,
				deductions=60, feedback="", justification="",
			)
		self.assertEqual(self._t3_page(ship).context["deductions"], 60)

	def test_the_latest_pass_is_the_one_carried(self):
		# A later pass that lowered the deduction stands over an earlier one.
		ship = make_ship(self.project, status=Ship.ShipStatus.T2_QUEUE, journal_minutes=(180,))
		for deductions in (60, 15):
			T2.objects.create(
				ship=ship, reviewer=self.reviewer, decision=T2.Decision.RETURN_T1,
				deductions=deductions, feedback="", justification="",
			)
		self.assertEqual(self._t2_page(ship).context["carried_deductions"], 15)

	def test_a_rejected_ships_deduction_carries_to_the_reship(self):
		# Its hours carry to the reship (above), so the call on them does too.
		rejected = make_ship(self.project, status=Ship.ShipStatus.REJECTED, journal_minutes=(180,))
		T2.objects.create(
			ship=rejected, reviewer=self.reviewer, decision=T2.Decision.RETURN_T1,
			deductions=45, feedback="", justification="",
		)
		reship = make_ship(self.project, status=Ship.ShipStatus.T2_QUEUE, journal_minutes=(30,))
		self.assertEqual(self._t2_page(reship).context["carried_deductions"], 45)

	def test_a_paid_ships_deduction_does_not_carry(self):
		paid = make_ship(self.project, status=Ship.ShipStatus.FINALIZED, journal_minutes=(180,))
		T2.objects.create(
			ship=paid, reviewer=self.reviewer, decision=T2.Decision.APPROVE,
			deductions=45, feedback="", justification="",
		)
		update = make_ship(self.project, status=Ship.ShipStatus.T2_QUEUE, journal_minutes=(60,))
		self.assertEqual(self._t2_page(update).context["carried_deductions"], 0)


class ReviewPageEvidenceTests(BaseTestCase):
	"""What the project review pages put in front of a reviewer."""

	def setUp(self):
		super().setUp()
		self.reviewer = grant_perms(make_user("t1rev"), "t1_review")
		self.client.force_login(self.reviewer)
		self.project = make_project(make_user("author"), shippable=True)
		self.ship = make_ship(self.project, journal_minutes=(60,))
		self.journal = self.ship.journals.get()
		self.session = self.journal.timelapses.get()

	def _page(self):
		return self.client.get(reverse("review_project", args=[self.ship.id]))

	def test_the_lookout_description_travels_with_the_recording(self):
		"""What the Lookout reviewer wrote is why the video isn't embedded here.

		It is hung on the session objects the page renders, which only works if
		they are the prefetched ones — a fresh `timelapses.all()` in the
		template would quietly drop it and show "no description" instead.
		"""
		TimelapseAnnotation.objects.create(
			review=self.journal.timelapse_review,
			session=self.session,
			description="Modelled the bracket start to finish, no gaps.",
		)

		response = self._page()
		self.assertContains(response, "Modelled the bracket start to finish, no gaps.")
		self.assertNotContains(response, "No description from Lookout review")

	def test_a_review_links_to_its_checkpoint_post(self):
		permalink = "https://hackclub.slack.com/archives/C0CHECK/p1765123456000100"
		T1.objects.create(
			ship=self.ship, reviewer=self.reviewer, feedback="ok", internal_notes="ok",
			approved=False, checkpoint_permalink=permalink,
		)
		T1.objects.create(ship=self.ship, reviewer=self.reviewer, feedback="", internal_notes="", approved=True)
		response = self._page()
		# The one with a post gets the button; the one without gets nothing to click.
		self.assertContains(response, f'href="{permalink}"', count=1)
		self.assertContains(response, "Open in Slack", count=1)

	@override_settings(REVIEW_CHECKPOINT_ID="C0CHECK")
	def test_a_review_without_a_stored_link_finds_its_post_when_clicked(self):
		t1 = T1.objects.create(ship=self.ship, reviewer=self.reviewer, feedback="", internal_notes="", approved=False)
		at = t1.reviewed_at.timestamp()
		link = f"<https://atlantis.hackclub.com/projects/{self.project.id}|{self.project.title}>"
		other = f"<https://atlantis.hackclub.com/projects/{self.project.id}0|Other>"
		self.slack_history_mock.return_value = {"ok": True, "messages": [
			# Closer in time than the real post, but each one wrong in its own way.
			{"ts": f"{at + 1:.6f}", "text": f"<@U1> the T1 rejection of your project {link} has been rolled back by <@U2>."},
			{"ts": f"{at + 2:.6f}", "text": f"<@U1> your project {other} has been T1 reviewed by <@U2> and rejected."},
			{"ts": f"{at - 3:.6f}", "text": f"<@U1> your project {link} has been T2 reviewed by <@U2> and approved."},
			{"ts": f"{at + 5:.6f}", "text": f"<@U1> your project {link} has been T1 reviewed by <@U2> and rejected."},
			{"ts": f"{at + 40:.6f}", "text": f"<@U1> your project {link} has been T1 reviewed by <@U2> and approved."},
		]}

		# Rendering the page leaves Slack alone; only the click looks.
		url = reverse("review_checkpoint_post", args=["t1", t1.id])
		self.assertContains(self._page(), f'href="{url}"', count=1)
		self.slack_history_mock.assert_not_called()

		expected = fake_slack_permalink("C0CHECK", f"{at + 5:.6f}")
		self.assertRedirects(self.client.get(url), expected, fetch_redirect_response=False)
		kwargs = self.slack_history_mock.call_args.kwargs
		self.assertAlmostEqual(float(kwargs["oldest"]), at - 60, places=5)
		self.assertAlmostEqual(float(kwargs["latest"]), at + 60, places=5)
		self.assertEqual(T1.objects.get().checkpoint_permalink, expected)

		# Kept: the next click and the next page go straight to it.
		self.assertRedirects(self.client.get(url), expected, fetch_redirect_response=False)
		self.assertEqual(self.slack_history_mock.call_count, 1)
		self.assertContains(self._page(), f'href="{expected}"', count=1)

	@override_settings(REVIEW_CHECKPOINT_ID="C0CHECK")
	def test_a_post_that_cant_be_found_stores_nothing(self):
		t1 = T1.objects.create(ship=self.ship, reviewer=self.reviewer, feedback="", internal_notes="", approved=True)
		page = f"http://testserver{reverse('review_project', args=[self.ship.id])}"
		response = self.client.get(
			reverse("review_checkpoint_post", args=["t1", t1.id]), HTTP_REFERER=page, follow=True,
		)
		self.assertRedirects(response, page)
		self.assertIn("Couldn't find this T1 review's post in the checkpoint channel.", message_texts(response))
		self.assertEqual(T1.objects.get().checkpoint_permalink, "")

	def test_only_an_uploaded_fusion_design_gets_a_preview(self):
		"""The page reads the file itself, so a link elsewhere can't be previewed."""
		for value, previewed in (
			("editor_models/abc.f3d", True),
			("editor_models/abc.F3Z", True),
			("editor_models/abc.sldprt", False),
			("https://a360.co/abc", False),
			("https://example.com/abc.f3d", False),
		):
			with self.subTest(value=value):
				self.project.editor_model_url = value
				self.project.save()
				response = self._page()
				if previewed:
					self.assertContains(response, f'data-fusion-url="{reverse("serve_media", args=[value])}"')
				else:
					self.assertNotContains(response, "data-fusion-url")

	def test_only_an_uploaded_freecad_document_gets_a_preview(self):
		"""As with Fusion: the page reads the file itself, so only a stored
		.FCStd is previewed, and it never also gets the Fusion card."""
		for value, previewed in (
			("editor_models/abc.fcstd", True),
			("editor_models/abc.FCStd", True),
			("editor_models/abc.f3d", False),
			("editor_models/abc.zip", False),
			("https://example.com/abc.FCStd", False),
		):
			with self.subTest(value=value):
				self.project.editor_model_url = value
				self.project.save()
				response = self._page()
				url = reverse("serve_media", args=[value])
				if previewed:
					self.assertContains(response, 'data-card="freecad"')
					self.assertContains(response, f'data-fusion-url="{url}"', count=1)
					self.assertContains(response, "atlantis_site/freecad_viewer.js")
					self.assertContains(response, 'data-occt-base="https://cdn.jsdelivr.net/npm/occt-import-js@')
				else:
					self.assertNotContains(response, 'data-card="freecad"')

	def test_an_uploaded_zip_gets_a_file_list(self):
		"""A zip is read in the page too, so only a stored one gets the card,
		and the viewer for the designs inside comes with it."""
		for value, listed in (
			("editor_models/abc.zip", True),
			("editor_models/abc.ZIP", True),
			("editor_models/abc.fcstd", False),
			("https://example.com/abc.zip", False),
		):
			with self.subTest(value=value):
				self.project.editor_model_url = value
				self.project.save()
				response = self._page()
				if listed:
					self.assertContains(response, 'data-card="zipfiles"')
					self.assertContains(response, f'data-zip-url="{reverse("serve_media", args=[value])}"')
					self.assertContains(response, "atlantis_site/zip_viewer.js")
					self.assertContains(response, "data-zip-files")
					# The designs inside are previewed in the pane, not in
					# cards of their own.
					self.assertNotContains(response, 'data-card="freecad"')
					self.assertNotContains(response, 'data-card="fusion"')
				else:
					self.assertNotContains(response, 'data-card="zipfiles"')

	def test_the_cad_cards_share_one_viewer_markup(self):
		for value, card in (("editor_models/abc.f3d", "fusion"), ("editor_models/abc.fcstd", "freecad")):
			with self.subTest(value=value):
				self.project.editor_model_url = value
				self.project.save()
				response = self._page()
				self.assertContains(response, f'data-card="{card}"')
				self.assertContains(response, "data-cad-viewer", count=1)
				self.assertContains(response, "caca/viewer.css", count=1)

	def test_a_recording_nobody_described_says_so(self):
		self.assertContains(self._page(), "No description from Lookout review")

	def test_the_page_says_where_the_ship_stands_at_every_tier(self):
		T1.objects.create(
			ship=self.ship, reviewer=self.reviewer,
			feedback="ok", internal_notes="ok", approved=True,
		)
		tiers = {tier["label"]: tier for tier in self._page().context["siblings"]}

		self.assertEqual(tiers["T1"]["state"], "approved")
		self.assertEqual(tiers["T1"]["reviewer"], "t1rev")
		self.assertEqual(tiers["T2"]["state"], "")
		self.assertEqual(tiers["T3"]["state"], "")

	def test_only_the_latest_pass_per_tier_is_shown(self):
		"""A ship round the loop has older passes; those are the history's job."""
		for approved in (True, False):
			T1.objects.create(
				ship=self.ship, reviewer=self.reviewer,
				feedback="", internal_notes="", approved=approved,
			)
		tiers = {tier["label"]: tier for tier in self._page().context["siblings"]}
		self.assertEqual(tiers["T1"]["state"], "rejected")

	def test_the_journal_summary_counts_approved_time_not_tracked(self):
		# Signed off, or the ship is held out of T1 and there is no page to read.
		approve_timelapse(make_journal(self.project, ship=self.ship, time_spent=120))
		stats = self._page().context["journal_stats"]

		self.assertEqual(stats["count"], 2)
		self.assertEqual(stats["total_display"], "3h 0m")
		self.assertEqual(stats["average_display"], "1h 30m")
		self.assertEqual(stats["low_display"], "1h 0m")
		self.assertEqual(stats["high_display"], "2h 0m")


class InternalCommentTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		self.reviewer = grant_perms(make_user("t1rev", slack_username="T1 Rev"), "t1_review")
		self.client.force_login(self.reviewer)
		self.author = make_user("author")
		self.project = make_project(self.author, shippable=True)
		self.ship = make_ship(self.project)

	def _comment(self, ship=None, **overrides):
		data = {"text": "printables listing looks like a remix"}
		data.update(overrides)
		ship = ship or self.ship
		return self.client.post(
			reverse("add_internal_comment", args=[ship.id]),
			data,
			HTTP_REFERER=reverse("review_project", args=[ship.id]),
		)

	def test_get_not_allowed(self):
		self.assertEqual(
			self.client.get(reverse("add_internal_comment", args=[self.ship.id])).status_code, 405
		)

	def test_comment_recorded_without_a_review_action(self):
		response = self._comment()

		comment = InternalComment.objects.get()
		self.assertEqual(comment.ship, self.ship)
		self.assertEqual(comment.author, self.reviewer)
		self.assertEqual(comment.text, "printables listing looks like a remix")
		self.assertEqual(response.url, reverse("review_project", args=[self.ship.id]))

		# No decision was taken: the ship stays put and nothing was paid out.
		self.ship.refresh_from_db()
		self.assertEqual(self.ship.status, Ship.ShipStatus.T1_QUEUE)
		self.assertEqual(T1.objects.count(), 0)
		self.assertEqual(self.reviewer.hackclub_profile.layers, 0)

	def test_text_is_stripped(self):
		self._comment(text="   spaced out   ")
		self.assertEqual(InternalComment.objects.get().text, "spaced out")

	def test_empty_text_rejected(self):
		response = self._comment(text="   ")
		self.assertEqual(InternalComment.objects.count(), 0)
		self.assertIn("An internal comment can't be empty.", message_texts(response))

	def test_too_long_text_rejected(self):
		response = self._comment(text="x" * 1001)
		self.assertEqual(InternalComment.objects.count(), 0)
		self.assertIn(
			"Internal comment too long (max 1000 characters).", message_texts(response)
		)

		cache.clear()
		self._comment(text="x" * 1000)
		self.assertEqual(InternalComment.objects.count(), 1)

	def test_falls_back_to_root_without_a_referer(self):
		response = self.client.post(
			reverse("add_internal_comment", args=[self.ship.id]), {"text": "no referer"}
		)
		self.assertEqual(response.url, "/")

	def test_audit_log_recorded(self):
		self._comment()
		log = AuditLog.objects.get(action="internal_comment")
		self.assertEqual(log.actor, self.reviewer)
		self.assertEqual(log.metadata["ship_id"], self.ship.id)
		self.assertEqual(log.metadata["comment_id"], InternalComment.objects.get().id)

	def test_unknown_ship_404(self):
		response = self.client.post(reverse("add_internal_comment", args=[99999]), {"text": "hi"})
		self.assertEqual(response.status_code, 404)

	def test_shown_in_the_review_history_of_every_review_page(self):
		self._comment()
		organizer = grant_perms(make_user("organizer"), "organizer")
		self.client.force_login(organizer)

		for name in ("review_project", "ysws_review_project", "fraud_review_project"):
			with self.subTest(page=name):
				response = self.client.get(reverse(name, args=[self.ship.id]))
				self.assertContains(response, "printables listing looks like a remix")
				self.assertContains(response, "T1 Rev")
				self.assertEqual(
					[e["type"] for e in response.context["review_history"]],
					["timelapse", "comment"],
				)

	def test_interleaved_with_review_actions_oldest_first(self):
		self.client.post(
			reverse("t1_decision", args=[self.ship.id]),
			{"feedback": "nice", "internal_notes": "ok", "approved": "approved", **t1_checklist()},
		)
		self._comment()

		response = self.client.get(reverse("review_project", args=[self.ship.id]))
		self.assertEqual(
			[e["type"] for e in response.context["review_history"]],
			["timelapse", "t1", "comment"],
		)

	def test_shown_while_reviewing_a_later_ship_of_the_project(self):
		self._comment()
		self.ship.status = Ship.ShipStatus.REJECTED
		self.ship.save()
		reship = make_ship(self.project)

		response = self.client.get(reverse("review_project", args=[reship.id]))
		self.assertContains(response, "printables listing looks like a remix")
		self.assertContains(response, f"on ship #{self.ship.id}")

	def test_hidden_from_the_project_owner_and_explorers(self):
		self._comment()

		self.client.force_login(self.author)
		owner_view = self.client.get(reverse("project_detail", args=[self.project.id]))
		self.assertNotContains(owner_view, "printables listing looks like a remix")

		self.client.force_login(make_user("explorer"))
		visitor_view = self.client.get(
			reverse("project_detail", args=[self.project.id])
		)
		self.assertNotContains(visitor_view, "printables listing looks like a remix")

	def test_t3_reviewer_can_comment(self):
		self.client.force_login(grant_perms(make_user("fraudguy"), "t3_review"))
		self._comment()
		self.assertEqual(InternalComment.objects.count(), 1)

	def test_staff_without_perms_cannot_comment(self):
		staff = make_user("staffonly")
		staff.is_staff = True
		staff.save()
		self.client.force_login(staff)
		self.assertEqual(self._comment().status_code, 302)
		self.assertEqual(InternalComment.objects.count(), 0)

	def test_regular_user_cannot_comment(self):
		self.client.force_login(make_user("pleb"))
		self._comment()
		self.assertEqual(InternalComment.objects.count(), 0)

	def test_anonymous_cannot_comment(self):
		self.client.logout()
		self._comment()
		self.assertEqual(InternalComment.objects.count(), 0)


class LockUnlockProjectTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		self.reviewer = grant_perms(make_user("t2rev"), "t2_review")
		self.client.force_login(self.reviewer)
		self.author = make_user("author", slack_id="U0AUTHOR")
		self.project = make_project(self.author)

	def test_lock_project(self):
		response = self.client.post(reverse("lock_project", args=[self.project.id]))
		self.assertEqual(response.status_code, 302)
		self.project.refresh_from_db()
		self.assertTrue(self.project.locked)
		self.assertTrue(AuditLog.objects.filter(action="lock_project").exists())
		self.slack_dm_mocks["review"].assert_called_once()

	def test_unlock_project(self):
		self.project.locked = True
		self.project.save()
		self.client.post(reverse("unlock_project", args=[self.project.id]))
		self.project.refresh_from_db()
		self.assertFalse(self.project.locked)
		self.assertTrue(AuditLog.objects.filter(action="unlock_project").exists())

	def test_redirects_to_referer(self):
		response = self.client.post(
			reverse("lock_project", args=[self.project.id]), HTTP_REFERER="/root/projects/"
		)
		self.assertEqual(response.url, "/root/projects/")

	def test_offsite_referer_is_not_followed(self):
		# The Referer is attacker-supplied, so lock/unlock must not bounce the
		# reviewer off to whatever host it names.
		for view in ("lock_project", "unlock_project"):
			for referer in ("https://evil.example.com/phish", "//evil.example.com/phish"):
				with self.subTest(view=view, referer=referer):
					response = self.client.post(
						reverse(view, args=[self.project.id]), HTTP_REFERER=referer
					)
					self.assertEqual(response.url, "/")

	def test_unlock_redirects_to_onsite_referer(self):
		response = self.client.post(
			reverse("unlock_project", args=[self.project.id]), HTTP_REFERER="/root/projects/"
		)
		self.assertEqual(response.url, "/root/projects/")

	def test_t1_reviewer_cannot_lock(self):
		t1_reviewer = grant_perms(make_user("t1only"), "t1_review")
		self.client.force_login(t1_reviewer)
		self.client.post(reverse("lock_project", args=[self.project.id]))
		self.project.refresh_from_db()
		self.assertFalse(self.project.locked)

	def test_regular_user_cannot_lock(self):
		self.client.force_login(make_user("pleb"))
		self.client.post(reverse("lock_project", args=[self.project.id]))
		self.project.refresh_from_db()
		self.assertFalse(self.project.locked)

	def test_deleted_project_404(self):
		self.project.deleted = True
		self.project.save()
		response = self.client.post(reverse("lock_project", args=[self.project.id]))
		self.assertEqual(response.status_code, 404)


class BulkLockProjectsTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		self.client.force_login(grant_perms(make_user("organizer"), "organizer"))
		self.author = make_user("author", slack_id="U0AUTHOR")
		self.first = make_project(self.author, title="First")
		self.second = make_project(self.author, title="Second")
		self.keeper = make_project(self.author, title="Keeper")

	def _bulk_lock(self, ids, **extra):
		return self.client.post(reverse("lock_projects"), {"project_ids": ids}, **extra)

	def _locked_ids(self):
		return set(Project.objects.filter(locked=True).values_list("id", flat=True))

	def test_locks_only_selected_projects(self):
		batch = [self.first.id, self.second.id]
		response = self._bulk_lock(batch, HTTP_REFERER="/root/projects/?page=2")

		self.assertEqual(response.url, "/root/projects/?page=2")
		self.assertIn("Locked 2 project(s)", message_texts(response))
		self.assertEqual(self._locked_ids(), set(batch))
		logs = AuditLog.objects.filter(action="lock_project").order_by("id")
		self.assertEqual([log.metadata["project_id"] for log in logs], batch)
		self.assertTrue(all(log.metadata["batch_ids"] == batch for log in logs))
		self.assertEqual(self.slack_dm_mocks["review"].call_count, 2)

	def test_skip_dm_locks_without_messaging_owners(self):
		batch = [self.first.id, self.second.id]
		response = self.client.post(reverse("lock_projects"), {"project_ids": batch, "skip_dm": "1"})

		self.assertIn("Locked 2 project(s) without DMing the owners", message_texts(response))
		self.assertEqual(self._locked_ids(), set(batch))
		self.slack_dm_mocks["review"].assert_not_called()
		logs = AuditLog.objects.filter(action="lock_project")
		self.assertEqual(logs.count(), 2)
		self.assertTrue(all(log.metadata["owner_notified"] is False for log in logs))

	def test_already_locked_and_deleted_projects_are_skipped(self):
		Project.objects.filter(id=self.first.id).update(locked=True)
		Project.objects.filter(id=self.second.id).update(deleted=True)

		response = self._bulk_lock([self.first.id, self.second.id, self.keeper.id, 99999])

		self.assertIn("Locked 1 project(s), skipped 3 already locked or missing", message_texts(response))
		self.assertEqual(self._locked_ids(), {self.first.id, self.keeper.id})
		self.assertEqual(
			list(AuditLog.objects.filter(action="lock_project").values_list("metadata__project_id", flat=True)),
			[self.keeper.id],
		)
		self.slack_dm_mocks["review"].assert_called_once()

	def test_no_selection_is_rejected(self):
		response = self._bulk_lock(["nope"])
		self.assertIn("No projects selected", message_texts(response))
		self.assertEqual(self._locked_ids(), set())

	def test_t1_reviewer_cannot_bulk_lock(self):
		self.client.force_login(grant_perms(make_user("t1only"), "t1_review"))
		self._bulk_lock([self.first.id])
		self.assertEqual(self._locked_ids(), set())

	def test_projects_page_offers_bulk_lock_and_shows_locked(self):
		Project.objects.filter(id=self.first.id).update(locked=True)
		response = self.client.get(reverse("manage_projects"))
		self.assertContains(response, reverse("lock_projects"))
		self.assertContains(response, 'id="bulkLockSilent"')
		self.assertContains(response, '<span class="pill pill-bad">locked</span>', count=1)
