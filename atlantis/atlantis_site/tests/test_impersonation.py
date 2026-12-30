import os
from datetime import timedelta
from unittest.mock import patch

from django.urls import reverse
from django.utils import timezone

from .. import impersonation
from ..models import AuditLog, Profile
from .base import BaseTestCase, grant_perms, make_project, make_user

DEFAULT_PFP_ENV = {"DEFAULT_PFP": "https://example.com/default.png"}


@patch.dict(os.environ, DEFAULT_PFP_ENV)
class ImpersonationTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		self.organizer = grant_perms(make_user("organizer", slack_id="U0ORG"), "organizer")
		self.target = make_user("builder", slack_id="U0BUILD", slack_username="builder-name")
		self.client.force_login(self.organizer)

	def start(self, target=None, reason="checking what their dashboard shows"):
		target = target or self.target
		return self.client.post(reverse("start_impersonation", args=[target.id]), {"reason": reason})

	def test_pages_render_as_the_target_with_the_reason_shown(self):
		response = self.start()
		self.assertRedirects(response, reverse("dashboard"), fetch_redirect_response=False)

		page = self.client.get(reverse("dashboard"))
		self.assertEqual(page.context["user"], self.target)
		self.assertContains(page, "Viewing as <strong>builder-name</strong>")
		self.assertContains(page, "checking what their dashboard shows")

		entry = AuditLog.objects.get(action="start_impersonation")
		self.assertEqual(entry.actor, self.organizer)
		self.assertEqual(entry.metadata["user_id"], self.target.id)
		self.assertEqual(entry.metadata["reason"], "checking what their dashboard shows")

	def test_a_reason_is_required(self):
		self.start(reason="   ")
		self.assertNotIn(impersonation.SESSION_KEY, self.client.session)
		self.assertFalse(AuditLog.objects.filter(action="start_impersonation").exists())

	def test_only_organizers_can_start(self):
		self.client.force_login(grant_perms(make_user("t1", slack_id="U0T1"), "t1_review", "t2_review", "t3_review"))
		self.start()
		self.assertNotIn(impersonation.SESSION_KEY, self.client.session)

	def test_you_cannot_impersonate_yourself(self):
		self.start(target=self.organizer)
		self.assertNotIn(impersonation.SESSION_KEY, self.client.session)

	def test_staff_targets_bring_their_permissions(self):
		reviewer = grant_perms(make_user("reviewer", slack_id="U0REV"), "t1_review")
		self.start(target=reviewer)
		page = self.client.get(reverse("review_dash"))
		self.assertEqual(page.status_code, 200)
		self.assertEqual(page.context["user"], reviewer)
		# Theirs, not the organizer's: users is organizer-only.
		self.assertEqual(self.client.get(reverse("users")).status_code, 302)

	def test_writes_are_done_as_the_target_and_logged_under_the_organizer(self):
		project = make_project(self.target, title="Before")
		self.start()
		self.client.post(reverse("edit_project", args=[project.id]), {"title": "After", "description": "d"})
		project.refresh_from_db()
		self.assertEqual(project.title, "After")

		entry = AuditLog.objects.get(action="impersonated_request")
		self.assertEqual(entry.actor, self.organizer)
		self.assertEqual(entry.path, reverse("edit_project", args=[project.id]))
		self.assertEqual(entry.metadata["user_id"], self.target.id)
		self.assertEqual(entry.metadata["reason"], "checking what their dashboard shows")
		self.assertEqual(entry.form_data, {"title": "After", "description": "d"})

	def test_switching_from_an_organizer_is_started_by_the_real_one(self):
		other = make_user("other", slack_id="U0OTHER")
		organizer_two = grant_perms(make_user("organizer2", slack_id="U0ORG2"), "organizer")
		self.start(target=organizer_two)
		# Acting as an organizer, so starting another is a view that audits.
		self.start(target=other)
		entry = AuditLog.objects.filter(action="start_impersonation").latest("id")
		# Switching is started by the real organizer, not the one acted as.
		self.assertEqual(entry.actor, self.organizer)
		self.assertEqual(self.client.session[impersonation.SESSION_KEY]["user_id"], other.id)
		self.assertEqual(AuditLog.objects.get(action="stop_impersonation").metadata["ended_by"], "switched")

	def test_views_audit_as_the_target_stamped_with_the_organizer(self):
		from django.test import RequestFactory
		from ..views.helpers import record_audit
		request = RequestFactory().post("/x", {"a": "1"})
		request.user = self.target
		request.impersonator = self.organizer
		record_audit(request, "something", metadata={"k": "v"})
		entry = AuditLog.objects.get(action="something")
		self.assertEqual(entry.actor, self.target)
		self.assertEqual(entry.metadata, {"k": "v", "impersonated_by": self.organizer.id})

	def test_stopping_returns_to_the_organizer_and_is_logged_under_them(self):
		self.start()
		response = self.client.post(reverse("stop_impersonation"))
		self.assertRedirects(response, reverse("users"), fetch_redirect_response=False)
		self.assertNotIn(impersonation.SESSION_KEY, self.client.session)
		self.assertEqual(self.client.get(reverse("users")).status_code, 200)

		entry = AuditLog.objects.get(action="stop_impersonation")
		self.assertEqual(entry.actor, self.organizer)
		self.assertEqual(entry.metadata["ended_by"], "organizer")
		self.assertEqual(entry.metadata["reason"], "checking what their dashboard shows")

	def test_losing_organizer_ends_it_on_the_next_request(self):
		self.start()
		self.organizer.user_permissions.clear()

		page = self.client.get(reverse("dashboard"))
		self.assertEqual(page.wsgi_request.user, self.organizer)
		self.assertNotIn(impersonation.SESSION_KEY, self.client.session)
		entry = AuditLog.objects.get(action="stop_impersonation")
		self.assertEqual(entry.metadata["ended_by"], "no_longer_allowed")

	def test_it_lapses_after_the_maximum_duration(self):
		self.start()
		session = self.client.session
		state = session[impersonation.SESSION_KEY]
		state["started_at"] = (timezone.now() - impersonation.MAX_DURATION - timedelta(minutes=1)).isoformat()
		session[impersonation.SESSION_KEY] = state
		session.save()

		page = self.client.get(reverse("dashboard"))
		self.assertEqual(page.wsgi_request.user, self.organizer)
		self.assertEqual(AuditLog.objects.get(action="stop_impersonation").metadata["ended_by"], "expired")

	def test_the_visit_counts_as_the_organizers_not_the_targets(self):
		self.start()
		self.client.get(reverse("dashboard"))
		self.assertIsNone(Profile.objects.get(user=self.target).last_seen)

	def test_logging_out_ends_it_and_logs_it(self):
		self.start()
		self.client.post(reverse("logout"))
		entry = AuditLog.objects.get(action="stop_impersonation")
		self.assertEqual(entry.actor, self.organizer)
		self.assertEqual(entry.metadata["ended_by"], "logout")
