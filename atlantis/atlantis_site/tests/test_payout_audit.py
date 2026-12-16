"""The payout audit page, and the case that prompted it.

"jupiter planet": 550 approved minutes at 1.2x paid 13 pearls. Pricing alone
can't do that: every approved minute at the base rate is 22. These tests pin
down where the missing time can go (before pricing, in payout_time) and that
the page shows it.
"""

from decimal import Decimal

from django.urls import reverse

from ..models import Ship, T2, T3
from .base import (
	BaseTestCase,
	approve_timelapse,
	during_week,
	grant_perms,
	in_week,
	make_journal,
	make_project,
	make_timelapse,
	make_user,
	t3_checklist,
)


class PayoutAuditTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		self.t3_reviewer = grant_perms(make_user("t3rev"), "t3_review")
		self.lead = grant_perms(make_user("lead"), "reviewer_lead")
		self.author = make_user("author", slack_id="U0AUTHOR", layers=0)
		self.project = make_project(self.author, shippable=True, title="jupiter planet")
		self.ship = Ship.objects.create(project=self.project, status=Ship.ShipStatus.T3_QUEUE)
		# 9h10m approved, 4h35m in each of two weeks: inside both weeks' five
		# base-rate hours, so every minute prices at 2/h.
		self.week_patch = during_week(3)
		self.week_patch.enable()
		self.addCleanup(self.week_patch.disable)
		for week in (1, 2):
			journal = make_journal(self.project, ship=self.ship, time_spent=0)
			make_timelapse(self.project, journal=journal, minutes=275, recorded_at=in_week(week))
			approve_timelapse(journal)

	def _approve(self, payout_time, multiplier="1.2"):
		self.client.force_login(self.t3_reviewer)
		self.client.post(reverse("t3_decision", args=[self.ship.id]), {
			"decision": T3.Decision.APPROVE,
			"internal_notes": "",
			"payout_time": str(payout_time),
			"airtable_time": str(payout_time),
			"payout_multiplier": multiplier,
			"justification": "ok",
			**t3_checklist(),
		})
		return T3.objects.get(ship=self.ship)

	def _audit(self):
		self.client.force_login(self.lead)
		response = self.client.get(reverse("payout_audit"), {"q": str(self.project.id)})
		self.assertEqual(response.status_code, 200)
		return response.context["payouts"][0]

	def test_all_approved_time_at_1_2x_pays_at_least_22(self):
		"""Week splitting, brackets, rounding and the multiplier can't produce 13."""
		self.assertEqual(self._approve(550).payout_layers, 22)

	def test_a_t2_deduction_on_top_of_the_cuts_reproduces_13(self):
		T2.objects.create(
			ship=self.ship, reviewer=self.lead, decision=T2.Decision.APPROVE,
			deductions=225, feedback="", justification="idle time",
		)
		audit = self._audit()
		self.assertEqual(audit.prefill_minutes, 325)

		# The T3 reviewer accepts the prefill.
		self.assertEqual(self._approve(325).payout_layers, 13)

		audit = self._audit()
		self.assertEqual(audit.approved_minutes, 550)
		self.assertEqual(audit.payout_minutes, 325)
		self.assertEqual(audit.lost_minutes, 225)
		self.assertEqual(audit.deduction, 225)
		self.assertEqual(audit.reviewer_change_minutes, 0)
		self.assertEqual(audit.paid_pearls, 13)
		self.assertEqual(audit.flat_base_pearls, 22)
		self.assertEqual(audit.recorded_total, Decimal("12.96"))

	def test_a_t3_reviewer_lowering_payout_time_reproduces_13(self):
		self.assertEqual(self._approve(325).payout_layers, 13)
		audit = self._audit()
		self.assertEqual(audit.deduction, 0)
		self.assertEqual(audit.lost_minutes, 225)
		self.assertEqual(audit.reviewer_change_minutes, 225)

	def test_a_ship_id_finds_its_project(self):
		self.client.force_login(self.lead)
		response = self.client.get(reverse("payout_audit"), {"ship": str(self.ship.id)})
		self.assertEqual(response.context["project"], self.project)
		self.assertContains(response, "Approved time lost before pricing")

	def test_only_leads_and_organizers_can_open_it(self):
		self.client.force_login(self.t3_reviewer)
		self.assertEqual(self.client.get(reverse("payout_audit")).status_code, 302)
		self.client.force_login(grant_perms(make_user("org"), "organizer"))
		self.assertEqual(self.client.get(reverse("payout_audit")).status_code, 200)
