"""Telling a reviewer that a project they approved was returned.

A T2 return answers to the T1 reviewer; a T3 return answers to the T2 reviewer
and nobody else, wherever it sends the ship.
"""

from django.test import override_settings
from django.urls import reverse

from ..models import Profile, Ship, T1, T2, T3
from ..returned import next_stage_results
from .base import BaseTestCase, grant_perms, make_project, make_ship, make_user


class ReturnedApprovalTestCase(BaseTestCase):
	def setUp(self):
		super().setUp()
		self.t1er = grant_perms(make_user("t1er", slack_id="U0T1"), "t1_review")
		self.t2er = grant_perms(make_user("t2er", slack_id="U0T2"), "t2_review")
		self.t3er = grant_perms(make_user("t3er", slack_id="U0T3"), "t3_review")
		self.project = make_project(make_user("author", slack_id="U0AUTHOR"), shippable=True, title="Benchy")

	def approved_at_t1(self, reviewer=None, ship=None):
		ship = ship or make_ship(self.project, status=Ship.ShipStatus.T2_QUEUE)
		T1.objects.create(ship=ship, reviewer=reviewer or self.t1er, feedback="", internal_notes="", approved=True)
		return ship

	def approved_at_t2(self, reviewer=None):
		ship = self.approved_at_t1()
		T2.objects.create(ship=ship, reviewer=reviewer or self.t2er, decision=T2.Decision.APPROVE)
		Ship.objects.filter(pk=ship.pk).update(status=Ship.ShipStatus.T3_QUEUE)
		return ship

	def t2_decide(self, ship, decision=T2.Decision.RETURN_T1, reviewer=None, **data):
		self.client.force_login(reviewer or self.t2er)
		self.client.post(reverse("t2_decision", args=[ship.id]), {
			"decision": decision, "deductions": "0", "feedback": "wrong license", "justification": "", **data,
		})

	def t3_decide(self, ship, decision=T3.Decision.RETURN_T2, reviewer=None, **data):
		self.client.force_login(reviewer or self.t3er)
		self.client.post(reverse("t3_decision", args=[ship.id]), {
			"decision": decision, "internal_notes": "hours look inflated", "payout_time": "60",
			"airtable_time": "60", "justification": "ok", **data,
		})

	def dms(self):
		"""{slack id: text} of every DM but the shipper's."""
		sent = [call.args for call in self.slack_dm_mocks["review"].call_args_list]
		reviewers = [(slack_id, text) for text, slack_id in sent if slack_id != "U0AUTHOR"]
		self.assertEqual(len(reviewers), len(dict(reviewers)), "somebody was DM'd twice")
		return dict(reviewers)

	def rows(self, user):
		self.client.force_login(user)
		response = self.client.get(reverse("returned_approvals"))
		self.assertEqual(response.status_code, 200)
		return response.context["rows"]


class ReturnDmTests(ReturnedApprovalTestCase):
	def test_a_t2_return_dms_the_t1_reviewer_why(self):
		self.t2_decide(self.approved_at_t1())
		dms = self.dms()
		self.assertEqual(list(dms), ["U0T1"])
		self.assertIn("Benchy", dms["U0T1"])
		self.assertIn("which you approved at T1", dms["U0T1"])
		self.assertIn("returned to T1 by <@U0T2> during T2 review", dms["U0T1"])
		self.assertTrue(dms["U0T1"].endswith(">>> *Feedback:* wrong license"))
		self.assertIn(reverse("returned_approvals"), dms["U0T1"])

	def test_a_t3_return_dms_only_the_t2_reviewer(self):
		for decision in (T3.Decision.RETURN_T2, T3.Decision.RETURN_T1):
			with self.subTest(decision=decision):
				self.slack_dm_mocks["review"].reset_mock()
				self.t3_decide(self.approved_at_t2(), decision=decision, feedback="add photos")
				dms = self.dms()
				self.assertEqual(list(dms), ["U0T2"])
				self.assertIn(f"returned to {decision} by <@U0T3> during T3 review", dms["U0T2"])
				self.assertTrue(dms["U0T2"].endswith(
					">>> *Internal notes:* hours look inflated\n\n*Note to the shipper:* add photos"
				))

	def test_the_shipper_never_sees_the_internal_notes(self):
		self.t3_decide(self.approved_at_t2())
		to_author = [c.args[0] for c in self.slack_dm_mocks["review"].call_args_list if c.args[1] == "U0AUTHOR"]
		self.assertEqual(len(to_author), 1)
		self.assertNotIn("inflated", to_author[0])

	@override_settings(REVIEW_CHECKPOINT_ID="C0CHECK")
	def test_other_decisions_dm_no_reviewer(self):
		self.t2_decide(self.approved_at_t1(), decision=T2.Decision.APPROVE)
		self.t2_decide(self.approved_at_t1(), decision=T2.Decision.CHANGES)
		self.t3_decide(self.approved_at_t2(), decision=T3.Decision.APPROVE)
		self.assertEqual(self.dms(), {})

	def test_only_the_latest_approver_hears(self):
		other = grant_perms(make_user("other", slack_id="U0OTHER"), "t1_review")
		ship = self.approved_at_t1(reviewer=other)
		self.approved_at_t1(ship=ship)
		self.t2_decide(ship)
		self.assertEqual(list(self.dms()), ["U0T1"])

	def test_a_return_with_no_approval_behind_it_dms_nobody(self):
		self.t2_decide(make_ship(self.project, status=Ship.ShipStatus.T2_QUEUE))
		self.assertEqual(self.dms(), {})
		self.assertTrue(T2.objects.exists())

	def test_returning_your_own_approval_doesnt_dm_you(self):
		self.t2_decide(self.approved_at_t1(reviewer=self.t2er))
		self.assertEqual(self.dms(), {})

	def test_who_isnt_dmd(self):
		former = make_user("former", slack_id="U0FORMER")
		self.t2_decide(self.approved_at_t1(reviewer=former))
		for change in ({"return_dms": False}, {"return_dms": True, "banned": True}, {"banned": False, "slack_id": ""}):
			with self.subTest(change=change):
				Profile.objects.filter(user=self.t1er).update(**change)
				self.t2_decide(self.approved_at_t1())
		self.assertEqual(self.dms(), {})


