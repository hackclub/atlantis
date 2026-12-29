"""Presence tracking, and the activity/time figures the metrics page draws."""

import os
import re
from collections import Counter
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from io import StringIO
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.test import override_settings
from django.core.cache import cache
from django.core.management import call_command
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from .. import challenge, weeks
from ..models import ActiveDay, AirtableSubmission, AuditLog, FinalWeekExtension, Item, Journal, Order, Ship, T1, T2, T3, MetricsSnapshot, Profile, SaverCredit, TimelapseReview
from ..presence import WRITE_EVERY, record_seen
from ..views.admin.metrics import _rate_scatter, build_metrics, build_streak_stats
from .base import (
	BaseTestCase,
	approve_timelapse,
	during_week,
	grant_perms,
	make_journal,
	make_project,
	make_ship,
	make_timelapse,
	make_user,
)

DEFAULT_PFP_ENV = {"DEFAULT_PFP": "https://example.com/default.png"}


class PresenceTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		# The throttle lives in the cache, so a stale window from another test
		# would silently swallow the writes under test.
		cache.clear()

	def test_request_records_last_seen_and_the_day(self):
		user = make_user("builder")
		self.client.force_login(user)

		self.client.get(reverse("dashboard"))

		profile = Profile.objects.get(user=user)
		self.assertIsNotNone(profile.last_seen)
		self.assertEqual(
			list(ActiveDay.objects.filter(user=user).values_list("day", flat=True)),
			[timezone.localdate(timezone.now(), weeks.zone())],
		)

	def test_anonymous_requests_record_nothing(self):
		self.client.get(reverse("index"))

		self.assertFalse(ActiveDay.objects.exists())
		self.assertFalse(Profile.objects.filter(last_seen__isnull=False).exists())

	def test_second_request_inside_the_window_does_not_write_again(self):
		user = make_user("builder")

		self.assertTrue(record_seen(user))
		first = Profile.objects.get(user=user).last_seen

		self.assertFalse(record_seen(user))
		self.assertEqual(Profile.objects.get(user=user).last_seen, first)

	def test_the_requests_behind_the_first_run_no_query(self):
		"""Every signed-in request ends here, images included."""
		user = make_user("builder")
		record_seen(user)

		with self.assertNumQueries(0):
			record_seen(user)

	def test_another_process_does_not_write_it_again(self):
		user = make_user("builder")
		record_seen(user)
		first = Profile.objects.get(user=user).last_seen

		with patch.dict("atlantis_site.presence._asked", clear=True):
			self.assertFalse(record_seen(user))

		self.assertEqual(Profile.objects.get(user=user).last_seen, first)

	def test_the_window_expiring_writes_again(self):
		user = make_user("builder")
		record_seen(user)

		later = timezone.now() + timedelta(seconds=WRITE_EVERY + 1)
		with patch("atlantis_site.presence.timezone.now", return_value=later):
			self.assertTrue(record_seen(user))

		self.assertEqual(Profile.objects.get(user=user).last_seen, later)

	def test_a_second_day_adds_a_row_and_a_repeat_day_does_not(self):
		user = make_user("builder")
		today = timezone.localdate(timezone.now(), weeks.zone())
		yesterday = today - timedelta(days=1)

		ActiveDay.objects.create(user=user, day=yesterday)
		record_seen(user)
		with patch.dict("atlantis_site.presence._asked", clear=True):
			record_seen(user)

		self.assertEqual(
			sorted(ActiveDay.objects.filter(user=user).values_list("day", flat=True)),
			[yesterday, today],
		)


@patch.dict(os.environ, DEFAULT_PFP_ENV)
class MetricsActivityTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		cache.clear()
		self.organizer = grant_perms(make_user("organizer", slack_id="U0ORG"), "organizer")
		self.client.force_login(self.organizer)

	def _page(self):
		"""Load the metrics page once.

		Once, because the presence middleware records this request too: the
		numbers are computed before it runs, so a second load would count the
		organizer as active today and move the figures under the assertions.
		"""
		response = self.client.get(reverse("metrics"))
		self.assertEqual(response.status_code, 200)
		return response.context

	def _role_count(self, context, codename):
		return next(r["count"] for r in context["users"]["roles"] if r["codename"] == codename)

	def test_role_counts_through_groups_and_direct_grants(self):
		reviewers = Group.objects.create(name="reviewers")
		t1 = Permission.objects.get(content_type__app_label="atlantis_site", codename="t1_review")
		reviewers.permissions.add(t1)
		in_group = make_user("in_group")
		in_group.groups.add(reviewers)
		# In the group and granted directly: still one T1 reviewer.
		both = grant_perms(make_user("both"), "t1_review", "baller")
		both.groups.add(reviewers)
		grant_perms(make_user("lapse"), "timelapse_review")
		make_user("pleb")

		context = self._page()
		self.assertEqual(self._role_count(context, "t1_review"), 2)
		self.assertEqual(self._role_count(context, "baller"), 1)
		self.assertEqual(self._role_count(context, "timelapse_review"), 1)
		self.assertEqual(self._role_count(context, "t3_review"), 0)
		self.assertEqual(self._role_count(context, "organizer"), 1)

	def test_permission_grants_are_read_once_per_page(self):
		grant_perms(make_user("reviewer"), "t1_review", "baller")

		with CaptureQueriesContext(connection) as queries:
			build_metrics(timezone.now())

		grant_reads = [
			q["sql"] for q in queries.captured_queries
			if '"groups__permissions__codename"' in q["sql"] or '"user_permissions__codename"' in q["sql"]
		]
		# One query for grants through a group, one for direct grants.
		self.assertEqual(len(grant_reads), 2)

	def test_role_cards_link_organizers_to_the_users_page(self):
		response = self.client.get(reverse("metrics"))
		self.assertContains(response, f'href="{reverse("users")}?role=baller"')

	def test_role_cards_are_plain_for_metrics_only_viewers(self):
		self.client.force_login(grant_perms(make_user("watcher"), "metrics"))
		response = self.client.get(reverse("metrics"))
		self.assertContains(response, 'class="stat-card role-count"')
		self.assertNotContains(response, "?role=")

	def test_counts_who_is_here(self):
		now = timezone.now()
		today = timezone.localdate(now, weeks.zone())
		here_now = make_user("here-now", slack_id="U1")
		here_today = make_user("here-today", slack_id="U2")
		here_earlier = make_user("here-earlier", slack_id="U3")

		Profile.objects.filter(user=here_now).update(last_seen=now - timedelta(minutes=1))
		Profile.objects.filter(user=here_today).update(last_seen=now - timedelta(hours=3))
		Profile.objects.filter(user=here_earlier).update(last_seen=now - timedelta(days=9))
		ActiveDay.objects.create(user=here_now, day=today)
		ActiveDay.objects.create(user=here_today, day=today)
		ActiveDay.objects.create(user=here_earlier, day=today - timedelta(days=9))
		# Outside the 30-day window entirely.
		ActiveDay.objects.create(user=here_earlier, day=today - timedelta(days=40))

		activity = self._page()["activity"]

		self.assertEqual(activity["active_now"], 1)
		self.assertEqual(activity["active_today"], 2)
		self.assertEqual(activity["active_in_window"], 3)
		self.assertEqual(activity["total_users"], 4)
		# Three user-days inside the window, over the whole thirty: presence
		# has been on record since well before it started.
		self.assertEqual(activity["dau_days"], 30)
		self.assertEqual(activity["avg_dau"], 0.1)

	def test_the_dau_average_only_divides_by_the_days_on_record(self):
		user = make_user("builder", slack_id="U9")
		today = timezone.localdate(timezone.now(), weeks.zone())
		# Nothing older: tracking, as far as this site knows, started four days
		# ago, and dividing by thirty would read as a collapse in traffic.
		for offset in range(4):
			ActiveDay.objects.create(user=user, day=today - timedelta(days=offset))

		activity = self._page()["activity"]

		self.assertEqual(activity["dau_days"], 4)
		self.assertEqual(activity["avg_dau"], 1.0)

	def test_signups_today_and_the_daily_average(self):
		# Noon on each local date, not `now` less a number of 24-hour days:
		# across the November DST change that lands on the wrong date in the
		# last hour before midnight Eastern, and the day counts are off by one.
		today = timezone.localdate(timezone.now(), weeks.zone())
		for offset in (0, 1, 5, 40):
			user = make_user(f"joiner-{offset}", slack_id=f"US{offset}")
			user.date_joined = datetime.combine(
				today - timedelta(days=offset), time(12), tzinfo=weeks.zone()
			)
			user.save(update_fields=["date_joined"])

		activity = self._page()["activity"]

		# The organizer joined today too.
		self.assertEqual(activity["signups_today"], 2)
		self.assertEqual(activity["signups_last_7"], 4)
		self.assertEqual(activity["signups_last_30"], 4)
		self.assertEqual(activity["avg_signups_window"], round(4 / 30, 1))
		self.assertEqual(activity["signup_days"], 41)
		self.assertEqual(activity["avg_signups_all_time"], round(5 / 41, 1))
		self.assertEqual(len(activity["daily_signups"]), 14)
		self.assertEqual(activity["daily_signups"][-1]["value"], 2)

	def test_daily_charts_fill_in_the_quiet_days(self):
		user = make_user("builder", slack_id="U9")
		today = timezone.localdate(timezone.now(), weeks.zone())
		ActiveDay.objects.create(user=user, day=today)
		ActiveDay.objects.create(user=user, day=today - timedelta(days=2))

		rows = self._page()["activity"]["daily_active"]

		self.assertEqual(len(rows), 14)
		self.assertEqual([row["value"] for row in rows[-3:]], [1, 0, 1])


