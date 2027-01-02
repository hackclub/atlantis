"""Walking a review queue: ordering, next, skip, and claims.

The desks and the review pages are covered by test_admin_review /
test_admin_timelapse_review. What's here is the movement between them — the
part that turns four separate pages into one queue a reviewer works through.
"""

from datetime import timedelta
from unittest.mock import patch

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from django.contrib.auth.models import User
from django.core.cache import cache

from ..models import Journal, PrintablesListing, PrintablesUpload, QueueBoost, Timelapse, Ship, T1, T2, T3, TimelapseReview
from ..views.admin.queue import (
	QUEUES, REJECTED_FIRST_LIMIT, REVIEW_STAT_KEYS, SEND_BACK_CUTOFF, age_bucket, age_display, all_reviews_page,
	claim_holder, claim_review, next_item_id, percentile, release_claim, review_stats,
)
from ..views.helpers import payable_minutes_by_ship, payable_minutes_for_ship
from .base import (
	BaseTestCase,
	approve_timelapse,
	grant_perms,
	make_journal,
	make_project,
	make_ship,
	make_user,
	message_texts,
	t1_checklist,
)


def ages(ship, **offsets):
	"""Backdate a ship. created_at is auto_now_add, so it needs an UPDATE."""
	Ship.objects.filter(pk=ship.pk).update(created_at=timezone.now() - timedelta(**offsets))
	ship.refresh_from_db()
	return ship


class QueueOrderTests(BaseTestCase):
	"""Oldest first. A queue worked newest-first starves the people who have
	been waiting longest, which is the whole population the queue exists for."""

	def setUp(self):
		super().setUp()
		self.reviewer = grant_perms(make_user("t1rev"), "t1_review")
		self.client.force_login(self.reviewer)
		self.project = make_project(make_user("author"), shippable=True)

	def test_pending_is_oldest_first(self):
		newest = make_ship(self.project)
		oldest = ages(make_ship(self.project), days=9)
		middle = ages(make_ship(self.project), days=3)

		response = self.client.get(reverse("review_dash"))
		self.assertEqual(
			[ship.id for ship in response.context["ships"]],
			[oldest.id, middle.id, newest.id],
		)

	def test_owners_in_debt_jump_the_queue(self):
		oldest = ages(make_ship(self.project), days=9)
		in_debt = make_project(make_user("borrower", layers=-50), shippable=True)
		debt_newer = make_ship(in_debt)
		debt_older = ages(make_ship(in_debt), days=2)

		rows = self.client.get(reverse("review_dash")).context["ships"]
		# In debt first, and oldest first within each group.
		self.assertEqual([ship.id for ship in rows], [debt_older.id, debt_newer.id, oldest.id])
		self.assertEqual([ship.in_debt for ship in rows], [True, True, False])

	def test_a_long_wait_goes_ahead_of_fresh_debt(self):
		long_wait = ages(make_ship(self.project), days=31)
		in_debt = make_project(make_user("borrower", layers=-50), shippable=True)
		debt_fresh = ages(make_ship(in_debt), days=19)
		debt_stale = ages(make_ship(in_debt), days=21)
		newest = make_ship(self.project)

		rows = self.client.get(reverse("review_dash")).context["ships"]
		# Debt that's waited 20d still leads; 30d without debt beats debt under 20d.
		self.assertEqual(
			[ship.id for ship in rows], [debt_stale.id, long_wait.id, debt_fresh.id, newest.id]
		)

	def test_a_zero_balance_is_not_debt(self):
		oldest = ages(make_ship(self.project), days=9)
		broke = make_project(make_user("broke", layers=0), shippable=True)
		newest = make_ship(broke)
		rows = self.client.get(reverse("review_dash")).context["ships"]
		self.assertEqual([ship.id for ship in rows], [oldest.id, newest.id])

	def _sent_back(self, project, t1_rejects=0, t1_changes=0, t2_changes=0, t2_returns=0, shipped_at=None):
		"""Give a project earlier ships that reviewers returned to it, made
		at `shipped_at` (now by default)."""
		reviewer, _ = User.objects.get_or_create(username=f"rev{project.id}")
		ships = []
		for approved, changes in [(False, False)] * t1_rejects + [(False, True)] * t1_changes:
			ship = make_ship(project, status=Ship.ShipStatus.REJECTED, journal_minutes=(60,))
			T1.objects.create(ship=ship, reviewer=reviewer, approved=approved, changes_requested=changes, feedback="no")
			ships.append(ship.id)
		for decision in [T2.Decision.CHANGES] * t2_changes + [T2.Decision.RETURN_T1] * t2_returns:
			ship = make_ship(project, status=Ship.ShipStatus.FINALIZED, journal_minutes=(60,))
			T2.objects.create(ship=ship, reviewer=reviewer, decision=decision, feedback="", justification="")
			ships.append(ship.id)
		if shipped_at is not None:
			Ship.objects.filter(id__in=ships).update(created_at=shipped_at)

	def test_only_ships_from_the_cutoff_on_count(self):
		old = make_project(make_user("old"), shippable=True)
		self._sent_back(old, t1_changes=1, shipped_at=SEND_BACK_CUTOFF - timedelta(seconds=1))
		self._sent_back(old, t1_rejects=2)
		old_ship = ages(make_ship(old), days=9)
		edge = make_project(make_user("edge"), shippable=True)
		self._sent_back(edge, t1_rejects=1, shipped_at=SEND_BACK_CUTOFF)
		self._sent_back(edge, t1_rejects=2)
		edge_ship = ages(make_ship(edge), days=5)
		newest = make_ship(self.project)

		rows = self.client.get(reverse("review_dash")).context["ships"]
		# Send-backs on ships from before the cutoff are forgotten; a ship made
		# at the cutoff itself counts.
		self.assertEqual([ship.id for ship in rows], [old_ship.id, newest.id, edge_ship.id])

	def test_projects_sent_back_more_than_twice_go_to_the_bottom(self):
		three = make_project(make_user("three"), shippable=True)
		self._sent_back(three, t1_rejects=1, t1_changes=1, t2_changes=1)
		three_ship = ages(make_ship(three), days=9)
		two = make_project(make_user("two"), shippable=True)
		self._sent_back(two, t1_rejects=1, t2_changes=1, t2_returns=3)
		two_ship = ages(make_ship(two), days=5)
		newest = make_ship(self.project)

		rows = self.client.get(reverse("review_dash")).context["ships"]
		# Twice is still in line (returns to T1 don't count); a third time
		# goes behind even the newest ship.
		self.assertEqual([ship.id for ship in rows], [two_ship.id, newest.id, three_ship.id])
		response = self.client.get(reverse("review_next"))
		self.assertRedirects(
			response, reverse("review_project", args=[two_ship.id]), fetch_redirect_response=False
		)

	def test_sent_back_often_goes_below_debt_and_long_waits(self):
		in_debt = make_project(make_user("borrower", layers=-50), shippable=True)
		self._sent_back(in_debt, t1_rejects=3)
		debt_stale = ages(make_ship(in_debt), days=40)
		newest = make_ship(self.project)

		rows = self.client.get(reverse("review_dash")).context["ships"]
		self.assertEqual([ship.id for ship in rows], [newest.id, debt_stale.id])

	def test_four_t1_send_backs_go_last_on_t1_and_t2(self):
		before = SEND_BACK_CUTOFF - timedelta(days=1)
		# Every Printables file uploaded, which would otherwise put it first.
		four = make_project(
			make_user("four"), shippable=True, printablesUrl="https://www.printables.com/model/301-thing",
		)
		PrintablesListing.objects.create(model_id="301", files=[["1", "e1"]], fetched_at=timezone.now())
		PrintablesUpload.objects.create(
			project=four, printables_file_id="1", name="a.stl", etag="e1", size=1, storage_key="printables_files/a",
		)
		self._sent_back(four, t1_rejects=1, t1_changes=3, shipped_at=before)
		four_ship = ages(make_ship(four), days=20)
		# Three is still in line, and what T2 sent back doesn't add to them.
		three = make_project(make_user("three"), shippable=True)
		self._sent_back(three, t1_rejects=1, t1_changes=2, t2_changes=1, t2_returns=1, shipped_at=before)
		three_ship = ages(make_ship(three), days=9)
		often = make_project(make_user("often"), shippable=True)
		self._sent_back(often, t1_rejects=3)
		often_ship = ages(make_ship(often), days=5)
		newest = make_ship(self.project)

		last = [three_ship.id, newest.id, often_ship.id, four_ship.id]
		unchanged = [four_ship.id, three_ship.id, newest.id, often_ship.id]
		for key, status, expected in (
			("t1", Ship.ShipStatus.T1_QUEUE, last),
			("t2", Ship.ShipStatus.T2_QUEUE, last),
			("t3", Ship.ShipStatus.T3_QUEUE, unchanged),
		):
			with self.subTest(desk=key):
				Ship.objects.filter(id__in=last).update(status=status)
				self.assertEqual([ship.id for ship in QUEUES[key].pending()], expected)

	def test_next_opens_a_ship_in_debt_first(self):
		ages(make_ship(self.project), days=9)
		in_debt = make_ship(make_project(make_user("borrower", layers=-1), shippable=True))
		response = self.client.get(reverse("review_next"))
		self.assertRedirects(
			response, reverse("review_project", args=[in_debt.id]), fetch_redirect_response=False
		)

	def test_rows_carry_their_wait(self):
		ages(make_ship(self.project), days=9)
		row = self.client.get(reverse("review_dash")).context["ships"][0]
		self.assertEqual(row.age_display, "9d")
		self.assertEqual(row.age_bucket, "overdue")

	def test_deleted_projects_are_not_in_the_queue(self):
		make_ship(self.project)
		self.project.deleted = True
		self.project.save()
		self.assertEqual(list(self.client.get(reverse("review_dash")).context["ships"]), [])

	def test_age_display_units(self):
		now = timezone.now()
		self.assertEqual(age_display(now - timedelta(days=2, hours=3)), "2d")
		self.assertEqual(age_display(now - timedelta(hours=5)), "5h")
		self.assertEqual(age_display(now - timedelta(minutes=20)), "20m")
		# Reads as a duration mid-sentence, which is where the review pages put it.
		self.assertEqual(age_display(now), "<1m")

	def test_age_buckets_track_the_sla(self):
		now = timezone.now()
		self.assertEqual(age_bucket(now - timedelta(days=5), 4), "overdue")
		self.assertEqual(age_bucket(now - timedelta(days=3), 4), "aging")
		self.assertEqual(age_bucket(now - timedelta(hours=2), 4), "fresh")


