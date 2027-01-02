import hashlib
import io
import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import requests

from django.conf import settings
from django.core.cache import cache
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, override_settings
from django.urls import reverse
from django.utils import timezone

from ..models import PrintablesFileCheck, PrintablesListing, PrintablesUpload, Project, Ship
from .. import printables_check
from ..views.helpers import multipart_etag
from .base import BaseTestCase, grant_perms, make_journal, make_project, make_ship, make_user, message_texts, ship_checklist

PART = 8 * 1024 * 1024

# Worked out with md5sum and xxd rather than the code under test: the MD5 of
# the concatenated binary MD5 of each 8 MiB part, then the part count.
ONE_PART_ETAG = "412a5e563a3c3a4b53a016566fb35934-1"   # b"a" * 8 MiB
TWO_PART_ETAG = "d48185ea3bff0560c665be76651d58d7-2"   # that, then b"bbb"
SMALL_ETAG = "dd1fd309c5e5fb65e057f37a576b4ee3-1"      # b"solid"
STL_ETAG = "2a46b7673dd4cabce9a7c494c9177e05-1"        # b"mesh!"
THREE_MF_ETAG = "4c1b2704fcdd950d4cd3b6c68266005c-1"   # b"pk3mf"


class MultipartEtagTests(BaseTestCase):
	def test_parts_split_at_8_mib(self):
		self.assertEqual(multipart_etag(io.BytesIO(b"solid")), SMALL_ETAG)
		self.assertEqual(multipart_etag(io.BytesIO(b"a" * PART)), ONE_PART_ETAG)
		self.assertEqual(multipart_etag(io.BytesIO(b"a" * PART + b"bbb")), TWO_PART_ETAG)


def listed(file_id, name, etag, size, folder=""):
	return {"id": file_id, "name": name, "folder": folder, "fileSize": size, "etag": etag, "modified": None}