@patch.dict(os.environ, DEFAULT_PFP_ENV)
def _query_shape(sql):
	"""A query with its literal values blanked, so the same query run over
	different ids or dates reads as one shape."""
	sql = re.sub(r"'(?:[^']|'')*'", "?", sql)
	sql = re.sub(r"\b\d+(?:\.\d+)?\b", "?", sql)
	return re.sub(r"\(\?(?:, \?)*\)", "(?)", sql)


@during_week(3)
class MetricsQueryCountTests(BaseTestCase):
	def test_loading_the_page_runs_no_query_twice(self):
		"""Every kind of row the page reads, so each section runs its queries,
		then one load of the page: no query may repeat with only its values
		changed. The cache table is left out, because several parts of the
		page each read their own key from it."""
		cache.clear()
		organizer = grant_perms(make_user("organizer", slack_id="U0ORG"), "organizer")
		reviewers_group = Group.objects.create(name="reviewers")
		reviewers_group.permissions.add(*Permission.objects.filter(
			content_type__app_label="atlantis_site", codename__in=["t1_review", "t2_review"],
		))
		reviewers = []
		for n in range(3):
			reviewer = grant_perms(
				make_user(f"reviewer{n}", slack_id=f"UR{n}"),
				"t1_review", "t2_review", "t3_review", "timelapse_review", *(["baller"] if n == 0 else []),
			)
			reviewer.groups.add(reviewers_group)
			reviewers.append(reviewer)
		item = Item.objects.create(name="Thing", description="x", cost=5)
		now = timezone.now()
		statuses = list(Ship.ShipStatus.values)
		for n in range(len(statuses) * 2):
			builder = make_user(f"builder{n}", slack_id=f"U{n}")
			project = make_project(builder)
			for age in (0, 2, 9, 35):
				journal = make_journal(project, time_spent=30 + n)
				Journal.objects.filter(pk=journal.pk).update(created_at=now - timedelta(days=age))
				if age % 2:
					approve_timelapse(journal, reviewer=reviewers[1])
			ship = make_ship(project, status=statuses[n % len(statuses)], journal_minutes=(60, 90))
			Ship.objects.filter(pk=ship.pk).update(created_at=now - timedelta(days=n))
			T1.objects.create(ship=ship, reviewer=reviewers[n % 3], feedback="", internal_notes="", approved=bool(n % 2))
			T2.objects.create(ship=ship, reviewer=reviewers[(n + 1) % 3], feedback="ok", justification="ok", deductions=n)
			if ship.status == Ship.ShipStatus.FINALIZED:
				T3.objects.create(ship=ship, reviewer=reviewers[2], decision=T3.Decision.APPROVE, payout_time=100, airtable_time=100)
				AirtableSubmission.objects.create(ship=ship, record_id=f"rec{n}")
			Order.objects.create(
				owner=builder, item=item, fulfiller=organizer,
				status=Order.OrderStatus.FULFILLED if n % 2 else Order.OrderStatus.PENDING,
			)
			AuditLog.objects.create(actor=organizer, action="t1_decision")
		FinalWeekExtension.objects.create(user=reviewers[0], days=2)
		make_ship(
			make_project(make_user("held", slack_id="UH")),
			status=Ship.ShipStatus.T1_QUEUE, journal_minutes=(50,), timelapse_approved=False,
		)
		self.client.force_login(organizer)

		with CaptureQueriesContext(connection) as queries:
			response = self.client.get(reverse("metrics"))

		self.assertEqual(response.status_code, 200)
		shapes = Counter(
			_query_shape(q["sql"]) for q in queries.captured_queries
			if '"atlantis_cache"' not in q["sql"]
		)
		repeated = {shape: n for shape, n in shapes.items() if n > 1}
		self.assertEqual(repeated, {}, "\n".join(repeated))


class MetricsHoursTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		cache.clear()
		self.organizer = grant_perms(make_user("organizer", slack_id="U0ORG"), "organizer")
		self.client.force_login(self.organizer)

	def _hours(self):
		response = self.client.get(reverse("metrics"))
		self.assertEqual(response.status_code, 200)
		return response.context["hours"]

	def test_hours_logged_pending_and_approved(self):
		owner = make_user("builder", slack_id="U1")
		project = make_project(owner)
		reviewed = make_journal(project, time_spent=120)
		approve_timelapse(
			reviewed,
			removals=[(reviewed.timelapses.get(), 0, 30 * 60)],
		)
		make_journal(project, time_spent=60)

		hours = self._hours()

		self.assertEqual(hours["today"], 3.0)
		self.assertEqual(hours["devlogs_today"], 2)
		# Only the lapse nobody has signed off is waiting on a reviewer.
		self.assertEqual(hours["pending"], 1.0)
		self.assertEqual(hours["pending_devlogs"], 1)
		self.assertEqual(hours["window"], 3.0)
		# Two of the reviewed lapse's hours survived the half-hour cut.
		self.assertEqual(hours["approved_window"], 1.5)

	def test_hours_windows_each_count_their_own_lapses_in_one_query(self):
		project = make_project(make_user("builder", slack_id="U1"))
		now = timezone.now()
		for minutes, age in ((60, timedelta()), (120, timedelta(days=3)), (240, timedelta(days=10)), (480, timedelta(days=40))):
			journal = make_journal(project, time_spent=minutes)
			Journal.objects.filter(pk=journal.pk).update(created_at=now - age)

		with CaptureQueriesContext(connection) as queries:
			hours = build_metrics(now)["hours"]

		self.assertEqual(hours["today"], 1.0)
		self.assertEqual(hours["last_7"], 3.0)
		self.assertEqual(hours["window"], 7.0)
		self.assertEqual(hours["all_time"], 15.0)
		windowed_sums = [
			q["sql"] for q in queries.captured_queries
			if 'SUM("atlantis_site_timelapse"."tracked_seconds")' in q["sql"]
			and '"created_at" >=' in q["sql"] and "GROUP BY" not in q["sql"]
		]
		self.assertEqual(len(windowed_sums), 1)

	def test_averages_are_per_day_per_builder_and_per_lapse(self):
		for name in ("one", "two"):
			project = make_project(make_user(f"builder-{name}", slack_id=f"U{name}"))
			make_journal(project, time_spent=180)

		hours = self._hours()

		self.assertEqual(hours["window"], 6.0)
		self.assertEqual(hours["builders_window"], 2)
		self.assertEqual(hours["avg_per_builder"], 3.0)
		self.assertEqual(hours["avg_per_day"], 0.2)
		self.assertEqual(hours["avg_per_devlog_display"], "3h 0m")
		self.assertEqual(hours["daily_hours"][-1]["value"], 6.0)

	def test_builders_per_week_counts_each_builder_once_per_calendar_week(self):
		busy = make_project(make_user("busy", slack_id="U-busy"))
		quit = make_project(make_user("quit", slack_id="U-quit"))
		make_journal(busy, time_spent=60)
		make_journal(busy, time_spent=60)
		last_week = timezone.now() - timedelta(weeks=1)
		for project in (busy, quit):
			stale = make_journal(project, time_spent=60)
			Journal.objects.filter(pk=stale.pk).update(created_at=last_week)

		rows = self._hours()["weekly_builders"]

		self.assertEqual(len(rows), 8)
		self.assertEqual([row["value"] for row in rows[-2:]], [2, 1])
		self.assertEqual(rows[-1]["sub"], "so far")
		self.assertNotIn("sub", rows[-2])

	def test_seven_day_average_ignores_older_lapses(self):
		project = make_project(make_user("builder", slack_id="U1"))
		make_journal(project, time_spent=420)
		stale = make_journal(project, time_spent=600)
		Journal.objects.filter(pk=stale.pk).update(
			created_at=timezone.now() - timedelta(days=10)
		)

		hours = self._hours()

		# The ten-day-old lapse is inside the 30-day window but outside the
		# short one, so only the recent seven hours divide by seven.
		self.assertEqual(hours["last_7"], 7.0)
		self.assertEqual(hours["devlogs_last_7"], 1)
		self.assertEqual(hours["avg_per_day_7"], 1.0)
		self.assertEqual(hours["window"], 17.0)

	def test_this_week_counts_from_monday_midnight_local(self):
		project = make_project(make_user("builder", slack_id="U1"))
		make_journal(project, time_spent=120)
		last_week = make_journal(project, time_spent=300)
		with timezone.override(settings.CHALLENGE_TIMEZONE):
			today = timezone.localdate()
			monday = datetime.combine(
				today - timedelta(days=today.weekday()), time.min,
				tzinfo=timezone.get_current_timezone(),
			)
		# A minute before the week opened: last week's, however recent.
		Journal.objects.filter(pk=last_week.pk).update(created_at=monday - timedelta(minutes=1))

		hours = self._hours()

		self.assertEqual(hours["this_week"], 2.0)
		self.assertEqual(hours["devlogs_this_week"], 1)
		self.assertEqual(hours["builders_this_week"], 1)
		self.assertEqual(hours["week_start"], monday.date())

	def test_shipped_hours_count_every_shipped_lapse(self):
		project = make_project(make_user("builder", slack_id="U1"))
		make_ship(project, status=Ship.ShipStatus.FINALIZED, journal_minutes=(120,))
		make_ship(project, status=Ship.ShipStatus.REJECTED, journal_minutes=(60,))
		make_ship(project, status=Ship.ShipStatus.T2_QUEUE, journal_minutes=(30, 30))
		# Logged but never shipped: not shipped hours.
		make_journal(project, time_spent=600)

		response = self.client.get(reverse("metrics"))
		ships = response.context["ships"]

		self.assertEqual(ships["shipped_hours"], 4.0)
		self.assertEqual(ships["shipped_devlogs"], 4)

	def test_finalized_hours_are_what_the_records_carry_not_the_footage(self):
		project = make_project(make_user("builder", slack_id="U1"))
		reviewer = make_user("t3", slack_id="U-t3")
		# Five hours of footage, approved for three: three is what HQ is sent,
		# so three is what was finalized.
		ship = make_ship(project, status=Ship.ShipStatus.FINALIZED, journal_minutes=(300,))
		T3.objects.create(
			ship=ship, reviewer=reviewer, decision=T3.Decision.APPROVE,
			payout_time=180, airtable_time=180,
		)
		AirtableSubmission.objects.create(ship=ship, record_id="rec1")
		# Still in review: not finalized, whatever a T3 return put on it.
		queued = make_ship(project, status=Ship.ShipStatus.T2_QUEUE, journal_minutes=(60,))
		T3.objects.create(
			ship=queued, reviewer=reviewer, decision=T3.Decision.RETURN_T2,
			payout_time=60, airtable_time=60,
		)

		ships = self.client.get(reverse("metrics")).context["ships"]

		self.assertEqual(ships["finalized_hours"], 3.0)
		self.assertEqual(ships["airtable_hours"], 3.0)
		self.assertEqual(ships["airtable_unsent"], 0)
		self.assertEqual(ships["airtable_unsent_hours"], 0)

	def test_average_hours_per_shipped_and_t3_approved_project(self):
		reviewer = make_user("t3", slack_id="U-t3")
		approved = make_project(make_user("builder1", slack_id="U1"))
		# Three hours went out across its ships, the rejected one included,
		# and T3 approved two and a half of them.
		ship = make_ship(approved, status=Ship.ShipStatus.FINALIZED, journal_minutes=(120,))
		make_ship(approved, status=Ship.ShipStatus.REJECTED, journal_minutes=(60,))
		T3.objects.create(
			ship=ship, reviewer=reviewer, decision=T3.Decision.APPROVE,
			payout_time=150, airtable_time=150,
		)
		# Shipped once and still in review: shipped, not T3-approved.
		make_ship(
			make_project(make_user("builder2", slack_id="U2")),
			status=Ship.ShipStatus.T2_QUEUE, journal_minutes=(60,),
		)
		# Logged but never shipped: neither.
		make_journal(make_project(make_user("builder3", slack_id="U3")), time_spent=600)

		ships = self.client.get(reverse("metrics")).context["ships"]

		self.assertEqual(ships["shipped_projects"], 2)
		self.assertEqual(ships["avg_hours_per_shipped_project"], 2.0)
		self.assertEqual(ships["t3_approved_projects"], 1)
		self.assertEqual(ships["avg_hours_per_t3_approved_project"], 3.0)
		self.assertEqual(ships["avg_finalized_hours_per_t3_approved_project"], 2.5)

	def test_average_hours_per_project_are_blank_before_anything_ships(self):
		make_journal(make_project(make_user("builder", slack_id="U1")), time_spent=60)

		response = self.client.get(reverse("metrics"))
		ships = response.context["ships"]

		self.assertIsNone(ships["avg_hours_per_shipped_project"])
		self.assertIsNone(ships["avg_hours_per_t3_approved_project"])
		self.assertContains(response, "Avg hours per shipped project")

	def test_queued_hours_sum_every_review_queue(self):
		project = make_project(make_user("builder", slack_id="U1"))
		make_ship(project, status=Ship.ShipStatus.T1_QUEUE, journal_minutes=(60,))
		make_ship(project, status=Ship.ShipStatus.T2_QUEUE, journal_minutes=(30, 30))
		make_ship(project, status=Ship.ShipStatus.T3_QUEUE, journal_minutes=(90,))
		# Out of the queues either way: not counted.
		make_ship(project, status=Ship.ShipStatus.FINALIZED, journal_minutes=(120,))
		make_ship(project, status=Ship.ShipStatus.REJECTED, journal_minutes=(60,))

		ships = self.client.get(reverse("metrics")).context["ships"]

		self.assertEqual(ships["queued_hours"], 3.5)
		self.assertEqual(ships["queued_devlogs"], 4)
		self.assertEqual(
			[(t["label"], t["hours"]) for t in ships["queued_hours_by_tier"]],
			[("T1", 1.0), ("T2", 1.0), ("T3", 1.5)],
		)

	def test_queued_airtable_hours_are_what_the_queues_would_send(self):
		reviewer = make_user("t2", slack_id="U-t2")

		def project(n):
			return make_project(make_user(f"builder{n}", slack_id=f"U{n}"))

		make_ship(project(1), status=Ship.ShipStatus.T1_QUEUE, journal_minutes=(60,))
		# Not on the T1 desk until its lapses are signed off, and counted whole.
		make_ship(
			project(5), status=Ship.ShipStatus.T1_QUEUE, journal_minutes=(45,),
			timelapse_approved=False,
		)
		# A deleted project's ship isn't waiting on anyone.
		gone = project(6)
		make_ship(gone, status=Ship.ShipStatus.T2_QUEUE, journal_minutes=(600,))
		gone.deleted = True
		gone.save(update_fields=["deleted"])
		# Only the latest T2 pass's deductions come off, as on the T3 form.
		in_t3 = make_ship(project(2), status=Ship.ShipStatus.T3_QUEUE, journal_minutes=(120,))
		for minutes in (60, 30):
			T2.objects.create(
				ship=in_t3, reviewer=reviewer, deductions=minutes,
				feedback="ok", justification="ok",
			)
		# A rejected ship's hours ride along with the next one.
		reshipped = project(3)
		make_ship(reshipped, status=Ship.ShipStatus.REJECTED, journal_minutes=(60,))
		make_ship(reshipped, status=Ship.ShipStatus.T2_QUEUE, journal_minutes=(30,))
		# Finalized but never sent: not in the queues, only in the backlog.
		finalized = make_ship(project(4), status=Ship.ShipStatus.FINALIZED, journal_minutes=(120,))
		T3.objects.create(
			ship=finalized, reviewer=reviewer, decision=T3.Decision.APPROVE,
			payout_time=102, airtable_time=102,
		)

		ships = self.client.get(reverse("metrics")).context["ships"]

		self.assertEqual(ships["queued_airtable_hours"], 4.8)
		self.assertEqual(ships["airtable_backlog_hours"], 6.5)
		stages = {row["label"]: (row["value"], row["sub"]) for row in ships["queued_airtable_by_stage"]}
		self.assertEqual(stages, {
			"Held for timelapse review": (0.8, "1 ship"),
			"T1 review": (1.0, "1 ship"),
			"T2 review": (1.5, "1 ship"),
			"Fraud (T3)": (1.5, "1 ship"),
		})

	def test_shipped_hours_by_status_add_up_to_the_shipped_total(self):
		project = make_project(make_user("builder", slack_id="U1"))
		make_ship(project, status=Ship.ShipStatus.T1_QUEUE, journal_minutes=(60,))
		make_ship(project, status=Ship.ShipStatus.CHANGES_REQUESTED, journal_minutes=(30, 60))
		make_ship(project, status=Ship.ShipStatus.REJECTED, journal_minutes=(120,))
		make_ship(project, status=Ship.ShipStatus.FINALIZED, journal_minutes=(30,))

		ships = self.client.get(reverse("metrics")).context["ships"]
		rows = {row["label"]: row for row in ships["hours_by_status"]}

		self.assertEqual(rows["Under T1 Review"]["value"], 1.0)
		self.assertEqual(rows["Changes requested"]["value"], 1.5)
		self.assertEqual(rows["Changes requested"]["sub"], "2 lapses")
		self.assertEqual(rows["Rejected"]["value"], 2.0)
		self.assertEqual(rows["Rejected"]["sub"], "1 lapse")
		self.assertEqual(rows["Finalized"]["value"], 0.5)
		self.assertEqual(rows["Under T2 Review"]["value"], 0)
		self.assertEqual(sum(row["value"] for row in rows.values()), ships["shipped_hours"])

	def test_airtable_hours_are_what_each_created_record_was_sent(self):
		project = make_project(make_user("builder", slack_id="U1"))
		reviewer = make_user("t3", slack_id="U-t3")

		def finalized(*t3s, record_id="rec1"):
			ship = make_ship(project, status=Ship.ShipStatus.FINALIZED, journal_minutes=(60,))
			for decision, minutes in t3s:
				T3.objects.create(
					ship=ship, reviewer=reviewer, decision=decision,
					payout_time=minutes, airtable_time=minutes,
				)
			AirtableSubmission.objects.create(ship=ship, record_id=record_id)

		# A later return doesn't displace the approval Airtable was sent.
		finalized((T3.Decision.APPROVE, 120), (T3.Decision.RETURN_T2, 600))
		finalized((T3.Decision.APPROVE, 30), (T3.Decision.APPROVE, 60), record_id="rec2")
		# Claimed but never created: nothing reached Airtable.
		finalized((T3.Decision.APPROVE, 900), record_id="")

		ships = self.client.get(reverse("metrics")).context["ships"]

		self.assertEqual(ships["airtable_hours"], 3.0)
		self.assertEqual(ships["airtable_ships"], 2)
		self.assertEqual(ships["airtable_unsent"], 1)

	def test_finalized_hours_are_pushed_hours_plus_the_unsent(self):
		project = make_project(make_user("builder", slack_id="U1"))
		reviewer = make_user("t3", slack_id="U-t3")

		def finalized(minutes, record_id=None):
			ship = make_ship(project, status=Ship.ShipStatus.FINALIZED, journal_minutes=(60,))
			T3.objects.create(
				ship=ship, reviewer=reviewer, decision=T3.Decision.APPROVE,
				payout_time=minutes, airtable_time=minutes,
			)
			if record_id is not None:
				AirtableSubmission.objects.create(ship=ship, record_id=record_id)

		finalized(120, record_id="rec1")
		finalized(50, record_id="rec2")
		# Failed, and never attempted at all: both still owe HQ a record.
		finalized(30, record_id="")
		finalized(45)

		ships = self.client.get(reverse("metrics")).context["ships"]

		self.assertEqual(ships["finalized_hours"], 4.1)
		self.assertEqual(ships["airtable_hours"], 2.8)
		self.assertEqual(ships["airtable_unsent"], 2)
		self.assertEqual(ships["airtable_unsent_hours"], 1.3)
		self.assertEqual(
			round(ships["airtable_hours"] + ships["airtable_unsent_hours"], 1),
			ships["finalized_hours"],
		)

	def test_t3_airtable_time_counts_approvals_only(self):
		project = make_project(make_user("builder", slack_id="U1"))
		reviewer = make_user("t3", slack_id="U-t3")
		ship = make_ship(project, status=Ship.ShipStatus.FINALIZED, journal_minutes=(60,))
		# Sent back first with the form's prefilled time, then approved.
		T3.objects.create(
			ship=ship, reviewer=reviewer, decision=T3.Decision.RETURN_T1,
			payout_time=600, airtable_time=600,
		)
		T3.objects.create(
			ship=ship, reviewer=reviewer, decision=T3.Decision.APPROVE,
			payout_time=90, airtable_time=90,
		)

		reviews = self.client.get(reverse("metrics")).context["reviews"]

		self.assertEqual(reviews["t3_airtable_display"], "1h 30m")

	def test_average_pearl_multiplier_counts_approvals_only(self):
		project = make_project(make_user("builder", slack_id="U1"))
		reviewer = make_user("t3", slack_id="U-t3")
		ship = make_ship(project, status=Ship.ShipStatus.FINALIZED, journal_minutes=(60,))
		# A return's slider never paid anything, so it stays out of the average.
		T3.objects.create(
			ship=ship, reviewer=reviewer, decision=T3.Decision.RETURN_T1,
			payout_time=60, airtable_time=60, payout_multiplier=Decimal("3.0"),
		)
		for multiplier in ("1.5", "1.0"):
			T3.objects.create(
				ship=ship, reviewer=reviewer, decision=T3.Decision.APPROVE,
				payout_time=60, airtable_time=60, payout_multiplier=Decimal(multiplier),
			)

		response = self.client.get(reverse("metrics"))
		reviews = response.context["reviews"]

		self.assertEqual(reviews["avg_payout_multiplier_display"], "1.25x")
		self.assertEqual(reviews["t3_approved"], 2)
		self.assertContains(response, "Avg T3 pearl multiplier")

	def test_funnel_counts_each_step_out_of_the_one_before(self):
		make_user("signed-up-only", slack_id="U1")
		make_project(make_user("made-project", slack_id="U2"))
		# Two projects with time between them still count once.
		tracker = make_user("tracked", slack_id="U3")
		make_journal(make_project(tracker), time_spent=30)
		make_journal(make_project(tracker), time_spent=30)
		make_ship(make_project(make_user("shipped", slack_id="U4")), journal_minutes=(60,))
		# A ship with no tracked time behind it skips a step, so it stops there.
		skipper = make_user("skipper", slack_id="U5")
		Ship.objects.create(project=make_project(skipper))

		# Everyone signed up, the organizer and the base fixtures included.
		signups = get_user_model().objects.count()

		funnel = self.client.get(reverse("metrics")).context["funnel"]

		self.assertEqual(
			[(row["label"], row["value"]) for row in funnel["steps"]],
			[("Signed up", signups), ("Made a project", 4), ("Tracked some time", 2), ("Shipped a project", 1)],
		)
		self.assertEqual(funnel["steps"][3]["sub"].split(" · ")[1], "50.0% of previous")
		self.assertEqual(funnel["overall_rate"], round(100 / signups, 1))

	def test_a_site_with_nothing_on_it_does_not_divide_by_zero(self):
		hours = self._hours()

		self.assertEqual(hours["today"], 0)
		self.assertEqual(hours["avg_per_builder"], 0.0)
		self.assertEqual(hours["avg_per_devlog_display"], "0h 0m")
		self.assertEqual(hours["avg_per_day_7"], 0.0)

	def test_challenge_hours_only_count_the_program_weeks(self):
		project = make_project(make_user("builder", slack_id="U1"))
		inside = make_journal(project, time_spent=120)
		before = make_journal(project, time_spent=300)
		after = make_journal(project, time_spent=600)
		Journal.objects.filter(pk=inside.pk).update(created_at=weeks.starts_at())
		Journal.objects.filter(pk=before.pk).update(created_at=weeks.starts_at() - timedelta(minutes=1))
		# The end is exclusive: midnight after the last Sunday is already past it.
		Journal.objects.filter(pk=after.pk).update(created_at=weeks.ends_at())

		hours = self._hours()

		self.assertEqual(hours["challenge"], 2.0)
		self.assertEqual(hours["devlogs_challenge"], 1)
		self.assertEqual(hours["builders_challenge"], 1)
		self.assertEqual(hours["challenge_start"], weeks.start_date())
		self.assertEqual(
			hours["challenge_end"],
			weeks.ends_at().date() - timedelta(days=1),
		)

	def _ship_at(self, project, moment):
		ship = Ship.objects.create(project=project)
		Ship.objects.filter(pk=ship.pk).update(created_at=moment)
		return ship

	@override_settings(CHALLENGE_START_DATE="2026-09-21", CHALLENGE_WEEKS=8)
	def test_ship_counts_by_window(self):
		# Noon on Wednesday Oct 7: week 3 of a program that opened Sep 21, so
		# today, this week, this month and the program are all different spans.
		eastern = weeks.zone()
		now = datetime(2026, 10, 7, 12, tzinfo=eastern)
		alice = make_project(make_user("alice", slack_id="U1"))
		bob = make_project(make_user("bob", slack_id="U2"))

		self._ship_at(alice, now - timedelta(hours=1))                     # today
		self._ship_at(bob, datetime(2026, 10, 5, tzinfo=eastern))           # Monday midnight: this week
		self._ship_at(alice, datetime(2026, 10, 4, 23, 59, tzinfo=eastern)) # last week, this month
		self._ship_at(alice, datetime(2026, 9, 30, 23, 59, tzinfo=eastern)) # last month, in the program
		self._ship_at(bob, weeks.starts_at() - timedelta(minutes=1))       # before the program
		self._ship_at(bob, weeks.ends_at())                                # after it: the end is exclusive

		ships = build_metrics(now)["ships"]

		self.assertEqual(ships["today"], 1)
		self.assertEqual(ships["this_week"], 2)
		self.assertEqual(ships["shippers_this_week"], 2)
		self.assertEqual(ships["week_start"], date(2026, 10, 5))
		self.assertEqual(ships["this_month"], 3)
		self.assertEqual(ships["shippers_this_month"], 2)
		self.assertEqual(ships["month_start"], date(2026, 10, 1))
		self.assertEqual(ships["challenge"], 4)
		self.assertEqual(ships["shippers_challenge"], 2)
		self.assertEqual(ships["total"], 6)

	@override_settings(CHALLENGE_START_DATE="2026-09-21", CHALLENGE_WEEKS=8)
	def test_ships_per_program_week_stops_at_the_live_week(self):
		week2_opens, week2_closes = weeks.week_bounds(2)
		project = make_project(make_user("builder", slack_id="U1"))
		self._ship_at(project, weeks.starts_at())
		self._ship_at(project, week2_opens)
		self._ship_at(project, week2_closes - timedelta(minutes=1))

		rows = build_metrics(week2_opens + timedelta(days=1))["ships"]["per_week"]

		self.assertEqual([row["value"] for row in rows], [1, 2])
		self.assertEqual(rows[0]["label"], weeks.week_label(1))
		self.assertNotIn("sub", rows[0])
		self.assertEqual(rows[1]["sub"], "so far")

	@override_settings(CHALLENGE_START_DATE="2026-09-21", CHALLENGE_WEEKS=8)
	def test_ships_per_program_week_is_one_query_however_many_weeks_have_opened(self):
		project = make_project(make_user("builder", slack_id="U1"))
		for index in range(1, weeks.week_count() + 1):
			self._ship_at(project, weeks.week_bounds(index)[0])

		def ship_count_queries(now):
			with CaptureQueriesContext(connection) as queries:
				rows = build_metrics(now)["ships"]["per_week"]
			counted = [
				q["sql"] for q in queries.captured_queries
				if 'FROM "atlantis_site_ship"' in q["sql"] and "COUNT(" in q["sql"]
				and '"created_at" <' in q["sql"]
			]
			return rows, len(counted)

		early_rows, early = ship_count_queries(weeks.week_bounds(2)[0] + timedelta(days=1))
		late_rows, late = ship_count_queries(weeks.week_bounds(8)[0] + timedelta(days=1))

		self.assertEqual([row["value"] for row in early_rows], [1, 1])
		self.assertEqual([row["value"] for row in late_rows], [1] * 8)
		self.assertEqual(early, late)