class RejectedFirstTests(BaseTestCase):
	"""On T1 and T2, a reviewer's own rejections come back to them first: up
	to REJECTED_FIRST_LIMIT projects they rejected at T1, in queue order, then
	the rest of the queue as everyone sees it."""

	def setUp(self):
		super().setUp()
		self.reviewer = grant_perms(make_user("both-tiers"), "t1_review", "t2_review")
		self.other = grant_perms(make_user("other"), "t1_review", "t2_review")
		self.client.force_login(self.reviewer)

	def project(self, name, reviewer=None, changes=False):
		"""A project with an earlier ship that `reviewer` rejected (or, with
		`changes`, asked changes on) at T1."""
		project = make_project(make_user(name), shippable=True)
		if reviewer is not None:
			ship = make_ship(project, status=Ship.ShipStatus.REJECTED, journal_minutes=(60,))
			T1.objects.create(
				ship=ship, reviewer=reviewer, approved=False, changes_requested=changes,
				feedback="no", internal_notes="no",
			)
		return project

	def desk(self, name="review_dash"):
		return [row.id for row in self.client.get(reverse(name)).context["ships"]]

	def test_your_rejection_comes_first_on_t1(self):
		oldest = ages(make_ship(self.project("plain")), days=9)
		theirs = ages(make_ship(self.project("theirs", reviewer=self.other)), days=5)
		mine = make_ship(self.project("mine", reviewer=self.reviewer))

		self.assertEqual(self.desk(), [mine.id, oldest.id, theirs.id])
		rows = self.client.get(reverse("review_dash")).context["ships"]
		self.assertEqual([row.rejected_by_you for row in rows], [True, False, False])
		self.assertEqual(rows[0].queue_index, 1)
		self.assertRedirects(
			self.client.get(reverse("review_next")),
			reverse("review_project", args=[mine.id]), fetch_redirect_response=False,
		)
		# Everyone else sees the queue in its usual order.
		self.client.force_login(self.other)
		self.assertEqual(self.desk(), [theirs.id, oldest.id, mine.id])

	def test_a_request_for_changes_is_not_a_rejection(self):
		oldest = ages(make_ship(self.project("plain")), days=9)
		changed = make_ship(self.project("changed", reviewer=self.reviewer, changes=True))
		self.assertEqual(self.desk(), [oldest.id, changed.id])

	def test_only_the_first_fifteen_jump(self):
		plain = ages(make_ship(self.project("plain")), days=40)
		mine = [
			ages(make_ship(self.project(f"mine{n}", reviewer=self.reviewer)), days=30 - n)
			for n in range(REJECTED_FIRST_LIMIT + 2)
		]
		self.assertEqual(REJECTED_FIRST_LIMIT, 15)
		# The first fifteen of yours in queue order, then everything else in
		# queue order, the two left over among them.
		self.assertEqual(
			self.desk(),
			[ship.id for ship in mine[:15]] + [plain.id] + [ship.id for ship in mine[15:]],
		)

	def test_ones_you_would_be_passed_over_do_not_take_a_place(self):
		flagged = self.project("flagged", reviewer=self.reviewer)
		flagged.flagged = True
		flagged.save()
		ages(make_ship(flagged), days=20)
		plain = ages(make_ship(self.project("plain")), days=9)
		mine = make_ship(self.project("mine", reviewer=self.reviewer))
		self.assertEqual(self.desk(), [mine.id, plain.id])

	def test_four_t1_send_backs_stay_last_for_whoever_rejected_them(self):
		def sent_back(name, changes):
			"""A project this reviewer rejected once, then asked `changes` times for changes on."""
			project = self.project(name, reviewer=self.reviewer)
			for _ in range(changes):
				ship = make_ship(project, status=Ship.ShipStatus.REJECTED, journal_minutes=(60,))
				T1.objects.create(
					ship=ship, reviewer=self.reviewer, approved=False, changes_requested=True,
					feedback="no", internal_notes="no",
				)
			return make_ship(project)

		four = ages(sent_back("four", 3), days=20)
		plain = ages(make_ship(self.project("plain")), days=9)
		three = sent_back("three", 2)
		for name, status in (
			("review_dash", Ship.ShipStatus.T1_QUEUE), ("ysws_review_dash", Ship.ShipStatus.T2_QUEUE),
		):
			with self.subTest(desk=name):
				Ship.objects.filter(id__in=[four.id, plain.id, three.id]).update(status=status)
				self.assertEqual(self.desk(name), [three.id, plain.id, four.id])

	def test_your_rejection_comes_first_on_t2(self):
		oldest = ages(make_ship(self.project("plain"), status=Ship.ShipStatus.T2_QUEUE), days=9)
		mine = make_ship(self.project("mine", reviewer=self.reviewer), status=Ship.ShipStatus.T2_QUEUE)
		# Rejected by you, then approved at T1 by someone else on its reship.
		T1.objects.create(ship=mine, reviewer=self.other, approved=True, feedback="", internal_notes="")

		self.assertEqual(self.desk("ysws_review_dash"), [mine.id, oldest.id])
		self.assertRedirects(
			self.client.get(reverse("ysws_review_next")),
			reverse("ysws_review_project", args=[mine.id]), fetch_redirect_response=False,
		)
		response = self.client.get(reverse("ysws_review_project", args=[mine.id]))
		self.assertEqual(response.context["queue_position"], 1)

	def test_t3_is_unchanged(self):
		oldest = ages(make_ship(self.project("plain"), status=Ship.ShipStatus.T3_QUEUE), days=9)
		mine = make_ship(self.project("mine", reviewer=self.reviewer), status=Ship.ShipStatus.T3_QUEUE)
		self.assertEqual(next_item_id("t3", user=self.reviewer), oldest.id)


