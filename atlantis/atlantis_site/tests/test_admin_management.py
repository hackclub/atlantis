import csv
import io
import os
from datetime import datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.contrib.auth.models import Group
from django.test import override_settings
from django.urls import reverse

from ..models import (
	AuditLog,
	Item,
	Journal,
	Order,
	Project,
	Ship,
	T1,
	T2,
	T3,
	TimelapseReview,
)
from ..views.admin import management as management_views
from .base import (
	VALID_PRINTABLES_URL,
	VALID_R2_URL,
	BaseTestCase,
	User,
	approve_timelapse,
	grant_perms,
	make_journal,
	make_project,
	make_ship,
	make_timelapse,
	make_user,
	message_texts,
)

DEFAULT_PFP_ENV = {"DEFAULT_PFP": "https://example.com/default.png"}


class OrganizerOnlyAccessTests(BaseTestCase):
	def _urls(self):
		return [
			reverse("users"),
			reverse("manage_projects"),
			reverse("audit_log"),
			reverse("metrics"),
		]

	@patch.dict(os.environ, DEFAULT_PFP_ENV)
	def test_non_organizers_redirected(self):
		users = [
			make_user("pleb"),
			grant_perms(make_user("t1"), "t1_review"),
			grant_perms(make_user("fulfiller"), "fulfillment"),
		]
		for user in users:
			self.client.force_login(user)
			for url in self._urls():
				with self.subTest(user=user.username, url=url):
					self.assertEqual(self.client.get(url).status_code, 302)

	@patch.dict(os.environ, DEFAULT_PFP_ENV)
	def test_organizer_allowed(self):
		self.client.force_login(grant_perms(make_user("organizer"), "organizer"))
		for url in self._urls():
			with self.subTest(url=url):
				self.assertEqual(self.client.get(url).status_code, 200)


class AdminDashAccessTests(BaseTestCase):
	def test_any_staff_perm_grants_access(self):
		for codename in ("organizer", "fulfillment", "t1_review", "t2_review", "t3_review"):
			user = grant_perms(make_user(f"dash_{codename}"), codename)
			self.client.force_login(user)
			with self.subTest(perm=codename):
				self.assertEqual(self.client.get(reverse("admin_dash")).status_code, 200)

	def test_regular_user_redirected(self):
		self.client.force_login(make_user("pleb"))
		self.assertEqual(self.client.get(reverse("admin_dash")).status_code, 302)


@patch.dict(os.environ, DEFAULT_PFP_ENV)
class UsersViewTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		self.organizer = grant_perms(make_user("organizer", slack_username="The Organizer"), "organizer")
		self.client.force_login(self.organizer)

	def test_lists_all_users(self):
		make_user("alice", slack_username="alice-slack")
		response = self.client.get(reverse("users"))
		usernames = [u.username for u in response.context["users"]]
		self.assertIn("alice", usernames)
		self.assertIn("organizer", usernames)

	def test_search_by_slack_username(self):
		make_user("alice", slack_username="alice-slack")
		make_user("bob", slack_username="bob-slack")
		response = self.client.get(reverse("users"), {"q": "alice"})
		usernames = [u.username for u in response.context["users"]]
		self.assertEqual(usernames, ["alice"])

	@patch.object(management_views, "ADMIN_PAGE_SIZE", 2)
	def test_paginates_and_keeps_the_search_in_the_links(self):
		for name in ("alice-1", "alice-2", "alice-3"):
			make_user(name, slack_username=f"{name}-slack")
		response = self.client.get(reverse("users"), {"q": "alice"})
		self.assertEqual(len(response.context["users"]), 2)
		self.assertContains(response, 'href="?q=alice&amp;page=2"')
		self.assertContains(response, "3 users")

		second = self.client.get(reverse("users"), {"q": "alice", "page": 2})
		self.assertEqual([u.username for u in second.context["users"]], ["alice-3"])
		self.assertContains(second, 'href="?q=alice&amp;page=1"')
		self.assertNotContains(second, "page=3")

	def test_a_single_page_draws_no_pager(self):
		response = self.client.get(reverse("users"))
		self.assertNotContains(response, 'class="pagination"')

	def test_role_filter_lists_only_holders(self):
		grant_perms(make_user("baller"), "baller")
		make_user("pleb")
		response = self.client.get(reverse("users"), {"role": "baller"})
		self.assertEqual([u.username for u in response.context["users"]], ["baller"])

	def test_unknown_role_is_ignored(self):
		make_user("pleb")
		response = self.client.get(reverse("users"), {"role": "nonsense"})
		self.assertIn("pleb", [u.username for u in response.context["users"]])
		self.assertEqual(response.context["role"], "")


class EditUserTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		self.organizer = grant_perms(make_user("organizer"), "organizer")
		self.client.force_login(self.organizer)
		self.target = make_user("target", layers=5)
		self.group = Group.objects.create(name="Reviewers")

	def _edit(self, **overrides):
		data = {
			"editSub": "target",
			"editEmail": "target@example.com",
			"editFirstName": "Tar",
			"editLastName": "Get",
			"editUsername": "target-slack",
			"editSlackId": "U0TARGET",
			"editSlackPfpUrl": "",
			"editLayers": "5",
		}
		data.update(overrides)
		return self.client.post(reverse("edit_user", args=[self.target.id]), data)

	def test_updates_user_and_profile(self):
		self._edit(editEmail="new@example.com", editUsername="new-slack", editLayers="77")
		self.target.refresh_from_db()
		profile = self.target.hackclub_profile
		profile.refresh_from_db()

		self.assertEqual(self.target.email, "new@example.com")
		self.assertEqual(profile.slack_username, "new-slack")
		self.assertEqual(profile.layers, 77)
		self.assertTrue(AuditLog.objects.filter(action="edit_user").exists())

	def test_invalid_layers_ignored(self):
		self._edit(editLayers="not-a-number")
		self.target.hackclub_profile.refresh_from_db()
		self.assertEqual(self.target.hackclub_profile.layers, 5)

	def test_groups_grant_staff_status(self):
		self._edit(groups=[str(self.group.id)])
		self.target.refresh_from_db()
		self.assertTrue(self.target.is_staff)
		self.assertEqual(list(self.target.groups.all()), [self.group])

	def test_removing_groups_revokes_staff_status(self):
		self.target.groups.add(self.group)
		self.target.is_staff = True
		self.target.save()

		self._edit()
		self.target.refresh_from_db()
		self.assertFalse(self.target.is_staff)
		self.assertEqual(self.target.groups.count(), 0)

	def test_superuser_without_groups_stays_staff(self):
		self.target.is_superuser = True
		self.target.is_staff = True
		self.target.save()

		self._edit()
		self.target.refresh_from_db()
		self.assertTrue(self.target.is_staff)

	def test_direct_permissions_keep_staff_status(self):
		grant_perms(self.target, "timelapse_review")
		self.target.is_staff = True
		self.target.save()

		self._edit()
		self.target.refresh_from_db()
		self.assertTrue(self.target.is_staff)

	def test_valid_pfp_url_updated(self):
		self._edit(editSlackPfpUrl="https://example.com/new-pfp.png")
		self.target.hackclub_profile.refresh_from_db()
		self.assertEqual(
			self.target.hackclub_profile.slack_pfp_url, "https://example.com/new-pfp.png"
		)

	def test_invalid_pfp_url_keeps_previous(self):
		self.image_url_mocks["management"].return_value = False
		self._edit(editSlackPfpUrl="https://example.com/broken")
		self.target.hackclub_profile.refresh_from_db()
		self.assertEqual(self.target.hackclub_profile.slack_pfp_url, "https://example.com/pfp.png")

	def test_unknown_user_404(self):
		response = self.client.post(reverse("edit_user", args=[99999]), {})
		self.assertEqual(response.status_code, 404)