@override_settings(ALLOW_JOURNALING=True)
class UploadPrintablesFilesTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		self.owner = make_user("owner")
		self.project = make_project(self.owner, shippable=True)
		self.client.force_login(self.owner)
		self.model = {
			"id": "12345", "slug": "cool-thing", "makesCount": 0, "slas": [], "otherFiles": [],
			"stls": [
				listed("1", "body.step", SMALL_ETAG, 5),
				listed("2", "lid.stp", TWO_PART_ETAG, PART + 3, folder="parts"),
				listed("3", "body.stl", STL_ETAG, 5),
				listed("4", "plate.3mf", THREE_MF_ETAG, 5),
			],
			# Same bytes as body.step, but G-code isn't a file to upload.
			"gcodes": [listed("5", "body.gcode", SMALL_ETAG, 5)],
		}
		patcher = patch("atlantis_site.views.client.projects.get_model_info", side_effect=lambda *a, **k: self.model)
		self.lookup = patcher.start()
		self.addCleanup(patcher.stop)

	def _upload(self, *files):
		cache.clear()  # the view's rate limit would turn away a second post
		return self.client.post(reverse("upload_printables_files", args=[self.project.id]), {"files": list(files)})

	def test_files_matching_printables_are_kept_and_others_refused(self):
		response = self._upload(
			SimpleUploadedFile("anything.step", b"solid"),
			SimpleUploadedFile("lid.stp", b"a" * PART + b"bbb"),
			SimpleUploadedFile("mesh.stl", b"mesh!"),
			SimpleUploadedFile("plate.3mf", b"pk3mf"),
			# Same size as body.step, one byte different.
			SimpleUploadedFile("body.step", b"solix"),
		)

		self.assertTrue(self.lookup.call_args.kwargs.get("fresh"))
		kept = {upload.printables_file_id: upload for upload in PrintablesUpload.objects.filter(project=self.project)}
		self.assertEqual(set(kept), {"1", "2", "3", "4"})
		self.assertEqual((kept["1"].name, kept["1"].etag, kept["1"].size), ("body.step", SMALL_ETAG, 5))
		self.assertEqual((kept["2"].folder, kept["2"].size), ("parts", PART + 3))
		with default_storage.open(kept["1"].storage_key) as stored:
			self.assertEqual(stored.read(), b"solid")
		self.assertTrue(any("doesn't match any of the STEP, STL or 3MF files" in text for text in message_texts(response)))

	def test_the_same_file_again_is_not_stored_twice(self):
		self._upload(SimpleUploadedFile("body.step", b"solid"))
		response = self._upload(SimpleUploadedFile("body.step", b"solid"))
		self.assertEqual(PrintablesUpload.objects.count(), 1)
		self.assertIn("We already have body.step.", message_texts(response))

	def test_a_file_changed_on_printables_replaces_the_old_copy(self):
		self._upload(SimpleUploadedFile("body.step", b"solid"))
		old_key = PrintablesUpload.objects.get().storage_key
		self.model["stls"][0] = listed("1", "body.step", ONE_PART_ETAG, PART)
		response = self._upload(SimpleUploadedFile("body.step", b"a" * PART))
		self.assertEqual(list(PrintablesUpload.objects.values_list("etag", flat=True)), [ONE_PART_ETAG])
		self.assertFalse(default_storage.exists(old_key))
		self.assertIn("body.step changed on Printables, so your old copy was removed.", message_texts(response))

	def _ship(self):
		cache.clear()  # shipping is rate limited too
		return self.client.post(reverse("ship_project", args=[self.project.id]), ship_checklist())

	def _ready_to_reship(self):
		make_ship(self.project, status=Ship.ShipStatus.FINALIZED)
		make_journal(self.project, time_spent=200)

	def test_a_first_ship_needs_no_uploads(self):
		make_journal(self.project, time_spent=200)
		self._ship()
		self.assertEqual(Ship.objects.count(), 1)

	def test_a_reship_needs_every_current_file_uploaded(self):
		self._ready_to_reship()
		response = self._ship()
		self.assertEqual(Ship.objects.count(), 1)
		self.assertTrue(any("before you reship" in text for text in message_texts(response)))
		blockers = self.client.get(reverse("project_detail", args=[self.project.id])).context["ship_blockers"]
		self.assertIn("slip-printables", [blocker.get("slip") for blocker in blockers])

		self._upload(
			SimpleUploadedFile("body.step", b"solid"), SimpleUploadedFile("lid.stp", b"a" * PART + b"bbb"),
			SimpleUploadedFile("mesh.stl", b"mesh!"), SimpleUploadedFile("plate.3mf", b"pk3mf"),
		)
		self._ship()
		self.assertEqual(Ship.objects.count(), 2)

	def test_a_reship_drops_copies_of_files_changed_on_printables(self):
		self._upload(SimpleUploadedFile("body.step", b"solid"), SimpleUploadedFile("mesh.stl", b"mesh!"))
		stale = PrintablesUpload.objects.get(printables_file_id="1")
		self.model["stls"][0] = listed("1", "body.step", ONE_PART_ETAG, PART)
		self._ready_to_reship()
		response = self._ship()
		self.assertEqual(Ship.objects.count(), 1)
		self.assertEqual(list(PrintablesUpload.objects.values_list("printables_file_id", flat=True)), ["3"])
		self.assertFalse(default_storage.exists(stale.storage_key))
		self.assertTrue(any("body.step" in text and "Still missing" in text for text in message_texts(response)))

	def test_nothing_is_deleted_on_a_failed_or_partial_lookup(self):
		self._upload(SimpleUploadedFile("body.step", b"solid"))
		self._ready_to_reship()
		# body.step is gone from this answer, but the answer lacks a file list.
		self.model = {**self.model, "stls": self.model["stls"][1:]}
		del self.model["gcodes"]
		response = self._ship()
		self.assertTrue(any("whole Printables file list" in text for text in message_texts(response)))
		self.lookup.side_effect = ValueError("rate limited")
		self._ship()
		self.assertEqual(PrintablesUpload.objects.count(), 1)
		self.assertEqual(Ship.objects.count(), 1)

	def test_only_the_owner_can_upload(self):
		self.client.force_login(make_user("someone-else"))
		response = self._upload(SimpleUploadedFile("body.step", b"solid"))
		self.assertEqual(response.status_code, 404)
		self.assertFalse(PrintablesUpload.objects.exists())

	def test_project_page_lists_which_files_are_held(self):
		self._upload(SimpleUploadedFile("body.step", b"solid"))
		with patch("atlantis_site.views.client.projects.get_model_info", return_value=self.model):
			page = self.client.get(reverse("project_detail", args=[self.project.id])).content.decode()
		slip = page[page.index('id="slip-printables"'):]
		self.assertIn("&#10003; body.step", slip)
		self.assertIn("&ndash; parts/lid.stp", slip)
		self.assertIn("&ndash; body.stl", slip)
		self.assertIn("&ndash; plate.3mf", slip)
		self.assertNotIn("body.gcode", slip)

	def _csrf_token(self):
		# The CSRF check is what reads the form first in production, so these
		# posts go through it rather than the test client's exemption.
		self.client = Client(enforce_csrf_checks=True)
		self.client.force_login(self.owner)
		self.client.get(reverse("project_detail", args=[self.project.id]))
		return self.client.cookies["csrftoken"].value

	def test_a_full_batch_of_files_is_read_and_kept(self):
		count = settings.DATA_UPLOAD_MAX_NUMBER_FILES
		contents = [f"mesh {n}".encode() for n in range(count)]
		self.model["stls"] = [
			listed(str(n), f"part{n}.stl", hashlib.md5(hashlib.md5(data).digest()).hexdigest() + "-1", len(data))
			for n, data in enumerate(contents)
		]
		token = self._csrf_token()
		files = [SimpleUploadedFile(f"part{n}.stl", data) for n, data in enumerate(contents)]

		response = self.client.post(
			reverse("upload_printables_files", args=[self.project.id]),
			{"files": files}, HTTP_X_REQUESTED_WITH="XMLHttpRequest", HTTP_X_CSRFTOKEN=token,
		)

		self.assertEqual(response.status_code, 200)
		self.assertTrue(response.json()["ok"])
		self.assertEqual(PrintablesUpload.objects.filter(project=self.project).count(), count)

	def test_more_files_than_django_reads_get_a_message_not_a_bare_400(self):
		# Django refuses these while the CSRF check reads the form, before the
		# view and its own limit run, so the message comes from the 400 handler.
		token = self._csrf_token()
		url = reverse("upload_printables_files", args=[self.project.id])
		page = reverse("project_detail", args=[self.project.id])
		files = [SimpleUploadedFile(f"part{n}.stl", b"mesh!") for n in range(settings.DATA_UPLOAD_MAX_NUMBER_FILES + 1)]
		too_many = "That's too many files to upload at once. Upload them in smaller batches."

		by_script = self.client.post(url, {"files": files}, HTTP_X_REQUESTED_WITH="XMLHttpRequest", HTTP_X_CSRFTOKEN=token)
		self.assertEqual(by_script.status_code, 400)
		self.assertEqual(by_script.json(), {"ok": False, "messages": [{"level": "error", "text": too_many}]})

		for file in files:
			file.seek(0)
		by_browser = self.client.post(url, {"files": files, "csrfmiddlewaretoken": token}, HTTP_REFERER=f"http://testserver{page}")
		self.assertRedirects(by_browser, f"http://testserver{page}", fetch_redirect_response=False)
		self.assertEqual(message_texts(by_browser), [too_many])
		self.assertFalse(PrintablesUpload.objects.exists())

	def _page(self):
		with patch("atlantis_site.views.client.projects.get_model_info", return_value=self.model):
			return self.client.get(reverse("project_detail", args=[self.project.id])).content.decode()

	def test_a_finalized_project_can_still_upload(self):
		make_ship(self.project, status=Ship.ShipStatus.FINALIZED)
		self.assertIn('id="slip-printables"', self._page())
		self._upload(SimpleUploadedFile("body.step", b"solid"))
		self.assertEqual(PrintablesUpload.objects.count(), 1)


