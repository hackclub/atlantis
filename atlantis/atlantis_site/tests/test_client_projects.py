import importlib
from datetime import timedelta
from unittest.mock import patch

from django.core.cache import cache
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape

from .. import lookout
from ..hca import AddressUnavailable, IdentityUnavailable
from ..models import Journal, Timelapse, Project, Ship
from ..checklists import SHIP_CHECKLIST
from ..views.client.projects import EXPLORE_PER_PAGE, EXPLORE_SEED_KEY, RESHIP_LIMIT_MESSAGE
from .base import (
	VALID_EDITOR_LINK,
	VALID_PRINTABLES_URL,
	BaseTestCase,
	after_post_prep,
	grant_perms,
	image_upload,
	make_journal,
	make_project,
	make_ship,
	make_lookout,
	make_timelapse,
	make_user,
	message_texts,
	ship_checklist,
	stl_upload,
)


class ProjectListTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		self.user = make_user("owner")
		self.client.force_login(self.user)

	def test_login_required(self):
		self.client.logout()
		self.assertEqual(self.client.get(reverse("projects")).status_code, 302)

	def test_lists_only_own_non_deleted_projects(self):
		mine = make_project(self.user, title="Mine")
		make_project(self.user, title="Deleted", deleted=True)
		make_project(make_user("other"), title="Theirs")

		response = self.client.get(reverse("projects"))
		self.assertEqual(response.status_code, 200)
		self.assertEqual(list(response.context["projects"]), [mine])


class CreateProjectTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		self.user = make_user("creator")
		self.client.force_login(self.user)

	def _create(self, **overrides):
		data = {"title": "New Project", "description": "Something cool.", "printables_url": ""}
		data.update(overrides)
		return self.client.post(reverse("create_project"), data)

	def test_get_not_allowed(self):
		self.assertEqual(self.client.get(reverse("create_project")).status_code, 405)

	def test_creates_project_for_current_user(self):
		response = self._create(printables_url=VALID_PRINTABLES_URL)
		self.assertRedirects(response, reverse("projects"))

		project = Project.objects.get()
		self.assertEqual(project.owner, self.user)
		self.assertEqual(project.title, "New Project")
		self.assertEqual(project.printablesUrl, VALID_PRINTABLES_URL)
		self.assertFalse(project.locked)

	def test_strips_whitespace(self):
		self._create(title="  Padded  ", description="  desc padded  " + "x" * 10)
		project = Project.objects.get()
		self.assertEqual(project.title, "Padded")

	def test_title_required(self):
		response = self._create(title="   ")
		self.assertEqual(Project.objects.count(), 0)
		self.assertIn("Title is required.", message_texts(response))

	def test_title_max_length(self):
		self.assertEqual(self._create(title="x" * 61).status_code, 302)
		self.assertEqual(Project.objects.count(), 0)
		cache.clear()  # the create rate limit
		self._create(title="x" * 60)
		self.assertEqual(Project.objects.count(), 1)

	def test_description_required(self):
		self._create(description="")
		self.assertEqual(Project.objects.count(), 0)

	def test_description_max_length(self):
		self._create(description="x" * 1001)
		self.assertEqual(Project.objects.count(), 0)
		cache.clear()  # the create rate limit
		self._create(description="x" * 1000)
		self.assertEqual(Project.objects.count(), 1)

	def test_invalid_printables_url_rejected(self):
		response = self._create(printables_url="https://thingiverse.com/thing/1")
		self.assertEqual(Project.objects.count(), 0)
		self.assertIn("Printables URL must be a valid printables.com link.", message_texts(response))


class EditProjectTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		self.user = make_user("editor")
		self.project = make_project(self.user)
		self.client.force_login(self.user)

	def _edit(self, project=None, **overrides):
		data = {"title": "Updated", "description": "Updated description.", "printables_url": ""}
		data.update(overrides)
		project = project or self.project
		return self.client.post(reverse("edit_project", args=[project.id]), data)

	def test_edits_own_project(self):
		self._edit(printables_url=VALID_PRINTABLES_URL)
		self.project.refresh_from_db()
		self.assertEqual(self.project.title, "Updated")
		self.assertEqual(self.project.printablesUrl, VALID_PRINTABLES_URL)

	def test_cannot_edit_other_users_project(self):
		other_project = make_project(make_user("other"))
		self.assertEqual(self._edit(project=other_project).status_code, 404)

	def test_cannot_edit_deleted_project(self):
		self.project.deleted = True
		self.project.save()
		self.assertEqual(self._edit().status_code, 404)

	def test_cannot_edit_locked_project(self):
		self.project.locked = True
		self.project.save()
		response = self._edit()
		self.assertIn("You cannot edit a locked project.", message_texts(response))
		self.project.refresh_from_db()
		self.assertNotEqual(self.project.title, "Updated")

	def test_validations_leave_project_unchanged(self):
		for overrides in ({"title": ""}, {"title": "x" * 61}, {"description": ""},
						  {"description": "x" * 1001}, {"printables_url": "http://bad"}):
			with self.subTest(**overrides):
				self._edit(**overrides)
				self.project.refresh_from_db()
				self.assertEqual(self.project.title, "Test Project")


class ParticipantCannotDeleteProjectTests(BaseTestCase):
	"""Only admins can delete projects (see db_delete_project)."""

	def test_old_delete_route_is_gone(self):
		user = make_user("deleter")
		project = make_project(user)
		self.client.force_login(user)
		response = self.client.post(f"/projects/{project.id}/delete/")
		self.assertEqual(response.status_code, 404)
		project.refresh_from_db()
		self.assertFalse(project.deleted)


class ProjectDetailTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		self.user = make_user("viewer")
		self.client.force_login(self.user)

	def _detail(self, project):
		return self.client.get(reverse("project_detail", args=[project.id]))

	def test_owner_can_view(self):
		project = make_project(self.user)
		self.assertEqual(self._detail(project).status_code, 200)

	def test_owner_gets_the_writing_tools(self):
		project = make_project(self.user, shippable=True)
		make_journal(project, time_spent=200)
		response = self._detail(project)
		self.assertTrue(response.context["is_owner"])
		body = response.content.decode()
		for name in ("ship_project", "edit_project", "create_journal", "start_timelapse"):
			self.assertIn(reverse(name, args=[project.id]), body)

	def test_can_ship_when_all_requirements_met(self):
		project = make_project(self.user, shippable=True)
		make_journal(project, time_spent=200)
		response = self._detail(project)
		self.assertTrue(response.context["can_ship"])
		self.assertEqual(response.context["ship_blockers"], [])
		self.assertEqual(response.context["ship_disabled_reason"], "")

	def test_blockers_list_everything_missing_at_once(self):
		"""One click has to answer the whole question, not the first part of it."""
		project = make_project(self.user)
		response = self._detail(project)
		self.assertFalse(response.context["can_ship"])
		texts = [blocker["text"] for blocker in response.context["ship_blockers"]]
		self.assertEqual(len(texts), 4)
		for fragment in ("Printables URL", "editor model", "screenshot", "at least one lapse"):
			self.assertTrue(
				any(fragment in text for text in texts),
				f"{fragment} missing from {texts}",
			)

	def test_blockers_carry_the_slip_that_clears_them(self):
		project = make_project(self.user)
		make_journal(project, time_spent=200)
		blockers = self._detail(project).context["ship_blockers"]
		self.assertEqual(
			[blocker.get("slip") for blocker in blockers],
			["slip-edit", "slip-model", "slip-screenshot"],
		)

	def test_a_halting_state_is_the_whole_answer(self):
		"""Nothing else on the list is worth doing while a ship is in review."""
		project = make_project(self.user)
		make_ship(project, status=Ship.ShipStatus.T1_QUEUE)
		blockers = self._detail(project).context["ship_blockers"]
		self.assertEqual(len(blockers), 1)
		self.assertIn("finalized or rejected", blockers[0]["text"])

	def test_the_ship_button_is_live_even_when_blocked(self):
		"""It opens the list of what's missing; a dead button says nothing."""
		project = make_project(self.user)
		body = self._detail(project).content.decode()
		self.assertIn('data-slip="slip-blocked"', body)
		self.assertNotIn("<button type=\"button\" class=\"ink-btn\" disabled>ship it</button>", body)

	def test_cannot_ship_reasons(self):
		cases = [
			("locked", dict(shippable=True, locked=True), "locked"),
			("no printables url", dict(shippable=True, printablesUrl=""), "Printables URL"),
			("no editor model", dict(shippable=True, editor_model_url=""), "editor model"),
			("no screenshot", dict(shippable=True, image_url=""), "screenshot"),
		]
		for label, kwargs, expected_fragment in cases:
			with self.subTest(label=label):
				project = make_project(self.user, **kwargs)
				make_journal(project, time_spent=200)
				response = self._detail(project)
				self.assertFalse(response.context["can_ship"])
				self.assertIn(expected_fragment, response.context["ship_disabled_reason"])

	def test_cannot_ship_without_journals(self):
		project = make_project(self.user, shippable=True)
		response = self._detail(project)
		self.assertFalse(response.context["can_ship"])
		self.assertIn("lapse", response.context["ship_disabled_reason"])

	def test_cannot_ship_with_pending_ship(self):
		project = make_project(self.user, shippable=True)
		make_ship(project, status=Ship.ShipStatus.T1_QUEUE)
		response = self._detail(project)
		self.assertFalse(response.context["can_ship"])
		self.assertIn("finalized or rejected", response.context["ship_disabled_reason"])

	def test_can_reship_after_rejection_once_a_new_lapse_exists(self):
		project = make_project(self.user, shippable=True)
		make_ship(project, status=Ship.ShipStatus.REJECTED)
		make_journal(project, time_spent=5)
		response = self._detail(project)
		self.assertTrue(response.context["can_ship"])
		self.assertEqual(response.context["ship_disabled_reason"], "")

	def test_can_resubmit_after_changes_requested_without_a_new_lapse(self):
		project = make_project(self.user, shippable=True)
		make_ship(project, status=Ship.ShipStatus.CHANGES_REQUESTED)
		response = self._detail(project)
		self.assertTrue(response.context["can_ship"])
		self.assertTrue(response.context["resubmitting"])
		self.assertContains(response, "Before you resubmit")

	def test_cannot_resubmit_returned_ship_with_no_lapses_left(self):
		project = make_project(self.user, shippable=True)
		ship = make_ship(project, status=Ship.ShipStatus.CHANGES_REQUESTED, journal_minutes=(60,))
		ship.journals.get().delete()
		response = self._detail(project)
		self.assertFalse(response.context["can_ship"])
		self.assertIn("before you can resubmit", response.context["ship_disabled_reason"])

	def test_returned_ships_lapses_offer_edit(self):
		project = make_project(self.user, shippable=True)
		ship = make_ship(project, status=Ship.ShipStatus.CHANGES_REQUESTED, journal_minutes=(60,))
		journal = ship.journals.get()
		response = self._detail(project)
		self.assertContains(response, f'id="slip-lapse-edit-{journal.id}"')

	def test_in_review_ships_lapses_offer_no_edit_or_delete(self):
		project = make_project(self.user, shippable=True)
		ship = make_ship(project, status=Ship.ShipStatus.T1_QUEUE, journal_minutes=(60,))
		journal = ship.journals.get()
		response = self._detail(project)
		self.assertNotContains(response, f'id="slip-lapse-edit-{journal.id}"')

	def test_cannot_reship_after_rejection_without_a_new_lapse(self):
		"""The rejected ship owns every lapse, so the button must stay dark.

		Offering it would only bounce the post on ship_project's own
		unassigned-journal gate.
		"""
		project = make_project(self.user, shippable=True)
		make_ship(project, status=Ship.ShipStatus.REJECTED)
		response = self._detail(project)
		self.assertFalse(response.context["can_ship"])
		self.assertIn("new lapse", response.context["ship_disabled_reason"])

	def test_time_spent_totals_journals(self):
		project = make_project(self.user)
		make_journal(project, time_spent=90)
		make_journal(project, time_spent=45)
		response = self._detail(project)
		self.assertEqual(response.context["time_spent"], "2h 15m")

	def test_ship_latest_feedback_uses_most_recent_review(self):
		from ..models import T1
		project = make_project(self.user, shippable=True)
		ship = make_ship(project)
		reviewer = make_user("reviewer")
		T1.objects.create(ship=ship, reviewer=reviewer, feedback="old", internal_notes="", approved=True)
		T1.objects.create(ship=ship, reviewer=reviewer, feedback="newer", internal_notes="", approved=True)
		response = self._detail(project)
		self.assertEqual(response.context["ships"][0].latest_feedback, "newer")

	def test_long_feedback_is_carried_whole_for_the_click(self):
		"""The page only has a line for the note, so the rest of it rides
		along in the attribute the slip reads."""
		from ..models import T1
		project = make_project(self.user, shippable=True)
		ship = make_ship(project)
		reviewer = make_user("reviewer")
		feedback = "the walls are too thin. " * 20
		T1.objects.create(ship=ship, reviewer=reviewer, feedback=feedback, internal_notes="", approved=False)
		body = self._detail(project).content.decode()
		self.assertIn('class="ship-note js-note"', body)
		self.assertIn(f'data-note="{feedback}"', body)

	def test_printables_data_from_api(self):
		self.model_info_mocks[0].return_value = {"makesCount": 7}
		project = make_project(self.user, shippable=True)
		response = self._detail(project)
		self.assertEqual(response.context["printablesData"], {"makesCount": 7})

	def test_printables_api_failure_defaults_to_zero_makes(self):
		self.model_info_mocks[0].side_effect = Exception("api down")
		project = make_project(self.user, shippable=True)
		response = self._detail(project)
		self.assertEqual(response.context["printablesData"], {"makesCount": 0})


class ExploreTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		self.user = make_user("explorer")
		self.client.force_login(self.user)

	def test_excludes_own_locked_and_deleted_projects(self):
		other = make_user("other")
		visible = make_project(other, title="Visible")
		make_journal(visible)
		make_journal(make_project(other, title="Locked", locked=True))
		make_journal(make_project(other, title="Deleted", deleted=True))
		make_journal(make_project(self.user, title="Mine"))

		response = self.client.get(reverse("explore"))
		self.assertEqual(list(response.context["projects"]), [visible])

	def test_excludes_projects_with_no_journals(self):
		other = make_user("other")
		make_project(other, title="Empty")
		written_in = make_project(other, title="Written in")
		make_journal(written_in)

		response = self.client.get(reverse("explore"))
		self.assertEqual(list(response.context["projects"]), [written_in])

	def test_lists_a_project_once_however_many_journals_it_has(self):
		other = make_user("other")
		busy = make_project(other, title="Busy")
		make_journal(busy)
		make_journal(busy)
		make_journal(busy)

		response = self.client.get(reverse("explore"))
		self.assertEqual(list(response.context["projects"]), [busy])


# The module, not the `projects` view that views.client re-exports under the
# same name.
project_views = importlib.import_module("atlantis_site.views.client.projects")


class ExplorePaginationTests(BaseTestCase):
	"""The shelf comes a page at a time, in one shuffle per visit."""

	def setUp(self):
		super().setUp()
		self.user = make_user("explorer")
		self.client.force_login(self.user)
		other = make_user("other")
		self.total = EXPLORE_PER_PAGE + 6
		self.projects = []
		for n in range(self.total):
			project = make_project(other, title=f"Project {n}")
			Journal.objects.create(project=project, title="Lapse")
			self.projects.append(project)

	def _page(self, page=None):
		params = {"page": page} if page is not None else {}
		return self.client.get(reverse("explore"), params)

	def _ids(self, response):
		return [project.id for project in response.context["projects"]]

	def test_first_page_is_one_page_and_links_to_more(self):
		response = self._page()
		self.assertEqual(len(self._ids(response)), EXPLORE_PER_PAGE)
		self.assertContains(response, 'href="?page=2" data-more')
		self.assertContains(response, "data-live-region")

	def test_paging_on_walks_every_project_exactly_once(self):
		first = self._ids(self._page())
		second_response = self._page(2)
		second = self._ids(second_response)
		self.assertEqual(len(second), self.total - EXPLORE_PER_PAGE)
		self.assertEqual(sorted(first + second), sorted(p.id for p in self.projects))
		self.assertFalse(second_response.context["page_obj"].has_next())
		self.assertNotContains(second_response, 'class="more-books"')

	def test_paging_keeps_the_order_and_a_fresh_visit_reshuffles(self):
		self._page()
		seed = self.client.session[EXPLORE_SEED_KEY]
		page_one = self._ids(self._page(1))
		self.assertEqual(self.client.session[EXPLORE_SEED_KEY], seed)
		self.assertEqual(self._ids(self._page(1)), page_one)

		self._page()
		self.assertNotEqual(self.client.session[EXPLORE_SEED_KEY], seed)

	def test_a_page_past_the_end_lands_on_the_last(self):
		self._page()
		response = self._page(99)
		self.assertEqual(response.status_code, 200)
		self.assertEqual(len(self._ids(response)), self.total - EXPLORE_PER_PAGE)

	def test_paging_without_a_seed_still_works(self):
		response = self._page(2)
		self.assertEqual(response.status_code, 200)
		self.assertIn(EXPLORE_SEED_KEY, self.client.session)


class LookoutRefreshTests(BaseTestCase):
	"""The book shows the Lookouts we hold and asks Lookout off the request."""

	def setUp(self):
		super().setUp()
		self.user = make_user("recorder")
		self.client.force_login(self.user)
		self.project = make_project(self.user)
		self.session = make_lookout(self.project, minutes=10, owner=self.user, status=Timelapse.Status.ACTIVE)
		self._make_stale(self.session)

	def _make_stale(self, session):
		Timelapse.objects.filter(pk=session.pk).update(
			updated_at=timezone.now() - timedelta(minutes=5)
		)

	def _detail(self):
		return self.client.get(reverse("project_detail", args=[self.project.id]))

	def _payload(self, status="complete", seconds=1800):
		return {"session": {"status": status}, "trackedSeconds": seconds, "screenshotCount": 12}

	def test_the_page_renders_before_lookout_is_asked(self):
		with patch.object(project_views, "run_in_background") as queued, \
				patch.object(project_views.lookout, "get_internal_session") as ask:
			response = self._detail()

		self.assertEqual(response.status_code, 200)
		ask.assert_not_called()
		queued.assert_called_once_with(project_views._refresh_lookouts, [self.session.pk])
		# What we held is what was drawn.
		self.assertEqual(response.context["lookout_status"]["label"], "recording")

	def test_the_refresh_lands_for_the_next_load(self):
		with patch.object(
			project_views.lookout, "get_internal_session", return_value=self._payload()
		) as ask:
			first = self._detail()
		ask.assert_called_once_with(self.session.session_id)
		# Inline under test, the job still ran after the page was built from
		# the stored rows, so this load is the one behind.
		self.assertEqual(first.context["lookout_status"]["label"], "recording")

		self.session.refresh_from_db()
		self.assertEqual(self.session.status, Timelapse.Status.COMPLETE)
		self.assertEqual(self.session.tracked_seconds, 1800)
		second = self._detail()
		self.assertIn(self.session, second.context["pickable_timelapses"])
		self.assertIsNone(second.context["lookout_status"])

	def test_reloads_inside_the_window_ask_once(self):
		with patch.object(
			project_views.lookout, "get_internal_session",
			side_effect=lookout.LookoutError("down"),
		) as ask:
			self._detail()
			self._detail()
			self._detail()
		# A failed ask writes nothing to the row, so without the cache key
		# every one of those loads would have asked again.
		self.assertEqual(ask.call_count, 1)

	def test_the_window_reopens_once_the_key_expires(self):
		with patch.object(
			project_views.lookout, "get_internal_session",
			side_effect=lookout.LookoutError("down"),
		) as ask:
			self._detail()
			cache.delete(f"lookout-refresh:{self.session.pk}")
			self._detail()
		self.assertEqual(ask.call_count, 2)

	def test_lookout_being_down_does_not_take_the_page_with_it(self):
		with patch.object(
			project_views.lookout, "get_internal_session",
			side_effect=lookout.LookoutError("down"),
		):
			response = self._detail()
		self.assertEqual(response.status_code, 200)

	def test_a_recently_heard_from_session_is_not_asked_about(self):
		Timelapse.objects.filter(pk=self.session.pk).update(updated_at=timezone.now())
		with patch.object(project_views.lookout, "get_internal_session") as ask:
			self._detail()
		ask.assert_not_called()

	def test_at_most_three_are_asked_about_per_load(self):
		for _ in range(4):
			self._make_stale(make_lookout(
				self.project, minutes=10, owner=self.user, status=Timelapse.Status.ACTIVE
			))
		with patch.object(
			project_views.lookout, "get_internal_session",
			return_value=self._payload(status="active", seconds=600),
		) as ask:
			self._detail()
		self.assertEqual(ask.call_count, project_views.LOOKOUT_REFRESH_LIMIT)

	def test_a_session_that_finished_meanwhile_is_left_alone(self):
		# The recorder synced it between the page queueing the job and the job
		# running: the job re-reads the row and finds nothing to ask.
		Timelapse.objects.filter(pk=self.session.pk).update(status=Timelapse.Status.COMPLETE)
		with patch.object(project_views.lookout, "get_internal_session") as ask:
			project_views._refresh_lookouts([self.session.pk])
		ask.assert_not_called()

	def test_a_visitor_never_triggers_a_refresh(self):
		self.client.force_login(make_user("visitor"))
		make_journal(self.project)
		with patch.object(project_views.lookout, "get_internal_session") as ask:
			self.assertEqual(self._detail().status_code, 200)
		ask.assert_not_called()


class ProjectDetailVisitorTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		self.user = make_user("visitor")
		self.owner = make_user("owner")
		self.client.force_login(self.user)

	def _detail(self, project):
		return self.client.get(reverse("project_detail", args=[project.id]))

	def test_anyone_logged_in_can_view_unlocked_project(self):
		project = make_project(self.owner)
		self.assertEqual(self._detail(project).status_code, 200)

	def test_locked_project_forbidden_for_regular_users(self):
		project = make_project(self.owner, locked=True)
		self.assertEqual(self._detail(project).status_code, 403)

	def test_locked_project_visible_to_organizer(self):
		project = make_project(self.owner, locked=True)
		organizer = grant_perms(make_user("organizer"), "organizer")
		self.client.force_login(organizer)
		self.assertEqual(self._detail(project).status_code, 200)

	def test_deleted_project_404(self):
		project = make_project(self.owner, deleted=True)
		self.assertEqual(self._detail(project).status_code, 404)

	def test_visitor_gets_no_writing_tools(self):
		project = make_project(self.owner, shippable=True)
		response = self._detail(project)
		self.assertFalse(response.context["is_owner"])
		body = response.content.decode()
		for name in ("ship_project", "edit_project", "update_project_image",
					 "update_editor_model", "create_journal", "start_timelapse"):
			self.assertNotIn(reverse(name, args=[project.id]), body)

	def test_visitor_is_offered_the_follow_button(self):
		project = make_project(self.owner)
		self.assertIn(reverse("follow_project", args=[project.id]), self._detail(project).content.decode())

	def test_visitor_never_sees_reviewer_feedback(self):
		from ..models import T1
		project = make_project(self.owner, shippable=True)
		ship = make_ship(project)
		T1.objects.create(
			ship=ship, reviewer=make_user("reviewer"),
			feedback="thin walls, reprint it", internal_notes="", approved=False,
		)

		response = self._detail(project)
		self.assertEqual(response.context["ships"][0].latest_feedback, "")
		self.assertNotIn("thin walls, reprint it", response.content.decode())

		self.client.force_login(self.owner)
		self.assertContains(self._detail(project), "thin walls, reprint it")

	def test_visitor_sees_no_lookouts_of_their_own_or_the_owners(self):
		project = make_project(self.owner)
		make_lookout(project, minutes=60)
		response = self._detail(project)
		self.assertEqual(list(response.context["pickable_timelapses"]), [])
		self.assertEqual(list(response.context["unfinished_timelapses"]), [])


@override_settings(ALLOW_JOURNALING=True)
class CreateJournalTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		self.user = make_user("journaler")
		self.project = make_project(self.user)
		self.client.force_login(self.user)

	def _create(self, project=None, timelapses=None, **overrides):
		project = project or self.project
		if timelapses is None:
			timelapses = [str(make_lookout(project, minutes=60).pk)]
		data = {
			"lookout_timelapses": timelapses,
			"title": "Progress update",
			"image": image_upload(),
			"STL": stl_upload(),
		}
		data.update(overrides)
		data = {k: v for k, v in data.items() if v is not None}
		return self.client.post(reverse("create_journal", args=[project.id]), data)

	def test_get_redirects_without_creating(self):
		response = self.client.get(reverse("create_journal", args=[self.project.id]))
		self.assertEqual(response.status_code, 302)
		self.assertEqual(Journal.objects.count(), 0)

	def test_creates_journal_with_uploaded_files(self):
		response = self._create()
		self.assertIn("Lapse added successfully", message_texts(response))

		journal = Journal.objects.get()
		self.assertEqual(journal.project, self.project)
		self.assertEqual(journal.tracked_minutes, 60)
		self.assertEqual(journal.title, "Progress update")
		self.assertIsNone(journal.ship)
		# Stored as private-bucket object keys, not public URLs.
		self.assertTrue(journal.image_url.startswith("images/"))
		self.assertTrue(journal.model_url.startswith("models/"))
		self.assertTrue(journal.model_url.endswith(".stl"))

	@override_settings(ALLOW_JOURNALING=False)
	def test_journaling_disabled_blocks_regular_users(self):
		response = self._create()
		self.assertEqual(Journal.objects.count(), 0)
		self.assertIn("Journaling is disallowed on this instance!", message_texts(response))

	@override_settings(ALLOW_JOURNALING=False)
	def test_journaling_disabled_allows_organizer(self):
		organizer = grant_perms(make_user("organizer"), "organizer")
		project = make_project(organizer)
		self.client.force_login(organizer)
		self._create(project=project)
		self.assertEqual(Journal.objects.count(), 1)

	def test_cannot_journal_other_users_project(self):
		other_project = make_project(make_user("other"))
		self.assertEqual(self._create(project=other_project).status_code, 404)

	def test_cannot_journal_locked_project(self):
		self.project.locked = True
		self.project.save()
		self._create()
		self.assertEqual(Journal.objects.count(), 0)

	def test_requires_at_least_one_timelapse(self):
		response = self._create(timelapses=[])
		self.assertEqual(Journal.objects.count(), 0)
		self.assertIn(
			"Attach at least one timelapse to your lapse!",
			message_texts(response),
		)

	def test_rejects_non_integer_timelapse_ids(self):
		response = self._create(timelapses=["abc"])
		self.assertEqual(Journal.objects.count(), 0)
		self.assertIn("Invalid Lookout selection.", message_texts(response))

	def test_time_is_the_sum_of_attached_timelapses(self):
		ids = [
			str(make_lookout(self.project, minutes=90).pk),
			str(make_lookout(self.project, minutes=45).pk),
		]
		self._create(timelapses=ids)
		self.assertEqual(Journal.objects.get().tracked_minutes, 135)

	def test_rejects_unfinished_timelapse(self):
		timelapse = make_lookout(
			self.project, minutes=60, status=Timelapse.Status.ACTIVE
		)
		self._create(timelapses=[str(timelapse.pk)])
		self.assertEqual(Journal.objects.count(), 0)

	def test_rejects_timelapse_from_another_project(self):
		other = make_project(self.user, title="Other")
		timelapse = make_lookout(other, minutes=60)
		self._create(timelapses=[str(timelapse.pk)])
		self.assertEqual(Journal.objects.count(), 0)

	def test_rejects_another_users_timelapse(self):
		timelapse = make_lookout(
			self.project, minutes=60, owner=make_user("stranger")
		)
		self._create(timelapses=[str(timelapse.pk)])
		self.assertEqual(Journal.objects.count(), 0)

	def test_cannot_reuse_an_already_attached_timelapse(self):
		timelapse = make_lookout(self.project, minutes=60)
		self._create(timelapses=[str(timelapse.pk)])
		self.assertEqual(Journal.objects.count(), 1)

		# Clear the create_journal rate limit so the reuse guard is what's tested.
		cache.clear()
		response = self._create(timelapses=[str(timelapse.pk)])
		self.assertEqual(Journal.objects.count(), 1)
		self.assertIn(
			"One or more of those Lookouts can't be attached. Refresh and try again.",
			message_texts(response),
		)

	def test_title_required(self):
		response = self._create(title="   ")
		self.assertEqual(Journal.objects.count(), 0)
		self.assertIn("Your lapse needs a title.", message_texts(response))

	def test_image_required(self):
		response = self._create(image=None)
		self.assertEqual(Journal.objects.count(), 0)
		self.assertIn("An image is required.", message_texts(response))

	def test_stl_required(self):
		response = self._create(STL=None)
		self.assertEqual(Journal.objects.count(), 0)
		self.assertIn("An STL model is required.", message_texts(response))

	def test_model_must_have_stl_extension(self):
		response = self._create(STL=stl_upload(name="model.obj"))
		self.assertEqual(Journal.objects.count(), 0)
		self.assertIn("Uploaded model must be an STL file.", message_texts(response))

	def test_image_size_limit(self):
		from django.core.files.uploadedfile import SimpleUploadedFile
		big = SimpleUploadedFile("big.png", b"\0" * (5 * 1024 * 1024 + 1))
		response = self._create(image=big)
		self.assertEqual(Journal.objects.count(), 0)
		self.assertIn("Max file size for images is 5MB.", message_texts(response))

	def test_image_must_be_real_image(self):
		from django.core.files.uploadedfile import SimpleUploadedFile
		fake = SimpleUploadedFile("fake.png", b"just some text")
		response = self._create(image=fake)
		self.assertEqual(Journal.objects.count(), 0)
		self.assertIn(
			"Uploaded image must be a valid PNG, JPEG, GIF, or WEBP file.",
			message_texts(response),
		)