@patch.dict(os.environ, DEFAULT_PFP_ENV)
class MetricsSnapshotTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		cache.clear()
		self.organizer = grant_perms(make_user("organizer", slack_id="U0ORG"), "organizer")
		self.client.force_login(self.organizer)

	def _run(self, at, *args):
		out = StringIO()
		with patch("atlantis_site.management.commands.snapshot_metrics.timezone.now", return_value=at):
			call_command("snapshot_metrics", *args, stdout=out)
		return out.getvalue()

	def test_a_run_at_2359_eastern_files_the_page_under_that_day(self):
		make_journal(make_project(make_user("builder", slack_id="U1")), time_spent=120)
		# 03:59 UTC on the 24th: still the 23rd in New York (EDT).
		at = datetime(2026, 9, 23, 23, 59, tzinfo=ZoneInfo("America/New_York"))

		self._run(at)

		snapshot = MetricsSnapshot.objects.get()
		self.assertEqual(snapshot.day, datetime(2026, 9, 23).date())
		self.assertEqual(snapshot.taken_at, at)
		self.assertEqual(snapshot.data["hours"]["all_time"], 2.0)

	def test_a_run_at_any_other_minute_does_nothing(self):
		# 23:59 UTC, and a run held up just past local midnight.
		self._run(datetime(2026, 9, 23, 23, 59, tzinfo=ZoneInfo("UTC")))
		self._run(datetime(2026, 9, 24, 0, 0, 30, tzinfo=ZoneInfo("America/New_York")))
		self.assertFalse(MetricsSnapshot.objects.exists())

	def test_force_ignores_the_clock_and_a_rerun_replaces_the_day(self):
		at = datetime(2026, 9, 23, 12, 0, tzinfo=ZoneInfo("America/New_York"))
		self._run(at, "--force")
		make_journal(make_project(make_user("builder", slack_id="U1")), time_spent=60)
		self._run(at + timedelta(hours=1), "--force")

		snapshot = MetricsSnapshot.objects.get()
		self.assertEqual(snapshot.data["hours"]["all_time"], 1.0)

	def test_the_page_shows_a_past_day_with_its_dates_intact(self):
		make_journal(make_project(make_user("builder", slack_id="U1")), time_spent=180)
		at = datetime(2026, 9, 23, 23, 59, tzinfo=ZoneInfo("America/New_York"))
		self._run(at)
		# Live has moved on since the snapshot.
		make_journal(make_project(make_user("builder2", slack_id="U2")), time_spent=600)

		response = self.client.get(reverse("metrics"), {"day": "2026-09-23"})

		self.assertEqual(response.status_code, 200)
		self.assertEqual(response.context["hours"]["all_time"], 3.0)
		self.assertEqual(response.context["hours"]["challenge_start"], weeks.start_date())
		self.assertEqual(response.context["generated_at"], at)
		self.assertContains(response, "Back to live")

		live = self.client.get(reverse("metrics"))
		self.assertEqual(live.context["hours"]["all_time"], 13.0)
		self.assertEqual(live.context["snapshot_days"], [datetime(2026, 9, 23).date()])

	def test_a_day_with_no_snapshot_or_a_bad_date_is_a_404(self):
		self.assertEqual(self.client.get(reverse("metrics"), {"day": "2026-01-01"}).status_code, 404)
		self.assertEqual(self.client.get(reverse("metrics"), {"day": "nonsense"}).status_code, 404)
		self.assertEqual(self.client.get(reverse("metrics"), {"day": "2026-02-31"}).status_code, 404)