class BoostTests(BaseTestCase):
	"""Projects whose owner has a QueueBoost sit three places further up."""

	def setUp(self):
		super().setUp()
		self.reviewer = grant_perms(
			make_user("everywhere"), "t1_review", "t2_review", "t3_review", "timelapse_review",
		)
		self.client.force_login(self.reviewer)

	def ship(self, name, days, boosted=False, t1_send_backs=0, **fields):
		user = make_user(name)
		if boosted:
			QueueBoost.objects.create(user=user)
		project = make_project(user, shippable=True, **fields)
		for _ in range(t1_send_backs):
			T1.objects.create(
				ship=make_ship(project, status=Ship.ShipStatus.REJECTED), reviewer=self.reviewer,
				approved=False, changes_requested=True, feedback="no", internal_notes="no",
			)
		return ages(make_ship(project), days=days)

	def titles(self, ships):
		"""The owners' names, in the order the T1 desk shows their ships."""
		shown = [row.id for row in self.client.get(reverse("review_dash")).context["ships"]]
		names = {ship.id: ship.project.owner.username for ship in ships}
		return [names[ship_id] for ship_id in shown]

	def test_moves_up_three_places_on_every_ship_desk(self):
		ships = [self.ship(f"p{n}", days=20 - n, boosted=n == 5) for n in range(1, 7)]
		expected = [ships[n].id for n in (0, 4, 1, 2, 3, 5)]
		for name, status in (
			("review_dash", Ship.ShipStatus.T1_QUEUE), ("ysws_review_dash", Ship.ShipStatus.T2_QUEUE),
			("fraud_review_dash", Ship.ShipStatus.T3_QUEUE),
		):
			with self.subTest(desk=name):
				Ship.objects.filter(id__in=expected).update(status=status)
				rows = self.client.get(reverse(name)).context["ships"]
				self.assertEqual([row.id for row in rows], expected)

	def test_moves_up_on_the_timelapse_desk(self):
		projects = [make_project(make_user(f"p{n}")) for n in range(5)]
		for n, project in enumerate(projects):
			journal = make_journal(project)
			Journal.objects.filter(pk=journal.pk).update(created_at=timezone.now() - timedelta(days=9 - n))
		QueueBoost.objects.create(user=projects[4].owner)
		rows = self.client.get(reverse("timelapse_review_dash"), {"filter": "all"}).context["projects"]
		self.assertEqual([row.id for row in rows], [projects[n].id for n in (0, 4, 1, 2, 3)])

	def test_next_follows_the_boosted_order(self):
		self.ship("a", days=9)
		boosted = self.ship("b", days=5, boosted=True)
		self.assertRedirects(
			self.client.get(reverse("review_next")),
			reverse("review_project", args=[boosted.id]), fetch_redirect_response=False,
		)

	def test_a_removed_boost_moves_nothing(self):
		ships = [
			self.ship("a", 9), self.ship("b", 8), self.ship("c", 7), self.ship("d", 6),
			self.ship("removed", 5, boosted=True), self.ship("x", 4, boosted=True),
		]
		QueueBoost.objects.filter(user__username="removed").update(removed_at=timezone.now())
		self.assertEqual(self.titles(ships), ["a", "b", "x", "c", "d", "removed"])

	def test_boosted_projects_keep_their_order(self):
		ships = [
			self.ship("a", 9), self.ship("b", 8), self.ship("c", 7), self.ship("d", 6),
			self.ship("x", 5, boosted=True), self.ship("y", 4, boosted=True), self.ship("e", 3),
		]
		self.assertEqual(self.titles(ships), ["a", "x", "y", "b", "c", "d", "e"])

	def test_goes_above_every_rule_but_four_t1_send_backs(self):
		rejected = self.ship("rejected-by-you", days=2)
		T1.objects.create(
			ship=make_ship(rejected.project, status=Ship.ShipStatus.REJECTED), reviewer=self.reviewer,
			approved=False, feedback="no", internal_notes="no",
		)
		ships = [
			rejected,
			self.ship("plain", days=9),
			# Sent back more than twice, so the last of these until it's boosted.
			self.ship("often", days=8, boosted=True, t1_send_backs=3),
			self.ship("four-a", days=7, t1_send_backs=4),
			self.ship("four-b", days=6, boosted=True, t1_send_backs=4),
		]
		# Past the reviewer's own rejection, while the four-time ones only
		# move among themselves.
		self.assertEqual(self.titles(ships), ["often", "rejected-by-you", "plain", "four-b", "four-a"])

	def test_projects_the_desk_hides_do_not_use_up_a_place(self):
		ships = [self.ship("a", 9), self.ship("b", 8), self.ship("c", 7), self.ship("d", 6)]
		self.ship("flagged", 5, flagged=True)
		self.ship("locked", 4, locked=True)
		ships.append(self.ship("x", 3, boosted=True))
		self.assertEqual(self.titles(ships), ["a", "x", "b", "c", "d"])


class NextTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		self.reviewer = grant_perms(make_user("t1rev"), "t1_review")
		self.client.force_login(self.reviewer)
		self.project = make_project(make_user("author"), shippable=True)

	def test_next_opens_the_longest_waiting_ship(self):
		make_ship(self.project)
		oldest = ages(make_ship(self.project), days=6)
		response = self.client.get(reverse("review_next"))
		self.assertRedirects(
			response, reverse("review_project", args=[oldest.id]), fetch_redirect_response=False
		)

	def test_skip_passes_over_a_ship(self):
		oldest = ages(make_ship(self.project), days=6)
		second = ages(make_ship(self.project), days=2)
		response = self.client.get(reverse("review_next"), {"skip": str(oldest.id)})
		self.assertRedirects(
			response,
			f"{reverse('review_project', args=[second.id])}?skip={oldest.id}",
			fetch_redirect_response=False,
		)

	def test_skips_accumulate_down_the_queue(self):
		first = ages(make_ship(self.project), days=6)
		second = ages(make_ship(self.project), days=4)
		third = ages(make_ship(self.project), days=2)
		response = self.client.get(reverse("review_next"), {"skip": f"{first.id},{second.id}"})
		self.assertRedirects(
			response,
			f"{reverse('review_project', args=[third.id])}?skip={first.id},{second.id}",
			fetch_redirect_response=False,
		)

	def test_empty_queue_goes_back_to_the_desk(self):
		response = self.client.get(reverse("review_next"))
		self.assertRedirects(response, reverse("review_dash"), fetch_redirect_response=False)
		self.assertIn("Nothing else waiting in project review.", message_texts(response))

	def test_junk_in_the_skip_list_is_ignored(self):
		ship = make_ship(self.project)
		response = self.client.get(reverse("review_next"), {"skip": "abc,,-4, 9x"})
		self.assertRedirects(
			response, reverse("review_project", args=[ship.id]), fetch_redirect_response=False
		)

	def test_next_needs_the_queue_s_permission(self):
		self.client.force_login(grant_perms(make_user("t1only"), "t1_review"))
		self.assertEqual(self.client.get(reverse("fraud_review_next")).status_code, 302)
		self.assertEqual(self.client.get(reverse("ysws_review_next")).status_code, 302)


class DecisionAdvancesTests(BaseTestCase):
	"""A decision lands the reviewer on the next item, not back at the desk."""

	def setUp(self):
		super().setUp()
		self.reviewer = grant_perms(make_user("t1rev"), "t1_review")
		self.client.force_login(self.reviewer)
		self.project = make_project(make_user("author", slack_id="U0A"), shippable=True)

	def _approve(self, ship, query=""):
		return self.client.post(
			reverse("t1_decision", args=[ship.id]) + query,
			{"feedback": "nice", "internal_notes": "ok", "approved": "approved", **t1_checklist()},
		)

	def test_decision_opens_the_next_ship(self):
		first = ages(make_ship(self.project), days=6)
		second = ages(make_ship(self.project), days=2)
		response = self._approve(first)
		self.assertRedirects(
			response,
			f"{reverse('review_project', args=[second.id])}?skip={first.id}",
			fetch_redirect_response=False,
		)

	def test_last_decision_returns_to_the_desk(self):
		only = make_ship(self.project)
		response = self._approve(only)
		self.assertRedirects(response, reverse("review_dash"), fetch_redirect_response=False)

	def test_skips_survive_the_decision(self):
		skipped = ages(make_ship(self.project), days=8)
		current = ages(make_ship(self.project), days=6)
		nxt = ages(make_ship(self.project), days=2)
		response = self._approve(current, query=f"?skip={skipped.id}")
		self.assertRedirects(
			response,
			f"{reverse('review_project', args=[nxt.id])}?skip={skipped.id},{current.id}",
			fetch_redirect_response=False,
		)

	def test_the_decision_itself_is_unchanged(self):
		ship = make_ship(self.project)
		self._approve(ship)
		ship.refresh_from_db()
		self.assertEqual(ship.status, Ship.ShipStatus.T2_QUEUE)
		self.assertTrue(T1.objects.get(ship=ship).approved)


