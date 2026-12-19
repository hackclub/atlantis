"""The organizer's count of T1 and T2 reviews per reviewer between two dates."""

import re
from datetime import datetime
from zoneinfo import ZoneInfo

from django.test import override_settings
from django.urls import reverse

from ..models import T1, T2
from .base import BaseTestCase, grant_perms, make_project, make_ship, make_user

EASTERN = ZoneInfo("America/New_York")
UTC = ZoneInfo("UTC")


def at(reviewed_at, review):
	# reviewed_at is auto_now_add, so it can only be set after the fact.
	type(review).objects.filter(pk=review.pk).update(reviewed_at=reviewed_at)
	return review


@override_settings(CHALLENGE_TIMEZONE="America/New_York")
class ReviewCountsTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		self.organizer = grant_perms(make_user("organizer"), "organizer")
		self.alice = grant_perms(make_user("alice"), "t1_review", "t2_review")
		self.bob = grant_perms(make_user("bob"), "t1_review")
		self.ship = make_ship(make_project(make_user("author"), shippable=True))
		self.client.force_login(self.organizer)

	def t1(self, reviewer, reviewed_at, **kwargs):
		return at(reviewed_at, T1.objects.create(
			ship=self.ship, reviewer=reviewer, feedback="f", internal_notes="n",
			approved=kwargs.get("approved", True), changes_requested=kwargs.get("changes_requested", False),
		))

	def t2(self, reviewer, reviewed_at, decision=T2.Decision.APPROVE):
		return at(reviewed_at, T2.objects.create(
			ship=self.ship, reviewer=reviewer, decision=decision, feedback="f", justification="j",
		))

	def counts(self, reviewers, start="2026-03-02", end="2026-03-04"):
		return self.client.get(reverse("review_counts"), {
			"reviewer": [r.pk for r in reviewers], "start": start, "end": end,
		})

	def row(self, response, user):
		html = response.content.decode()
		match = re.search(
			rf'<tr data-reviewer="{user.pk}">.*?<td data-t1>(\d+)</td>\s*<td data-t2>(\d+)</td>\s*<td data-total>(\d+)</td>',
			html, re.S,
		)
		self.assertIsNotNone(match, f"no row for {user.username}")
		return tuple(int(n) for n in match.groups())

	def test_only_organizers_can_open_it(self):
		for user in [
			make_user("pleb"),
			self.alice,
			grant_perms(make_user("lead"), "reviewer_lead"),
			grant_perms(make_user("watcher"), "metrics"),
			grant_perms(make_user("baller"), "baller"),
		]:
			self.client.force_login(user)
			with self.subTest(user=user.username):
				self.assertEqual(self.client.get(reverse("review_counts")).status_code, 302)

		self.client.force_login(self.organizer)
		response = self.client.get(reverse("review_counts"))
		self.assertEqual(response.status_code, 200)
		# Its rail link is the current one, not the T1 desk it sits under.
		self.assertContains(response, f'href="{reverse("review_counts")}" aria-current="page"')
		self.assertNotContains(response, f'href="{reverse("review_dash")}" class="nav-counted" aria-current="page"')

	def test_both_end_days_count_in_full_in_the_program_timezone(self):
		# Inside: the first instant of the start day and the last second of
		# the end day, Eastern. 02:00 UTC on Mar 5 is still Mar 4 in Eastern.
		self.t1(self.alice, datetime(2026, 3, 2, 0, 0, tzinfo=EASTERN))
		self.t1(self.alice, datetime(2026, 3, 4, 23, 59, 59, tzinfo=EASTERN))
		self.t2(self.alice, datetime(2026, 3, 5, 2, 0, tzinfo=UTC))
		# One more evening review on the end day, after midnight UTC, so
		# cutting days in UTC can't break even by luck.
		self.t1(self.alice, datetime(2026, 3, 4, 22, 0, tzinfo=EASTERN))
		# Outside: a second before the start day, the midnight after the end
		# day, and 03:00 UTC on Mar 2, which is still Mar 1 in Eastern.
		self.t1(self.alice, datetime(2026, 3, 1, 23, 59, 59, tzinfo=EASTERN))
		self.t1(self.alice, datetime(2026, 3, 5, 0, 0, tzinfo=EASTERN))
		self.t2(self.alice, datetime(2026, 3, 2, 3, 0, tzinfo=UTC))

		self.assertEqual(self.row(self.counts([self.alice]), self.alice), (3, 1, 4))

	def test_a_single_day_range_counts_that_day(self):
		self.t1(self.alice, datetime(2026, 3, 3, 12, 0, tzinfo=EASTERN))
		self.t1(self.alice, datetime(2026, 3, 4, 12, 0, tzinfo=EASTERN))
		response = self.counts([self.alice], start="2026-03-03", end="2026-03-03")
		self.assertEqual(self.row(response, self.alice), (1, 0, 1))

	def test_counts_every_verdict_for_each_chosen_reviewer_only(self):
		noon = datetime(2026, 3, 3, 12, 0, tzinfo=EASTERN)
		self.t1(self.alice, noon, approved=True)
		self.t1(self.alice, noon, approved=False)
		self.t1(self.alice, noon, approved=False, changes_requested=True)
		self.t2(self.alice, noon, decision=T2.Decision.RETURN_T1)
		self.t2(self.alice, noon, decision=T2.Decision.CHANGES)
		self.t1(self.bob, noon)
		carol = grant_perms(make_user("carol"), "t2_review")
		self.t2(carol, noon)

		response = self.counts([self.alice, self.bob])

		self.assertEqual(self.row(response, self.alice), (3, 2, 5))
		self.assertEqual(self.row(response, self.bob), (1, 0, 1))
		self.assertNotIn(f'data-reviewer="{carol.pk}"', response.content.decode())
		self.assertRegex(
			response.content.decode(),
			r"<tr data-totals>\s*<th>All of them</th>\s*<th>4</th>\s*<th>2</th>\s*<th>6</th>",
		)

	def test_a_chosen_reviewer_with_no_reviews_shows_zero(self):
		self.assertEqual(self.row(self.counts([self.bob]), self.bob), (0, 0, 0))

	def test_offers_reviewers_and_past_reviewers_but_not_everyone(self):
		# Lost the grant but wrote a review: still pickable.
		former = make_user("former")
		self.t2(former, datetime(2026, 3, 3, tzinfo=EASTERN))
		make_user("bystander")

		html = self.client.get(reverse("review_counts")).content.decode()

		for user in (self.alice, self.bob, former):
			self.assertIn(f'name="reviewer" value="{user.pk}"', html)
		self.assertNotIn(">bystander<", html)

	def test_bad_input_shows_an_error_instead_of_counts(self):
		cases = [
			({"reviewer": [self.alice.pk], "start": "2026-03-05", "end": "2026-03-04"}, "The start date is after the end date."),
			({"reviewer": [self.alice.pk], "start": "2026-02-30", "end": "2026-03-04"}, "Give a start and an end date as YYYY-MM-DD."),
			({"reviewer": [self.alice.pk], "start": "", "end": "2026-03-04"}, "Give a start and an end date as YYYY-MM-DD."),
			({"start": "2026-03-02", "end": "2026-03-04"}, "Pick at least one reviewer."),
		]
		for params, error in cases:
			with self.subTest(params=params):
				response = self.client.get(reverse("review_counts"), params)
				self.assertEqual(response.status_code, 200)
				self.assertContains(response, error)
				self.assertNotContains(response, "review-counts-table")