def printables_model(*files):
	return {"id": "1", "slug": "thing", "makesCount": 0, "stls": list(files), "gcodes": [], "slas": [], "otherFiles": []}


@override_settings(PRINTABLES_CHECK_DELAY_SECONDS=0, PRINTABLES_REMINDER_DELAY_SECONDS=0)
class UploadReminderTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		self.organizer = grant_perms(make_user("organizer", slack_id="UORG"), "organizer")
		self.client.force_login(self.organizer)
		self.answers = {}
		patcher = patch("atlantis_site.views.helpers.get_model_info", side_effect=lambda model_id, fresh=False: self.answers[model_id])
		self.lookup = patcher.start()
		self.addCleanup(patcher.stop)
		patcher = patch("atlantis_site.views.helpers.send_slack_dm", return_value="1.0")
		self.dm = patcher.start()
		self.addCleanup(patcher.stop)

	def _project(self, model_id, owner, files, held=(), shipped=True, **kwargs):
		project = make_project(owner, printablesUrl=f"https://www.printables.com/model/{model_id}-thing", **kwargs)
		if shipped:
			make_ship(project, status=Ship.ShipStatus.T1_QUEUE, journal_minutes=())
		self.answers[model_id] = printables_model(*files)
		for file in held:
			PrintablesUpload.objects.create(
				project=project, printables_file_id=file["id"], name=file["name"], etag=file["etag"],
				size=file["fileSize"], storage_key="printables_files/x",
			)
		return project

	def test_counts_open_projects_and_dms_each_owner_missing_files_once(self):
		one, two, nobody = make_user("one", slack_id="U1"), make_user("two", slack_id="U2"), make_user("nobody", slack_id="")
		a1, a2 = listed("11", "a.step", "e11-1", 5), listed("12", "a.stl", "e12-1", 5)
		partly = self._project("101", one, [a1, a2], held=[a1])
		b1 = listed("21", "b.3mf", "e21-1", 5)
		self._project("102", one, [b1], held=[b1])
		bare = self._project("103", two, [listed("31", "c.step", "e31-1", 5)])
		self._project("104", nobody, [listed("41", "d.stl", "e41-1", 5)])
		finalized = self._project("105", two, [listed("51", "e.step", "e51-1", 5)])
		make_ship(finalized, status=Ship.ShipStatus.FINALIZED)
		self._project("106", two, [listed("61", "f.step", "e61-1", 5)], locked=True)
		self._project("107", two, [listed("71", "g.gcode", "e71-1", 5)])
		h1 = listed("81", "h.step", "e81-1", 5)
		self._project("108", make_user("done", slack_id="U4"), [h1], held=[h1])
		# Never shipped: not looked up, counted or DM'd.
		self._project("109", make_user("unshipped", slack_id="U5"), [listed("91", "i.step", "e91-1", 5)], shipped=False)

		self.client.post(reverse("start_printables_check"))
		looked_up = {call.args[0] for call in self.lookup.call_args_list}
		self.assertEqual(looked_up, {"101", "102", "103", "104", "105", "107", "108"})

		page = self.client.get(reverse("manage_projects")).content.decode()
		# Six projects with files to upload (the finalized one too), two complete.
		self.assertIn("<strong>33%</strong> of projects have all their files uploaded (2 of 6)", page)
		# Four owners, Slack or not. One has a complete and an incomplete
		# project, so only the owner of 108 counts as done.
		self.assertIn("<strong>25%</strong> of people have uploaded all their files (1 of 4)", page)
		# Some: 101 (one of two files), 102 and 108. Per person, the owner of
		# 101 and 102, and the owner of 108.
		self.assertIn("<strong>50%</strong> of projects have some files uploaded (3 of 6)", page)
		self.assertIn("<strong>50%</strong> of people have uploaded some of their files (2 of 4)", page)
		self.assertIn("(1 finalized, which aren't DM'd)", page)
		self.assertIn("and 1 has no Slack account", page)
		self.assertIn('name="people" value="2"', page)

		# A count the organizer didn't confirm sends nothing.
		self.client.post(reverse("remind_printables_uploads"), {"people": "3"})
		self.dm.assert_not_called()

		self.client.post(reverse("remind_printables_uploads"), {"people": "2"})
		sent = {call.args[1]: call.args[0] for call in self.dm.call_args_list}
		self.assertEqual(set(sent), {"U1", "U2"})
		self.assertIn(f"https://atlantis.hackclub.com/projects/{partly.id}/#slip-printables", sent["U1"])
		self.assertEqual(sent["U1"].count("#slip-printables"), 1)
		self.assertIn(f"/projects/{bare.id}/#slip-printables", sent["U2"])
		# Counted in the figures, but never in a DM.
		self.assertNotIn(f"/projects/{finalized.id}/", sent["U2"])

		self.client.post(reverse("remind_printables_uploads"), {"people": "2"})
		self.assertEqual(self.dm.call_count, 2)

	def test_the_check_drops_copies_that_no_longer_match(self):
		owner = make_user("one", slack_id="U1")
		current, old = listed("11", "a.step", "e11-2", 5), listed("11", "a.step", "e11-1", 5)
		project = self._project("101", owner, [current], held=[old])
		self.client.post(reverse("start_printables_check"))
		self.assertFalse(PrintablesUpload.objects.filter(project=project).exists())
		self.assertIn("(0 of 1)", self.client.get(reverse("manage_projects")).content.decode())

	def test_figures_show_without_a_check_from_lists_the_refresh_keeps_current(self):
		owner = make_user("one", slack_id="U1")
		a1 = listed("11", "a.step", "e11-1", 5)
		self._project("101", owner, [a1], held=[a1])
		self._project("102", owner, [listed("21", "b.step", "e21-1", 5)])
		self._project("103", owner, [listed("31", "c.step", "e31-1", 5)])
		# 102's list is fresh, 103's is a day and a half old, 101 has none.
		PrintablesListing.objects.create(model_id="102", files=[["21", "e21-1"]], fetched_at=timezone.now())
		PrintablesListing.objects.create(
			model_id="103", files=[["31", "e31-1"]], fetched_at=timezone.now() - timedelta(hours=36),
		)
		page = self.client.get(reverse("manage_projects")).content.decode()
		self.assertIn("(0 of 2)", page)
		self.assertIn("1 project not looked up yet", page)
		# Reminders still wait for a check, so they go out on fresh lists.
		self.assertNotIn('name="people"', page)

		limited = requests.HTTPError(response=SimpleNamespace(status_code=429))
		answers = {"101": self.answers["101"], "103": limited}

		def answer(model_id, fresh=False):
			if isinstance(answers[model_id], Exception):
				raise answers[model_id]
			return answers[model_id]

		self.lookup.side_effect = answer
		with patch("atlantis_site.printables_check.time.sleep"):
			# The missing one goes first; Printables then rate limits the stale one.
			self.assertEqual(printables_check.refresh_stale_listings(limit=10), 1)
			self.assertEqual([call.args[0] for call in self.lookup.call_args_list], ["101", "103"])
			answers["103"] = self.answers["103"]
			self.lookup.reset_mock()
			self.assertEqual(printables_check.refresh_stale_listings(limit=10), 1)
		self.assertEqual([call.args[0] for call in self.lookup.call_args_list], ["103"])
		self.assertIn("(1 of 3)", self.client.get(reverse("manage_projects")).content.decode())

	def _three_owners_missing_files(self):
		for n in (1, 2, 3):
			self._project(f"10{n}", make_user(f"owner{n}", slack_id=f"U{n}"), [listed(f"{n}1", "a.step", f"e{n}-1", 5)])
		self.client.post(reverse("start_printables_check"))
		return PrintablesFileCheck.objects.get()

	def test_dms_are_paced_wait_out_rate_limits_and_report_progress(self):
		self._three_owners_missing_files()
		with override_settings(PRINTABLES_REMINDER_DELAY_SECONDS=1.2), \
				patch("atlantis_site.printables_check.time.sleep") as sleep:
			self.client.post(reverse("remind_printables_uploads"), {"people": "3"})
		self.assertEqual([call.args[0] for call in sleep.call_args_list], [1.2, 1.2])
		# Each DM waits out Slack's Retry-After itself, a few times over.
		self.assertTrue(all(call.kwargs.get("rate_limit_retries") for call in self.dm.call_args_list))
		state = self.client.get(reverse("printables_check_status")).json()
		self.assertEqual(
			(state["reminding"], state["reminders_total"], state["reminders_sent"], state["reminders_done"]),
			(False, 3, 3, True),
		)

	def test_an_interrupted_run_picks_up_without_dming_anyone_twice(self):
		check = self._three_owners_missing_files()
		sent = []

		def dm(text, slack_id, **kwargs):
			sent.append(slack_id)
			if len(sent) == 2:
				raise RuntimeError("worker went away")
			return "1.0"

		self.dm.side_effect = dm
		with self.assertRaises(RuntimeError):
			self.client.post(reverse("remind_printables_uploads"), {"people": "3"})
		check.refresh_from_db()
		self.assertEqual(check.reminders_sent, 2)
		self.assertIsNone(check.reminders_finished_at)

		# Its heartbeat goes stale; the next look at the page takes it over.
		PrintablesFileCheck.objects.filter(pk=check.pk).update(reminder_heartbeat_at=check.reminded_at - printables_check.STALE_AFTER)
		self.client.get(reverse("printables_check_status"))
		self.assertEqual(sent, ["U1", "U2", "U3"])
		check.refresh_from_db()
		self.assertIsNotNone(check.reminders_finished_at)

		# A run whose worker is alive isn't started twice.
		self.assertFalse(printables_check.resume_reminders(check))

	def test_a_stopped_check_offers_no_dms(self):
		self._project("101", make_user("one", slack_id="U1"), [listed("11", "a.step", "e11-1", 5)])
		self.client.post(reverse("start_printables_check"))
		PrintablesFileCheck.objects.update(cancelled=True)
		page = self.client.get(reverse("manage_projects")).content.decode()
		self.assertNotIn('name="people"', page)
		self.assertIn("stopped before it finished", page)
		self.client.post(reverse("remind_printables_uploads"), {"people": "1"})
		self.dm.assert_not_called()

	def test_reminders_are_organizers_only(self):
		self._project("101", make_user("one", slack_id="U1"), [listed("11", "a.step", "e11-1", 5)])
		self.client.post(reverse("start_printables_check"))
		self.client.force_login(make_user("someone", slack_id="U9"))
		self.client.post(reverse("remind_printables_uploads"), {"people": "1"})
		self.dm.assert_not_called()


class ReviewPrintablesFilesTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		self.reviewer = grant_perms(make_user("reviewer"), "t1_review")
		self.client.force_login(self.reviewer)

	def _ship(self, model_id, files, held=()):
		project = make_project(make_user(f"owner{model_id}"), printablesUrl=f"https://www.printables.com/model/{model_id}-thing")
		ship = make_ship(project, status=Ship.ShipStatus.T1_QUEUE)
		PrintablesListing.objects.create(
			model_id=model_id, files=[[f["id"], f["etag"]] for f in files], fetched_at=timezone.now(),
		)
		for file in held:
			PrintablesUpload.objects.create(
				project=project, printables_file_id=file["id"], name=file["name"], etag=file["etag"],
				size=file["fileSize"], storage_key=default_storage.save("printables_files/x", io.BytesIO(b"solid")),
			)
		return ship

	def test_ships_with_every_file_uploaded_go_first_and_their_step_is_fetched_ahead(self):
		a1 = listed("11", "a.step", "e11-1", 5)
		older = self._ship("201", [a1])
		b1, b2 = listed("21", "b.step", "e21-1", 5), listed("22", "b.stl", "e22-1", 5)
		partly = self._ship("202", [b1, b2], held=[b1])
		c1, c2 = listed("31", "small.step", "e31-1", 5), listed("32", "big.step", "e32-1", 9)
		complete = self._ship("203", [c1, c2], held=[c1, c2])
		# Only a copy of an older version: as good as nothing uploaded.
		stale = self._ship("204", [listed("41", "d.step", "e41-2", 5)], held=[listed("41", "d.step", "e41-1", 5)])
		from ..views.admin.queue import QUEUES
		# Oldest first within each group, but the complete one, though newest,
		# leads, and the partly uploaded one comes next.
		self.assertEqual(
			list(QUEUES["t1"].pending().values_list("id", flat=True)), [complete.id, partly.id, older.id, stale.id],
		)
		desk = self.client.get(reverse("review_dash"))
		self.assertContains(desk, "files uploaded", count=1)
		self.assertContains(desk, ">partially uploaded</span>", count=1)

		# Reviewing another ship, the page fetches and meshes ahead the next
		# one's biggest matching STEP file.
		page = self.client.get(reverse("review_project", args=[older.id])).content.decode()
		big = PrintablesUpload.objects.get(project=complete.project, name="big.step")
		self.assertIn(f'data-printables="{reverse("review_printables_file", args=[big.id, "big.step"])}"', page)

	def test_review_page_rechecks_uploads_and_only_matching_ones_download(self):
		current, old = listed("11", "a.step", "e11-2", 5), listed("12", "b.stl", "e12-1", 5)
		changed, changed_before = listed("13", "c.3mf", "e13-2", 6), listed("13", "c.3mf", "e13-1", 6)
		missing, no_etag = listed("14", "d.stl", "e14-1", 7, folder="parts"), listed("15", "e.step", None, 8)
		ship = self._ship("201", [current, changed, missing], held=[current, old, changed_before])
		Project.objects.filter(pk=ship.project_id).update(editor_model_url="editor_models/design.f3d")
		model = printables_model(current, changed, missing, no_etag)
		model["gcodes"] = [listed("16", "f.gcode", "e16-1", 9)]
		with patch("atlantis_site.views.admin.review.get_model_info", return_value=model) as lookup, \
				patch("atlantis_site.views.helpers._fetch_model_info", return_value=model):
			page = self.client.get(reverse("review_project", args=[ship.id])).content.decode()
		# Asked afresh, not from the cache.
		lookup.assert_called_with("201", fresh=True)
		good = PrintablesUpload.objects.get(name="a.step")
		stale = PrintablesUpload.objects.get(name="b.stl")
		# The card's file viewer lists both, each marked, and only the
		# matching one can be opened. Nothing else on the page lists them.
		viewer = json.loads(page.split('<script id="printablesViewable" type="application/json">', 1)[1].split("</script>", 1)[0])
		# Every file on the page is listed, greyed out (no url) unless it is a
		# copy that matches: b.stl's file is gone from Printables and c.3mf has
		# changed since its copy was uploaded.
		self.assertEqual(viewer, [
			{"path": "a.step", "size": 5, "state": "matches", "url": reverse("review_printables_file", args=[good.id, "a.step"])},
			{"path": "b.stl", "size": 5, "state": "stale", "url": ""},
			{"path": "c.3mf", "size": 6, "state": "stale", "url": ""},
			{"path": "e.step", "size": 8, "state": "no_etag", "url": ""},
			{"path": "f.gcode", "size": 9, "state": "unsupported", "url": ""},
			{"path": "parts/d.stl", "size": 7, "state": "missing", "url": ""},
		])
		self.assertNotIn(f"/root/printables-files/{stale.id}/", page)
		self.assertNotIn(f'href="{reverse("review_printables_file", args=[good.id, "a.step"])}"', page)
		# Below the editor file's preview, each with a Shift key to jump to.
		self.assertLess(page.index('data-card="fusion" data-jump="m"'), page.index('data-card="printablesfiles" data-jump="p"'))

		response = self.client.get(reverse("review_printables_file", args=[good.id, "a.step"]))
		self.assertEqual(b"".join(response.streaming_content), b"solid")
		self.assertIn('filename="a.step"', response["Content-Disposition"])
		self.assertEqual(self.client.get(reverse("review_printables_file", args=[stale.id, "b.stl"])).status_code, 404)

		# Not for owners or anyone else without review access.
		self.client.force_login(ship.project.owner)
		self.assertNotEqual(self.client.get(reverse("review_printables_file", args=[good.id, "a.step"])).status_code, 200)
