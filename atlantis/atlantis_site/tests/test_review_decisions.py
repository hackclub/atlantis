"""Approval and rejection rates by reviewer, and the export of the reasons."""

import csv
import io
from datetime import datetime
from zoneinfo import ZoneInfo

from django.test import override_settings
from django.urls import reverse

from ..models import AuditLog, Profile, T1, T2, T3
from .base import BaseTestCase, grant_perms, make_project, make_ship, make_user

EASTERN = ZoneInfo("America/New_York")
NOON = datetime(2026, 3, 3, 12, 0, tzinfo=EASTERN)


@override_settings(CHALLENGE_TIMEZONE="America/New_York")
class ReviewDecisionsTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		self.lead = grant_perms(make_user("lead"), "reviewer_lead")
		self.alice = make_user("alice")
		self.bob = make_user("bob")
		self.ship = make_ship(make_project(make_user("author"), shippable=True, title="Benchy"))
		self.client.force_login(self.lead)

	def at(self, when, review):
		# reviewed_at is auto_now_add, so it can only be set after the fact.
		type(review).objects.filter(pk=review.pk).update(reviewed_at=when)
		return review

	def t1(self, verdict="approved", reviewer=None, when=NOON, feedback="", notes=""):
		return self.at(when, T1.objects.create(
			ship=self.ship, reviewer=reviewer or self.alice, feedback=feedback, internal_notes=notes,
			approved=verdict == "approved", changes_requested=verdict == "changes",
		))

	def t2(self, decision, when=NOON, **data):
		return self.at(when, T2.objects.create(ship=self.ship, reviewer=self.alice, decision=decision, **data))

	def t3(self, decision, when=NOON, **data):
		return self.at(when, T3.objects.create(
			ship=self.ship, reviewer=self.alice, decision=decision, payout_time=0, airtable_time=0, **data,
		))

	def page(self, **params):
		response = self.client.get(reverse("review_decisions"), params)
		self.assertEqual(response.status_code, 200)
		return response

	def table(self, tier, **params):
		"""[(name, total, [(n, rate), ...]), ...] of one tier's table."""
		(table,) = [t for t in self.page(**params).context["tables"] if t["tier"] == tier]
		return [(r["name"], r["total"], [(c["n"], c["rate"]) for c in r["cells"]]) for r in table["rows"]]

	def export(self, **params):
		response = self.client.get(reverse("rejection_reasons_csv"), params)
		self.assertEqual(response.status_code, 200)
		self.assertEqual(response["Content-Type"], "text/csv; charset=utf-8")
		return list(csv.DictReader(io.StringIO(response.content.decode("utf-8-sig"))))

	def test_t1_rates_keep_changes_apart_from_rejections(self):
		for verdict in ("approved", "approved", "changes", "denied"):
			self.t1(verdict)
		self.t1("denied", reviewer=self.bob)
		self.assertEqual(self.table("T1"), [
			("alice", 4, [(2, "50.0%"), (1, "25.0%"), (1, "25.0%")]),
			("bob", 1, [(0, "0.0%"), (0, "0.0%"), (1, "100.0%")]),
		])
		everyone = self.page().context["tables"][0]["everyone"]
		self.assertEqual((everyone["total"], [c["n"] for c in everyone["cells"]]), (5, [2, 1, 2]))

	def test_each_reviewer_shows_whether_they_get_return_dms(self):
		self.t1("approved")
		self.t1("denied", reviewer=self.bob)
		carol = make_user("carol", slack_id="")
		self.t1("approved", reviewer=carol)
		Profile.objects.filter(user=self.bob).update(return_dms=False)
		(table,) = [t for t in self.page().context["tables"] if t["tier"] == "T1"]
		# Without a Slack account nobody can be DM'd, whatever the setting says.
		self.assertEqual(
			{row["name"]: row["dms_on"] for row in table["rows"]},
			{"alice": True, "bob": False, "carol": False},
		)

	def test_t2_and_t3_have_their_own_tables(self):
		for decision in (T2.Decision.APPROVE, T2.Decision.CHANGES, T2.Decision.RETURN_T1):
			self.t2(decision)
		for decision in (T3.Decision.APPROVE, T3.Decision.RETURN_T1, T3.Decision.RETURN_T2):
			self.t3(decision)
		self.assertEqual([n for n, _ in self.table("T2")[0][2]], [1, 1, 1])
		self.assertEqual([n for n, _ in self.table("T3")[0][2]], [1, 2])
		self.assertEqual(self.table("T1"), [])

	def test_both_end_days_count_in_full_in_the_program_timezone(self):
		self.t1(when=datetime(2026, 3, 1, 23, 59, 59, tzinfo=EASTERN))
		self.t1(when=datetime(2026, 3, 2, 0, 0, tzinfo=EASTERN))
		self.t1("denied", when=datetime(2026, 3, 4, 23, 59, 59, tzinfo=EASTERN))
		self.t1("denied", when=datetime(2026, 3, 5, 0, 0, tzinfo=EASTERN))
		dates = {"start": "2026-03-02", "end": "2026-03-04"}
		self.assertEqual(self.table("T1", **dates)[0][1], 2)
		self.assertEqual([row["date"] for row in self.export(**dates)], ["2026-03-04"])
		self.assertContains(self.page(**dates), "Mar 4, 2026")
		# Either end can be left open.
		self.assertEqual(self.table("T1", start="2026-03-02")[0][1], 3)
		self.assertEqual(self.table("T1", end="2026-03-04")[0][1], 3)
		self.assertEqual(self.table("T1")[0][1], 4)

	def test_bad_dates_show_an_error(self):
		for params, error in (
			({"start": "2026-02-30"}, "Give dates as YYYY-MM-DD."),
			({"end": "soon"}, "Give dates as YYYY-MM-DD."),
			({"start": "2026-03-05", "end": "2026-03-04"}, "The start date is after the end date."),
		):
			with self.subTest(params=params):
				self.assertContains(self.page(**params), error)
				self.assertContains(self.client.get(reverse("rejection_reasons_csv"), params, follow=True), error)

	def test_exports_the_reason_for_everything_not_approved(self):
		self.t1("approved", feedback="lovely")
		self.t1("denied", feedback="no STEP file", notes="second time", when=NOON.replace(hour=11))
		self.t2(T2.Decision.CHANGES, feedback="wrong license", when=NOON.replace(hour=10))
		self.t3(T3.Decision.RETURN_T2, internal_notes="hours inflated", when=NOON.replace(hour=9))
		rows = self.export()
		self.assertEqual(
			[(r["tier"], r["outcome"], r["feedback"], r["internal_notes"]) for r in rows],
			[
				("T1", "Rejected", "no STEP file", "second time"),
				("T2", "Changes requested", "wrong license", ""),
				("T3", "Returned", "", "hours inflated"),
			],
		)
		self.assertEqual((rows[0]["project"], rows[0]["reviewer"]), ("Benchy", "alice"))
		self.assertTrue(rows[0]["url"].endswith(reverse("review_project", args=[self.ship.id])))
		self.assertEqual(AuditLog.objects.get(action="export_rejection_reasons").metadata["count"], 3)
		self.assertEqual([r["feedback"] for r in self.export(outcome="rejected")], ["no STEP file"])

	def test_the_page_lists_the_reasons_and_keeps_the_filters_on_the_export(self):
		self.t1("denied", feedback="<script>x</script>")
		self.t1("changes", feedback="add photos")
		response = self.page(start="2026-03-01", outcome="rejected")
		self.assertEqual(len(response.context["reasons"]), 1)
		self.assertNotContains(response, "<script>x</script>")
		self.assertContains(
			response, f'{reverse("rejection_reasons_csv")}?start=2026-03-01&amp;outcome=rejected"',
		)
		self.assertEqual(len(self.page(outcome="nonsense").context["reasons"]), 2)

	def test_the_reasons_page(self):
		for _ in range(26):
			self.t1("denied", notes="no")
		self.assertContains(self.page(outcome="rejected"), 'href="?outcome=rejected&amp;page=2"')
		self.assertEqual(len(self.page(page=2).context["reasons"]), 1)
		# The export isn't cut into pages.
		self.assertEqual(len(self.export(page=2)), 26)

	def test_exported_text_cant_run_as_a_formula(self):
		self.t1("denied", feedback='=HYPERLINK("http://x")')
		self.assertEqual(self.export()[0]["feedback"], '\'=HYPERLINK("http://x")')

	def test_only_leads_and_organizers_can_open_it(self):
		for perm, status in (
			("organizer", 200), ("reviewer_lead", 200), ("t1_review", 302), ("t2_review", 302),
			("t3_review", 302), ("baller", 302), ("metrics", 302),
		):
			with self.subTest(perm=perm):
				self.client.force_login(grant_perms(make_user(f"has-{perm}"), perm))
				self.assertEqual(self.client.get(reverse("review_decisions")).status_code, status)
				self.assertEqual(self.client.get(reverse("rejection_reasons_csv")).status_code, status)
				rail = self.client.get(reverse("admin_dash")).content.decode()
				self.assertEqual(reverse("review_decisions") in rail, status == 200)

	def test_its_rail_link_is_the_current_one(self):
		self.assertContains(self.page(), f'href="{reverse("review_decisions")}" aria-current="page"')