class LookoutQueueTests(BaseTestCase):
	"""The Lookout queue holds projects, not lapses.

	Every lapse on a project is the same person recording the same build, so
	the unit of work is the project: one page, one sitting, one decision.
	"""

	def setUp(self):
		super().setUp()
		self.reviewer = grant_perms(make_user("lapserev"), "timelapse_review")
		self.client.force_login(self.reviewer)
		self.project = make_project(make_user("author"), shippable=True)

	def _describe(self, project):
		"""A description for every Lookout waiting on the project.

		The decision view won't take a pass until each recording in it has one,
		so a test about where "next" lands has to supply them.
		"""
		sessions = Timelapse.objects.filter(
			journal__project=project, journal__timelapse_review__isnull=True
		)
		return {f"description_{session.id}": "watched it" for session in sessions}

	def _lapse(self, project, days_ago=0, **kwargs):
		journal = make_journal(project, **kwargs)
		Journal.objects.filter(pk=journal.pk).update(
			created_at=timezone.now() - timedelta(days=days_ago)
		)
		journal.refresh_from_db()
		return journal

	def test_next_opens_the_project_not_the_lapse(self):
		self._lapse(self.project, 3)
		self._lapse(self.project, 1)
		response = self.client.get(reverse("timelapse_review_next"))
		self.assertRedirects(
			response,
			reverse("timelapse_review_project", args=[self.project.id]),
			fetch_redirect_response=False,
		)

	def test_projects_are_ordered_by_their_longest_waiting_lapse(self):
		newer = make_project(make_user("newer"), shippable=True)
		older = make_project(make_user("older"), shippable=True)
		self._lapse(newer, 2)
		self._lapse(older, 9)

		rows = self.client.get(reverse("timelapse_review_dash") + "?filter=all").context["projects"]
		self.assertEqual([p.id for p in rows], [older.id, newer.id])

	def test_projects_whose_owner_is_in_debt_come_first(self):
		older = make_project(make_user("older"), shippable=True)
		in_debt = make_project(make_user("borrower", layers=-25), shippable=True)
		self._lapse(older, 9)
		self._lapse(in_debt, 1)

		rows = self.client.get(reverse("timelapse_review_dash") + "?filter=all").context["projects"]
		self.assertEqual([p.id for p in rows], [in_debt.id, older.id])
		self.assertTrue(rows[0].in_debt)

	def test_a_project_waiting_30_days_goes_ahead_of_fresh_debt(self):
		long_wait = make_project(make_user("patient"), shippable=True)
		in_debt = make_project(make_user("borrower", layers=-25), shippable=True)
		self._lapse(long_wait, 30)
		self._lapse(in_debt, 5)

		rows = self.client.get(reverse("timelapse_review_dash") + "?filter=all").context["projects"]
		self.assertEqual([p.id for p in rows], [long_wait.id, in_debt.id])

	def test_a_project_waits_from_its_oldest_lapse_not_its_creation(self):
		self._lapse(self.project, 9)
		self._lapse(self.project, 1)
		row = self.client.get(reverse("timelapse_review_dash") + "?filter=all").context["projects"][0]
		self.assertEqual(row.age_display, "9d")
		self.assertEqual(row.age_bucket, "overdue")

	def test_a_row_totals_the_work_inside_it(self):
		ship = make_ship(self.project, journal_minutes=(), timelapse_approved=False)
		self._lapse(self.project, 3, ship=ship, time_spent=90)
		self._lapse(self.project, 1, ship=ship, time_spent=30)

		row = self.client.get(reverse("timelapse_review_dash") + "?filter=all").context["projects"][0]
		self.assertEqual(row.lapse_count, 2)
		self.assertEqual(row.recording_count, 2)
		self.assertEqual(row.tracked_label, "2h 0m")
		self.assertEqual(row.held_ships, [ship.id])

	def test_lapses_within_a_project_are_oldest_first(self):
		second = self._lapse(self.project, 4)
		first = self._lapse(self.project, 8)
		row = self.client.get(reverse("timelapse_review_dash") + "?filter=all").context["projects"][0]
		self.assertEqual(row.lapse_ids, [first.id, second.id])

	def test_an_unshipped_project_is_on_the_desk(self):
		"""A journal has a project long before it has a ship."""
		journal = make_journal(self.project)
		self.assertIsNone(journal.ship_id)

		row = self.client.get(reverse("timelapse_review_dash") + "?filter=all").context["projects"][0]
		self.assertEqual(row.id, self.project.id)
		self.assertEqual(row.held_ships, [])

	def test_signing_off_opens_the_next_project(self):
		other = make_project(make_user("other"), shippable=True)
		self._lapse(self.project, 6)
		self._lapse(other, 2)

		response = self.client.post(
			reverse("timelapse_decision", args=[self.project.id]),
			{"internal_notes": "clean", **self._describe(self.project)},
		)
		self.assertRedirects(
			response,
			f"{reverse('timelapse_review_project', args=[other.id])}?skip={self.project.id}",
			fetch_redirect_response=False,
		)

	def test_the_last_pass_returns_to_the_desk(self):
		self._lapse(self.project)
		response = self.client.post(
			reverse("timelapse_decision", args=[self.project.id]),
			{"internal_notes": "clean", **self._describe(self.project)},
		)
		self.assertRedirects(
			response, reverse("timelapse_review_dash"), fetch_redirect_response=False
		)

	def test_the_header_counts_projects_and_the_lapses_under_them(self):
		other = make_project(make_user("other"), shippable=True)
		self._lapse(self.project)
		self._lapse(self.project)
		self._lapse(other)

		stats = {s["label"]: s["value"] for s in
				 self.client.get(reverse("timelapse_review_dash") + "?filter=all").context["queue_stats"]}
		self.assertEqual(stats["Waiting"], "2")
		self.assertEqual(stats["Lapses"], "3")


class LookoutReviewPageTests(BaseTestCase):
	"""One page per project: everything waiting on it, and what came before."""

	def setUp(self):
		super().setUp()
		self.reviewer = grant_perms(make_user("lapserev"), "timelapse_review")
		self.client.force_login(self.reviewer)
		self.project = make_project(make_user("author"), shippable=True)

	def _page(self):
		return self.client.get(
			reverse("timelapse_review_project", args=[self.project.id])
		)

	def test_the_page_carries_every_waiting_lapse(self):
		first = make_journal(self.project, time_spent=60)
		second = make_journal(self.project, time_spent=30)
		context = self._page().context

		self.assertEqual([lapse.id for lapse in context["pending"]], [first.id, second.id])
		self.assertEqual(context["lapse_count"], 2)
		self.assertEqual(context["recording_count"], 2)
		self.assertEqual(context["tracked_display"], "1h 30m")

	def test_already_signed_off_lapses_are_shown_read_only(self):
		done = make_journal(self.project, time_spent=60)
		approve_timelapse(done, reviewer=self.reviewer, internal_notes="watched it")
		make_journal(self.project, time_spent=30)

		context = self._page().context
		self.assertEqual([lapse.id for lapse in context["reviewed"]], [done.id])
		self.assertEqual(context["reviewed"][0].reviewer_name, "lapserev")

	def test_a_finished_project_offers_nothing_to_decide(self):
		approve_timelapse(make_journal(self.project), reviewer=self.reviewer)
		context = self._page().context
		self.assertEqual(list(context["pending"]), [])
		self.assertFalse(context["claim_held"])
		self.assertIsNone(context["queue_position"])

	def test_position_counts_projects(self):
		other = make_project(make_user("other"), shippable=True)
		journal = make_journal(other)
		Journal.objects.filter(pk=journal.pk).update(
			created_at=timezone.now() - timedelta(days=5)
		)
		make_journal(self.project)

		context = self._page().context
		self.assertEqual(context["queue_position"], 2)
		self.assertEqual(context["queue_total"], 2)

	def test_a_deleted_project_is_gone(self):
		make_journal(self.project)
		self.project.deleted = True
		self.project.save()
		self.assertEqual(self._page().status_code, 404)


