from unittest.mock import patch

from django.core.cache import cache
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from .. import lookout
from ..models import AuditLog, BoostCodeword, QueueBoost
from .base import BaseTestCase, grant_perms, make_journal, make_lookout, make_project, make_timelapse, make_user


class IndexAndDashboardTests(BaseTestCase):
	def test_index_public(self):
		self.assertEqual(self.client.get(reverse("index")).status_code, 200)

	def test_dashboard_requires_login(self):
		response = self.client.get(reverse("dashboard"))
		self.assertEqual(response.status_code, 302)

	def test_dashboard_renders_for_logged_in_user(self):
		user = make_user()
		self.client.force_login(user)
		response = self.client.get(reverse("dashboard"))
		self.assertEqual(response.status_code, 200)
		self.assertEqual(response.context["profile"], user.hackclub_profile)


CODEWORD = "test-word"


class RedeemCodewordTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		BoostCodeword.objects.create(word=CODEWORD)
		self.user = make_user()
		self.client.force_login(self.user)

	def redeem(self, codeword):
		cache.clear()  # The rate limit's.
		return self.client.post(reverse("redeem_codeword"), {"codeword": codeword}).json()["html"]

	def test_requires_login(self):
		self.client.logout()
		self.client.post(reverse("redeem_codeword"), {"codeword": CODEWORD})
		self.assertFalse(QueueBoost.objects.exists())

	def test_a_wrong_word_boosts_nothing_and_can_be_retried(self):
		for wrong in ("", CODEWORD[:-1], CODEWORD + "s"):
			self.assertIn("wrong word", self.redeem(wrong))
		self.assertFalse(QueueBoost.objects.exists())
		self.assertIn("boosted up 3 places", self.redeem(f" {CODEWORD.title()} "))
		self.assertEqual(QueueBoost.objects.get().user, self.user)

	def test_works_once_per_user(self):
		self.redeem(CODEWORD)
		# Again, from a page that was still open.
		self.redeem(CODEWORD)
		self.assertEqual(QueueBoost.objects.count(), 1)
		self.client.force_login(make_user("another"))
		self.assertIn("boosted up 3 places", self.redeem(CODEWORD))

	def test_nothing_is_right_until_a_word_is_set(self):
		BoostCodeword.objects.update(word="")
		self.assertIn("wrong word", self.redeem(""))
		BoostCodeword.objects.all().delete()
		self.assertIn("wrong word", self.redeem(""))
		self.assertIn("wrong word", self.redeem(CODEWORD))
		self.assertFalse(QueueBoost.objects.exists())

	def test_organizers_change_it_without_anyone_going_twice(self):
		self.redeem(CODEWORD)
		self.client.force_login(grant_perms(make_user("org"), "organizer"))
		self.assertContains(self.client.get(reverse("boost_codeword")), CODEWORD)
		self.client.post(reverse("boost_codeword"), {"word": " New-Word "})
		self.assertEqual(BoostCodeword.objects.get().word, "New-Word")
		self.assertTrue(AuditLog.objects.filter(action="boost_codeword_edit").exists())

		self.client.force_login(self.user)
		self.redeem("new-word")
		self.assertEqual(QueueBoost.objects.count(), 1)
		self.client.force_login(make_user("another"))
		self.assertIn("wrong word", self.redeem(CODEWORD))
		self.assertIn("boosted up 3 places", self.redeem("new-word"))

	def test_undoing_one_boost_lets_that_user_go_again(self):
		self.redeem(CODEWORD)
		other = make_user("another")
		self.client.force_login(other)
		self.redeem(CODEWORD)

		self.client.force_login(grant_perms(make_user("org"), "organizer"))
		page = self.client.get(reverse("boost_codeword"))
		self.assertEqual([boost.user for boost in page.context["boosts"]], [other, self.user])
		self.client.post(reverse("undo_boost", args=[self.user.id]))
		self.assertEqual(QueueBoost.objects.get().user, other)
		self.assertTrue(AuditLog.objects.filter(action="boost_undo").exists())

		self.client.force_login(self.user)
		self.assertContains(self.client.get(reverse("dashboard")), 'id="hud-monocle"')
		self.assertIn("boosted up 3 places", self.redeem(CODEWORD))

	def test_a_boost_undone_for_good_cannot_be_redeemed_again(self):
		self.redeem(CODEWORD)
		organizer = grant_perms(make_user("org"), "organizer")
		self.client.force_login(organizer)
		self.client.post(reverse("remove_boost", args=[self.user.id]))
		self.assertContains(self.client.get(reverse("boost_codeword")), "removed for good")

		self.client.force_login(self.user)
		self.assertNotContains(self.client.get(reverse("dashboard")), "hud-monocle")
		self.assertIn("wrong word", self.redeem(CODEWORD))
		self.assertIsNotNone(QueueBoost.objects.get().removed_at)

		# Until an organizer lets them.
		self.client.force_login(organizer)
		self.client.post(reverse("undo_boost", args=[self.user.id]))
		self.client.force_login(self.user)
		self.assertIn("boosted up 3 places", self.redeem(CODEWORD))

	def test_only_organizers_see_or_change_it(self):
		self.redeem(CODEWORD)
		self.client.force_login(grant_perms(make_user("rev"), "t1_review", "reviewer_lead"))
		self.assertEqual(self.client.get(reverse("boost_codeword")).status_code, 302)
		self.client.post(reverse("boost_codeword"), {"word": "changed"})
		self.assertEqual(BoostCodeword.objects.get().word, CODEWORD)
		self.client.post(reverse("undo_boost", args=[self.user.id]))
		self.client.post(reverse("remove_boost", args=[self.user.id]))
		self.assertIsNone(QueueBoost.objects.get().removed_at)

	def test_the_monocle_goes_once_it_is_used(self):
		self.redeem("wrong")
		self.assertContains(self.client.get(reverse("dashboard")), 'id="hud-monocle"')
		self.redeem(CODEWORD)
		response = self.client.get(reverse("dashboard"))
		self.assertNotContains(response, "hud-monocle")
		self.assertNotContains(response, "codewordModal")

	def test_the_dashboard_does_not_give_it_away(self):
		self.assertNotContains(self.client.get(reverse("dashboard")), CODEWORD)


class UserProfileTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		self.owner = make_user("owner")
		self.visitor = make_user("visitor")
		self.public_project = make_project(self.owner, title="Public")
		self.locked_project = make_project(self.owner, title="Locked", locked=True)
		make_project(self.owner, title="Deleted", deleted=True)

	def _profile(self, user):
		return self.client.get(reverse("user_profile", args=[user.id]))

	def test_login_required(self):
		self.assertEqual(self._profile(self.owner).status_code, 302)

	def test_unknown_user_404(self):
		self.client.force_login(self.visitor)
		self.assertEqual(self.client.get(reverse("user_profile", args=[99999])).status_code, 404)

	def test_visitor_sees_only_unlocked_projects(self):
		self.client.force_login(self.visitor)
		response = self._profile(self.owner)
		self.assertEqual(list(response.context["projects"]), [self.public_project])
		self.assertFalse(response.context["is_self"])

	def test_owner_sees_own_locked_projects(self):
		self.client.force_login(self.owner)
		response = self._profile(self.owner)
		self.assertEqual(
			list(response.context["projects"]), [self.public_project, self.locked_project]
		)
		self.assertTrue(response.context["is_self"])

	def test_organizer_sees_locked_projects(self):
		organizer = grant_perms(make_user("organizer"), "organizer")
		self.client.force_login(organizer)
		response = self._profile(self.owner)
		self.assertEqual(
			list(response.context["projects"]), [self.public_project, self.locked_project]
		)

	def test_deleted_projects_never_shown(self):
		self.client.force_login(self.owner)
		titles = [p.title for p in self._profile(self.owner).context["projects"]]
		self.assertNotIn("Deleted", titles)

	def test_logout_button_only_on_own_profile(self):
		self.client.force_login(self.owner)
		self.assertContains(self._profile(self.owner), reverse("logout"))
		self.assertNotContains(self._profile(self.visitor), reverse("logout"))


	def test_more_journals_cost_no_more_queries(self):
		"""Each listed journal's tracked time comes back with the journals."""
		self.client.force_login(self.owner)
		make_journal(self.public_project, time_spent=30)
		self._profile(self.owner)  # warm the session and caches
		with CaptureQueriesContext(connection) as one:
			self._profile(self.owner)
		for minutes in (10, 20, 45):
			make_journal(self.public_project, time_spent=minutes)
		with CaptureQueriesContext(connection) as four:
			response = self._profile(self.owner)
		self.assertEqual(len(four), len(one))
		self.assertEqual(
			sorted(journal.tracked_minutes for journal in response.context["journals"]), [10, 20, 30, 45]
		)


class LookoutSyncErrorTests(BaseTestCase):
	"""sync_timelapse must not relay Lookout's own error text to the client.

	LookoutError messages embed the internal endpoint and up to 500 characters
	of the upstream response body, so they belong in the log, not the response.
	"""

	INTERNAL_DETAIL = (
		"Lookout GET https://lookout.internal/api/v1/internal/sessions/abc "
		"returned 500: {\"trace\": \"secret-internal-detail\"}"
	)

	def setUp(self):
		super().setUp()
		cache.clear()
		self.owner = make_user("recorder")
		self.project = make_project(self.owner)
		self.session = make_lookout(self.project)
		self.client.force_login(self.owner)

	def _sync(self):
		return self.client.post(reverse("sync_timelapse", args=[self.session.pk]))

	@patch("atlantis_site.views.client.timelapse.lookout.get_internal_session")
	def test_upstream_detail_is_not_returned(self, mock_get):
		mock_get.side_effect = lookout.LookoutError(self.INTERNAL_DETAIL)
		response = self._sync()
		self.assertEqual(response.status_code, 502)
		payload = response.json()
		self.assertFalse(payload["ok"])
		self.assertNotIn("secret-internal-detail", response.content.decode())
		self.assertNotIn("lookout.internal", response.content.decode())
		self.assertEqual(payload["error"], "Could not reach Lookout right now.")

	@patch("atlantis_site.views.client.timelapse.lookout.get_internal_session")
	def test_upstream_detail_is_logged(self, mock_get):
		mock_get.side_effect = lookout.LookoutError(self.INTERNAL_DETAIL)
		with self.assertLogs("atlantis_site.views.client.timelapse", level="WARNING") as logs:
			self._sync()
		self.assertIn("secret-internal-detail", "\n".join(logs.output))

	@patch("atlantis_site.views.client.timelapse.lookout.get_internal_session")
	def test_successful_sync_still_reports_state(self, mock_get):
		mock_get.return_value = {
			"session": {"status": "complete", "totalActiveSeconds": 120},
			"trackedSeconds": 3600,
			"screenshotCount": 4,
		}
		payload = self._sync().json()
		self.assertTrue(payload["ok"])
		self.assertEqual(payload["trackedSeconds"], 3600)

	def test_other_users_session_is_404(self):
		self.client.force_login(make_user("stranger"))
		self.assertEqual(self._sync().status_code, 404)
