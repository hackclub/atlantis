import io
from unittest.mock import patch

from django.core.cache import cache
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.urls import reverse

from ..models import PrintablesUpload, Ship
from ..views.helpers import multipart_etag
from .base import BaseTestCase, make_project, make_ship, make_user, message_texts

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