class FilteredSessionTests(BaseTestCase):
	"""A session started from a filtered desk walks that table, not the whole queue."""

	def setUp(self):
		super().setUp()
		self.reviewer = grant_perms(make_user("t1rev"), "t1_review")
		self.client.force_login(self.reviewer)
		plain = make_project(make_user("plain", slack_id="U-p"), shippable=True)
		odd = make_project(
			make_user("odd", slack_id="U-o"), shippable=True, flagged=True, flag_reason="hmm",
		)
		self.plain_old = ages(make_ship(plain), days=9)
		self.flagged_first = ages(make_ship(odd), days=6)
		self.plain_mid = ages(make_ship(plain), days=4)
		self.flagged_second = ages(make_ship(odd), days=2)

	def _approve(self, ship, query=""):
		return self.client.post(
			reverse("t1_decision", args=[ship.id]) + query,
			{"feedback": "nice", "internal_notes": "ok", "approved": "approved", **t1_checklist()},
		)

	def test_the_desk_hands_its_filter_to_the_session(self):
		response = self.client.get(reverse("review_dash"), {"filter": "flagged"})
		self.assertEqual(response.context["review_query"], "filter=flagged")
		self.assertContains(response, f'{reverse("review_next")}?filter=flagged')

	def test_next_stays_inside_the_filter(self):
		response = self.client.get(reverse("review_next"), {"filter": "flagged"})
		self.assertRedirects(
			response,
			f"{reverse('review_project', args=[self.flagged_first.id])}?filter=flagged",
			fetch_redirect_response=False,
		)

	def test_a_decision_lands_on_the_next_row_of_the_filter(self):
		response = self._approve(self.flagged_first, query="?filter=flagged")
		self.assertRedirects(
			response,
			f"{reverse('review_project', args=[self.flagged_second.id])}"
			f"?skip={self.flagged_first.id}&filter=flagged",
			fetch_redirect_response=False,
		)

	def test_the_end_of_the_filter_goes_back_to_the_filtered_desk(self):
		response = self._approve(
			self.flagged_second, query=f"?skip={self.flagged_first.id}&filter=flagged"
		)
		self.assertRedirects(
			response, f"{reverse('review_dash')}?filter=flagged", fetch_redirect_response=False
		)
		self.assertIn(
			"Nothing else waiting in project review that matches this filter.",
			message_texts(response),
		)

	def test_the_review_page_counts_within_the_filter(self):
		response = self.client.get(
			reverse("review_project", args=[self.flagged_second.id]), {"filter": "flagged"}
		)
		self.assertEqual(response.context["queue_position"], 2)
		self.assertEqual(response.context["queue_total"], 2)
		self.assertEqual(response.context["session_query"], "filter=flagged")
		self.assertEqual(
			response.context["skip_url"],
			f"{reverse('review_next')}?skip={self.flagged_second.id}&filter=flagged",
		)
		self.assertEqual(response.context["queue_dash_url"], f"{reverse('review_dash')}?filter=flagged")

	def test_the_filtered_table_is_built_once_per_review_page(self):
		"""The page places the ship in the table and fetches ahead for the
		next row of it; both read the same table, built from one set of
		queries rather than one per use."""
		project = self.flagged_second.project
		project.editor_model_url = "https://cad.onshape.com/documents/0123456789abcdef01234567/w/89abcdef0123456789abcdef"
		project.save()
		with CaptureQueriesContext(connection) as queries:
			response = self.client.get(
				reverse("review_project", args=[self.flagged_first.id]), {"filter": "flagged"}
			)
		self.assertEqual(response.context["queue_position"], 1)
		self.assertEqual(response.context["prefetch"]["next"], f"ship-{self.flagged_second.id}")
		table_hours = [
			q["sql"] for q in queries
			if 'SUM("atlantis_site_timelapse"."tracked_seconds")' in q["sql"]
		]
		self.assertEqual(len(table_hours), 1)

	def test_the_sort_is_walked_in_its_order(self):
		# Newest in the queue, but the most hours of anything in it.
		long = make_ship(
			make_project(make_user("long", slack_id="U-l"), shippable=True),
			journal_minutes=(600, 600),
		)
		response = self.client.get(reverse("review_next"), {"sort": "hours"})
		self.assertRedirects(
			response,
			f"{reverse('review_project', args=[long.id])}?sort=hours",
			fetch_redirect_response=False,
		)

	def test_flagged_and_locked_rows_stay_off_the_all_tab(self):
		locked = make_project(make_user("shut", slack_id="U-s"), shippable=True, locked=True)
		locked_ship = ages(make_ship(locked), days=7)
		response = self.client.get(reverse("review_dash"))
		shown = {row.id for row in response.context["ships"]}
		self.assertEqual(shown, {self.plain_old.id, self.plain_mid.id})
		response = self.client.get(reverse("review_dash"), {"filter": "flagged"})
		self.assertEqual(
			{row.id for row in response.context["ships"]},
			{self.flagged_first.id, self.flagged_second.id},
		)
		response = self.client.get(reverse("review_dash"), {"filter": "locked"})
		self.assertEqual({row.id for row in response.context["ships"]}, {locked_ship.id})
		# Narrowing to anything else still leaves them out.
		response = self.client.get(reverse("review_dash"), {"filter": "overdue"})
		self.assertNotIn(self.flagged_first.id, {row.id for row in response.context["ships"]})

	def test_next_from_the_whole_queue_passes_over_flagged_and_locked(self):
		locked = make_project(make_user("shut", slack_id="U-s"), shippable=True, locked=True)
		ages(make_ship(locked), days=8)
		response = self.client.get(reverse("review_next"), {"skip": str(self.plain_old.id)})
		self.assertRedirects(
			response,
			f"{reverse('review_project', args=[self.plain_mid.id])}?skip={self.plain_old.id}",
			fetch_redirect_response=False,
		)

	def test_a_decision_skips_over_flagged_to_the_next_plain_ship(self):
		response = self._approve(self.plain_old)
		self.assertRedirects(
			response,
			f"{reverse('review_project', args=[self.plain_mid.id])}?skip={self.plain_old.id}",
			fetch_redirect_response=False,
		)

	def test_the_review_page_counts_without_flagged_and_locked(self):
		response = self.client.get(reverse("review_project", args=[self.plain_mid.id]))
		self.assertEqual(response.context["queue_position"], 2)
		self.assertEqual(response.context["queue_total"], 2)

	def test_the_timelapse_desk_names_its_default_tab(self):
		self.client.force_login(grant_perms(make_user("lapserev"), "timelapse_review"))
		response = self.client.get(reverse("timelapse_review_dash"))
		self.assertEqual(response.context["review_query"], "filter=shipped")
		response = self.client.get(reverse("timelapse_review_dash"), {"filter": "all"})
		self.assertEqual(response.context["review_query"], "")


class ClaimTests(BaseTestCase):
	"""One reviewer at a time, held in the cache and expiring on its own."""

	def setUp(self):
		super().setUp()
		self.one = grant_perms(make_user("rev-one"), "t1_review")
		self.two = grant_perms(make_user("rev-two"), "t1_review")
		self.project = make_project(make_user("author"), shippable=True)

	def test_opening_a_review_claims_it(self):
		ship = make_ship(self.project)
		self.client.force_login(self.one)
		self.client.get(reverse("review_project", args=[ship.id]))
		self.assertEqual(claim_holder("t1", ship.id)["user_id"], self.one.id)

	def test_a_claimed_review_is_skipped_by_next(self):
		claimed = ages(make_ship(self.project), days=6)
		free = ages(make_ship(self.project), days=2)
		claim_review("t1", claimed.id, self.one)

		self.client.force_login(self.two)
		response = self.client.get(reverse("review_next"))
		self.assertRedirects(
			response, reverse("review_project", args=[free.id]), fetch_redirect_response=False
		)

	def test_a_claim_of_your_own_is_not_skipped(self):
		mine = ages(make_ship(self.project), days=6)
		ages(make_ship(self.project), days=2)
		claim_review("t1", mine.id, self.one)
		self.assertEqual(next_item_id("t1", user=self.one), mine.id)

	def test_a_fully_claimed_queue_sends_you_back_to_the_desk(self):
		ship = make_ship(self.project)
		claim_review("t1", ship.id, self.one)
		self.client.force_login(self.two)
		self.assertRedirects(
			self.client.get(reverse("review_next")),
			reverse("review_dash"),
			fetch_redirect_response=False,
		)

	def test_visiting_a_claimed_review_directly_warns_instead_of_bouncing(self):
		ship = make_ship(self.project)
		claim_review("t1", ship.id, self.one)
		self.client.force_login(self.two)
		response = self.client.get(reverse("review_project", args=[ship.id]))
		self.assertEqual(response.status_code, 200)
		self.assertEqual(response.context["claim_conflict"]["user_id"], self.one.id)

	def test_a_reviewer_only_ever_holds_one_claim(self):
		first = make_ship(self.project)
		second = make_ship(self.project)
		claim_review("t1", first.id, self.one)
		claim_review("t1", second.id, self.one)
		self.assertIsNone(claim_holder("t1", first.id))
		self.assertEqual(claim_holder("t1", second.id)["user_id"], self.one.id)

	def test_going_back_to_the_desk_releases_the_claim(self):
		ship = make_ship(self.project)
		self.client.force_login(self.one)
		self.client.get(reverse("review_project", args=[ship.id]))
		self.client.get(reverse("review_dash"))
		self.assertIsNone(claim_holder("t1", ship.id))

	def test_deciding_releases_the_claim(self):
		ship = make_ship(self.project)
		self.client.force_login(self.one)
		self.client.get(reverse("review_project", args=[ship.id]))
		self.client.post(
			reverse("t1_decision", args=[ship.id]),
			{"feedback": "nice", "internal_notes": "ok", "approved": "approved", **t1_checklist()},
		)
		self.assertIsNone(claim_holder("t1", ship.id))

	def test_a_settled_ship_is_not_claimed(self):
		"""Nothing can be decided on it, so a lease on it would only be in the way."""
		ship = make_ship(self.project, status=Ship.ShipStatus.T2_QUEUE)
		self.client.force_login(self.one)
		response = self.client.get(reverse("review_project", args=[ship.id]))
		self.assertIsNone(claim_holder("t1", ship.id))
		self.assertIsNone(response.context["queue_position"])

	def test_a_finished_project_is_not_claimed(self):
		approve_timelapse(make_journal(self.project))
		self.client.force_login(grant_perms(make_user("lapserev"), "timelapse_review"))
		self.client.get(reverse("timelapse_review_project", args=[self.project.id]))
		self.assertIsNone(claim_holder("lookout", self.project.id))

	def test_opening_a_project_pass_claims_the_project(self):
		make_journal(self.project)
		reviewer = grant_perms(make_user("lapserev2"), "timelapse_review")
		self.client.force_login(reviewer)
		self.client.get(reverse("timelapse_review_project", args=[self.project.id]))
		self.assertEqual(claim_holder("lookout", self.project.id)["user_id"], reviewer.id)

	def test_release_is_a_no_op_without_a_claim(self):
		self.assertFalse(release_claim(self.one))


