import io
from unittest.mock import patch

from django.core.cache import cache
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.urls import reverse

from ..models import StepUpload
from ..views.helpers import multipart_etag
from .base import BaseTestCase, make_project, make_user, message_texts

PART = 8 * 1024 * 1024

# Worked out with md5sum and xxd rather than the code under test: the MD5 of
# the concatenated binary MD5 of each 8 MiB part, then the part count.
ONE_PART_ETAG = "412a5e563a3c3a4b53a016566fb35934-1"   # b"a" * 8 MiB
TWO_PART_ETAG = "d48185ea3bff0560c665be76651d58d7-2"   # that, then b"bbb"
SMALL_ETAG = "dd1fd309c5e5fb65e057f37a576b4ee3-1"      # b"solid"


class MultipartEtagTests(BaseTestCase):
	def test_parts_split_at_8_mib(self):
		self.assertEqual(multipart_etag(io.BytesIO(b"solid")), SMALL_ETAG)
		self.assertEqual(multipart_etag(io.BytesIO(b"a" * PART)), ONE_PART_ETAG)
		self.assertEqual(multipart_etag(io.BytesIO(b"a" * PART + b"bbb")), TWO_PART_ETAG)


def step(file_id, name, etag, size, folder=""):
	return {"id": file_id, "name": name, "folder": folder, "fileSize": size, "etag": etag, "modified": None}


@override_settings(ALLOW_JOURNALING=True)
class UploadStepFilesTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		self.owner = make_user("owner")
		self.project = make_project(self.owner, shippable=True)
		self.client.force_login(self.owner)
		self.model = {
			"id": "12345", "slug": "cool-thing", "makesCount": 0, "gcodes": [], "slas": [], "otherFiles": [],
			"stls": [
				step("1", "body.step", SMALL_ETAG, 5),
				step("2", "lid.stp", TWO_PART_ETAG, PART + 3, folder="parts"),
				# A mesh with the same bytes is not a STEP file to match.
				step("3", "body.stl", SMALL_ETAG, 5),
			],
		}
		patcher = patch("atlantis_site.views.client.projects.get_model_info", side_effect=lambda *a, **k: self.model)
		self.lookup = patcher.start()
		self.addCleanup(patcher.stop)

	def _upload(self, *files):
		cache.clear()  # the view's rate limit would turn away a second post
		return self.client.post(reverse("upload_step_files", args=[self.project.id]), {"step_files": list(files)})

	def test_files_matching_printables_are_kept_and_others_refused(self):
		response = self._upload(
			SimpleUploadedFile("anything.step", b"solid"),
			SimpleUploadedFile("lid.stp", b"a" * PART + b"bbb"),
			# Same size as body.step, one byte different.
			SimpleUploadedFile("body.step", b"solix"),
		)

		self.assertTrue(self.lookup.call_args.kwargs.get("fresh"))
		kept = {upload.printables_file_id: upload for upload in StepUpload.objects.filter(project=self.project)}
		self.assertEqual(set(kept), {"1", "2"})
		self.assertEqual((kept["1"].name, kept["1"].etag, kept["1"].size), ("body.step", SMALL_ETAG, 5))
		self.assertEqual((kept["2"].folder, kept["2"].size), ("parts", PART + 3))
		with default_storage.open(kept["1"].storage_key) as stored:
			self.assertEqual(stored.read(), b"solid")
		self.assertTrue(any("isn't any of the STEP files" in text for text in message_texts(response)))

	def test_the_same_file_again_is_not_stored_twice(self):
		self._upload(SimpleUploadedFile("body.step", b"solid"))
		response = self._upload(SimpleUploadedFile("body.step", b"solid"))
		self.assertEqual(StepUpload.objects.count(), 1)
		self.assertIn("We already have body.step.", message_texts(response))

	def test_a_changed_file_on_printables_is_a_new_version(self):
		self._upload(SimpleUploadedFile("body.step", b"solid"))
		self.model["stls"][0] = step("1", "body.step", ONE_PART_ETAG, PART)
		self._upload(SimpleUploadedFile("body.step", b"a" * PART))
		self.assertEqual(
			sorted(StepUpload.objects.values_list("etag", flat=True)), sorted([SMALL_ETAG, ONE_PART_ETAG])
		)

	def test_only_the_owner_can_upload(self):
		self.client.force_login(make_user("someone-else"))
		response = self._upload(SimpleUploadedFile("body.step", b"solid"))
		self.assertEqual(response.status_code, 404)
		self.assertFalse(StepUpload.objects.exists())

	def test_project_page_lists_which_step_files_are_held(self):
		self._upload(SimpleUploadedFile("body.step", b"solid"))
		with patch("atlantis_site.views.client.projects.get_model_info", return_value=self.model):
			page = self.client.get(reverse("project_detail", args=[self.project.id])).content.decode()
		self.assertIn('id="slip-step"', page)
		self.assertIn("&#10003; body.step", page)
		self.assertIn("&ndash; parts/lid.stp", page)
		self.assertNotIn("body.stl", page[page.index('id="slip-step"'):])