# A fixed calendar, so how far through the week "now" is — and so who is on
# pace — doesn't depend on the day the suite runs.
FIXED_CHALLENGE = {"CHALLENGE_START_DATE": "2026-09-21", "CHALLENGE_WEEKS": 8}
EASTERN = ZoneInfo("America/New_York")


@override_settings(**FIXED_CHALLENGE, CHALLENGE_TIMEZONE="America/New_York")
class MetricsStreakTests(BaseTestCase):
	def _builder(self, name, *minutes_at):
		user = make_user(name, slack_id=f"U-{name}")
		project = make_project(user)
		for minutes, when in minutes_at:
			journal = make_journal(project, time_spent=0)
			make_timelapse(project, journal=journal, minutes=minutes, recorded_at=when)
		return user

	def test_the_live_week_splits_into_done_on_pace_and_behind(self):
		# Thursday noon: half the week gone, so on pace is 2h 30m so far.
		now = datetime(2026, 9, 24, 12, tzinfo=EASTERN)
		monday = datetime(2026, 9, 22, 10, tzinfo=EASTERN)
		self._builder("done", (300, monday))
		self._builder("on-pace", (200, monday))
		self._builder("behind", (60, monday))
		saved = self._builder("saved", (100, monday))
		SaverCredit.objects.bulk_create([SaverCredit(user=saved, week_index=1) for _ in range(1)])
		# Prep time only: a participant, but nothing on this week.
		self._builder("prepper", (500, datetime(2026, 9, 15, 10, tzinfo=EASTERN)))
		# Signed up and never logged anything: not a participant at all.
		make_user("lurker", slack_id="U-lurker")

		stats = build_streak_stats(now)

		self.assertEqual(stats["live_week"], 1)
		self.assertEqual(stats["elapsed_pct"], 50)
		self.assertEqual(stats["participants"], 5)
		self.assertEqual(stats["still_in"], 5)
		self.assertEqual(stats["done"], 1)
		self.assertEqual(stats["short"], 4)
		# on-pace (200m); saved is 100m + 1h saver = 160m, also ahead of 150m.
		self.assertEqual(stats["on_pace"], 2)
		self.assertEqual(stats["behind_pace"], 2)
		self.assertEqual(stats["nothing_yet"], 1)
		self.assertEqual(stats["saver_hours_this_week"], 1)
		self.assertEqual(
			[row["value"] for row in stats["this_week"]],
			[1, 0, 1, 1, 1, 0, 1],
		)

	def test_closed_weeks_count_who_is_out_and_who_was_rescued(self):
		# Wednesday of week 3: weeks 1 and 2, judged as a pair, have closed.
		now = datetime(2026, 10, 7, 12, tzinfo=EASTERN)
		week_1 = datetime(2026, 9, 23, 10, tzinfo=EASTERN)
		week_2 = datetime(2026, 9, 30, 10, tzinfo=EASTERN)
		self._builder("survivor", (300, week_1), (300, week_2))
		self._builder("dropped", (60, week_1))
		rescued = self._builder("rescued", (120, week_1), (300, week_2))
		SaverCredit.objects.bulk_create([SaverCredit(user=rescued, week_index=1) for _ in range(3)])

		stats = build_streak_stats(now)

		self.assertEqual(stats["live_week"], 3)
		self.assertEqual(stats["participants"], 3)
		self.assertEqual(stats["out"], 1)
		self.assertEqual(stats["still_in"], 2)
		self.assertEqual(stats["weeks_rescued"], 1)
		self.assertEqual(stats["survived_by_week"][0]["value"], 2)
		self.assertEqual(stats["survived_by_week"][0]["sub"], "1 missed")
		# Whoever is out isn't counted against this week.
		self.assertEqual(stats["short"], 2)

	def test_projects_and_ships_are_averaged_over_those_still_in(self):
		# Wednesday of week 3: weeks 1 and 2 have closed.
		now = datetime(2026, 10, 7, 12, tzinfo=EASTERN)
		week_1 = datetime(2026, 9, 23, 10, tzinfo=EASTERN)
		week_2 = datetime(2026, 9, 30, 10, tzinfo=EASTERN)
		survivor = self._builder("survivor", (300, week_1), (300, week_2))
		make_ship(survivor.projects.get())
		make_ship(make_project(survivor))
		make_project(survivor, deleted=True)
		self._builder("steady", (300, week_1), (300, week_2))
		# Out of the program: their projects and ships don't count.
		dropped = self._builder("dropped", (60, week_1))
		make_ship(dropped.projects.get())

		stats = build_streak_stats(now)

		self.assertEqual(stats["still_in"], 2)
		# survivor's two live projects plus steady's one; the deleted one is left out.
		self.assertEqual(stats["still_in_projects"], 3)
		self.assertEqual(stats["still_in_shipped"], 2)
		self.assertEqual(stats["avg_projects_still_in"], 1.5)
		self.assertEqual(stats["avg_shipped_still_in"], 1.0)

	def test_completed_by_week_counts_logged_hours_and_averages_them(self):
		# Wednesday of week 2: week 1 has closed, week 2 is live.
		now = datetime(2026, 10, 1, 12, tzinfo=EASTERN)
		week_1 = datetime(2026, 9, 23, 10, tzinfo=EASTERN)
		week_2 = datetime(2026, 9, 30, 10, tzinfo=EASTERN)
		self._builder("steady", (300, week_1), (360, week_2))
		self._builder("keen", (420, week_1))
		self._builder("short", (200, week_1))
		# Five hours credited, but three of them bought: not completed.
		saved = self._builder("saved", (120, week_1))
		SaverCredit.objects.bulk_create([SaverCredit(user=saved, week_index=1) for _ in range(3)])

		stats = build_streak_stats(now)

		rows = stats["completed_by_week"]
		self.assertEqual([row["label"] for row in rows], ["Week 1", "Week 2"])
		self.assertEqual([row["value"] for row in rows], [2, 1])
		# (300 + 420) / 2 = 360m.
		self.assertEqual(rows[0]["sub"], "avg 6h 0m")
		self.assertEqual(rows[1]["sub"], "avg 6h 0m so far")
		self.assertEqual(stats["completed_this_week"], 1)
		self.assertEqual(stats["avg_completed_display"], "6h 0m")

	def test_the_grace_pair_counts_ten_between_the_weeks_until_it_closes(self):
		# Wednesday of week 2.
		now = datetime(2026, 9, 30, 12, tzinfo=EASTERN)
		week_1 = datetime(2026, 9, 23, 10, tzinfo=EASTERN)
		week_2 = datetime(2026, 9, 29, 10, tzinfo=EASTERN)
		self._builder("split", (420, week_1), (180, week_2))
		self._builder("front-loaded", (600, week_1))
		# Five this week counts as done, but week 1 is still short.
		self._builder("late", (300, week_2))
		self._builder("short", (240, week_1), (300, week_2))

		stats = build_streak_stats(now)

		self.assertEqual(stats["done"], 4)
		self.assertTrue(stats["grace_live"])
		self.assertEqual(stats["grace_label"], "1 & 2")
		self.assertEqual(stats["grace_hours"], 10)
		self.assertEqual(stats["grace_secured"], 2)
		self.assertEqual(stats["grace_secured_rate"], 50.0)

		# Week 3: the pair has closed and the card goes.
		stats = build_streak_stats(datetime(2026, 10, 7, 12, tzinfo=EASTERN))
		self.assertNotIn("grace_live", stats)

	def test_weeks_7_and_8_get_the_card_too(self):
		# Wednesdays of weeks 1-6, each with its five.
		settled = [
			(300, datetime(2026, 9, 23, 10, tzinfo=EASTERN) + timedelta(weeks=i))
			for i in range(6)
		]
		week_7 = datetime(2026, 11, 4, 10, tzinfo=EASTERN)
		week_8 = datetime(2026, 11, 11, 10, tzinfo=EASTERN)
		self._builder("split", *settled, (420, week_7), (180, week_8))
		self._builder("late", *settled, (300, week_8))

		# Week 6: no pair is live.
		stats = build_streak_stats(datetime(2026, 10, 28, 12, tzinfo=EASTERN))
		self.assertNotIn("grace_live", stats)

		# Wednesday of week 8.
		stats = build_streak_stats(datetime(2026, 11, 11, 12, tzinfo=EASTERN))
		self.assertTrue(stats["grace_live"])
		self.assertEqual(stats["grace_label"], "7 & 8")
		self.assertEqual(stats["grace_hours"], 10)
		self.assertEqual(stats["grace_secured"], 1)
		self.assertEqual(stats["grace_secured_rate"], 50.0)

	def test_the_bulk_standings_agree_with_one_at_a_time(self):
		now = datetime(2026, 9, 30, 12, tzinfo=EASTERN)
		users = [
			self._builder("a", (300, datetime(2026, 9, 23, 10, tzinfo=EASTERN))),
			self._builder("b", (60, datetime(2026, 9, 23, 10, tzinfo=EASTERN)), (90, now)),
		]
		SaverCredit.objects.create(user=users[1], week_index=1)

		bulk = challenge.standings(now)

		for user in users:
			self.assertEqual(bulk[user.id], challenge.standing(user, now))

	def test_before_the_weeks_open_there_is_no_live_week(self):
		stats = build_streak_stats(datetime(2026, 9, 18, 12, tzinfo=EASTERN))

		self.assertFalse(stats["started"])
		self.assertIsNone(stats["live_week"])
		self.assertNotIn("done", stats)


class ReviewQuotaTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		self.ship = make_ship(make_project(make_user("builder", slack_id="U0BUILD")), journal_minutes=())

	def _behind(self):
		return {row["label"]: row["value"] for row in build_metrics(timezone.now())["reviews"]["behind_on_quota"]}

	def _t1s(self, reviewer, n):
		for _ in range(n):
			T1.objects.create(ship=self.ship, reviewer=reviewer, feedback="", internal_notes="", approved=True)

	def _t2s(self, reviewer, n):
		for _ in range(n):
			T2.objects.create(ship=self.ship, reviewer=reviewer, feedback="", justification="")

	def _lapses(self, reviewer, minutes):
		project = make_project(reviewer)
		approve_timelapse(make_journal(project, time_spent=minutes), reviewer=reviewer)

	def test_each_reviewer_only_owes_their_highest_desk(self):
		t2 = grant_perms(make_user("t2", slack_id="U0T2"), "t2_review", "t1_review", "timelapse_review")
		t1 = grant_perms(make_user("t1", slack_id="U0T1"), "t1_review", "timelapse_review")
		lapse = grant_perms(make_user("lapse", slack_id="U0LAPSE"), "timelapse_review")
		# T1 reviews don't count towards a T2 reviewer's minimum.
		self._t1s(t2, 10)
		self._t2s(t2, 4)
		self._t1s(t1, 3)
		self._lapses(lapse, 150)

		self.assertEqual(self._behind(), {
			"t2 · T2": "4 / 10",
			"t1 · T1": "3 / 10",
			"lapse · Timelapse": "2h 30m / 10h",
		})

	def test_hitting_the_minimum_drops_you_off_the_list(self):
		t1 = grant_perms(make_user("t1", slack_id="U0T1"), "t1_review")
		lapse = grant_perms(make_user("lapse", slack_id="U0LAPSE"), "timelapse_review")
		self._t1s(t1, 10)
		self._lapses(lapse, 300)
		self._lapses(lapse, 300)

		self.assertEqual(self._behind(), {})

	def test_ballers_and_organizers_owe_nothing(self):
		grant_perms(make_user("baller", slack_id="U0BALL"), "baller", "t2_review")
		grant_perms(make_user("organizer", slack_id="U0ORG"), "organizer", "t1_review")
		grant_perms(make_user("fraud", slack_id="U0FRAUD"), "t3_review")

		self.assertEqual(self._behind(), {})

	def test_last_weeks_reviews_do_not_count(self):
		t2 = grant_perms(make_user("t2", slack_id="U0T2"), "t2_review")
		self._t2s(t2, 10)
		week_start, _ = weeks.current_week_bounds()
		T2.objects.update(reviewed_at=week_start - timedelta(minutes=1))

		self.assertEqual(self._behind(), {"t2 · T2": "0 / 10"})

	def test_a_group_grant_counts_and_the_page_lists_them(self):
		group = Group.objects.create(name="t1s")
		group.permissions.add(Permission.objects.get(content_type__app_label="atlantis_site", codename="t1_review"))
		make_user("grouped", slack_id="U0GRP").groups.add(group)
		organizer = grant_perms(make_user("organizer", slack_id="U0ORG"), "organizer")
		self.client.force_login(organizer)

		with patch.dict(os.environ, DEFAULT_PFP_ENV):
			response = self.client.get(reverse("metrics"))
		self.assertContains(response, "grouped · T1")