class SecondOpinionTests(BaseTestCase):
	"""T2 is a second look at T1's call, so a T2 reviewer isn't handed a ship
	they reviewed at T1 — and is warned if they open one anyway."""

	def setUp(self):
		super().setUp()
		self.reviewer = grant_perms(make_user("both-tiers"), "t1_review", "t2_review")
		self.client.force_login(self.reviewer)
		self.project = make_project(make_user("author"), shippable=True)

	def reviewed_at_t1(self, ship, reviewer=None):
		T1.objects.create(ship=ship, reviewer=reviewer or self.reviewer,
						  feedback="", internal_notes="", approved=True)
		return ship

	def test_next_skips_a_ship_you_reviewed_at_t1(self):
		self.reviewed_at_t1(ages(make_ship(self.project, status=Ship.ShipStatus.T2_QUEUE), days=6))
		other = ages(make_ship(self.project, status=Ship.ShipStatus.T2_QUEUE), days=2)
		self.assertRedirects(
			self.client.get(reverse("ysws_review_next")),
			reverse("ysws_review_project", args=[other.id]),
			fetch_redirect_response=False,
		)

	def test_someone_elses_t1_review_is_not_skipped(self):
		ship = self.reviewed_at_t1(
			make_ship(self.project, status=Ship.ShipStatus.T2_QUEUE),
			reviewer=grant_perms(make_user("t1rev"), "t1_review"),
		)
		self.assertEqual(next_item_id("t2", user=self.reviewer), ship.id)

	def test_only_the_latest_t1_review_counts(self):
		ship = self.reviewed_at_t1(make_ship(self.project, status=Ship.ShipStatus.T2_QUEUE))
		self.reviewed_at_t1(ship, reviewer=grant_perms(make_user("t1rev2"), "t1_review"))
		self.assertEqual(next_item_id("t2", user=self.reviewer), ship.id)
		response = self.client.get(reverse("ysws_review_project", args=[ship.id]))
		self.assertFalse(response.context["reviewed_at_t1"])

	def test_your_latest_t1_review_is_skipped_after_someone_elses(self):
		ship = self.reviewed_at_t1(
			make_ship(self.project, status=Ship.ShipStatus.T2_QUEUE),
			reviewer=grant_perms(make_user("t1rev3"), "t1_review"),
		)
		self.reviewed_at_t1(ship)
		self.assertIsNone(next_item_id("t2", user=self.reviewer))

	def test_skipping_and_deciding_walk_past_your_t1_ships(self):
		current = ages(make_ship(self.project, status=Ship.ShipStatus.T2_QUEUE), days=9)
		self.reviewed_at_t1(ages(make_ship(self.project, status=Ship.ShipStatus.T2_QUEUE), days=6))
		last = ages(make_ship(self.project, status=Ship.ShipStatus.T2_QUEUE), days=2)

		skipped = self.client.get(reverse("ysws_review_next"), {"skip": current.id})
		self.assertRedirects(
			skipped, reverse("ysws_review_project", args=[last.id]) + f"?skip={current.id}",
			fetch_redirect_response=False,
		)
		decided = self.client.post(reverse("t2_decision", args=[current.id]), {
			"decision": T2.Decision.APPROVE, "deductions": "0",
		})
		self.assertRedirects(
			decided, reverse("ysws_review_project", args=[last.id]) + f"?skip={current.id}",
			fetch_redirect_response=False,
		)

	def test_a_queue_of_only_your_t1_ships_sends_you_back_to_the_desk(self):
		self.reviewed_at_t1(make_ship(self.project, status=Ship.ShipStatus.T2_QUEUE))
		self.assertRedirects(
			self.client.get(reverse("ysws_review_next")),
			reverse("ysws_review_dash"),
			fetch_redirect_response=False,
		)

	def test_opening_one_directly_warns(self):
		ship = self.reviewed_at_t1(make_ship(self.project, status=Ship.ShipStatus.T2_QUEUE))
		response = self.client.get(reverse("ysws_review_project", args=[ship.id]))
		self.assertEqual(response.status_code, 200)
		self.assertTrue(response.context["reviewed_at_t1"])
		self.assertContains(response, "You reviewed this at T1")

	def test_no_warning_on_a_ship_you_didnt_review(self):
		ship = make_ship(self.project, status=Ship.ShipStatus.T2_QUEUE)
		response = self.client.get(reverse("ysws_review_project", args=[ship.id]))
		self.assertFalse(response.context["reviewed_at_t1"])
		self.assertNotContains(response, "You reviewed this at T1")


class HeartbeatTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		self.one = grant_perms(make_user("rev-one"), "t1_review")
		self.two = grant_perms(make_user("rev-two"), "t1_review")
		self.project = make_project(make_user("author"), shippable=True)
		self.ship = make_ship(self.project)

	def _beat(self, queue="t1", item_id=None):
		return self.client.post(
			reverse("review_heartbeat", args=[queue, item_id or self.ship.id])
		)

	def test_the_holder_keeps_the_claim(self):
		self.client.force_login(self.one)
		claim_review("t1", self.ship.id, self.one)
		response = self._beat()
		self.assertEqual(response.status_code, 200)
		self.assertTrue(response.json()["ok"])

	def test_the_desk_does_not_read_your_claim_twice(self):
		"""It has just read every row's to show who is on what."""
		self.client.force_login(self.one)
		claim_review("t1", self.ship.id, self.one)
		with CaptureQueriesContext(connection) as queries:
			self.client.get(reverse("review_dash"))
		reads = [
			q["sql"] for q in queries
			if q["sql"].startswith("SELECT") and f"review-claim:t1:{self.ship.id}" in q["sql"]
		]
		self.assertEqual(len(reads), 1, reads)
		self.assertIsNone(claim_holder("t1", self.ship.id))

	def test_renewing_is_one_read_and_one_write(self):
		"""Every open review sends one of these every ninety seconds."""
		claim_review("t1", self.ship.id, self.one)
		with patch("atlantis_site.cache_backend._next_cull_check", float("inf")), \
				CaptureQueriesContext(connection) as queries:
			self.assertTrue(claim_review("t1", self.ship.id, self.one))
		cache_queries = [q["sql"] for q in queries if "atlantis_cache" in q["sql"]]
		self.assertEqual(len(cache_queries), 2, cache_queries)

	def test_someone_else_s_claim_answers_409(self):
		claim_review("t1", self.ship.id, self.one)
		self.client.force_login(self.two)
		response = self._beat()
		self.assertEqual(response.status_code, 409)
		self.assertEqual(response.json()["holder"], "rev-one")

	def test_an_unclaimed_review_is_claimed_by_the_beat(self):
		self.client.force_login(self.one)
		self.assertEqual(self._beat().status_code, 200)
		self.assertEqual(claim_holder("t1", self.ship.id)["user_id"], self.one.id)

	def test_get_is_not_allowed(self):
		self.client.force_login(self.one)
		self.assertEqual(
			self.client.get(reverse("review_heartbeat", args=["t1", self.ship.id])).status_code,
			405,
		)

	def test_a_queue_you_can_t_review_is_refused(self):
		self.client.force_login(self.one)  # t1 only
		response = self.client.post(reverse("review_heartbeat", args=["t3", self.ship.id]))
		self.assertEqual(response.status_code, 403)

	def test_an_unknown_queue_is_a_404(self):
		self.client.force_login(self.one)
		response = self.client.post(reverse("review_heartbeat", args=["nope", self.ship.id]))
		self.assertEqual(response.status_code, 404)

	def test_anonymous_is_turned_away(self):
		self.assertEqual(self._beat().status_code, 302)


class ReviewContextTests(BaseTestCase):
	"""What the shell needs to place a review in its queue."""

	def setUp(self):
		super().setUp()
		self.reviewer = grant_perms(make_user("organizer"), "organizer")
		self.client.force_login(self.reviewer)
		self.project = make_project(make_user("author"), shippable=True)

	def test_position_counts_from_the_front_of_the_queue(self):
		ages(make_ship(self.project), days=6)
		second = ages(make_ship(self.project), days=4)
		ages(make_ship(self.project), days=2)
		response = self.client.get(reverse("review_project", args=[second.id]))
		self.assertEqual(response.context["queue_position"], 2)
		self.assertEqual(response.context["queue_total"], 3)
		self.assertEqual(response.context["queue_remaining"], 1)

	def test_skip_url_adds_this_review_to_the_skip_list(self):
		ship = make_ship(self.project)
		response = self.client.get(reverse("review_project", args=[ship.id]), {"skip": "42"})
		self.assertEqual(
			response.context["skip_url"], f"{reverse('review_next')}?skip=42,{ship.id}"
		)
		self.assertEqual(response.context["skip_value"], "42")

	def test_prefetch_names_the_next_project_s_model(self):
		"""The page fetches ahead for what Skip would open, never for itself."""
		onshape_link = "https://cad.onshape.com/documents/0123456789abcdef01234567/w/89abcdef0123456789abcdef"
		current = ages(make_ship(make_project(make_user("first"), shippable=True, editor_model_url="editor_models/a.f3d")), days=6)
		later = make_project(make_user("second"), shippable=True, editor_model_url=onshape_link)
		ages(make_ship(later), days=2)
		page = lambda: self.client.get(reverse("review_project", args=[current.id])).context["prefetch"]

		next_ship = later.ships.get()
		item = {"item": f"ship-{current.id}"}
		self.assertEqual(page(), {**item, "next": f"ship-{next_ship.id}", "onshape_url": reverse("onshape_document", args=[later.id])})

		later.editor_model_url = "editor_models/b.zip"
		later.save()
		self.assertEqual(page(), {**item, "next": f"ship-{next_ship.id}", "file_url": reverse("serve_media", args=["editor_models/b.zip"])})

		# A link elsewhere has nothing the page can fetch.
		later.editor_model_url = "https://example.com/b.f3d"
		later.save()
		self.assertEqual(page(), item)

	def test_prefetch_follows_skip_not_position(self):
		"""Skip opens the first unskipped ship, which can sit ahead of this one,
		and nothing at all once the reviewer has passed over the rest."""
		first = ages(make_ship(make_project(make_user("first"), shippable=True, editor_model_url="editor_models/a.f3d")), days=6)
		last = make_ship(self.project)
		url = reverse("review_project", args=[last.id])
		item = {"item": f"ship-{last.id}"}
		self.assertEqual(self.client.get(url).context["prefetch"], {**item, "next": f"ship-{first.id}", "file_url": reverse("serve_media", args=["editor_models/a.f3d"])})
		self.assertEqual(self.client.get(url, {"skip": str(first.id)}).context["prefetch"], item)

	def test_the_owner_snapshot_summarises_their_record(self):
		author = make_user("prolific", layers=140)
		project = make_project(author, shippable=True)
		make_ship(project, status=Ship.ShipStatus.FINALIZED)
		make_ship(project, status=Ship.ShipStatus.REJECTED)
		ship = make_ship(project)
		owner = self.client.get(reverse("review_project", args=[ship.id])).context["owner"]
		self.assertEqual(owner["pearls"], 140)
		self.assertEqual(owner["ships"], 3)
		self.assertEqual(owner["finalized"], 1)
		self.assertEqual(owner["rejected"], 1)
		self.assertTrue(owner["verified"])

	def test_the_ship_snapshot_separates_this_ship_from_the_project(self):
		make_journal(self.project)  # an older entry, not on this ship
		ship = make_ship(self.project, journal_minutes=(60, 30))
		subject = self.client.get(reverse("review_project", args=[ship.id])).context["subject"]
		self.assertEqual(subject["journals"], 3)
		self.assertEqual(subject["ship_journals"], 2)
		self.assertEqual(subject["attempt"], 1)
		self.assertEqual(subject["attempts"], 1)

	def test_preflight_flags_what_is_missing(self):
		bare = make_project(make_user("careless"))
		ship = make_ship(bare, journal_minutes=())
		preflight = self.client.get(reverse("review_project", args=[ship.id])).context["preflight"]
		labels = {check["label"]: check["state"] for check in preflight["checks"]}
		self.assertEqual(labels["Printables listing"], "fail")
		self.assertEqual(labels["Timelapse footage"], "fail")
		self.assertEqual(labels["Editor model"], "warn")
		self.assertEqual(preflight["failed"], 2)

	def test_preflight_is_quiet_on_a_clean_ship(self):
		ship = make_ship(self.project)
		preflight = self.client.get(reverse("review_project", args=[ship.id])).context["preflight"]
		self.assertEqual(preflight["failed"], 0)
		self.assertEqual(preflight["warned"], 0)

	def test_the_desk_header_counts_the_queue(self):
		ages(make_ship(self.project), days=9)
		make_ship(self.project)
		stats = {stat["label"]: stat["value"] for stat in
				 self.client.get(reverse("review_dash")).context["queue_stats"]}
		self.assertEqual(stats["Waiting"], "2")
		self.assertEqual(stats["Oldest"], "9d")
		self.assertEqual(stats["Overdue"], "1")