@patch.dict(os.environ, DEFAULT_PFP_ENV)
class BanUserTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		self.organizer = grant_perms(make_user("organizer"), "organizer")
		self.target = make_user("target")

	def _ban(self, banned="1", user=None):
		self.client.force_login(self.organizer)
		return self.client.post(reverse("set_user_ban", args=[(user or self.target).id]), {"banned": banned})

	def _banned(self, user=None):
		profile = (user or self.target).hackclub_profile
		profile.refresh_from_db()
		return profile.banned

	def test_ban_and_unban(self):
		self._ban("1")
		self.assertTrue(self._banned())
		self.assertTrue(AuditLog.objects.filter(action="ban_user").exists())

		self._ban("0")
		self.assertFalse(self._banned())
		self.assertTrue(AuditLog.objects.filter(action="unban_user").exists())

	def test_staff_cannot_be_banned(self):
		other = grant_perms(make_user("other-organizer"), "organizer")
		self._ban("1", user=other)
		self.assertFalse(self._banned(other))

	def test_requires_organizer(self):
		self.client.force_login(make_user("pleb"))
		self.client.post(reverse("set_user_ban", args=[self.target.id]), {"banned": "1"})
		self.assertFalse(self._banned())

	def test_banned_user_sees_ban_screen_everywhere(self):
		self._ban("1")
		self.client.force_login(self.target)
		for url in (reverse("dashboard"), reverse("projects"), reverse("explore"), reverse("shop")):
			response = self.client.get(url)
			self.assertEqual(response.status_code, 403)
			self.assertContains(response, "You have been banned from Atlantis", status_code=403)

	def test_banned_user_cannot_create_project_or_journal(self):
		project = make_project(self.target)
		self._ban("1")
		self.client.force_login(self.target)

		self.client.post(reverse("create_project"), {"title": "New", "description": "x"})
		self.assertEqual(Project.objects.filter(owner=self.target).count(), 1)

		self.client.post(reverse("create_journal", args=[project.id]), {"text": "hi"})
		self.assertFalse(Journal.objects.filter(project=project).exists())

	def test_banned_user_can_log_out(self):
		self._ban("1")
		self.client.force_login(self.target)
		response = self.client.post(reverse("logout"))
		self.assertEqual(response.status_code, 302)
		self.assertNotIn("_auth_user_id", self.client.session)

	def test_unbanned_user_gets_through(self):
		self.client.force_login(self.target)
		response = self.client.get(reverse("projects"))
		self.assertNotContains(response, "You have been banned from Atlantis")


@patch.dict(os.environ, DEFAULT_PFP_ENV)
class ManageProjectsTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		self.organizer = grant_perms(make_user("organizer"), "organizer")
		self.client.force_login(self.organizer)
		self.owner = make_user("owner", slack_username="owner-slack")

	def test_lists_all_projects_including_deleted(self):
		make_project(self.owner, title="Alive")
		make_project(self.owner, title="Dead", deleted=True)
		response = self.client.get(reverse("manage_projects"))
		self.assertEqual(len(response.context["projects"]), 2)

	def test_edit_prefills_the_canonical_printables_link(self):
		make_project(self.owner,
			printablesUrl="http://www.printables.com/cs/model/1939421-cool-thing/files")
		response = self.client.get(reverse("manage_projects"))
		self.assertContains(
			response, 'data-printables-url="https://www.printables.com/model/1939421-cool-thing"'
		)

	def test_search_by_title(self):
		make_project(self.owner, title="Benchy Boat")
		make_project(self.owner, title="Calibration Cube")
		response = self.client.get(reverse("manage_projects"), {"q": "benchy"})
		self.assertEqual([p.title for p in response.context["projects"]], ["Benchy Boat"])

	def test_search_by_owner_slack_username(self):
		make_project(self.owner, title="Owned")
		other = make_user("other", slack_username="unrelated")
		make_project(other, title="Other project")
		response = self.client.get(reverse("manage_projects"), {"q": "owner-slack"})
		self.assertEqual([p.title for p in response.context["projects"]], ["Owned"])

	def test_status_annotation(self):
		project = make_project(self.owner)
		make_ship(project, status=Ship.ShipStatus.T2_QUEUE, journal_minutes=(60,))
		response = self.client.get(reverse("manage_projects"))
		annotated = next(p for p in response.context["projects"] if p.id == project.id)
		self.assertEqual(annotated.status_display, "Under T2 Review")
		self.assertEqual(annotated.time_spent_display, "1h 0m")
		self.assertEqual(annotated.journal_count, 1)

	def test_no_ships_status(self):
		make_project(self.owner)
		response = self.client.get(reverse("manage_projects"))
		self.assertEqual(response.context["projects"][0].status_display, "No ships yet")

	@override_settings(CHALLENGE_START_DATE="2026-09-21", CHALLENGE_WEEKS=8, CHALLENGE_TIMEZONE="America/New_York")
	def test_filter_by_week_first_shipped(self):
		eastern = ZoneInfo("America/New_York")

		def ship_at(project, *local):
			ship = make_ship(project, journal_minutes=())
			Ship.objects.filter(pk=ship.pk).update(created_at=datetime(*local, tzinfo=eastern))

		# Late on week 2's Sunday locally, already Monday in UTC; shipped again
		# in week 3, which mustn't make it a week-3 project.
		early = make_project(self.owner, title="Early")
		ship_at(early, 2026, 10, 4, 23, 30)
		ship_at(early, 2026, 10, 7, 12, 0)
		later = make_project(self.owner, title="Later")
		ship_at(later, 2026, 10, 6, 12, 0)
		prep = make_project(self.owner, title="Prep")
		ship_at(prep, 2026, 9, 1, 12, 0)
		make_project(self.owner, title="Unshipped")

		def titles(week):
			response = self.client.get(reverse("manage_projects"), {"week": week})
			return sorted(p.title for p in response.context["projects"])

		self.assertEqual(titles("2"), ["Early"])
		self.assertEqual(titles("3"), ["Later"])
		self.assertEqual(titles("prep"), ["Prep"])
		self.assertEqual(titles("post"), [])
		self.assertEqual(titles("nonsense"), ["Early", "Later", "Prep", "Unshipped"])

	@patch.object(management_views, "ADMIN_PAGE_SIZE", 2)
	def test_paginates_and_annotates_only_the_page(self):
		projects = [make_project(self.owner, title=f"Owned {n}") for n in range(3)]
		make_ship(projects[2], status=Ship.ShipStatus.T2_QUEUE, journal_minutes=(60,))

		response = self.client.get(reverse("manage_projects"), {"q": "owned"})
		self.assertEqual([p.id for p in response.context["projects"]], [p.id for p in projects[:2]])
		self.assertContains(response, 'href="?q=owned&amp;page=2"')

		second = self.client.get(reverse("manage_projects"), {"q": "owned", "page": 2})
		(last,) = second.context["projects"]
		self.assertEqual(last.id, projects[2].id)
		self.assertEqual(last.status_display, "Under T2 Review")
		self.assertEqual(last.journal_count, 1)


class AdminEditProjectTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		self.organizer = grant_perms(make_user("organizer"), "organizer")
		self.client.force_login(self.organizer)
		self.project = make_project(make_user("owner"), title="Original")

	def _edit(self, **overrides):
		data = {
			"editTitle": "Renamed",
			"editDescription": "New description",
			"editPrintablesUrl": VALID_PRINTABLES_URL,
			"editEditorModelUrl": VALID_R2_URL,
			"editDeleted": "0",
		}
		data.update(overrides)
		return self.client.post(reverse("admin_edit_project", args=[self.project.id]), data)

	def test_edits_project(self):
		self._edit()
		self.project.refresh_from_db()
		self.assertEqual(self.project.title, "Renamed")
		self.assertEqual(self.project.printablesUrl, "https://www.printables.com/model/12345-cool-thing")
		self.assertEqual(self.project.editor_model_url, VALID_R2_URL)
		self.assertFalse(self.project.deleted)

		log = AuditLog.objects.get(action="edit_project")
		self.assertEqual(log.metadata["previous"]["title"], "Original")

	def test_can_soft_delete_and_restore(self):
		self._edit(editDeleted="1")
		self.project.refresh_from_db()
		self.assertTrue(self.project.deleted)

	def test_validations(self):
		cases = [
			{"editTitle": "x" * 61},
			{"editDescription": "x" * 1001},
			{"editPrintablesUrl": "https://thingiverse.com/thing"},
			{"editEditorModelUrl": "https://evil.example.com/model"},
		]
		for overrides in cases:
			with self.subTest(**overrides):
				self._edit(**overrides)
				self.project.refresh_from_db()
				self.assertEqual(self.project.title, "Original")

	def test_blank_urls_allowed(self):
		self._edit(editPrintablesUrl="", editEditorModelUrl="")
		self.project.refresh_from_db()
		self.assertEqual(self.project.title, "Renamed")

	def test_non_organizer_cannot_edit(self):
		self.client.force_login(grant_perms(make_user("t2rev"), "t2_review"))
		self._edit()
		self.project.refresh_from_db()
		self.assertEqual(self.project.title, "Original")


class DbDeleteProjectTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		self.organizer = grant_perms(make_user("organizer"), "organizer")
		self.client.force_login(self.organizer)
		self.owner = make_user("owner")
		self.project = make_project(self.owner, shippable=True)

	def test_hard_deletes_project_with_journals_and_ships(self):
		ship = make_ship(self.project, journal_minutes=(60, 60))
		make_journal(self.project)
		response = self.client.post(reverse("db_delete_project", args=[self.project.id]))

		self.assertIn(f"Removed {self.project.title} from the DB", message_texts(response))
		self.assertFalse(Project.objects.filter(id=self.project.id).exists())
		self.assertFalse(Ship.objects.filter(id=ship.id).exists())
		self.assertEqual(Journal.objects.count(), 0)

	def test_records_audit_log(self):
		make_ship(self.project, journal_minutes=(60, 60))
		make_journal(self.project)
		project_id, title = self.project.id, self.project.title

		self.client.post(reverse("db_delete_project", args=[project_id]))

		log = AuditLog.objects.get(action="db_delete_project")
		self.assertEqual(log.actor, self.organizer)
		self.assertEqual(log.target, f"Project #{project_id} ({title})")
		self.assertEqual(log.metadata["project_id"], project_id)
		self.assertEqual(log.metadata["title"], title)
		self.assertEqual(log.metadata["owner_id"], self.owner.id)
		self.assertEqual(log.metadata["owner_username"], "owner")
		self.assertEqual(log.metadata["journals_deleted"], 3)
		self.assertEqual(log.metadata["ships_deleted"], 1)
		self.assertFalse(log.metadata["bulk"])

	def test_failed_delete_is_not_audited(self):
		with patch.object(management_views, "_purge_project", side_effect=RuntimeError("boom")):
			response = self.client.post(reverse("db_delete_project", args=[self.project.id]))

		self.assertIn("DB delete failed, boom", message_texts(response))
		self.assertTrue(Project.objects.filter(id=self.project.id).exists())
		self.assertFalse(AuditLog.objects.filter(action="db_delete_project").exists())

	def test_get_not_allowed(self):
		response = self.client.get(reverse("db_delete_project", args=[self.project.id]))
		self.assertEqual(response.status_code, 405)
		self.assertTrue(Project.objects.filter(id=self.project.id).exists())

	def test_unknown_project_404(self):
		response = self.client.post(reverse("db_delete_project", args=[99999]))
		self.assertEqual(response.status_code, 404)


class DbDeleteJournalTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		self.organizer = grant_perms(make_user("organizer"), "organizer")
		self.client.force_login(self.organizer)
		self.owner = make_user("owner")
		self.project = make_project(self.owner)
		self.journal = make_journal(self.project, time_spent=90)
		self.session = self.journal.timelapses.get()

	def _delete(self, journal=None):
		return self.client.post(reverse("db_delete_journal", args=[(journal or self.journal).id]))

	def test_deletes_journal_and_unlinks_its_timelapses(self):
		approve_timelapse(self.journal)

		response = self._delete()

		self.assertRedirects(response, reverse("project_detail", args=[self.project.id]), fetch_redirect_response=False)
		self.assertFalse(Journal.objects.filter(id=self.journal.id).exists())
		self.assertFalse(TimelapseReview.objects.exists())
		self.session.refresh_from_db()
		self.assertIsNone(self.session.journal_id)
		self.assertEqual(self.session.project_id, self.project.id)

	def test_unlinked_timelapse_can_go_onto_a_new_journal(self):
		approve_timelapse(self.journal)
		self._delete()

		fresh = make_journal(self.project, time_spent=0)
		self.session.refresh_from_db()
		self.session.journal = fresh
		self.session.save()
		self.assertEqual(fresh.tracked_minutes, 90)

	def test_records_audit_log(self):
		review = approve_timelapse(self.journal)
		journal_id = self.journal.id

		self._delete()

		log = AuditLog.objects.get(action="db_delete_journal")
		self.assertEqual(log.actor, self.organizer)
		self.assertEqual(log.target, f"Journal #{journal_id} (Journal entry)")
		self.assertEqual(log.metadata["project_id"], self.project.id)
		self.assertEqual(log.metadata["owner_username"], "owner")
		self.assertEqual(log.metadata["timelapses_unlinked"], [self.session.id])
		self.assertEqual(log.metadata["timelapse_review_id"], review.id)

	def test_refuses_journal_on_finalized_ship(self):
		ship = make_ship(self.project, status=Ship.ShipStatus.FINALIZED, journal_minutes=(60,))
		journal = ship.journals.get()

		response = self._delete(journal)

		self.assertIn("This lapse is on a finalized ship and has been paid out; it can't be deleted.", message_texts(response))
		self.assertTrue(Journal.objects.filter(id=journal.id).exists())
		self.assertFalse(AuditLog.objects.filter(action="db_delete_journal").exists())

	def test_allows_journal_on_ship_still_in_review(self):
		ship = make_ship(self.project, status=Ship.ShipStatus.T1_QUEUE, journal_minutes=(60,))
		journal = ship.journals.get()

		self._delete(journal)

		self.assertFalse(Journal.objects.filter(id=journal.id).exists())
		self.assertTrue(Ship.objects.filter(id=ship.id).exists())

	def test_non_organizer_cannot_delete(self):
		for user in (self.owner, grant_perms(make_user("t1"), "t1_review")):
			with self.subTest(user=user.username):
				self.client.force_login(user)
				self.assertEqual(self._delete().status_code, 302)
				self.assertTrue(Journal.objects.filter(id=self.journal.id).exists())

	def test_get_not_allowed(self):
		response = self.client.get(reverse("db_delete_journal", args=[self.journal.id]))
		self.assertEqual(response.status_code, 405)
		self.assertTrue(Journal.objects.filter(id=self.journal.id).exists())

	def test_unknown_journal_404(self):
		self.assertEqual(self.client.post(reverse("db_delete_journal", args=[99999])).status_code, 404)

	def test_delete_button_shown_to_organizers_only(self):
		url = reverse("db_delete_journal", args=[self.journal.id])
		self.assertContains(self.client.get(reverse("project_detail", args=[self.project.id])), url)

		self.client.force_login(self.owner)
		self.assertNotContains(self.client.get(reverse("project_detail", args=[self.project.id])), url)


class DbDeleteProjectsBulkTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		self.organizer = grant_perms(make_user("organizer"), "organizer")
		self.client.force_login(self.organizer)
		self.owner = make_user("owner")
		self.first = make_project(self.owner, title="First")
		self.second = make_project(self.owner, title="Second")
		self.keeper = make_project(self.owner, title="Keeper")

	def _bulk_delete(self, ids):
		return self.client.post(reverse("db_delete_projects"), {"project_ids": ids})

	def test_deletes_only_selected_projects(self):
		ship = make_ship(self.first, journal_minutes=(60, 60))
		make_journal(self.second)
		keeper_journal = make_journal(self.keeper)

		response = self._bulk_delete([self.first.id, self.second.id])

		self.assertIn("Removed 2 project(s) from the DB", message_texts(response))
		self.assertEqual(list(Project.objects.values_list("id", flat=True)), [self.keeper.id])
		self.assertFalse(Ship.objects.filter(id=ship.id).exists())
		self.assertEqual(list(Journal.objects.values_list("id", flat=True)), [keeper_journal.id])

	def test_records_one_audit_log_per_project(self):
		make_ship(self.first, journal_minutes=(60, 60))
		batch = [self.first.id, self.second.id]

		self._bulk_delete(batch)

		logs = AuditLog.objects.filter(action="db_delete_project").order_by("id")
		self.assertEqual(
			[log.target for log in logs],
			[f"Project #{self.first.id} (First)", f"Project #{self.second.id} (Second)"],
		)
		for log in logs:
			self.assertEqual(log.actor, self.organizer)
			self.assertTrue(log.metadata["bulk"])
			self.assertEqual(log.metadata["batch_ids"], batch)

		first_log, second_log = logs
		self.assertEqual(first_log.metadata["journals_deleted"], 2)
		self.assertEqual(first_log.metadata["ships_deleted"], 1)
		self.assertEqual(second_log.metadata["journals_deleted"], 0)
		self.assertEqual(second_log.metadata["ships_deleted"], 0)

	def test_audit_target_type_stays_filterable_as_project(self):
		self._bulk_delete([self.first.id])
		response = self.client.get(reverse("audit_log"), {"target_type": "Project"})
		self.assertEqual(
			[log.target for log in response.context["logs"]],
			[f"Project #{self.first.id} (First)"],
		)

	def test_no_selection_is_rejected(self):
		response = self._bulk_delete([])
		self.assertIn("No projects selected", message_texts(response))
		self.assertEqual(Project.objects.count(), 3)
		self.assertFalse(AuditLog.objects.filter(action="db_delete_project").exists())

	def test_non_integer_ids_ignored(self):
		response = self._bulk_delete(["not-an-id", self.first.id])
		self.assertIn("Removed 1 project(s) from the DB", message_texts(response))
		self.assertFalse(Project.objects.filter(id=self.first.id).exists())
		self.assertEqual(AuditLog.objects.filter(action="db_delete_project").count(), 1)

	def test_only_garbage_ids_is_rejected(self):
		response = self._bulk_delete(["nope", ""])
		self.assertIn("No projects selected", message_texts(response))
		self.assertEqual(Project.objects.count(), 3)

	def test_nonexistent_ids_are_rejected(self):
		response = self._bulk_delete([99998, 99999])
		self.assertIn("None of the selected projects exist", message_texts(response))
		self.assertEqual(Project.objects.count(), 3)
		self.assertFalse(AuditLog.objects.filter(action="db_delete_project").exists())

	def test_partial_failure_audits_only_successful_deletes(self):
		real_purge = management_views._purge_project

		def flaky_purge(project):
			if project.id == self.second.id:
				raise RuntimeError("boom")
			return real_purge(project)

		with patch.object(management_views, "_purge_project", side_effect=flaky_purge):
			response = self._bulk_delete([self.first.id, self.second.id])

		texts = message_texts(response)
		self.assertIn("DB delete failed for Second, boom", texts)
		self.assertIn("Removed 1 project(s) from the DB", texts)
		self.assertFalse(Project.objects.filter(id=self.first.id).exists())
		self.assertTrue(Project.objects.filter(id=self.second.id).exists())

		log = AuditLog.objects.get(action="db_delete_project")
		self.assertEqual(log.metadata["project_id"], self.first.id)

	def test_get_not_allowed(self):
		response = self.client.get(reverse("db_delete_projects"))
		self.assertEqual(response.status_code, 405)
		self.assertEqual(Project.objects.count(), 3)

	def test_non_organizer_cannot_bulk_delete(self):
		self.client.force_login(grant_perms(make_user("t2rev"), "t2_review"))
		response = self._bulk_delete([self.first.id, self.second.id])
		self.assertEqual(response.status_code, 302)
		self.assertEqual(Project.objects.count(), 3)
		self.assertFalse(AuditLog.objects.filter(action="db_delete_project").exists())


class AuditLogViewTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		self.organizer = grant_perms(make_user("organizer"), "organizer")
		self.client.force_login(self.organizer)
		self.actor = make_user("acting_user", first_name="Acty")
		AuditLog.objects.create(actor=self.actor, action="t1_decision", target="Ship #1 (x)")
		AuditLog.objects.create(actor=self.organizer, action="edit_user", target="User #2 (y)")

	def test_lists_all_logs(self):
		response = self.client.get(reverse("audit_log"))
		self.assertEqual(len(response.context["logs"]), 2)

	def test_filter_by_action(self):
		response = self.client.get(reverse("audit_log"), {"action": "t1_decision"})
		self.assertEqual([log.action for log in response.context["logs"]], ["t1_decision"])

	def test_filter_by_actor(self):
		response = self.client.get(reverse("audit_log"), {"actor": "acting"})
		self.assertEqual([log.actor for log in response.context["logs"]], [self.actor])

	def test_filter_by_actor_first_name(self):
		response = self.client.get(reverse("audit_log"), {"actor": "Acty"})
		self.assertEqual(len(response.context["logs"]), 1)

	def test_filter_by_target_type(self):
		response = self.client.get(reverse("audit_log"), {"target_type": "Ship"})
		self.assertEqual([log.target for log in response.context["logs"]], ["Ship #1 (x)"])

	def test_target_types_derived_from_logs(self):
		response = self.client.get(reverse("audit_log"))
		self.assertEqual(response.context["target_types"], ["Ship", "User"])

	def test_pagination(self):
		for i in range(60):
			AuditLog.objects.create(action=f"bulk_{i}")
		response = self.client.get(reverse("audit_log"))
		self.assertEqual(len(response.context["logs"]), 50)
		response = self.client.get(reverse("audit_log"), {"page": "2"})
		self.assertEqual(len(response.context["logs"]), 12)


class MetricsPermissionTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		self.viewer = grant_perms(make_user("viewer"), "metrics")
		self.client.force_login(self.viewer)

	def test_metrics_perm_opens_metrics_and_admin_home(self):
		self.assertEqual(self.client.get(reverse("metrics")).status_code, 200)
		self.assertEqual(self.client.get(reverse("admin_dash")).status_code, 200)

	@patch.dict(os.environ, DEFAULT_PFP_ENV)
	def test_metrics_perm_does_not_open_other_organizer_pages(self):
		for url in [reverse("users"), reverse("manage_projects"), reverse("audit_log")]:
			with self.subTest(url=url):
				self.assertEqual(self.client.get(url).status_code, 302)


class MetricsViewTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		self.organizer = grant_perms(make_user("organizer"), "organizer")
		self.client.force_login(self.organizer)

	def test_renders_with_empty_database(self):
		response = self.client.get(reverse("metrics"))
		self.assertEqual(response.status_code, 200)
		self.assertEqual(response.context["projects"]["total"], 0)

	def test_renders_with_seeded_data(self):
		author = make_user("author", layers=30)
		reviewer = make_user("reviewer")
		project = make_project(author, shippable=True)
		ship = make_ship(project, status=Ship.ShipStatus.FINALIZED, journal_minutes=(120, 60))
		T1.objects.create(ship=ship, reviewer=reviewer, feedback="", internal_notes="", approved=True)
		T2.objects.create(ship=ship, reviewer=reviewer, decision=T2.Decision.APPROVE,
						  deductions=10, feedback="", justification="")
		T3.objects.create(ship=ship, reviewer=reviewer, decision=T3.Decision.APPROVE,
						  payout_time=120, airtable_time=150, internal_notes="")
		item = Item.objects.create(name="Thing", description="x", cost=5)
		Order.objects.create(owner=author, item=item, status=Order.OrderStatus.FULFILLED,
							 fulfiller=reviewer)
		AuditLog.objects.create(actor=reviewer, action="t1_decision")

		response = self.client.get(reverse("metrics"))
		self.assertEqual(response.status_code, 200)

		context = response.context
		self.assertEqual(context["projects"]["total"], 1)
		self.assertEqual(context["projects"]["total_journals"], 2)
		self.assertEqual(context["ships"]["total"], 1)
		self.assertEqual(context["ships"]["finalized"], 1)
		self.assertEqual(context["reviews"]["t1_total"], 1)
		self.assertEqual(context["reviews"]["t1_approval_rate"], 100.0)
		self.assertEqual(context["reviews"]["total_layers_paid"], 16)
		self.assertEqual(context["shop"]["total_orders"], 1)
		self.assertEqual(context["shop"]["layers_spent"], 5)
		self.assertEqual(context["users"]["layers_in_circulation"], 30)
		self.assertGreaterEqual(context["audit"]["total"], 1)


@override_settings(CHALLENGE_START_DATE="2026-09-21", CHALLENGE_WEEKS=8)
class UnfinishedHoursCsvTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		self.organizer = grant_perms(make_user("organizer", slack_id=""), "organizer")
		self.client.force_login(self.organizer)

	def _log(self, user, minutes, when):
		project = make_project(user)
		journal = make_journal(project, time_spent=0)
		make_timelapse(project, journal=journal, minutes=minutes, recorded_at=when)

	def _rows(self, when):
		with patch("django.utils.timezone.now", return_value=when):
			response = self.client.get(reverse("unfinished_hours_csv"))
		self.assertEqual(response["Content-Type"], "text/csv")
		return list(csv.DictReader(io.StringIO(response.content.decode())))

	def test_lists_only_people_short_on_this_week(self):
		ET = ZoneInfo("America/New_York")
		short = make_user("short", slack_id="U0SHORT", slack_username="short-slack")
		done = make_user("done", slack_id="U0DONE")
		make_user("noslack", slack_id="")
		make_user("nothing", slack_id="U0NOTHING")
		banned = make_user("banned", slack_id="U0BAN")
		banned.hackclub_profile.banned = True
		banned.hackclub_profile.save()
		self._log(short, 90, datetime(2026, 9, 29, 10, tzinfo=ET))
		self._log(done, 600, datetime(2026, 9, 29, 10, tzinfo=ET))
		self._log(banned, 60, datetime(2026, 9, 29, 10, tzinfo=ET))

		rows = self._rows(datetime(2026, 10, 3, 12, tzinfo=ET))

		self.assertEqual([r["slack_id"] for r in rows], ["U0SHORT"])
		self.assertEqual(rows[0]["username"], "short-slack")
		self.assertEqual(rows[0]["week"], "2")
		self.assertEqual(rows[0]["left"], "8h 30m")

	def test_empty_outside_the_program(self):
		ET = ZoneInfo("America/New_York")
		make_user("short", slack_id="U0SHORT")
		self.assertEqual(self._rows(datetime(2026, 9, 1, tzinfo=ET)), [])


class SignedOutRedirectTests(BaseTestCase):
	def test_staff_page_sends_signed_out_visitor_to_front_page(self):
		response = self.client.get(reverse("timelapse_review_dash"))
		self.assertEqual(response.status_code, 302)
		self.assertTrue(response["Location"].startswith(reverse("index") + "?next="))

	def test_login_required_page_sends_signed_out_visitor_to_front_page(self):
		response = self.client.get(reverse("dashboard"))
		self.assertEqual(response.status_code, 302)
		self.assertTrue(response["Location"].startswith(reverse("index") + "?next="))