class ReturnedApprovalsPageTests(ReturnedApprovalTestCase):
	def test_lists_each_return_to_the_reviewer_it_answers_to(self):
		by_t2 = self.approved_at_t1()
		self.t2_decide(by_t2)
		by_t3 = self.approved_at_t2()
		self.t3_decide(by_t3, decision=T3.Decision.RETURN_T1)

		(row,) = self.rows(self.t1er)
		self.assertEqual((row["ship"], row["approved_tier"], row["tier"], row["returned_to"]), (by_t2, "T1", "T2", "T1"))
		self.assertEqual(row["reasons"], [("Feedback", "wrong license")])
		self.assertEqual(row["approved_at"], by_t2.t1_reviews.get().reviewed_at)
		self.assertEqual(row["url"], reverse("review_project", args=[by_t2.id]))

		(row,) = self.rows(self.t2er)
		self.assertEqual((row["ship"], row["approved_tier"], row["tier"], row["returned_to"]), (by_t3, "T2", "T3", "T1"))
		self.assertEqual(row["url"], reverse("ysws_review_project", args=[by_t3.id]))

		self.assertEqual(self.rows(self.t3er), [])

	def test_someone_who_approves_at_both_tiers_sees_both_newest_first(self):
		first = self.approved_at_t1(reviewer=self.t2er)
		self.t2_decide(first, reviewer=self.t3er)
		second = self.approved_at_t2()
		self.t3_decide(second)
		self.assertEqual([row["ship"] for row in self.rows(self.t2er)], [second, first])

	def test_a_return_stays_listed_after_the_ship_moves_on(self):
		ship = self.approved_at_t1()
		self.t2_decide(ship)
		other = grant_perms(make_user("other", slack_id="U0OTHER"), "t1_review")
		self.approved_at_t1(reviewer=other, ship=ship)
		self.assertEqual([row["ship"] for row in self.rows(self.t1er)], [ship])
		# The second approval hasn't been returned.
		self.assertEqual(self.rows(other), [])

	def test_a_rolled_back_return_is_gone(self):
		ship = self.approved_at_t1()
		self.t2_decide(ship)
		self.client.force_login(grant_perms(make_user("lead"), "reviewer_lead"))
		self.client.post(reverse("t2_rollback", args=[T2.objects.get().id]), {"reason": "misread"})
		self.assertEqual(self.rows(self.t1er), [])

	def test_it_pages(self):
		for _ in range(26):
			ship = Ship.objects.create(project=self.project)
			self.approved_at_t1(ship=ship)
			T2.objects.create(ship=ship, reviewer=self.t2er, decision=T2.Decision.RETURN_T1, feedback="no")
		self.client.force_login(self.t1er)
		response = self.client.get(reverse("returned_approvals"))
		self.assertEqual(len(response.context["rows"]), 25)
		self.assertContains(response, "Page 1 of 2")
		self.assertEqual(len(self.client.get(reverse("returned_approvals"), {"page": 2}).context["rows"]), 1)

	def test_what_reviewers_wrote_is_escaped(self):
		self.t2_decide(self.approved_at_t1(), feedback="<script>x</script>")
		self.client.force_login(self.t1er)
		self.assertNotContains(self.client.get(reverse("returned_approvals")), "<script>x</script>")

	def test_every_ship_reviewer_can_open_it_from_the_rail(self):
		for perm in ("t1_review", "t2_review", "t3_review", "baller", "reviewer_lead", "organizer"):
			with self.subTest(perm=perm):
				self.client.force_login(grant_perms(make_user(f"has-{perm}"), perm))
				self.assertContains(
					self.client.get(reverse("returned_approvals")),
					f'<a href="{reverse("returned_approvals")}" aria-current="page">returned approvals</a>',
				)

	def test_nobody_else_can(self):
		for perm in ("fulfillment", "timelapse_review", "metrics"):
			with self.subTest(perm=perm):
				self.client.force_login(grant_perms(make_user(f"has-{perm}"), perm))
				self.assertNotContains(self.client.get(reverse("admin_dash")), reverse("returned_approvals"))
				self.assertEqual(self.client.get(reverse("returned_approvals")).status_code, 302)
				self.assertEqual(self.client.post(reverse("set_return_dms"), {"enabled": "0"}).status_code, 302)
		self.assertFalse(Profile.objects.filter(return_dms=False).exists())