class PercentileTests(BaseTestCase):
	"""The 90th and not the mean — a mean hides exactly the tail we care about."""

	def test_interpolates_between_neighbours(self):
		self.assertEqual(percentile([0, 10], 0.5), 5)
		self.assertEqual(percentile([0, 10, 20, 30], 0.5), 15)

	def test_a_single_value_is_its_own_percentile(self):
		self.assertEqual(percentile([7], 0.9), 7)

	def test_nothing_measured_is_not_zero(self):
		self.assertIsNone(percentile([], 0.9))

	def test_the_long_tail_is_what_it_reports(self):
		"""Half fast, half slow: the mean says 5.5 and hides them; P90 says 10."""
		values = [1] * 5 + [10] * 5
		self.assertEqual(percentile(values, 0.9), 10)
		self.assertEqual(sum(values) / len(values), 5.5)


class DeskStatsTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		cache.clear()
		self.reviewer = grant_perms(make_user("rev"), "t1_review", "t2_review", "t3_review", "organizer")
		self.client.force_login(self.reviewer)
		self.project = make_project(make_user("author"), shippable=True)

	def _cards(self, queue_key):
		cache.clear()
		return {card["key"]: card for card in review_stats(queue_key)}

	def test_each_desk_carries_the_metrics_that_mean_something_there(self):
		"""Lookout review has no verdict to average, so it gets no ratio."""
		self.assertEqual(REVIEW_STAT_KEYS["lookout"], ["turnaround"])
		self.assertNotIn("approval_ratio", REVIEW_STAT_KEYS["lookout"])
		self.assertIn("reship_ratio", REVIEW_STAT_KEYS["t1"])
		self.assertIn("hours_pending", REVIEW_STAT_KEYS["t2"])

	def test_the_waiting_backlog_counts_toward_turnaround(self):
		"""A queue that is quietly growing has to show up before it is cleared."""
		self.assertIsNone(self._cards("t1")["turnaround"]["value"])

		ages(make_ship(self.project), days=8)
		card = self._cards("t1")["turnaround"]

		self.assertAlmostEqual(card["value"], 8.0, places=1)
		self.assertEqual(card["count"], 1)
		self.assertTrue(card["breached"])

	def test_the_slow_half_of_the_queue_is_the_number_reported(self):
		"""Ten waiting a week and ten waiting an hour is a week-long queue."""
		for _ in range(10):
			ages(make_ship(self.project), days=8)
		for _ in range(10):
			make_ship(self.project)

		self.assertAlmostEqual(self._cards("t1")["turnaround"]["value"], 8.0, places=1)

	def test_approval_ratio_is_the_share_of_decisions_that_approved(self):
		ship = make_ship(self.project)
		for approved in (True, True, False, False):
			T1.objects.create(
				ship=ship, reviewer=self.reviewer,
				feedback="", internal_notes="", approved=approved,
			)
		card = self._cards("t1")["approval_ratio"]
		self.assertEqual(card["value"], 50.0)
		self.assertEqual(card["count"], 4)

	def test_a_ratio_with_nothing_to_divide_is_not_zero(self):
		"""Nought decisions is "—", not "0% approved"."""
		self.assertIsNone(self._cards("t1")["approval_ratio"]["value"])

	def test_a_reship_is_an_attempt_after_a_rejection(self):
		make_ship(self.project, status=Ship.ShipStatus.REJECTED)
		make_ship(self.project)
		self.assertEqual(self._cards("t1")["reship_ratio"]["value"], 100.0)

	def test_a_ship_after_a_clean_approval_is_not_a_reship(self):
		"""A second ship after a finish is new work, not another go at a failure."""
		make_ship(self.project, status=Ship.ShipStatus.FINALIZED)
		make_ship(self.project)
		self.assertEqual(self._cards("t1")["reship_ratio"]["value"], 0.0)

	def test_hours_pending_is_what_the_queue_is_sitting_on(self):
		make_ship(self.project, status=Ship.ShipStatus.T2_QUEUE, journal_minutes=(120, 60))
		self.assertEqual(self._cards("t2")["hours_pending"]["value"], 3.0)

	def test_hours_pending_counts_what_a_reship_would_pay(self):
		"""A reship after a rejection pays for the rejected ship's hours too."""
		make_ship(self.project, status=Ship.ShipStatus.REJECTED, journal_minutes=(120, 120))
		make_ship(self.project, status=Ship.ShipStatus.T2_QUEUE, journal_minutes=(60,))
		self.assertEqual(self._cards("t2")["hours_pending"]["value"], 5.0)

	def test_bulk_payable_minutes_match_the_per_ship_ones(self):
		"""payable_minutes_by_ship is payable_minutes_for_ship for many ships
		at once, across every history that changes what a ship covers."""
		# A reship after a rejection: covers the rejected ship's journals.
		make_ship(self.project, status=Ship.ShipStatus.REJECTED, journal_minutes=(120, 120))
		reship = make_ship(self.project, journal_minutes=(60,))
		# An update after a finalized ship, with time cut in lapse review.
		updated = make_project(make_user("updater"), shippable=True)
		make_ship(updated, status=Ship.ShipStatus.FINALIZED, journal_minutes=(120,))
		update = make_ship(updated, status=Ship.ShipStatus.T2_QUEUE, journal_minutes=())
		journal = make_journal(updated, ship=update, time_spent=90)
		approve_timelapse(journal, removals=[(journal.timelapses.get(), 0, 1800)])
		# Finalized, then rejected, then shipped again.
		mixed = make_project(make_user("mixed"), shippable=True)
		make_ship(mixed, status=Ship.ShipStatus.FINALIZED, journal_minutes=(60,))
		make_ship(mixed, status=Ship.ShipStatus.REJECTED, journal_minutes=(60,))
		third = make_ship(mixed, status=Ship.ShipStatus.T3_QUEUE, journal_minutes=(30,))

		bulk = payable_minutes_by_ship(Ship.objects.all())
		self.assertEqual(bulk, {ship.id: payable_minutes_for_ship(ship) for ship in Ship.objects.all()})
		self.assertEqual(bulk[reship.id], 300)
		self.assertEqual(bulk[update.id], 60)
		self.assertEqual(bulk[third.id], 90)

	def test_bulk_payable_minutes_of_nothing_is_empty(self):
		self.assertEqual(payable_minutes_by_ship(Ship.objects.none()), {})

	def test_a_snapshot_has_no_direction_to_move_in(self):
		"""Hours pending is right now; there is no prior window to sit against."""
		make_ship(self.project, status=Ship.ShipStatus.T2_QUEUE)
		self.assertIsNone(self._cards("t2")["hours_pending"]["tone"])

	def test_the_desk_renders_the_cards_it_declares(self):
		response = self.client.get(reverse("review_dash"))
		self.assertEqual(
			[card["key"] for card in response.context["stat_cards"]],
			REVIEW_STAT_KEYS["t1"],
		)


