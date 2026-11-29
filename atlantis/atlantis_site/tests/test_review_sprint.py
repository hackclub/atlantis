from datetime import timedelta

from django.urls import reverse

from ..models import T1, T2, T3
from ..views.admin.dashboard import REVIEW_SPRINT_END, REVIEW_SPRINT_START, review_sprint
from .base import BaseTestCase, grant_perms, make_project, make_ship, make_user


class ReviewSprintTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		self.reviewer = grant_perms(make_user("sprint-reviewer"), "t2_review")
		self.project = make_project(make_user("sprint-owner"), shippable=True)

	def decision(self, model, ship, date, **fields):
		review = model.objects.create(ship=ship, reviewer=self.reviewer, **fields)
		model.objects.filter(pk=review.pk).update(reviewed_at=date)

	def test_approvals_and_rejections_count_without_double_counting(self):
		start = REVIEW_SPRINT_START
		ship = make_ship(self.project, journal_minutes=(90, 60))
		self.decision(T1, ship, start, approved=True)
		self.decision(T1, ship, start, approved=True)
		self.decision(T2, ship, start, deductions=30)
		self.decision(T3, ship, start, payout_time=120, airtable_time=120)
		self.decision(T1, make_ship(self.project, journal_minutes=(30,)), start, approved=False)
		self.assertEqual(review_sprint(start)["progress_minutes"], 180)

	def test_excludes_returns_change_requests_and_decisions_outside_window(self):
		start = REVIEW_SPRINT_START
		self.decision(T1, make_ship(self.project), start, approved=False, changes_requested=True)
		self.decision(T1, make_ship(self.project), start - timedelta(seconds=1), approved=True)
		self.decision(T1, make_ship(self.project), REVIEW_SPRINT_END, approved=True)
		self.decision(T2, make_ship(self.project), start, decision=T2.Decision.RETURN_T1)
		self.decision(T3, make_ship(self.project), start, decision=T3.Decision.RETURN_T2,
		              payout_time=0, airtable_time=0)
		make_ship(self.project)
		self.assertEqual(review_sprint(REVIEW_SPRINT_END)["hours"], 0)

	def test_milestones_and_bar_cap(self):
		self.decision(T1, make_ship(self.project, journal_minutes=(60000,)), REVIEW_SPRINT_START, approved=True)
		data = review_sprint(REVIEW_SPRINT_END)
		self.assertTrue(data["first_reached"])
		self.assertFalse(data["goal_reached"])
		self.assertTrue(data["ended"])
		self.decision(T1, make_ship(self.project, journal_minutes=(120000,)), REVIEW_SPRINT_START, approved=False)
		data = review_sprint(REVIEW_SPRINT_END)
		self.assertEqual(data["hours"], 3000)
		self.assertEqual(data["progress_minutes"], 120000)
		self.assertTrue(data["goal_reached"])

	def test_review_home_renders_but_never_public_queue(self):
		self.client.force_login(self.reviewer)
		response = self.client.get(reverse("admin_dash"))
		self.assertContains(response, "actioned hours")
		self.assertContains(response, "Swarit’s ice bucket")
		self.assertContains(response, "Mihi’s water bucket")
		self.assertContains(response, 'value="0" max="120000"')
		self.assertNotContains(self.client.get(reverse("queue_status")), "Review sprint")