class AllReturnsPageTests(ReturnedApprovalTestCase):
	def setUp(self):
		super().setUp()
		self.lead = grant_perms(make_user("lead"), "reviewer_lead")
		self.other = grant_perms(make_user("other", slack_id="U0OTHER"), "t1_review")

	def page(self, **params):
		self.client.force_login(self.lead)
		response = self.client.get(reverse("all_returns"), params)
		self.assertEqual(response.status_code, 200)
		return response

	def bars(self, response, chart):
		return [(row["label"], row["value"], row["sub"]) for row in response.context["charts"][chart]]

	def test_everybodys_returns_say_whose_they_were(self):
		by_t2 = self.approved_at_t1()
		self.t2_decide(by_t2)
		by_t3 = self.approved_at_t2()
		self.t3_decide(by_t3)
		rows = self.page().context["rows"]
		self.assertEqual([(row["ship"], row["approved_by"]) for row in rows], [(by_t3, "t2er"), (by_t2, "t1er")])

	def test_a_return_with_no_approval_behind_it_is_left_out(self):
		self.t2_decide(make_ship(self.project, status=Ship.ShipStatus.T2_QUEUE))
		response = self.page()
		self.assertEqual(response.context["rows"], [])
		self.assertEqual(response.context["charts"]["most"], [])

	def test_the_most_returned_come_first_split_by_tier(self):
		self.t2_decide(self.approved_at_t1())
		for _ in range(2):
			self.t2_decide(self.approved_at_t1(reviewer=self.t2er), reviewer=self.t3er)
		self.t3_decide(self.approved_at_t2())
		response = self.page()
		self.assertEqual(self.bars(response, "most"), [("t2er", 3, "(2 T1, 1 T2)"), ("t1er", 1, "(1 T1, 0 T2)")])
		self.assertEqual([row["bar"] for row in response.context["charts"]["most"]], [100.0, 33.3])

	def decided_at_t2(self, *decisions, reviewer=None):
		"""One T1 approval per decision, each ruled on by T2."""
		for decision in decisions:
			ship = self.approved_at_t1(reviewer=reviewer)
			T2.objects.create(ship=ship, reviewer=self.t2er, decision=decision)

	def test_each_tier_has_its_own_approval_rates(self):
		A, R = T2.Decision.APPROVE, T2.Decision.RETURN_T1
		self.decided_at_t2(A, A, A, A, R)
		self.decided_at_t2(A, A, A, A, A, reviewer=self.other)
		for ship in Ship.objects.filter(t2_reviews__decision=A)[:5]:
			T3.objects.create(ship=ship, reviewer=self.t3er, decision=T3.Decision.APPROVE, payout_time=0, airtable_time=0)
		response = self.page()
		self.assertEqual(self.bars(response, "t1_rate"), [("other", "100%", "(5 of 5)"), ("t1er", "80%", "(4 of 5)")])
		self.assertEqual([row["bar"] for row in response.context["charts"]["t1_rate"]], [100.0, 80.0])
		self.assertEqual(self.bars(response, "t2_rate"), [("t2er", "100%", "(5 of 5)")])
		# "other" has nothing in the table to narrow it to.
		self.assertEqual([bool(row["url"]) for row in response.context["charts"]["t1_rate"]], [False, True])

	def test_a_rate_needs_enough_decided_approvals(self):
		self.decided_at_t2(*[T2.Decision.APPROVE] * 4)
		# Still waiting on T2, so it isn't the fifth.
		self.approved_at_t1()
		self.assertEqual(self.bars(self.page(), "t1_rate"), [])

	def test_a_request_for_changes_didnt_pass(self):
		self.decided_at_t2(*[T2.Decision.APPROVE] * 4, T2.Decision.CHANGES)
		self.assertEqual(self.bars(self.page(), "t1_rate"), [("t1er", "80%", "(4 of 5)")])

	def test_a_rate_never_rounds_up_to_perfect(self):
		self.decided_at_t2(*[T2.Decision.APPROVE] * 200, T2.Decision.RETURN_T1)
		self.assertEqual(self.bars(self.page(), "t1_rate"), [("t1er", "99%", "(200 of 201)")])

	def test_an_approval_counts_once_by_its_last_decision(self):
		ship = self.approved_at_t1()
		# Passed by T2, sent back by T3, and then returned by T2 after all.
		T2.objects.create(ship=ship, reviewer=self.t2er, decision=T2.Decision.APPROVE)
		T2.objects.create(ship=ship, reviewer=self.t2er, decision=T2.Decision.RETURN_T1)
		self.assertEqual(next_stage_results("T2"), {self.t1er.id: (0, 1)})
		# A second approval of the same ship is judged on its own.
		self.approved_at_t1(reviewer=self.other, ship=ship)
		self.assertEqual(next_stage_results("T2"), {self.t1er.id: (0, 1)})
		T2.objects.create(ship=ship, reviewer=self.t2er, decision=T2.Decision.APPROVE)
		self.assertEqual(next_stage_results("T2"), {self.t1er.id: (0, 1), self.other.id: (1, 1)})

	def test_filtering_by_reviewer_narrows_the_table_not_the_charts(self):
		mine = self.approved_at_t1()
		self.t2_decide(mine)
		self.t2_decide(self.approved_at_t1(reviewer=self.other))
		response = self.page(reviewer=self.t1er.id)
		self.assertEqual([row["ship"] for row in response.context["rows"]], [mine])
		self.assertContains(response, f'<option value="{self.t1er.id}" selected>t1er (1)</option>')
		self.assertEqual(len(response.context["charts"]["most"]), 2)

	def test_the_filter_survives_paging(self):
		for _ in range(26):
			ship = self.approved_at_t1(ship=Ship.objects.create(project=self.project))
			T2.objects.create(ship=ship, reviewer=self.t2er, decision=T2.Decision.RETURN_T1, feedback="no")
		response = self.page(reviewer=self.t1er.id)
		self.assertContains(response, f'href="?reviewer={self.t1er.id}&amp;page=2"')

	def test_a_reviewer_nobody_offered_shows_everyone(self):
		self.t2_decide(self.approved_at_t1())
		for value in ("", "x", "²", "-1", str(self.lead.id), "9" * 30):
			with self.subTest(value=value):
				response = self.page(reviewer=value)
				self.assertIsNone(response.context["reviewer"])
				self.assertEqual(len(response.context["rows"]), 1)

	def test_only_leads_and_organizers_can_open_it(self):
		for perm, status in (
			("organizer", 200), ("reviewer_lead", 200), ("t1_review", 302), ("t2_review", 302),
			("t3_review", 302), ("baller", 302), ("metrics", 302),
		):
			with self.subTest(perm=perm):
				self.client.force_login(grant_perms(make_user(f"has-{perm}"), perm))
				self.assertEqual(self.client.get(reverse("all_returns")).status_code, status)
				rail = self.client.get(reverse("admin_dash")).content.decode()
				self.assertEqual(reverse("all_returns") in rail, status == 200)


class ReturnDmOptOutTests(ReturnedApprovalTestCase):
	def set_dms(self, enabled):
		self.client.force_login(self.t1er)
		return self.client.post(reverse("set_return_dms"), {"enabled": enabled}, follow=True)

	def test_opting_out_and_back_in(self):
		self.assertContains(self.set_dms("0"), 'role="switch" aria-checked="false"')
		ship = self.approved_at_t1()
		self.t2_decide(ship)
		self.assertEqual(self.dms(), {})
		# Still listed: only the DM is turned off.
		self.assertEqual([row["ship"] for row in self.rows(self.t1er)], [ship])

		self.assertContains(self.set_dms("1"), 'role="switch" aria-checked="true"')
		self.t2_decide(self.approved_at_t1())
		self.assertEqual(list(self.dms()), ["U0T1"])

	def test_it_only_changes_your_own(self):
		self.set_dms("0")
		self.assertEqual(list(Profile.objects.filter(return_dms=False)), [self.t1er.hackclub_profile])

	def test_it_takes_a_post(self):
		self.client.force_login(self.t1er)
		self.assertEqual(self.client.get(reverse("set_return_dms")).status_code, 405)
