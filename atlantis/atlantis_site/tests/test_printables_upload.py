import io
from unittest.mock import patch

from django.core.cache import cache
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.urls import reverse

from ..models import PrintablesUpload, Ship
from ..views.helpers import multipart_etag
from .base import BaseTestCase, grant_perms, make_project, make_ship, make_user, message_texts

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

	def test_a_changed_file_on_printables_is_a_new_version(self):
		self._upload(SimpleUploadedFile("body.step", b"solid"))
		self.model["stls"][0] = listed("1", "body.step", ONE_PART_ETAG, PART)
		self._upload(SimpleUploadedFile("body.step", b"a" * PART))
		self.assertEqual(
			sorted(PrintablesUpload.objects.values_list("etag", flat=True)), sorted([SMALL_ETAG, ONE_PART_ETAG])
		)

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

	def _page(self):
		with patch("atlantis_site.views.client.projects.get_model_info", return_value=self.model):
			return self.client.get(reverse("project_detail", args=[self.project.id])).content.decode()

	def test_finalized_project_gets_no_upload_and_refuses_one(self):
		make_ship(self.project, status=Ship.ShipStatus.FINALIZED)
		page = self._page()
		self.assertNotIn('id="slip-printables"', page)
		self.assertNotIn('data-slip="slip-printables"', page)
		response = self._upload(SimpleUploadedFile("body.step", b"solid"))
		self.assertFalse(PrintablesUpload.objects.exists())
		self.assertTrue(any("has been finalized" in text for text in message_texts(response)))

	def test_a_reship_after_finalizing_opens_it_again(self):
		make_ship(self.project, status=Ship.ShipStatus.FINALIZED)
		make_ship(self.project, status=Ship.ShipStatus.T1_QUEUE)
		self.assertIn('id="slip-printables"', self._page())
		self._upload(SimpleUploadedFile("body.step", b"solid"))
		self.assertEqual(PrintablesUpload.objects.count(), 1)


def printables_model(*files):
	return {"id": "1", "slug": "thing", "makesCount": 0, "stls": list(files), "gcodes": [], "slas": [], "otherFiles": []}


@override_settings(PRINTABLES_CHECK_DELAY_SECONDS=0)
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

	def _project(self, model_id, owner, files, held=(), **kwargs):
		project = make_project(owner, printablesUrl=f"https://www.printables.com/model/{model_id}-thing", **kwargs)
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

		self.client.post(reverse("start_printables_check"))
		looked_up = {call.args[0] for call in self.lookup.call_args_list}
		self.assertEqual(looked_up, {"101", "102", "103", "104", "107"})

		page = self.client.get(reverse("manage_projects")).content.decode()
		# Four projects with files to upload, one of them complete.
		self.assertIn("<strong>25%</strong> of projects have all their files uploaded (1 of 4)", page)
		self.assertIn("and 1 without a Slack account", page)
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
		self.assertNotIn(f"/projects/{finalized.id}/", sent["U2"])

		self.client.post(reverse("remind_printables_uploads"), {"people": "2"})
		self.assertEqual(self.dm.call_count, 2)

	def test_reminders_are_organizers_only(self):
		self._project("101", make_user("one", slack_id="U1"), [listed("11", "a.step", "e11-1", 5)])
		self.client.post(reverse("start_printables_check"))
		self.client.force_login(make_user("someone", slack_id="U9"))
		self.client.post(reverse("remind_printables_uploads"), {"people": "1"})
		self.dm.assert_not_called()