@override_settings(ALLOW_JOURNALING=True)
class EditJournalTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		self.user = make_user("editor")
		self.project = make_project(self.user)
		self.journal = make_journal(self.project, title="Old title")
		self.client.force_login(self.user)

	def _edit(self, journal=None, **data):
		journal = journal or self.journal
		data.setdefault("title", "New title")
		data = {k: v for k, v in data.items() if v is not None}
		return self.client.post(
			reverse("edit_journal", args=[journal.project_id, journal.id]), data
		)

	def test_get_not_allowed(self):
		response = self.client.get(reverse("edit_journal", args=[self.project.id, self.journal.id]))
		self.assertEqual(response.status_code, 405)

	def test_updates_title_and_keeps_files(self):
		self._edit()
		self.journal.refresh_from_db()
		self.assertEqual(self.journal.title, "New title")
		self.assertEqual(self.journal.image_url, "https://example.com/image.png")
		self.assertEqual(self.journal.model_url, "https://example.com/model.stl")

	def test_replaces_uploaded_files(self):
		self._edit(image=image_upload(), STL=stl_upload())
		self.journal.refresh_from_db()
		self.assertTrue(self.journal.image_url.startswith("images/"))
		self.assertTrue(self.journal.model_url.startswith("models/"))

	def test_time_is_untouched(self):
		self._edit()
		self.assertEqual(Journal.objects.get().tracked_minutes, 60)

	def test_title_required(self):
		response = self._edit(title="  ")
		self.journal.refresh_from_db()
		self.assertEqual(self.journal.title, "Old title")
		self.assertIn("Your lapse needs a title.", message_texts(response))

	def test_rejects_non_stl_model(self):
		response = self._edit(STL=stl_upload(name="model.obj"))
		self.journal.refresh_from_db()
		self.assertEqual(self.journal.title, "Old title")
		self.assertIn("Uploaded model must be an STL file.", message_texts(response))

	def test_rejects_fake_image(self):
		from django.core.files.uploadedfile import SimpleUploadedFile
		response = self._edit(image=SimpleUploadedFile("fake.png", b"just some text"))
		self.journal.refresh_from_db()
		self.assertEqual(self.journal.title, "Old title")
		self.assertIn(
			"Uploaded image must be a valid PNG, JPEG, GIF, or WEBP file.",
			message_texts(response),
		)

	def test_cannot_edit_other_users_journal(self):
		other = make_journal(make_project(make_user("other")), title="Theirs")
		self.assertEqual(self._edit(journal=other).status_code, 404)
		other.refresh_from_db()
		self.assertEqual(other.title, "Theirs")

	def test_cannot_edit_shipped_journal(self):
		ship = Ship.objects.create(project=self.project, status=Ship.ShipStatus.REJECTED)
		self.journal.ship = ship
		self.journal.save()
		response = self._edit()
		self.journal.refresh_from_db()
		self.assertEqual(self.journal.title, "Old title")
		self.assertIn("This lapse has already been shipped and can't be changed.", message_texts(response))

	def test_can_edit_journal_on_returned_ship(self):
		ship = Ship.objects.create(project=self.project, status=Ship.ShipStatus.CHANGES_REQUESTED)
		self.journal.ship = ship
		self.journal.save()
		response = self._edit()
		self.journal.refresh_from_db()
		self.assertNotEqual(self.journal.title, "Old title")
		self.assertEqual(self.journal.ship, ship)
		self.assertIn("Lapse updated.", message_texts(response))

	def test_cannot_edit_journal_on_ship_back_in_review(self):
		ship = Ship.objects.create(project=self.project, status=Ship.ShipStatus.T1_QUEUE)
		self.journal.ship = ship
		self.journal.save()
		response = self._edit()
		self.journal.refresh_from_db()
		self.assertEqual(self.journal.title, "Old title")
		self.assertIn("This lapse has already been shipped and can't be changed.", message_texts(response))

	def test_cannot_edit_on_locked_project(self):
		self.project.locked = True
		self.project.save()
		self._edit()
		self.journal.refresh_from_db()
		self.assertEqual(self.journal.title, "Old title")


class JournalControlsTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		self.user = make_user("journaler")
		self.project = make_project(self.user)
		self.client.force_login(self.user)

	def test_participant_cannot_delete_journal(self):
		"""Deleting a lapse would take its timelapses off it, so the route is gone."""
		journal = make_journal(self.project)
		lookout = make_lookout(self.project, journal=journal)
		response = self.client.post(f"/projects/{self.project.id}/journal/{journal.id}/delete/")
		self.assertEqual(response.status_code, 404)
		self.assertTrue(Journal.objects.filter(pk=journal.pk).exists())
		lookout.refresh_from_db()
		self.assertEqual(lookout.journal, journal)

	def test_detail_offers_edit_only_on_unshipped_lapses(self):
		loose = make_journal(self.project)
		shipped = make_ship(self.project, journal_minutes=(60,)).journals.get()
		body = self.client.get(reverse("project_detail", args=[self.project.id])).content.decode()
		self.assertIn(reverse("edit_journal", args=[self.project.id, loose.id]), body)
		self.assertNotIn(reverse("edit_journal", args=[self.project.id, shipped.id]), body)
		self.assertNotIn(f"/journal/{loose.id}/delete/", body)

	def test_visitor_gets_no_controls(self):
		journal = make_journal(self.project)
		self.client.force_login(make_user("visitor"))
		body = self.client.get(reverse("project_detail", args=[self.project.id])).content.decode()
		self.assertNotIn(reverse("edit_journal", args=[self.project.id, journal.id]), body)


class ShipProjectTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		self.user = make_user("shipper")
		self.project = make_project(self.user, shippable=True)
		self.client.force_login(self.user)

	def _ship(self, project=None, checklist=None):
		project = project or self.project
		return self.client.post(
			reverse("ship_project", args=[project.id]),
			ship_checklist() if checklist is None else checklist,
		)

	def test_get_redirects_without_shipping(self):
		make_journal(self.project, time_spent=200)
		self.client.get(reverse("ship_project", args=[self.project.id]))
		self.assertEqual(Ship.objects.count(), 0)

	def test_first_ship_requires_119_minutes(self):
		make_journal(self.project, time_spent=118)
		response = self._ship()
		self.assertEqual(Ship.objects.count(), 0)
		self.assertIn(
			"You must have at least 2 hours of logged time before you can ship!",
			message_texts(response),
		)

	def test_first_ship_with_119_minutes_succeeds(self):
		journal = make_journal(self.project, time_spent=119)
		response = self._ship()
		self.assertIn(
			f'Successfully shipped project "{self.project.title}"!', message_texts(response)
		)
		ship = Ship.objects.get()
		self.assertEqual(ship.status, Ship.ShipStatus.T1_QUEUE)
		journal.refresh_from_db()
		self.assertEqual(journal.ship, ship)

	def test_journal_time_sums_across_entries(self):
		make_journal(self.project, time_spent=100)
		make_journal(self.project, time_spent=100)
		self._ship()
		self.assertEqual(Ship.objects.count(), 1)

	def test_cannot_ship_other_users_project(self):
		other_project = make_project(make_user("other"), shippable=True)
		make_journal(other_project, time_spent=200)
		self.assertEqual(self._ship(other_project).status_code, 404)

	def test_cannot_ship_locked_project(self):
		self.project.locked = True
		self.project.save()
		make_journal(self.project, time_spent=200)
		self._ship()
		self.assertEqual(Ship.objects.count(), 0)

	def test_cannot_ship_without_printables_url(self):
		self.project.printablesUrl = ""
		self.project.save()
		make_journal(self.project, time_spent=200)
		self._ship()
		self.assertEqual(Ship.objects.count(), 0)

	def test_cannot_ship_without_editor_model(self):
		self.project.editor_model_url = ""
		self.project.save()
		make_journal(self.project, time_spent=200)
		response = self._ship()
		self.assertEqual(Ship.objects.count(), 0)
		self.assertIn(
			"You need to upload or link your editor model before you can ship!",
			message_texts(response),
		)

	def test_cannot_ship_without_screenshot(self):
		self.project.image_url = ""
		self.project.save()
		make_journal(self.project, time_spent=200)
		response = self._ship()
		self.assertEqual(Ship.objects.count(), 0)
		self.assertIn(
			"You need to upload a screenshot of your project before you can ship!",
			message_texts(response),
		)

	def test_cannot_ship_without_unassigned_journals(self):
		response = self._ship()
		self.assertEqual(Ship.objects.count(), 0)
		self.assertIn(
			"Your project must have at least one journal to be shipped", message_texts(response)
		)

	def test_cannot_reship_while_ship_in_flight(self):
		make_ship(self.project, status=Ship.ShipStatus.T2_QUEUE)
		make_journal(self.project, time_spent=200)
		response = self._ship()
		self.assertEqual(Ship.objects.count(), 1)
		self.assertIn(
			"You cannot reship until your most recent ship has been finalized or rejected.",
			message_texts(response),
		)

	def test_reship_requires_119_new_minutes(self):
		make_ship(self.project, status=Ship.ShipStatus.FINALIZED)
		make_journal(self.project, time_spent=118)
		response = self._ship()
		self.assertEqual(Ship.objects.count(), 1)
		self.assertIn(
			"Can't ship again without at least 2 hours of work!", message_texts(response)
		)

	def test_reship_after_rejection_skips_the_two_hour_requirement(self):
		make_ship(self.project, status=Ship.ShipStatus.REJECTED)
		new_journal = make_journal(self.project, time_spent=5)
		self._ship()
		self.assertEqual(Ship.objects.count(), 2)
		new_ship = Ship.objects.order_by("-id").first()
		new_journal.refresh_from_db()
		self.assertEqual(new_journal.ship, new_ship)

	def test_resubmit_after_changes_requested_reuses_the_same_ship(self):
		ship = make_ship(self.project, status=Ship.ShipStatus.CHANGES_REQUESTED)
		response = self._ship()
		self.assertEqual(Ship.objects.count(), 1)
		ship.refresh_from_db()
		self.assertEqual(ship.status, Ship.ShipStatus.T1_QUEUE)
		self.assertIn(f'Resubmitted "{self.project.title}" for T1 review!', message_texts(response))

	def test_a_new_ship_is_refused_once_shipping_closes(self):
		with after_post_prep(1):
			make_journal(self.project, time_spent=200)
			response = self._ship()
			self.assertEqual(Ship.objects.count(), 0)
			self.assertTrue(any("shipping is closed" in m for m in message_texts(response)))

	def test_a_reship_after_rejection_is_refused_once_shipping_closes(self):
		with after_post_prep(1):
			make_ship(self.project, status=Ship.ShipStatus.REJECTED)
			make_journal(self.project, time_spent=200)
			self._ship()
			self.assertEqual(Ship.objects.count(), 1)

	def test_changes_requested_can_still_be_resubmitted_once_shipping_closes(self):
		with after_post_prep(1):
			ship = make_ship(self.project, status=Ship.ShipStatus.CHANGES_REQUESTED)
			response = self._ship()
			ship.refresh_from_db()
			self.assertEqual(ship.status, Ship.ShipStatus.T1_QUEUE)
			self.assertIn(f'Resubmitted "{self.project.title}" for T1 review!', message_texts(response))

	def test_the_project_page_offers_the_resubmit_once_shipping_closes(self):
		with after_post_prep(1):
			make_ship(self.project, status=Ship.ShipStatus.CHANGES_REQUESTED)
			response = self.client.get(reverse("project_detail", args=[self.project.id]))
			self.assertNotContains(response, "shipping is closed")
		with after_post_prep(1):
			Ship.objects.update(status=Ship.ShipStatus.FINALIZED)
			response = self.client.get(reverse("project_detail", args=[self.project.id]))
			self.assertContains(response, "shipping is closed")

	def test_no_new_projects_once_shipping_closes(self):
		with after_post_prep(1):
			before = Project.objects.count()
			response = self.client.post(
				reverse("create_project"), {"title": "Late", "description": "x"}, follow=True,
			)
			self.assertEqual(Project.objects.count(), before)
			self.assertIn("Atlantis is over, so new projects can't be started.", message_texts(response))
			page = self.client.get(reverse("projects"))
			self.assertEqual(page.context["create_blocked_label"], "closed")

	def test_resubmit_takes_lapses_logged_since(self):
		ship = make_ship(self.project, status=Ship.ShipStatus.CHANGES_REQUESTED)
		new_journal = make_journal(self.project, time_spent=5)
		self._ship()
		self.assertEqual(Ship.objects.count(), 1)
		new_journal.refresh_from_db()
		self.assertEqual(new_journal.ship, ship)

	def test_cannot_resubmit_a_returned_ship_with_every_lapse_deleted(self):
		ship = make_ship(self.project, status=Ship.ShipStatus.CHANGES_REQUESTED, journal_minutes=(60,))
		ship.journals.get().delete()
		response = self._ship()
		ship.refresh_from_db()
		self.assertEqual(ship.status, Ship.ShipStatus.CHANGES_REQUESTED)
		self.assertIn(
			"Your project must have at least one journal to be resubmitted", message_texts(response)
		)

	def test_resubmit_with_every_lapse_replaced(self):
		ship = make_ship(self.project, status=Ship.ShipStatus.CHANGES_REQUESTED, journal_minutes=(60,))
		ship.journals.get().delete()
		new_journal = make_journal(self.project, time_spent=5)
		self._ship()
		ship.refresh_from_db()
		new_journal.refresh_from_db()
		self.assertEqual(ship.status, Ship.ShipStatus.T1_QUEUE)
		self.assertEqual(new_journal.ship, ship)

	def test_resubmit_still_needs_the_checklist(self):
		ship = make_ship(self.project, status=Ship.ShipStatus.CHANGES_REQUESTED)
		self._ship(checklist={})
		ship.refresh_from_db()
		self.assertEqual(ship.status, Ship.ShipStatus.CHANGES_REQUESTED)

	def test_reship_after_rejection_still_needs_a_new_journal(self):
		make_ship(self.project, status=Ship.ShipStatus.REJECTED)
		response = self._ship()
		self.assertEqual(Ship.objects.count(), 1)
		self.assertIn(
			"Your project must have at least one journal to be shipped", message_texts(response)
		)

	def test_reship_with_121_new_minutes_succeeds(self):
		make_ship(self.project, status=Ship.ShipStatus.FINALIZED)
		new_journal = make_journal(self.project, time_spent=121)
		self._ship()
		self.assertEqual(Ship.objects.count(), 2)
		new_ship = Ship.objects.order_by("-id").first()
		new_journal.refresh_from_db()
		self.assertEqual(new_journal.ship, new_ship)

	def test_reship_only_claims_unassigned_journals(self):
		old_ship = make_ship(self.project, status=Ship.ShipStatus.REJECTED, journal_minutes=(200,))
		old_journal = old_ship.journals.get()
		make_journal(self.project, time_spent=150)
		self._ship()
		old_journal.refresh_from_db()
		self.assertEqual(old_journal.ship, old_ship)


class ReshipLimitTests(BaseTestCase):
	"""A project gets its first ship and two reships, then needs an override."""

	def setUp(self):
		super().setUp()
		self.user = make_user("shipper")
		self.project = make_project(self.user, shippable=True)
		self.client.force_login(self.user)

	def _ships(self, count, last_status=Ship.ShipStatus.FINALIZED):
		for index in range(count):
			status = last_status if index == count - 1 else Ship.ShipStatus.FINALIZED
			make_ship(self.project, status=status, journal_minutes=(60,))

	def _ship(self):
		make_journal(self.project, time_spent=200)
		return self.client.post(reverse("ship_project", args=[self.project.id]), ship_checklist())

	def _grant(self, user):
		self.client.force_login(user)
		response = self.client.post(reverse("grant_reship", args=[self.project.id]))
		self.client.force_login(self.user)
		return response

	def test_second_reship_is_allowed(self):
		self._ships(2)
		self._ship()
		self.assertEqual(self.project.ships.count(), 3)

	def test_third_reship_is_refused(self):
		self._ships(3)
		response = self._ship()
		self.assertEqual(self.project.ships.count(), 3)
		self.assertIn(RESHIP_LIMIT_MESSAGE, message_texts(response))

	def test_rejected_ships_count_towards_the_limit(self):
		self._ships(3, last_status=Ship.ShipStatus.REJECTED)
		self._ship()
		self.assertEqual(self.project.ships.count(), 3)

	def test_resubmitting_a_returned_ship_is_not_a_reship(self):
		self._ships(3, last_status=Ship.ShipStatus.CHANGES_REQUESTED)
		self._ship()
		self.assertEqual(self.project.ships.count(), 3)
		self.assertEqual(self.project.ships.latest("id").status, Ship.ShipStatus.T1_QUEUE)

	def test_projects_shipped_before_the_limit_are_not_limited(self):
		self.project.reship_limited = False
		self.project.save()
		self._ships(5)
		self._ship()
		self.assertEqual(self.project.ships.count(), 6)

	def test_book_explains_the_limit(self):
		self._ships(3)
		make_journal(self.project, time_spent=200)
		response = self.client.get(reverse("project_detail", args=[self.project.id]))
		self.assertFalse(response.context["can_ship"])
		self.assertEqual(response.context["ship_disabled_reason"], RESHIP_LIMIT_MESSAGE)

	def test_reviewer_lead_grants_exactly_one_more_ship(self):
		lead = grant_perms(make_user("lead", slack_id="U0LEAD"), "reviewer_lead")
		self._ships(3)
		self._grant(lead)
		self._ship()
		self.assertEqual(self.project.ships.count(), 4)
		self.project.ships.filter(status=Ship.ShipStatus.T1_QUEUE).update(status=Ship.ShipStatus.FINALIZED)
		self._ship()
		self.assertEqual(self.project.ships.count(), 4)

	def test_organizer_sees_and_uses_the_override(self):
		organizer = grant_perms(make_user("org", slack_id="U0ORG"), "organizer")
		self._ships(3)
		self.client.force_login(organizer)
		page = self.client.get(reverse("project_detail", args=[self.project.id]))
		self.assertContains(page, reverse("grant_reship", args=[self.project.id]))
		self._grant(organizer)
		self.project.refresh_from_db()
		self.assertEqual(self.project.extra_reships, 1)

	def test_override_is_not_granted_before_the_limit(self):
		lead = grant_perms(make_user("lead", slack_id="U0LEAD"), "reviewer_lead")
		self._ships(2)
		self._grant(lead)
		self.project.refresh_from_db()
		self.assertEqual(self.project.extra_reships, 0)

	def test_other_reviewers_cannot_override(self):
		reviewer = grant_perms(make_user("t2", slack_id="U0T2"), "t2_review", "t3_review")
		self._ships(3)
		self.client.force_login(reviewer)
		page = self.client.get(reverse("project_detail", args=[self.project.id]))
		self.assertNotContains(page, reverse("grant_reship", args=[self.project.id]))
		self._grant(reviewer)
		self.project.refresh_from_db()
		self.assertEqual(self.project.extra_reships, 0)


