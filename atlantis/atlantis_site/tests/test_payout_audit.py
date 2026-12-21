"""The payout audit page.

Pricing never pays approved time below the base rate, so a payout under that
floor lost minutes before pricing: to a T2 deduction or to the T3 reviewer's
payout time. These tests pin down both paths and that the page shows them.
"""

from decimal import Decimal

from django.urls import reverse

from ..models import AuditLog, Profile, Ship, T2, T3
from .base import (
	BaseTestCase,
	approve_timelapse,
	during_week,
	grant_perms,
	in_week,
	make_journal,
	make_project,
	make_ship,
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
		self.project = make_project(self.author, shippable=True)
		self.ship = Ship.objects.create(project=self.project, status=Ship.ShipStatus.T3_QUEUE)
		# 8h approved, 4h in each of two weeks: inside both weeks' five
		# base-rate hours, so every minute prices at 2/h.
		self.week_patch = during_week(3)
		self.week_patch.enable()
		self.addCleanup(self.week_patch.disable)
		for week in (1, 2):
			journal = make_journal(self.project, ship=self.ship, time_spent=0)
			make_timelapse(self.project, journal=journal, minutes=240, recorded_at=in_week(week))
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

	def test_paying_all_approved_time_pays_the_base_rate_floor(self):
		"""Week splitting, brackets, rounding and the multiplier pay no less."""
		self.assertEqual(self._approve(480).payout_layers, 19)

	def test_a_t2_deduction_on_top_of_the_cuts_shows_as_lost_time(self):
		T2.objects.create(
			ship=self.ship, reviewer=self.lead, decision=T2.Decision.APPROVE,
			deductions=180, feedback="", justification="idle time",
		)
		audit = self._audit()
		self.assertEqual(audit.prefill_minutes, 300)

		# The T3 reviewer accepts the prefill.
		self.assertEqual(self._approve(300).payout_layers, 12)

		audit = self._audit()
		self.assertEqual(audit.approved_minutes, 480)
		self.assertEqual(audit.payout_minutes, 300)
		self.assertEqual(audit.lost_minutes, 180)
		self.assertEqual(audit.deduction, 180)
		self.assertEqual(audit.reviewer_change_minutes, 0)
		self.assertEqual(audit.paid_pearls, 12)
		self.assertEqual(audit.flat_base_pearls, 19)
		self.assertEqual(audit.recorded_total, Decimal("12.00"))

	def test_a_t3_reviewer_lowering_payout_time_shows_as_lost_time(self):
		self.assertEqual(self._approve(300).payout_layers, 12)
		audit = self._audit()
		self.assertEqual(audit.deduction, 0)
		self.assertEqual(audit.lost_minutes, 180)
		self.assertEqual(audit.reviewer_change_minutes, 180)

	def test_the_audit_prices_odd_minutes_as_the_finalization_did(self):
		# 285 minutes split 143/142 over the two weeks: 9.5 pearls, rounded up.
		self.assertEqual(self._approve(285, multiplier="1.0").payout_layers, 10)
		self.assertEqual(self._audit().recorded_total, Decimal("9.5"))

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


class PayoutGapsTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		self.lead = grant_perms(make_user("lead"), "reviewer_lead")
		self.reviewer = grant_perms(make_user("t3rev"), "t3_review")
		self.author = make_user("author")
		self.project = make_project(self.author, shippable=True)

	def _gaps(self):
		self.client.force_login(self.lead)
		response = self.client.get(reverse("payout_gaps"))
		self.assertEqual(response.status_code, 200)
		return response

	def _finalized(self, payout_time, layers, breakdown=None, multiplier="1.0"):
		ship = make_ship(self.project, status=Ship.ShipStatus.FINALIZED, journal_minutes=())
		t3 = T3.objects.create(
			ship=ship, reviewer=self.reviewer, payout_time=payout_time, airtable_time=payout_time,
			payout_multiplier=Decimal(multiplier), payout_layers=layers,
		)
		metadata = {"ship_id": ship.id, "t3_id": t3.id, "decision": T3.Decision.APPROVE}
		if breakdown is not None:
			metadata["payout_breakdown"] = breakdown
		AuditLog.objects.create(action="t3_decision", target=f"Ship #{ship.id}", metadata=metadata)
		return t3

	def test_lists_lapses_no_ship_has_taken(self):
		make_ship(self.project, status=Ship.ShipStatus.FINALIZED, journal_minutes=(60,))
		journal = make_journal(self.project, time_spent=130)
		approve_timelapse(journal, removals=[(journal.timelapses.get(), 0, 10 * 60)])
		make_journal(self.project, time_spent=20)

		shipped = make_project(make_user("other"), shippable=True)
		make_ship(shipped, journal_minutes=(90,))
		gone = make_project(make_user("gone"), shippable=True, deleted=True)
		make_journal(gone, time_spent=200)

		[row] = self._gaps().context["unattached"]
		self.assertEqual(row.project, self.project)
		self.assertEqual(row.journals, 2)
		self.assertEqual(row.unreviewed, 1)
		self.assertEqual(row.tracked_minutes, 150)
		self.assertEqual(row.approved_minutes, 140)
		self.assertTrue(row.has_finalized_ship)
		self.assertTrue(row.meets_reship_minimum)

	def test_the_reship_minimum_is_judged_on_tracked_time(self):
		make_journal(self.project, time_spent=118)
		[row] = self._gaps().context["unattached"]
		self.assertFalse(row.has_finalized_ship)
		self.assertFalse(row.meets_reship_minimum)
		self.assertEqual(row.reship_shortfall_minutes, 1)

	def test_lists_payouts_the_old_truncation_underpaid(self):
		# 100 bonus minutes are 11.67 pearls: 11 paid, 12 owed.
		short = self._finalized(100, 11, [{"week": "Week 1", "minutes": 100, "rate": "7"}])
		self._finalized(300, 10, [{"week": "Week 1", "minutes": 300, "rate": "2"}])
		# A flat-rate payout from before the week split: 125 minutes at 8 is 16.67.
		flat = self._finalized(125, None)
		# Paid on the split, but its breakdown wasn't recorded.
		self._finalized(60, 2)

		response = self._gaps()
		rows = response.context["underpaid"]
		self.assertEqual([(row.t3, row.paid, row.owed, row.short) for row in rows], [
			(short, 11, 12, 1), (flat, 16, 17, 1),
		])
		self.assertEqual(response.context["underpaid_total"], 2)
		self.assertEqual(response.context["unchecked"], 1)

	def test_only_leads_and_organizers_can_open_it(self):
		self.client.force_login(self.reviewer)
		self.assertEqual(self.client.get(reverse("payout_gaps")).status_code, 302)
		self.client.force_login(grant_perms(make_user("org"), "organizer"))
		self.assertEqual(self.client.get(reverse("payout_gaps")).status_code, 200)

	def _underpaid_pair(self):
		# 100 bonus minutes owe 12 but paid 11; 125 flat-rate minutes owe 17 but paid 16.
		split = self._finalized(100, 11, [{"week": "Week 1", "minutes": 100, "rate": "7"}])
		flat = self._finalized(125, None)
		return split, flat

	def _balance(self, user=None):
		return Profile.objects.get_or_create(user=user or self.author)[0].layers

	def test_an_organizer_pays_every_underpaid_payout_once(self):
		split, flat = self._underpaid_pair()
		before = self._balance()
		organizer = grant_perms(make_user("org"), "organizer")
		self.client.force_login(organizer)

		response = self.client.post(reverse("payout_gaps_pay"))
		self.assertRedirects(response, reverse("payout_gaps"), fetch_redirect_response=False)
		self.assertEqual(self._balance(), before + 2)
		split.refresh_from_db()
		flat.refresh_from_db()
		# The split payout now records what it paid in all, so undoing it takes back all of it.
		self.assertEqual(split.payout_layers, 12)
		self.assertIsNone(flat.payout_layers)
		entries = AuditLog.objects.filter(action="payout_top_up").order_by("id")
		self.assertEqual(
			[(e.actor, e.metadata["t3_id"], e.metadata["basis"], e.metadata["pearls"]) for e in entries],
			[(organizer, split.id, "split", 1), (organizer, flat.id, "flat rate", 1)],
		)

		# One DM for the shipper, naming both projects' top-ups.
		dm = self.slack_dm_mocks["misc"]
		dm.assert_called_once()
		text, slack_id = dm.call_args.args
		self.assertEqual(slack_id, "U0TEST")
		self.assertIn("you've just received 2 more pearls: 1 for <", text)
		self.assertEqual(text.count(f"/projects/{self.project.id}|"), 2)

		self.assertEqual(self._gaps().context["underpaid"], [])
		self.client.force_login(organizer)
		self.client.post(reverse("payout_gaps_pay"))
		self.assertEqual(self._balance(), before + 2)
		self.assertEqual(AuditLog.objects.filter(action="payout_top_up").count(), 2)
		dm.assert_called_once()

	def test_each_shipper_gets_one_dm_for_their_own_top_up(self):
		self._finalized(100, 11, [{"week": "Week 1", "minutes": 100, "rate": "7"}])
		other = make_user("other", slack_id="U0OTHER")
		self.project = make_project(other, shippable=True)
		self._finalized(125, None)
		self.client.force_login(grant_perms(make_user("org"), "organizer"))
		self.client.post(reverse("payout_gaps_pay"))

		sent = {call.args[1]: call.args[0] for call in self.slack_dm_mocks["misc"].call_args_list}
		self.assertEqual(set(sent), {"U0TEST", "U0OTHER"})
		self.assertIn("was rounded down by mistake, so you've just received 1 more pearl for it!", sent["U0OTHER"])
		self.assertIn(f"/projects/{self.project.id}|", sent["U0OTHER"])

	def test_only_organizers_can_pay(self):
		self._underpaid_pair()
		before = self._balance()
		response = self._gaps()
		self.assertFalse(response.context["can_pay"])
		self.assertNotContains(response, "data-pay-underpaid")
		self.assertEqual(self.client.post(reverse("payout_gaps_pay")).status_code, 302)
		self.assertEqual(self._balance(), before)
		self.slack_dm_mocks["misc"].assert_not_called()

		self.client.force_login(grant_perms(make_user("org"), "organizer"))
		self.assertContains(self.client.get(reverse("payout_gaps")), "data-pay-underpaid")
		self.assertEqual(self.client.get(reverse("payout_gaps_pay")).status_code, 405)
		self.assertEqual(self._balance(), before)