@override_settings(CHALLENGE_TIMEZONE="America/New_York")
class ReviewTrendTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		self.builder = make_user("builder", slack_id="U0BUILD")

	def _ship(self, created):
		ship = make_ship(make_project(self.builder), journal_minutes=(60,))
		Ship.objects.filter(pk=ship.pk).update(created_at=created)
		return ship

	def _t1(self, ship, at, reviewer, **decision):
		review = T1.objects.create(ship=ship, reviewer=reviewer, feedback="", internal_notes="", **decision)
		T1.objects.filter(pk=review.pk).update(reviewed_at=at)

	def _t2(self, ship, at, reviewer, **decision):
		review = T2.objects.create(ship=ship, reviewer=reviewer, feedback="", justification="", **decision)
		T2.objects.filter(pk=review.pk).update(reviewed_at=at)

	def _queue(self, now):
		ships = build_metrics(now)["ships"]
		# The days so far: forecast days past today carry no queue size.
		sizes = {
			d["label"].split()[0]: [v for v in d["data"] if v is not None]
			for d in ships["queue_history"]["datasets"] if not d.get("dashed")
		}
		return sizes, ships

	def test_queue_history_is_rebuilt_tier_by_tier_from_the_reviews(self):
		reviewer = make_user("rev", slack_id="U0REV")
		# T1 on Dec 1, T2 then back to T1 then T2 again on Dec 2, T3 on Dec 3,
		# out on Dec 4 when T3 approves it.
		passed = self._ship(datetime(2026, 12, 1, 10, tzinfo=EASTERN))
		self._t1(passed, datetime(2026, 12, 2, 10, tzinfo=EASTERN), reviewer, approved=True)
		self._t2(passed, datetime(2026, 12, 2, 12, tzinfo=EASTERN), reviewer, decision=T2.Decision.RETURN_T1)
		self._t1(passed, datetime(2026, 12, 2, 14, tzinfo=EASTERN), reviewer, approved=True)
		self._t2(passed, datetime(2026, 12, 3, 10, tzinfo=EASTERN), reviewer)
		T3.objects.create(ship=passed, reviewer=reviewer, payout_time=60, airtable_time=60)
		T3.objects.filter(ship=passed).update(reviewed_at=datetime(2026, 12, 4, 10, tzinfo=EASTERN))
		Ship.objects.filter(pk=passed.pk).update(status=Ship.ShipStatus.FINALIZED)
		# Sent back for changes on Dec 3, resubmitted to T1 with a lapse logged Dec 6.
		returned = self._ship(datetime(2026, 12, 2, 10, tzinfo=EASTERN))
		self._t1(returned, datetime(2026, 12, 3, 10, tzinfo=EASTERN), reviewer, approved=False, changes_requested=True)
		Journal.objects.filter(pk=make_journal(returned.project, ship=returned).pk).update(
			created_at=datetime(2026, 12, 6, 9, tzinfo=EASTERN)
		)
		# In and out of the queue inside one day: never there at midnight.
		rejected = self._ship(datetime(2026, 12, 3, 9, tzinfo=EASTERN))
		self._t1(rejected, datetime(2026, 12, 3, 15, tzinfo=EASTERN), reviewer, approved=False)
		Ship.objects.filter(pk=rejected.pk).update(status=Ship.ShipStatus.REJECTED)

		sizes, ships = self._queue(datetime(2026, 12, 8, 12, tzinfo=EASTERN))

		# Dec 1 through Dec 8.
		self.assertEqual(sizes, {
			"T1": [1, 1, 0, 0, 0, 1, 1, 1],
			"T2": [0, 1, 0, 0, 0, 0, 0, 0],
			"T3": [0, 0, 1, 0, 0, 0, 0, 0],
		})
		self.assertEqual({tier: values[-1] for tier, values in sizes.items()}, {
			"T1": ships["backlog"]["t1"], "T2": ships["backlog"]["t2"], "T3": ships["backlog"]["t3"],
		})

	def _t3(self, ship, at, reviewer):
		review = T3.objects.create(ship=ship, reviewer=reviewer, payout_time=60, airtable_time=60)
		T3.objects.filter(pk=review.pk).update(reviewed_at=at)

	def _forecasts(self, stats):
		return {f["label"].split()[0]: f["headline"] for f in stats["queue_forecasts"]}

	def test_each_queue_clears_at_reviews_a_day_times_its_approval_rate(self):
		reviewer = make_user("rev", slack_id="U0REV")
		for _ in range(3):
			self._ship(datetime(2026, 11, 1, 9, tzinfo=EASTERN))
		# Fourteen T1 reviews in the last fortnight (Dec 1 noon to Dec 15
		# noon): one a day, half of them approvals.
		for day in range(2, 16):
			ship = self._ship(datetime(2026, 11, 1, 9, tzinfo=EASTERN))
			if day == 15:
				self._t1(ship, datetime(2026, 12, day, 10, tzinfo=EASTERN), reviewer, approved=False, changes_requested=True)
				status = Ship.ShipStatus.CHANGES_REQUESTED
			else:
				self._t1(ship, datetime(2026, 12, day, 10, tzinfo=EASTERN), reviewer, approved=day % 2 == 0)
				status = Ship.ShipStatus.FINALIZED if day % 2 == 0 else Ship.ShipStatus.REJECTED
			Ship.objects.filter(pk=ship.pk).update(status=status)

		_, stats = self._queue(datetime(2026, 12, 15, 12, tzinfo=EASTERN))

		# Three waiting (the one sent back for changes isn't counted), cleared
		# at half a day: 1 left after four days, 0.5 after five. Nobody
		# reviews T2, so what T1 passes piles up there.
		self.assertEqual(self._forecasts(stats), {"T1": "Dec 20, 2026", "T2": "not emptying", "T3": "empty"})
		self.assertEqual(
			stats["queue_forecasts"][0]["detail"],
			"3 waiting, 1.0 reviewed/day x 50% approved = 0.5 passed/day",
		)

	def test_a_t1_backlog_holds_back_the_queues_below_it(self):
		reviewer = make_user("rev", slack_id="U0REV")
		backlog = [self._ship(datetime(2026, 11, 1, 9, tzinfo=EASTERN)) for _ in range(4)]
		passed = [self._ship(datetime(2026, 11, 1, 9, tzinfo=EASTERN)) for _ in range(14)]
		# T1 passes one a day on to T2; T2 and T3 each get through half a day.
		for day, ship in enumerate(passed, start=1):
			self._t1(ship, datetime(2026, 12, day, 13, tzinfo=EASTERN), reviewer, approved=True)
			if day <= 7:
				self._t2(ship, datetime(2026, 12, day, 14, tzinfo=EASTERN), reviewer)
				self._t3(ship, datetime(2026, 12, day, 15, tzinfo=EASTERN), reviewer)
				status = Ship.ShipStatus.FINALIZED
			else:
				status = Ship.ShipStatus.T2_QUEUE
			Ship.objects.filter(pk=ship.pk).update(status=status)

		sizes, stats = self._queue(datetime(2026, 12, 15, 12, tzinfo=EASTERN))

		self.assertEqual([values[-1] for values in sizes.values()], [len(backlog), 7, 0])
		# T1's four are gone in four days. Meanwhile T2 takes in one a day and
		# clears half, so it climbs to 9 before falling half a day: under one
		# on day 21, not day 13 as its own pace alone would say.
		self.assertEqual(self._forecasts(stats), {"T1": "Dec 19, 2026", "T2": "Jan 5, 2027", "T3": "empty"})
		t2 = next(d for d in stats["queue_history"]["datasets"] if d["label"] == "T2 forecast")
		self.assertEqual([v for v in t2["data"] if v is not None][:6], [7, 7.5, 8, 8.5, 9, 8.5])

	def test_a_queue_nobody_reviews_is_not_emptying(self):
		for day in (1, 2, 3):
			self._ship(datetime(2026, 12, day, 9, tzinfo=EASTERN))

		_, stats = self._queue(datetime(2026, 12, 3, 12, tzinfo=EASTERN))

		self.assertEqual(stats["queue_forecasts"][0]["headline"], "not emptying")
		# The program is over: no new ships come in, so the line stays flat.
		t1 = [v for v in stats["queue_history"]["datasets"][1]["data"] if v is not None]
		self.assertEqual(set(t1), {3})

	def test_reviews_are_charted_desk_by_desk_for_everyone_who_may_review_there(self):
		big = grant_perms(make_user("big", slack_id="U0BIG"), "baller", "t1_review", "t2_review")
		small = grant_perms(make_user("small", slack_id="U0SMALL"), "baller")
		other = grant_perms(make_user("other", slack_id="U0OTHER"), "t1_review")
		# No review permission any more: not charted.
		gone = make_user("gone", slack_id="U0GONE")
		ship = self._ship(datetime(2026, 12, 8, 9, tzinfo=EASTERN))
		self._t1(ship, datetime(2026, 12, 9, 10, tzinfo=EASTERN), big, approved=True)
		# Late evening Eastern is already the next day in UTC.
		self._t1(ship, datetime(2026, 12, 9, 23, 30, tzinfo=EASTERN), big, approved=True)
		self._t1(ship, datetime(2026, 12, 10, 10, tzinfo=EASTERN), other, approved=True)
		self._t1(ship, datetime(2026, 12, 10, 11, tzinfo=EASTERN), gone, approved=True)
		self._t2(ship, datetime(2026, 12, 10, 11, tzinfo=EASTERN), small)

		charts = build_metrics(datetime(2026, 12, 10, 18, tzinfo=EASTERN))["reviews"]["desk_reviews"]

		self.assertEqual(charts["t1"]["labels"], ["Dec 9", "Dec 10"])
		self.assertEqual(
			{desk: {d["label"]: (d["data"], d["baller"]) for d in chart["datasets"]} for desk, chart in charts.items()},
			{
				"t1": {"big (2)": ([2, 0], True), "other (1)": ([0, 1], False)},
				"t2": {"small (1)": ([0, 1], True)},
			},
		)
		# big's 2 of 4 T1 reviews; small's 1 of 1 T2.
		self.assertEqual(
			build_metrics(datetime(2026, 12, 10, 18, tzinfo=EASTERN))["reviews"]["baller_share"],
			{"days": 14, "t1": 50.0, "t1_week": 50.0, "t2": 100.0, "t2_week": 100.0},
		)
		# A week later big's first review has left the 7-day window but not the 14-day one.
		self.assertEqual(
			build_metrics(datetime(2026, 12, 16, 18, tzinfo=EASTERN))["reviews"]["baller_share"],
			{"days": 14, "t1": 50.0, "t1_week": 33.3, "t2": 100.0, "t2_week": 100.0},
		)
		# One colour per reviewer across the desks.
		self.assertNotEqual(charts["t1"]["datasets"][1]["color"], charts["t2"]["datasets"][0]["color"])

	def test_the_scatter_fits_a_line_and_places_each_reviewer_from_it(self):
		row = lambda label, own, rate, decided=4, reviews=5, approved=20: {
			"label": label, "own_rate": own, "rate": rate, "decided": decided, "reviews": reviews,
			"approved": approved,
		}
		rows = [row("a", 20, 40), row("b", 40, 50), row("c", 60, 80), row("d", 80, 70), row("e", 90, None, 0)]
		scatter = _rate_scatter(rows)
		self.assertEqual({p["color"] for p in scatter["points"]}, {None})
		# Equal weights, worked by hand: slope 1200/2000, through the means (50, 60); residuals
		# -2, -4, 14, -8 over a spread of sqrt(280 / 2).
		self.assertEqual(scatter["fit"], {"slope": 0.6, "intercept": 30.0, "r": 0.85})
		self.assertEqual(
			[(p["label"], p["sigma"]) for p in scatter["points"]],
			[("a", -0.17), ("b", -0.34), ("c", 1.18), ("d", -0.68)],
		)
		# The leaderboard: above the line first, bars against the furthest one.
		self.assertEqual(
			[(p["label"], p["bar"]) for p in scatter["ranked"]],
			[("c", 50.0), ("a", 7.2), ("b", 14.4), ("d", 28.8)],
		)
		# Everyone stays on the board. Of four, a's 3 passed approvals has
		# none below it and b's 5 has one (25%): both under the bottom 30%
		# (1.2 reviewers) and under 12, so both are badged. c's 8 has two below
		# it (50%), past the bottom 30%; d's 14 isn't under 12.
		few = [dict(r) for r in rows]
		for r, approved in zip(few, (3, 5, 8, 14)):
			r["approved"] = approved
		scatter = _rate_scatter(few)
		self.assertEqual(scatter["fit"], {"slope": 0.6, "intercept": 30.0, "r": 0.85})
		self.assertEqual(
			[(p["label"], p["bar"], p["few"]) for p in scatter["ranked"]],
			[("c", 50.0, False), ("a", 7.2, True), ("b", 14.4, True), ("d", 28.8, False)],
		)
		# Under 12 alone isn't enough: a with 12 is past it, and c's 8 now has
		# only b below it, so c moves into the bottom 30%.
		few[0]["approved"] = 12
		self.assertEqual({p["label"]: p["few"] for p in _rate_scatter(few)["ranked"]}, {"a": False, "b": True, "c": True, "d": False})
		# Tied at 3, a and b straddle the boundary (two of four at or below 3,
		# none below it): the whole tie is badged; c's 8 has both below it.
		few[0]["approved"] = few[1]["approved"] = 3
		self.assertEqual({p["label"]: p["few"] for p in _rate_scatter(few)["ranked"]}, {"a": True, "b": True, "c": False, "d": False})
		# Hiding the few leaves c and d, with bars against the furthest of
		# those two (from the sigmas shown), and the fit as it was.
		scatter = _rate_scatter(few, hide_few=True)
		self.assertEqual(scatter["fit"], {"slope": 0.6, "intercept": 30.0, "r": 0.85})
		self.assertEqual(scatter["hidden_few"], 2)
		self.assertEqual([(p["label"], p["bar"]) for p in scatter["ranked"]], [("c", 50.0), ("d", 28.8)])
		# They're off the plot too, though the fit above still counts them.
		self.assertEqual([p["label"] for p in scatter["points"]], ["c", "d"])
		# a weighs twice what the others do, worked by hand: means (44, 56),
		# slope 1680/2720, r 1680/sqrt(2720 * 1320); residuals -1.18, -3.53,
		# 14.12, -8.24 over sqrt(282.35 / 5 * 4 / 2).
		rows[0]["reviews"] = 10
		scatter = _rate_scatter(rows, review_weight=1)
		self.assertEqual(scatter["fit"], {"slope": 0.6176, "intercept": 28.8235, "r": 0.89})
		self.assertEqual(
			[(p["label"], p["sigma"]) for p in scatter["points"]],
			[("a", -0.11), ("b", -0.33), ("c", 1.33), ("d", -0.77)],
		)
		# Halfway, a weighs 1 + 9/2 against 1 + 4/2 for the rest: worked from
		# the weighted normal equations, slope 117/190.
		scatter = _rate_scatter(rows, review_weight=0.5)
		self.assertEqual(scatter["fit"], {"slope": 0.6158, "intercept": 28.9474, "r": 0.88})
		self.assertEqual(
			[(p["label"], p["sigma"]) for p in scatter["points"]],
			[("a", -0.12), ("b", -0.33), ("c", 1.31), ("d", -0.76)],
		)
		# At 0 the review counts drop out: the equal-weights fit above.
		self.assertEqual(_rate_scatter(rows, review_weight=0)["fit"], {"slope": 0.6, "intercept": 30.0, "r": 0.85})
		# Two points always sit on a line, so there is nothing to fit.
		scatter = _rate_scatter(rows[:2])
		self.assertIsNone(scatter["fit"])
		self.assertEqual([p["sigma"] for p in scatter["points"]], [None, None])
		self.assertEqual(scatter["ranked"], [])

	def test_each_approval_is_judged_by_the_next_desks_first_decision_on_it(self):
		t1_a, t1_b, t1_c = (make_user(name, slack_id=f"U0{name.upper()}") for name in ("ta", "tb", "tc"))
		t2_a, t2_b = (make_user(name, slack_id=f"U0{name.upper()}") for name in ("sa", "sb"))
		day = lambda d, h: datetime(2026, 11, d, h, tzinfo=EASTERN)

		# Returned to T1, so ta's approval fails; tb passes it again and T2
		# approves. T3 sends sa's approval back to T2, and sb's one sticks.
		ship = self._ship(day(1, 9))
		self._t1(ship, day(1, 10), t1_a, approved=True)
		self._t2(ship, day(1, 11), t2_a, decision=T2.Decision.RETURN_T1)
		self._t1(ship, day(1, 12), t1_b, approved=True)
		self._t2(ship, day(1, 13), t2_a)
		review = T3.objects.create(ship=ship, reviewer=t2_b, payout_time=60, airtable_time=60, decision=T3.Decision.RETURN_T2)
		T3.objects.filter(pk=review.pk).update(reviewed_at=day(1, 14))
		self._t2(ship, day(1, 15), t2_b)
		self._t3(ship, day(1, 16), t2_b)
		# Changes requested at T2 is not an approval.
		ship = self._ship(day(2, 9))
		self._t1(ship, day(2, 10), t1_a, approved=True)
		self._t2(ship, day(2, 11), t2_a, decision=T2.Decision.CHANGES)
		# Approved at T2, still waiting on T3.
		ship = self._ship(day(3, 9))
		self._t1(ship, day(3, 10), t1_a, approved=True)
		self._t2(ship, day(3, 11), t2_a)
		# Still waiting on T2.
		ship = self._ship(day(4, 9))
		self._t1(ship, day(4, 10), t1_a, approved=True)
		# Approved at T1 twice before T2 decided: T2 judged the later one only.
		ship = self._ship(day(5, 9))
		self._t1(ship, day(5, 10), t1_b, approved=True)
		self._t1(ship, day(5, 11), t1_a, approved=True)
		self._t2(ship, day(5, 12), t2_a)
		# Rejections aren't approvals to judge.
		ship = self._ship(day(6, 9))
		self._t1(ship, day(6, 10), t1_b, approved=False)
		# Nothing decided yet: listed, but with no rate.
		self._t1(self._ship(day(7, 9)), day(7, 10), t1_c, approved=True)

		# tc has turned the return DM off.
		Profile.objects.filter(user=t1_c).update(return_dms=False)
		# Only tb may still review, so only tb is on the reviews-per-day charts.
		grant_perms(t1_b, "t1_review")

		reviews = build_metrics(day(8, 12))["reviews"]
		charts = reviews["next_tier_approval"]
		# tb keeps the colour those charts gave them; everyone else takes the
		# markers after it.
		(desk_band,) = reviews["desk_reviews"]["t1"]["datasets"]
		markers = {p["label"]: p["color"] for key in ("t1_scatter", "t2_scatter") for p in charts[key]["points"]}
		self.assertEqual(markers["tb"], desk_band["color"])
		self.assertNotIn(desk_band["color"], [color for label, color in markers.items() if label != "tb"])

		summary = {
			desk: [(row["label"], row["rate"], row["sub"], row["own_rate"], row["own_sub"]) for row in rows]
			for desk, rows in charts.items()
			if not desk.endswith("_scatter")
		}
		# The own rate counts every review at the desk, superseded approvals
		# and rejections included; returns and changes aren't approvals.
		self.assertEqual(summary, {
			"t1": [
				("ta", 50.0, "2 of 4 · 1 waiting", 100.0, "5 of 5 reviews"),
				("tb", 100.0, "1 of 1", 66.7, "2 of 3 reviews"),
				("tc", None, "0 of 0 · 1 waiting", 100.0, "1 of 1 reviews"),
			],
			"t2": [
				("sb", 100.0, "1 of 1", 100.0, "1 of 1 reviews"),
				("sa", 0.0, "0 of 1 · 2 waiting", 60.0, "3 of 5 reviews"),
			],
			"t1_dms": [
				("DMs on", 60.0, "2 reviewers · 3 of 5 · 1 waiting", 87.5, "7 of 8 reviews"),
				("DMs off", None, "1 reviewer · 0 of 0 · 1 waiting", 100.0, "1 of 1 reviews"),
			],
		})

		# Only ta and tb have a decided T1 approval: two points, so no line.
		self.assertEqual(
			[(p["label"], p["x"], p["y"]) for p in charts["t1_scatter"]["points"]],
			[("ta", 100.0, 50.0), ("tb", 66.7, 100.0)],
		)
		self.assertIsNone(charts["t1_scatter"]["fit"])
		# Every plotted reviewer has a colour of their own across both plots.
		colours = [p["color"] for key in ("t1_scatter", "t2_scatter") for p in charts[key]["points"]]
		self.assertEqual(len(colours), 4)
		self.assertEqual(len(set(colours)), 4)

		viewer = grant_perms(make_user("watcher", slack_id="U0WATCH"), "metrics")
		self.client.force_login(viewer)
		self.assertContains(self.client.get(reverse("metrics")), '"label": "ta", "sub": "2 of 4 \\u00b7 1 waiting", "rate": 50.0')

		# From Nov 3 (Eastern): earlier approvals drop out, but the decisions
		# that judge the later ones still count whenever they came.
		response = self.client.get(reverse("metrics"), {"approvals_since": "2026-11-03"})
		rows = response.context["reviews"]["next_tier_approval"]
		self.assertEqual(
			{desk: [(row["label"], row["sub"]) for row in desk_rows] for desk, desk_rows in rows.items() if not desk.endswith("_scatter")},
			{
				# tb's only reviews in range are an approval nothing judged and
				# a rejection: no next-stage rate, but an own rate.
				"t1": [("ta", "2 of 2 · 1 waiting"), ("tb", "0 of 0"), ("tc", "0 of 0 · 1 waiting")],
				"t2": [("sa", "0 of 0 · 2 waiting")],
				"t1_dms": [("DMs on", "2 reviewers · 2 of 2 · 1 waiting"), ("DMs off", "1 reviewer · 0 of 0 · 1 waiting")],
			},
		)
		self.assertContains(response, 'name="approvals_since" id="approvals-since" value="2026-11-03"')
		# The fit-weight slider: kept between 0 and 1, and the default when it
		# isn't a number.
		for given, used in (("0.25", 0.25), ("7", 1.0), ("-1", 0.0), ("lots", 0.5)):
			response = self.client.get(reverse("metrics"), {"review_weight": given})
			self.assertEqual(response.context["review_weight"], used)
		self.assertContains(response, 'id="review-weight" form="approval-rate" min="0" max="1" step="0.05" value="0.5"')
		# The hide-few checkbox: off by default, on only for hide_few=1.
		self.assertFalse(response.context["hide_few"])
		self.assertNotContains(response, 'value="1" checked')
		response = self.client.get(reverse("metrics"), {"hide_few": "1"})
		self.assertTrue(response.context["hide_few"])
		self.assertContains(response, 'name="hide_few" id="hide-few" form="approval-rate" value="1" checked')