class ShipChecklistTests(BaseTestCase):
	"""The checklist between the button and the ship.

	The book won't let the button be pressed until every box is ticked, but the
	button is not the only way to post — so the gate is the view's, and these
	are about the view.
	"""

	def setUp(self):
		super().setUp()
		self.user = make_user("shipper")
		self.project = make_project(self.user, shippable=True)
		make_journal(self.project, time_spent=200)
		self.client.force_login(self.user)

	def _ship(self, data):
		return self.client.post(reverse("ship_project", args=[self.project.id]), data)

	def test_nothing_ticked_does_not_ship(self):
		response = self._ship({})
		self.assertEqual(Ship.objects.count(), 0)
		self.assertIn(
			"Go through the shipping checklist first",
			" ".join(message_texts(response)),
		)

	def test_one_missing_box_does_not_ship(self):
		data = ship_checklist()
		dropped = data["checklist"].pop()
		response = self._ship(data)
		self.assertEqual(Ship.objects.count(), 0)
		label = next(item["label"] for item in SHIP_CHECKLIST if item["key"] == dropped)
		self.assertIn(label, " ".join(message_texts(response)))

	def test_message_names_every_unticked_item(self):
		text = " ".join(message_texts(self._ship({})))
		for item in SHIP_CHECKLIST:
			self.assertIn(item["label"], text)

	def test_an_unrecognised_tick_is_not_a_tick(self):
		response = self._ship({"checklist": ["made_it_up"]})
		self.assertEqual(Ship.objects.count(), 0)
		self.assertIn(
			"Go through the shipping checklist first",
			" ".join(message_texts(response)),
		)

	def test_every_box_ticked_ships(self):
		self._ship(ship_checklist())
		self.assertEqual(Ship.objects.count(), 1)

	def test_the_checklist_is_on_the_project_page(self):
		response = self.client.get(reverse("project_detail", args=[self.project.id]))
		self.assertEqual(response.context["ship_checklist"], SHIP_CHECKLIST)
		for item in SHIP_CHECKLIST:
			self.assertContains(response, escape(item["label"]))

	def test_a_project_that_cannot_ship_gets_no_checklist(self):
		"""The slip posts the ship, so it only exists where the button is live."""
		self.project.locked = True
		self.project.save()
		response = self.client.get(reverse("project_detail", args=[self.project.id]))
		self.assertFalse(response.context["can_ship"])
		self.assertNotContains(response, 'id="slip-ship"')


class DebugOrganizerShipBypassTests(BaseTestCase):
	"""Organizers running with DEBUG on may ship with no journals and no time.

	Both halves are required — the bypass must stay shut for organizers in
	production and for ordinary users in development.
	"""

	def setUp(self):
		super().setUp()
		self.organizer = grant_perms(make_user("org"), "organizer")
		self.project = make_project(self.organizer, shippable=True)
		self.client.force_login(self.organizer)

	def _ship(self, project=None, checklist=None):
		project = project or self.project
		return self.client.post(
			reverse("ship_project", args=[project.id]),
			ship_checklist() if checklist is None else checklist,
		)

	@override_settings(DEBUG=True)
	def test_organizer_ships_with_no_journals_or_time(self):
		response = self._ship()
		self.assertIn(
			f'Successfully shipped project "{self.project.title}"!', message_texts(response)
		)
		ship = Ship.objects.get()
		self.assertEqual(ship.status, Ship.ShipStatus.T1_QUEUE)
		self.assertEqual(ship.journals.count(), 0)

	@override_settings(DEBUG=True)
	def test_organizer_reships_without_new_time(self):
		make_ship(self.project, status=Ship.ShipStatus.FINALIZED)
		self._ship()
		self.assertEqual(Ship.objects.count(), 2)

	@override_settings(DEBUG=True)
	def test_bypass_does_not_skip_printables_requirement(self):
		self.project.printablesUrl = ""
		self.project.save()
		response = self._ship()
		self.assertEqual(Ship.objects.count(), 0)
		self.assertIn("You need a printables URL to ship!", message_texts(response))

	@override_settings(DEBUG=True)
	def test_bypass_does_not_skip_locked_project(self):
		self.project.locked = True
		self.project.save()
		response = self._ship()
		self.assertEqual(Ship.objects.count(), 0)
		self.assertIn(
			"This project is locked. You cannot ship a locked project.", message_texts(response)
		)

	@override_settings(DEBUG=True)
	def test_bypass_does_not_skip_in_flight_ship_check(self):
		make_ship(self.project, status=Ship.ShipStatus.T2_QUEUE)
		response = self._ship()
		self.assertEqual(Ship.objects.count(), 1)
		self.assertIn(
			"You cannot reship until your most recent ship has been finalized or rejected.",
			message_texts(response),
		)

	@override_settings(DEBUG=False)
	def test_organizer_still_gated_without_debug(self):
		response = self._ship()
		self.assertEqual(Ship.objects.count(), 0)
		self.assertIn(
			"Your project must have at least one journal to be shipped", message_texts(response)
		)

	@override_settings(DEBUG=True)
	def test_non_organizer_still_gated_with_debug(self):
		user = make_user("plain", slack_id="U0PLAIN")
		project = make_project(user, shippable=True)
		self.client.force_login(user)
		response = self._ship(project)
		self.assertEqual(Ship.objects.count(), 0)
		self.assertIn(
			"Your project must have at least one journal to be shipped", message_texts(response)
		)

	@override_settings(DEBUG=True)
	def test_ship_button_enabled_for_organizer(self):
		response = self.client.get(reverse("project_detail", args=[self.project.id]))
		self.assertTrue(response.context["can_ship"])

	@override_settings(DEBUG=False)
	def test_ship_button_disabled_without_debug(self):
		response = self.client.get(reverse("project_detail", args=[self.project.id]))
		self.assertFalse(response.context["can_ship"])


class YswsEligibilityGateTests(BaseTestCase):
	"""Creating and shipping are claims on YSWS prizes, so HCA's answer decides.

	Anyone HCA has not verified — or has verified but ruled ineligible — is kept
	out of both, and told which of HCA's two doors to go through.
	"""

	INELIGIBLE = [
		("nothing submitted", "needs_submission", None, "Verify your identity"),
		("under review", "pending", None, "still reviewing your identity"),
		("turned down", "ineligible", False, "couldn't verify your identity"),
		("never told", "", None, "Verify your identity"),
		("verified but not eligible", "verified", False, "isn't eligible for YSWS"),
	]

	def _login(self, status, eligible, username="gated"):
		user = make_user(username, verification_status=status, ysws_eligible=eligible)
		self.client.force_login(user)
		return user

	def _create(self):
		return self.client.post(
			reverse("create_project"),
			{"title": "New Project", "description": "Something cool.", "printables_url": ""},
		)

	def test_ineligible_cannot_create_project(self):
		for label, status, eligible, fragment in self.INELIGIBLE:
			with self.subTest(label=label):
				Project.objects.all().delete()
				cache.clear()
				self._login(status, eligible, username=f"gated-create-{status}")
				response = self._create()
				self.assertEqual(Project.objects.count(), 0)
				self.assertTrue(
					any(fragment in text for text in message_texts(response)),
					message_texts(response),
				)

	def test_ineligible_cannot_ship(self):
		for label, status, eligible, fragment in self.INELIGIBLE:
			with self.subTest(label=label):
				cache.clear()
				user = self._login(status, eligible, username=f"gated-ship-{status}")
				project = make_project(user, shippable=True)
				make_journal(project, time_spent=200)
				response = self.client.post(
					reverse("ship_project", args=[project.id]), ship_checklist()
				)
				self.assertEqual(Ship.objects.count(), 0)
				self.assertTrue(
					any(fragment in text for text in message_texts(response)),
					message_texts(response),
				)

	def test_ineligible_owner_gets_the_reason_on_the_ship_button(self):
		user = self._login("pending", None)
		project = make_project(user, shippable=True)
		make_journal(project, time_spent=200)
		response = self.client.get(reverse("project_detail", args=[project.id]))
		self.assertFalse(response.context["can_ship"])
		self.assertIn("still reviewing your identity", response.context["ship_disabled_reason"])

	def test_ineligible_shelf_offers_no_create_form(self):
		self._login("needs_submission", None)
		response = self.client.get(reverse("projects"))
		self.assertIn("Verify your identity", response.context["create_blocked_reason"])
		self.assertNotIn(reverse("create_project"), response.content.decode())

	def test_eligible_shelf_offers_the_create_form(self):
		self.client.force_login(make_user("eligible"))
		response = self.client.get(reverse("projects"))
		self.assertEqual(response.context["create_blocked_reason"], "")
		self.assertIn(reverse("create_project"), response.content.decode())

	def test_verified_with_no_verdict_yet_is_let_through(self):
		"""HCA fills ysws_eligible in when it decides; only a definite no shuts
		the door."""
		self._login("verified", None)
		self.assertEqual(self._create().status_code, 302)
		self.assertEqual(Project.objects.count(), 1)

	def test_stale_no_is_rechecked_against_hca(self):
		"""A verification approved since login must not need a fresh login."""
		user = self._login("pending", None)

		def approve(profile):
			profile.save_verification("verified", True)

		with patch("atlantis_site.views.helpers.refresh_verification", side_effect=approve) as refresh:
			response = self._create()

		refresh.assert_called_once()
		self.assertEqual(Project.objects.count(), 1)
		user.hackclub_profile.refresh_from_db()
		self.assertTrue(user.hackclub_profile.is_ysws_eligible)

	def test_recheck_is_throttled_per_user(self):
		self._login("pending", None)
		with patch("atlantis_site.views.helpers.refresh_verification") as refresh:
			self.client.get(reverse("projects"))
			self.client.get(reverse("projects"))
		self.assertEqual(refresh.call_count, 1)

	def test_unreachable_hca_leaves_the_stored_answer_standing(self):
		self._login("pending", None)
		with patch(
			"atlantis_site.views.helpers.refresh_verification",
			side_effect=IdentityUnavailable("hca down"),
		):
			response = self._create()
		self.assertEqual(Project.objects.count(), 0)
		self.assertTrue(
			any("still reviewing" in text for text in message_texts(response)),
			message_texts(response),
		)


class AddressGateTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		cache.clear()
		self.user = make_user("addressless")
		self.client.force_login(self.user)

	def _create(self):
		return self.client.post(
			reverse("create_project"),
			{"title": "New Project", "description": "Something cool.", "printables_url": ""},
		)

	def test_no_address_cannot_create(self):
		self.fetch_addresses_mock.return_value = []
		response = self._create()
		self.assertEqual(Project.objects.count(), 0)
		self.assertIn("Add an address on HCA to ship", message_texts(response))

	def test_address_without_street_or_country_does_not_count(self):
		self.fetch_addresses_mock.return_value = [{"id": "adr_1", "city": "Shelburne"}]
		self._create()
		self.assertEqual(Project.objects.count(), 0)

	def test_unreachable_hca_blocks_creation(self):
		self.fetch_addresses_mock.side_effect = AddressUnavailable("hca down")
		response = self._create()
		self.assertEqual(Project.objects.count(), 0)
		self.assertTrue(
			any("Couldn't reach Hack Club" in text for text in message_texts(response)),
			message_texts(response),
		)

	def test_projects_page_disables_add_button(self):
		self.fetch_addresses_mock.return_value = []
		response = self.client.get(reverse("projects"))
		self.assertContains(response, "Add an address on HCA to ship")
		self.assertNotContains(response, 'id="createProjectModal"')

	def test_no_address_cannot_ship(self):
		project = make_project(self.user, shippable=True)
		make_journal(project, time_spent=200)
		self.fetch_addresses_mock.return_value = []
		response = self.client.post(reverse("ship_project", args=[project.id]), ship_checklist())
		self.assertEqual(Ship.objects.count(), 0)
		self.assertIn("Add an address on HCA to ship", message_texts(response))

	def test_ship_button_shows_the_reason(self):
		project = make_project(self.user, shippable=True)
		make_journal(project, time_spent=200)
		self.fetch_addresses_mock.return_value = []
		response = self.client.get(reverse("project_detail", args=[project.id]))
		self.assertFalse(response.context["can_ship"])
		self.assertContains(response, "Add an address on HCA to ship")

	def test_address_added_later_is_picked_up_immediately(self):
		self.fetch_addresses_mock.return_value = []
		self._create()
		cache.clear()  # the create rate limit, not the address answer
		self.fetch_addresses_mock.return_value = [{"line_1": "1 Main St", "country": "US"}]
		self._create()
		self.assertEqual(Project.objects.count(), 1)

	def test_yes_is_cached(self):
		self.client.get(reverse("projects"))
		self.client.get(reverse("projects"))
		self.assertEqual(self.fetch_addresses_mock.call_count, 1)


class UpdateEditorModelTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		self.user = make_user("modeler")
		self.project = make_project(self.user)
		self.client.force_login(self.user)

	def _update(self, project=None, **data):
		project = project or self.project
		return self.client.post(reverse("update_editor_model", args=[project.id]), data)

	def test_link_from_supported_editor_saved(self):
		response = self._update(editor_model_link=VALID_EDITOR_LINK)
		self.assertIn("Editor model updated successfully.", message_texts(response))
		self.project.refresh_from_db()
		self.assertEqual(self.project.editor_model_url, VALID_EDITOR_LINK)

	def test_link_must_be_http(self):
		self._update(editor_model_link="ftp://cad.onshape.com/doc")
		self.project.refresh_from_db()
		self.assertEqual(self.project.editor_model_url, "")

	def test_link_from_unsupported_editor_rejected(self):
		response = self._update(editor_model_link="https://example.com/model")
		self.project.refresh_from_db()
		self.assertEqual(self.project.editor_model_url, "")
		self.assertTrue(any("Unsupported editor model link" in m for m in message_texts(response)))

	def test_requires_file_or_link(self):
		response = self._update()
		self.assertIn(
			"Upload a file or provide a link for the editor model.", message_texts(response)
		)

	def test_locked_project_rejected(self):
		self.project.locked = True
		self.project.save()
		self._update(editor_model_link=VALID_EDITOR_LINK)
		self.project.refresh_from_db()
		self.assertEqual(self.project.editor_model_url, "")

	def test_not_owner_404(self):
		other_project = make_project(make_user("other"))
		self.assertEqual(
			self._update(project=other_project, editor_model_link=VALID_EDITOR_LINK).status_code,
			404,
		)

	@override_settings(ALLOW_JOURNALING=False)
	def test_file_uploads_disabled_when_journaling_off(self):
		from django.core.files.uploadedfile import SimpleUploadedFile
		response = self._update(editor_model_file=SimpleUploadedFile("part.f3d", b"data"))
		self.assertIn("File uploads are currently disabled.", message_texts(response))
		self.project.refresh_from_db()
		self.assertEqual(self.project.editor_model_url, "")

	@override_settings(ALLOW_JOURNALING=True)
	def test_file_upload_saved_to_storage(self):
		from django.core.files.uploadedfile import SimpleUploadedFile
		response = self._update(editor_model_file=SimpleUploadedFile("part.f3d", b"fusion data"))
		self.assertIn("Editor model updated successfully.", message_texts(response))
		self.project.refresh_from_db()
		# Stored as a private-bucket object key, not a public URL.
		self.assertTrue(self.project.editor_model_url.startswith("editor_models/"))
		self.assertTrue(self.project.editor_model_url.endswith(".f3d"))

	@override_settings(ALLOW_JOURNALING=True)
	def test_zip_file_upload_saved_to_storage(self):
		from django.core.files.uploadedfile import SimpleUploadedFile
		response = self._update(editor_model_file=SimpleUploadedFile("project.ZIP", b"PK\x03\x04"))
		self.assertIn("Editor model updated successfully.", message_texts(response))
		self.project.refresh_from_db()
		self.assertTrue(self.project.editor_model_url.startswith("editor_models/"))
		self.assertTrue(self.project.editor_model_url.endswith(".zip"))
		# An archive doesn't say which editor made it.
		self.assertIsNone(self.project.editor_name)

	@override_settings(ALLOW_JOURNALING=True)
	def test_unsupported_file_extension_rejected(self):
		from django.core.files.uploadedfile import SimpleUploadedFile
		response = self._update(editor_model_file=SimpleUploadedFile("part.stl", b"data"))
		self.assertTrue(any("Unsupported editor model file" in m for m in message_texts(response)))
		self.project.refresh_from_db()
		self.assertEqual(self.project.editor_model_url, "")

	@override_settings(ALLOW_JOURNALING=True)
	def test_fragment_or_query_cannot_smuggle_extension(self):
		from django.core.files.uploadedfile import SimpleUploadedFile
		# Read as a URL these end in .f3d, but they would be stored as .html.
		for name in ("part.f3d#.html", "part.f3d?.svg", "part.zip#.xhtml"):
			with self.subTest(name=name):
				response = self._update(editor_model_file=SimpleUploadedFile(name, b"<script>alert(1)</script>"))
				self.assertTrue(any("Unsupported editor model file" in m for m in message_texts(response)))
				self.project.refresh_from_db()
				self.assertEqual(self.project.editor_model_url, "")

	@override_settings(ALLOW_JOURNALING=True)
	def test_oversized_file_rejected(self):
		from django.core.files.uploadedfile import SimpleUploadedFile
		# A real 500MB upload is too heavy for a test, so the size check is
		# stubbed and only the limit it is asked about is asserted.
		with patch("atlantis_site.views.client.projects.validate_file_size", return_value=False) as validate:
			response = self._update(editor_model_file=SimpleUploadedFile("part.f3d", b"data"))
		self.assertEqual(validate.call_args.args[1], 500)
		self.assertIn("Editor model file too large. Max 500MB.", message_texts(response))

	def test_direct_link_to_a_source_file_accepted(self):
		"""Solidworks and FreeCAD have no share domain, so a direct link is the
		only link those two can offer — the admin form has always taken one."""
		link = "https://files.example.com/assembly.sldasm"
		response = self._update(editor_model_link=link)
		self.assertIn("Editor model updated successfully.", message_texts(response))
		self.project.refresh_from_db()
		self.assertEqual(self.project.editor_model_url, link)

	def test_direct_link_to_an_archive_accepted(self):
		link = "https://files.example.com/project.zip"
		self._update(editor_model_link=link)
		self.project.refresh_from_db()
		self.assertEqual(self.project.editor_model_url, link)

	def test_link_replaces_an_existing_link(self):
		self.project.editor_model_url = VALID_EDITOR_LINK
		self.project.save()
		newer = "https://cad.onshape.com/documents/newer"
		self._update(editor_model_link=newer)
		self.project.refresh_from_db()
		self.assertEqual(self.project.editor_model_url, newer)

	@override_settings(ALLOW_JOURNALING=True)
	def test_file_replaces_an_existing_link(self):
		from django.core.files.uploadedfile import SimpleUploadedFile
		self.project.editor_model_url = VALID_EDITOR_LINK
		self.project.save()
		self._update(editor_model_file=SimpleUploadedFile("part.f3d", b"fusion data"))
		self.project.refresh_from_db()
		self.assertTrue(self.project.editor_model_url.startswith("editor_models/"))

	def test_clear_removes_the_model(self):
		self.project.editor_model_url = VALID_EDITOR_LINK
		self.project.save()
		response = self._update(clear="1")
		self.assertIn("Editor model removed.", message_texts(response))
		self.project.refresh_from_db()
		self.assertEqual(self.project.editor_model_url, "")

	def test_clear_wins_over_the_fields_submitted_beside_it(self):
		"""Remove is a submit button on the form carrying the other two fields."""
		self.project.editor_model_url = VALID_EDITOR_LINK
		self.project.save()
		self._update(clear="1", editor_model_link="https://cad.onshape.com/documents/other")
		self.project.refresh_from_db()
		self.assertEqual(self.project.editor_model_url, "")

	def test_clear_with_nothing_set_is_refused(self):
		response = self._update(clear="1")
		self.assertIn("There is no editor model to remove.", message_texts(response))

	def test_clear_on_locked_project_refused(self):
		self.project.editor_model_url = VALID_EDITOR_LINK
		self.project.locked = True
		self.project.save()
		self._update(clear="1")
		self.project.refresh_from_db()
		self.assertEqual(self.project.editor_model_url, VALID_EDITOR_LINK)

	@override_settings(ALLOW_JOURNALING=True)
	def test_a_shapr3d_file_uploads_and_names_its_editor(self):
		from django.core.files.uploadedfile import SimpleUploadedFile
		response = self._update(editor_model_file=SimpleUploadedFile("design.shapr", b"data"))
		self.assertIn("Editor model updated successfully.", message_texts(response))
		self.project.refresh_from_db()
		self.assertTrue(self.project.editor_model_url.startswith("editor_models/"))
		self.assertTrue(self.project.editor_model_url.endswith(".shapr"))
		self.assertEqual(self.project.editor_name, "Shapr3D")

	def test_shapr3d_is_in_the_picker_and_named_on_the_page(self):
		import re
		self.project.editor_model_url = VALID_EDITOR_LINK
		self.project.save()
		html = self.client.get(
			reverse("project_detail", args=[self.project.id])
		).content.decode()
		accept = re.search(r'name="editor_model_file"[^>]*accept="([^"]*)"', html).group(1)
		self.assertIn(".shapr", accept)
		self.assertIn("Shapr3D", html)

	def test_clear_on_someone_elses_project_404s(self):
		other = make_project(make_user("other"), editor_model_url=VALID_EDITOR_LINK)
		self.assertEqual(self._update(project=other, clear="1").status_code, 404)
		other.refresh_from_db()
		self.assertEqual(other.editor_model_url, VALID_EDITOR_LINK)