class AllReviewsTableTests(BaseTestCase):
	"""The second table: what this desk has already decided."""

	def setUp(self):
		super().setUp()
		cache.clear()
		self.reviewer = grant_perms(make_user("rev"), "t1_review", "t2_review", "organizer")
		self.client.force_login(self.reviewer)
		self.project = make_project(make_user("author"), shippable=True, title="Tide Gauge")
		self.ship = make_ship(self.project)

	def test_a_verdict_is_flattened_the_same_way_at_every_tier(self):
		T1.objects.create(ship=self.ship, reviewer=self.reviewer,
						  feedback="", internal_notes="", approved=False)
		T2.objects.create(ship=self.ship, reviewer=self.reviewer,
						  decision=T2.Decision.RETURN_T1, feedback="", justification="")

		_, t1_rows = all_reviews_page("t1", 1)
		_, t2_rows = all_reviews_page("t2", 1)

		self.assertEqual(t1_rows[0]["status"], "rejected")
		self.assertEqual(t1_rows[0]["project"], "Tide Gauge")
		self.assertEqual(t2_rows[0]["status"], "returned")

	def test_a_lookout_pass_is_reported_with_what_came_off_it(self):
		journal = make_journal(self.project, time_spent=60)
		approve_timelapse(journal, reviewer=self.reviewer,
						  removals=[(journal.timelapses.get(), 0, 1500, "afk")])

		_, rows = all_reviews_page("lookout", 1)
		self.assertEqual(rows[0]["status"], "signed off")
		self.assertEqual(rows[0]["note"], "−0h 25m")

	def test_newest_first(self):
		first = T1.objects.create(ship=self.ship, reviewer=self.reviewer,
								  feedback="", internal_notes="", approved=True)
		second = T1.objects.create(ship=self.ship, reviewer=self.reviewer,
								   feedback="", internal_notes="", approved=False)
		_, rows = all_reviews_page("t1", 1)
		self.assertEqual([row["id"] for row in rows], [second.id, first.id])

	def test_it_pages(self):
		for _ in range(30):
			T1.objects.create(ship=self.ship, reviewer=self.reviewer,
							  feedback="", internal_notes="", approved=True)

		page, rows = all_reviews_page("t1", 1)
		self.assertEqual(len(rows), 25)
		self.assertEqual(page.paginator.num_pages, 2)
		self.assertTrue(page.has_next())

		page, rows = all_reviews_page("t1", 2)
		self.assertEqual(len(rows), 5)
		self.assertFalse(page.has_next())

	def test_the_desk_asks_for_the_page_in_the_query_string(self):
		for _ in range(30):
			T1.objects.create(ship=self.ship, reviewer=self.reviewer,
							  feedback="", internal_notes="", approved=True)
		response = self.client.get(reverse("review_dash"), {"page": 2})
		self.assertEqual(response.context["reviews_page"].number, 2)
		self.assertEqual(len(response.context["all_reviews"]), 5)


class T3MultiplierSortTests(BaseTestCase):
	"""The T3 desk's decided table, ordered by the pearl multiplier."""

	def setUp(self):
		super().setUp()
		cache.clear()
		self.reviewer = grant_perms(make_user("rev"), "t3_review")
		self.client.force_login(self.reviewer)
		author = make_user("author")

		def decide(multiplier, decision=T3.Decision.APPROVE):
			ship = make_ship(make_project(author, shippable=True))
			return T3.objects.create(
				ship=ship, reviewer=self.reviewer, decision=decision,
				payout_time=60, airtable_time=60, payout_multiplier=multiplier,
			)

		self.mid = decide("1.5")
		self.low = decide("0.5")
		self.high = decide("2.5")
		# Same multiplier as mid but newer, so it goes ahead of mid either way.
		self.mid_newer = decide("1.5")
		# A return pays nothing, so its multiplier must not put it on top.
		self.returned = decide("3.0", T3.Decision.RETURN_T2)

	def _ids(self, **params):
		response = self.client.get(reverse("fraud_review_dash"), params)
		return response, [row["id"] for row in response.context["all_reviews"]]

	def test_highest_first_shows_approvals_only(self):
		_, ids = self._ids(reviews_sort="multiplier")
		self.assertEqual(ids, [self.high.id, self.mid_newer.id, self.mid.id, self.low.id])

	def test_the_reverse_is_lowest_first(self):
		_, ids = self._ids(reviews_sort="multiplier_asc")
		self.assertEqual(ids, [self.low.id, self.mid_newer.id, self.mid.id, self.high.id])

	def test_no_sort_or_junk_keeps_every_decision_newest_first(self):
		for params in ({}, {"reviews_sort": "nonsense"}):
			response, ids = self._ids(**params)
			self.assertEqual(ids, [
				self.returned.id, self.mid_newer.id, self.high.id, self.low.id, self.mid.id,
			])
			self.assertEqual(response.context["reviews_sort"], "")

	def test_the_header_steps_highest_lowest_then_back(self):
		steps = {"": "reviews_sort=multiplier", "multiplier": "reviews_sort=multiplier_asc"}
		for current, expected in steps.items():
			href = self._ids(reviews_sort=current)[0].context["reviews_sort_href"]
			self.assertIn(expected, href)
		href = self._ids(reviews_sort="multiplier_asc")[0].context["reviews_sort_href"]
		self.assertNotIn("reviews_sort", href)

	def test_the_page_shows_each_multiplier(self):
		response, _ = self._ids(reviews_sort="multiplier")
		self.assertContains(response, "2.5&times;")
		self.assertContains(response, "Multiplier<span aria-hidden=\"true\">&darr;</span>")

	def test_paging_and_the_queue_s_filters_keep_the_order(self):
		response, _ = self._ids(reviews_sort="multiplier_asc")
		self.assertIn("reviews_sort=multiplier_asc", response.context["filter_params"])
		hrefs = {option["key"]: option["href"] for option in response.context["filter_options"]}
		self.assertIn("reviews_sort=multiplier_asc", hrefs["flagged"])

	def test_other_desks_ignore_it(self):
		grant_perms(self.reviewer, "t2_review")
		response = self.client.get(reverse("ysws_review_dash"), {"reviews_sort": "multiplier"})
		self.assertEqual(response.context["reviews_sort"], "")
		self.assertFalse(response.context["reviews_sortable"])
		self.assertNotContains(response, ">Multiplier<")


class LapseReviewerFilterTests(BaseTestCase):
	"""The timelapse desk's decided table, narrowed to one reviewer."""

	def setUp(self):
		super().setUp()
		cache.clear()
		self.busy = grant_perms(make_user("busy", slack_id="U-busy"), "timelapse_review")
		self.quiet = grant_perms(make_user("quiet", slack_id="U-quiet"), "timelapse_review")
		self.client.force_login(self.busy)
		project = make_project(make_user("author"), shippable=True)
		self.busy_reviews = [approve_timelapse(make_journal(project), reviewer=self.busy) for _ in range(2)]
		self.quiet_review = approve_timelapse(make_journal(project), reviewer=self.quiet)

	def _dash(self, **params):
		return self.client.get(reverse("timelapse_review_dash"), params)

	def test_everyone_who_has_reviewed_is_offered_busiest_first(self):
		options = self._dash().context["reviewer_options"]
		self.assertEqual(
			[(option["id"], option["count"]) for option in options],
			[(self.busy.id, 2), (self.quiet.id, 1)],
		)

	def test_picking_a_reviewer_narrows_the_table(self):
		response = self._dash(reviewer=self.quiet.id)
		self.assertEqual([row["id"] for row in response.context["all_reviews"]], [self.quiet_review.id])
		self.assertEqual(response.context["active_reviewer"], self.quiet.id)

	def test_no_reviewer_shows_everything(self):
		self.assertEqual(len(self._dash().context["all_reviews"]), 3)

	def test_junk_or_strangers_are_ignored(self):
		for value in ("abc", "999999"):
			response = self._dash(reviewer=value)
			self.assertEqual(len(response.context["all_reviews"]), 3)
			self.assertIsNone(response.context["active_reviewer"])

	def test_the_queue_s_filter_links_keep_the_reviewer(self):
		response = self._dash(reviewer=self.quiet.id)
		hrefs = {option["key"]: option["href"] for option in response.context["filter_options"]}
		self.assertIn(f"reviewer={self.quiet.id}", hrefs["flagged"])
		self.assertIn(f"reviewer={self.quiet.id}", response.context["filter_params"])

	def test_the_ship_desks_have_no_reviewer_filter(self):
		self.client.force_login(grant_perms(make_user("t1rev"), "t1_review"))
		response = self.client.get(reverse("review_dash"), {"reviewer": self.busy.id})
		self.assertEqual(response.context["reviewer_options"], [])
		self.assertIsNone(response.context["active_reviewer"])