@override_settings(ALLOW_JOURNALING=True)
class UpdateProjectImageTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		self.user = make_user("screenshotter")
		self.project = make_project(self.user)
		self.client.force_login(self.user)

	def _update(self, project=None, **data):
		project = project or self.project
		return self.client.post(reverse("update_project_image", args=[project.id]), data)

	def test_screenshot_saved_to_images_prefix(self):
		response = self._update(image=image_upload())
		self.assertIn("Screenshot updated successfully.", message_texts(response))
		self.project.refresh_from_db()
		# Stored as a private-bucket object key, not a public URL.
		self.assertTrue(self.project.image_url.startswith("images/"))
		self.assertTrue(self.project.image_url.endswith(".png"))

	def test_redirects_to_projects_by_default(self):
		self.assertRedirects(self._update(image=image_upload()), reverse("projects"))

	def test_redirects_to_detail_when_asked(self):
		response = self._update(image=image_upload(), next="detail")
		self.assertRedirects(response, reverse("project_detail", args=[self.project.id]))

	def test_requires_a_file(self):
		response = self._update()
		self.assertIn("Choose a screenshot to upload.", message_texts(response))
		self.project.refresh_from_db()
		self.assertEqual(self.project.image_url, "")

	def test_non_image_rejected(self):
		response = self._update(image=stl_upload("shot.png"))
		self.assertIn(
			"Uploaded image must be a valid PNG, JPEG, GIF, or WEBP file.", message_texts(response)
		)
		self.project.refresh_from_db()
		self.assertEqual(self.project.image_url, "")

	def test_oversized_image_rejected(self):
		from django.core.files.uploadedfile import SimpleUploadedFile
		big = SimpleUploadedFile("shot.png", b"\0" * (5 * 1024 * 1024 + 1), content_type="image/png")
		response = self._update(image=big)
		self.assertIn("Max file size for images is 5MB.", message_texts(response))
		self.project.refresh_from_db()
		self.assertEqual(self.project.image_url, "")

	def test_locked_project_rejected(self):
		self.project.locked = True
		self.project.save()
		self._update(image=image_upload())
		self.project.refresh_from_db()
		self.assertEqual(self.project.image_url, "")

	def test_not_owner_404(self):
		other_project = make_project(make_user("other"))
		self.assertEqual(self._update(project=other_project, image=image_upload()).status_code, 404)

	def test_get_not_allowed(self):
		response = self.client.get(reverse("update_project_image", args=[self.project.id]))
		self.assertEqual(response.status_code, 405)

	@override_settings(ALLOW_JOURNALING=False)
	def test_uploads_disabled_when_journaling_off(self):
		response = self._update(image=image_upload())
		self.assertIn("File uploads are currently disabled.", message_texts(response))
		self.project.refresh_from_db()
		self.assertEqual(self.project.image_url, "")


class FollowProjectTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		self.user = make_user("follower")
		self.owner = make_user("owner")
		self.project = make_project(self.owner)
		self.client.force_login(self.user)

	def _follow(self, project=None):
		project = project or self.project
		return self.client.post(reverse("follow_project", args=[project.id]))

	def _unfollow(self, project=None):
		project = project or self.project
		return self.client.post(reverse("unfollow_project", args=[project.id]))

	def test_follow_adds_user(self):
		response = self._follow()
		self.assertTrue(self.project.followers.filter(pk=self.user.pk).exists())
		self.assertTrue(any("now following" in m for m in message_texts(response)))

	def test_unfollow_removes_user(self):
		self.project.followers.add(self.user)
		response = self._unfollow()
		self.assertFalse(self.project.followers.filter(pk=self.user.pk).exists())
		self.assertTrue(any("unfollowed" in m for m in message_texts(response)))

	def test_cannot_follow_own_project(self):
		self.client.force_login(self.owner)
		self._follow()
		self.assertFalse(self.project.followers.filter(pk=self.owner.pk).exists())

	def test_cannot_follow_locked_project(self):
		locked = make_project(self.owner, locked=True)
		self.assertEqual(self._follow(locked).status_code, 403)

	def test_get_request_not_allowed(self):
		self.assertEqual(self.client.get(reverse("follow_project", args=[self.project.id])).status_code, 405)

	def test_detail_reports_follow_state(self):
		response = self.client.get(reverse("project_detail", args=[self.project.id]))
		self.assertFalse(response.context["is_following"])
		self.project.followers.add(self.user)
		response = self.client.get(reverse("project_detail", args=[self.project.id]))
		self.assertTrue(response.context["is_following"])

	def test_detail_reports_follower_count(self):
		response = self.client.get(reverse("project_detail", args=[self.project.id]))
		self.assertEqual(response.context["follower_count"], 0)
		self.project.followers.add(self.user, make_user("other_follower"))
		response = self.client.get(reverse("project_detail", args=[self.project.id]))
		self.assertEqual(response.context["follower_count"], 2)


@override_settings(ALLOW_JOURNALING=True)
class FollowerNotificationTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		self.owner = make_user("owner")
		self.follower = make_user("follower")
		self.project = make_project(self.owner, shippable=True)
		self.project.followers.add(self.follower)
		self.client.force_login(self.owner)

	@patch("atlantis_site.views.client.projects.notify_followers")
	def test_journal_creation_notifies_followers(self, mock_notify):
		self.client.post(
			reverse("create_journal", args=[self.project.id]),
			{
				"lookout_timelapses": [str(make_lookout(self.project, minutes=60).pk)],
				"title": "Update",
				"image": image_upload(),
				"STL": stl_upload(),
			},
		)
		self.assertEqual(Journal.objects.count(), 1)
		mock_notify.assert_called_once()
		args = mock_notify.call_args.args
		self.assertEqual(args[1], self.project)
		self.assertIn("new journal entry", args[2])

	@patch("atlantis_site.views.client.projects.notify_followers")
	def test_ship_notifies_followers(self, mock_notify):
		make_journal(self.project, time_spent=200)
		self.client.post(reverse("ship_project", args=[self.project.id]), ship_checklist())
		self.assertEqual(Ship.objects.count(), 1)
		mock_notify.assert_called_once()
		args = mock_notify.call_args.args
		self.assertEqual(args[1], self.project)
		self.assertIn("shipped", args[2])

	@patch("atlantis_site.views.helpers.send_slack_dm")
	def test_notify_followers_dms_followers_with_project_link(self, mock_dm):
		from django.test import RequestFactory

		from atlantis_site.views.helpers import notify_followers

		self.project.followers.add(self.owner)
		request = RequestFactory().get("/")
		notify_followers(request, self.project, "hello")

		expected_url = request.build_absolute_uri(
			reverse("project_detail", args=[self.project.id])
		)
		mock_dm.assert_called_once_with(f"hello {expected_url}", self.follower.hackclub_profile.slack_id)


class ServeMediaTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		self.user = make_user("viewer")
		self.client.force_login(self.user)

	def _store(self, key, content=b"filedata"):
		from django.core.files.base import ContentFile
		from django.core.files.storage import default_storage
		return default_storage.save(key, ContentFile(content))

	def test_streams_stored_object(self):
		key = self._store("images/abc.png", b"pngbytes")
		response = self.client.get(reverse("serve_media", args=[key]))
		self.assertEqual(response.status_code, 200)
		self.assertEqual(b"".join(response.streaming_content), b"pngbytes")
		self.assertEqual(response["Content-Type"], "image/png")
		self.assertNotIn("attachment", response.get("Content-Disposition", ""))

	def test_non_image_is_served_as_download(self):
		for key in ("editor_models/abc.html", "editor_models/abc.svg", "editor_models/abc.f3d", "models/abc.stl"):
			with self.subTest(key=key):
				key = self._store(key, b"<script>alert(1)</script>")
				response = self.client.get(reverse("serve_media", args=[key]))
				self.assertEqual(response.status_code, 200)
				self.assertEqual(response["Content-Type"], "application/octet-stream")
				self.assertTrue(response["Content-Disposition"].startswith("attachment"))
				self.assertIn("sandbox", response["Content-Security-Policy"])

	def test_requires_login(self):
		self.client.logout()
		response = self.client.get(reverse("serve_media", args=["images/abc.png"]))
		self.assertEqual(response.status_code, 302)

	def test_missing_key_returns_404(self):
		response = self.client.get(reverse("serve_media", args=["images/nope.png"]))
		self.assertEqual(response.status_code, 404)

	def test_rejects_disallowed_prefix(self):
		self._store("secrets/private.txt", b"secret")
		response = self.client.get(reverse("serve_media", args=["secrets/private.txt"]))
		self.assertEqual(response.status_code, 404)

	def test_rejects_path_traversal(self):
		response = self.client.get("/media/images/../secrets/x")
		self.assertEqual(response.status_code, 404)
