import io
import ipaddress
import time
from decimal import Decimal
from unittest.mock import MagicMock, patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import RequestFactory, TestCase

from slack_sdk.errors import SlackApiError

from ..models import (
	ALLOWED_EDITORS,
	AuditLog,
	InternalComment,
	T1,
	T2,
	T3,
	detect_editor,
	detect_editor_from_filename,
	detect_editor_from_link,
	is_editor_model_file,
)
from ..views import helpers
from ..views.helpers import (
	add_bars,
	build_journal_timeline,
	build_review_history,
	display_name,
	get_client_ip,
	internal_comments_for_project,
	is_valid_editor_model_url,
	is_valid_image_url,
	is_valid_printables_url,
	is_valid_stl_url,
	layers_for_minutes,
	random_storage_key,
	record_audit,
	reviewer_leaderboard,
	reviewer_leaderboards,
	send_slack_dm,
	sniff_image_extension,
	validate_file_size,
)
from .base import User, approve_timelapse, make_journal, make_project, make_ship, make_user, image_upload


class EditorDetectionTests(TestCase):
	def test_detect_editor_from_filename_known_extensions(self):
		self.assertEqual(detect_editor_from_filename("part.f3d"), "Fusion 360")
		self.assertEqual(detect_editor_from_filename("assembly.sldasm"), "Solidworks")
		self.assertEqual(detect_editor_from_filename("thing.FCStd"), "FreeCAD")
		self.assertEqual(detect_editor_from_filename("design.shapr"), "Shapr3D")

	def test_detect_editor_from_filename_is_case_insensitive(self):
		self.assertEqual(detect_editor_from_filename("PART.F3D"), "Fusion 360")

	def test_detect_editor_from_filename_ignores_archives(self):
		# A .zip is an accepted upload, but it names no editor.
		self.assertIsNone(detect_editor_from_filename("project.zip"))
		self.assertTrue(is_editor_model_file("project.zip"))
		self.assertTrue(is_editor_model_file("PROJECT.ZIP"))
		self.assertTrue(is_editor_model_file("editor_models/abc123.zip"))
		self.assertTrue(is_editor_model_file("part.f3d"))
		self.assertFalse(is_editor_model_file("notes.txt"))
		self.assertFalse(is_editor_model_file(""))

	def test_shapr3d_is_a_listed_editor(self):
		# Once taken without being advertised; a listed editor since #26.
		self.assertTrue(is_editor_model_file("design.shapr"))
		self.assertTrue(is_editor_model_file("DESIGN.SHAPR"))
		self.assertTrue(is_editor_model_file("editor_models/abc123.shapr"))
		self.assertTrue(is_valid_editor_model_url("editor_models/abc123.shapr"))
		self.assertEqual(detect_editor("design.shapr"), "Shapr3D")
		self.assertIn("Shapr3D", ALLOWED_EDITORS)

	def test_detect_editor_from_filename_unknown(self):
		self.assertIsNone(detect_editor_from_filename("model.stl"))
		self.assertIsNone(detect_editor_from_filename("no_extension"))
		self.assertIsNone(detect_editor_from_filename("box.scad"))
		self.assertIsNone(detect_editor_from_filename("scene.blend"))
		self.assertIsNone(detect_editor_from_filename("sketch.slvs"))

	def test_detect_editor_from_link_known_domains(self):
		self.assertEqual(detect_editor_from_link("https://onshape.com/doc/1"), "Onshape")
		self.assertEqual(detect_editor_from_link("https://cad.onshape.com/doc/1"), "Onshape")
		self.assertEqual(detect_editor_from_link("https://a360.co/abc"), "Fusion 360")
		self.assertEqual(detect_editor_from_link("https://myhub.autodesk360.com/x"), "Fusion 360")

	def test_detect_editor_from_link_rejects_lookalike_domains(self):
		self.assertIsNone(detect_editor_from_link("https://notonshape.com/doc"))
		self.assertIsNone(detect_editor_from_link("https://onshape.com.evil.com/doc"))
		self.assertIsNone(detect_editor_from_link("https://example.com/onshape.com"))

	def test_detect_editor_from_link_rejects_removed_editor(self):
		self.assertIsNone(detect_editor_from_link("https://collab.shapr3d.com/x"))

	def test_detect_editor_prefers_file_extension_in_url_path(self):
		self.assertEqual(detect_editor("https://cdn.example.com/files/part.f3d"), "Fusion 360")

	def test_detect_editor_falls_back_to_domain(self):
		self.assertEqual(detect_editor("https://cad.onshape.com/documents/abc"), "Onshape")

	def test_detect_editor_empty_values(self):
		self.assertIsNone(detect_editor(""))
		self.assertIsNone(detect_editor(None))
		self.assertIsNone(detect_editor("https://example.com/whatever"))


class UrlValidatorTests(TestCase):
	def test_valid_printables_urls(self):
		self.assertTrue(is_valid_printables_url("https://www.printables.com/model/123-thing"))
		self.assertTrue(is_valid_printables_url("HTTPS://WWW.PRINTABLES.COM/model/1"))
		self.assertTrue(is_valid_printables_url("https://printables.com:443/model/1"))

	def test_printables_url_must_name_a_model(self):
		# Every view reads the model ID off the link, so one without it can't ship.
		self.assertFalse(is_valid_printables_url("https://printables.com"))
		self.assertFalse(is_valid_printables_url("https://printables.com?q=1"))
		self.assertFalse(is_valid_printables_url("https://www.printables.com/@someone"))
		self.assertFalse(is_valid_printables_url("https://www.printables.com/model/"))
		self.assertFalse(is_valid_printables_url("https://www.printables.com/model/12abc"))
		self.assertFalse(is_valid_printables_url("https://www.printables.com/search/model/12"))

	def test_printables_model_id_from_any_page_of_a_model(self):
		cases = {
			"https://www.printables.com/model/1939421-cool-thing": "1939421",
			"https://www.printables.com/model/1939421/edit": "1939421",
			"https://www.printables.com/model/1939421-cool-thing/files": "1939421",
			"https://printables.com/model/1939421/": "1939421",
			"https://www.printables.com/model/1939421?lang=cs#comments": "1939421",
			"https://www.printables.com/model/0042-thing": "42",
			"http://printables.com/model/1939421": "1939421",
			"https://www.printables.com/cs/model/1939421-cool-thing/comments": "1939421",
		}
		for url, model_id in cases.items():
			with self.subTest(url):
				self.assertEqual(helpers.printables_model_id(url), model_id)

	def test_normalize_printables_url(self):
		cases = {
			# Already canonical, with and without a slug.
			"https://www.printables.com/model/1939421": "https://www.printables.com/model/1939421",
			"https://www.printables.com/model/12345-cool-thing": "https://www.printables.com/model/12345-cool-thing",
			# Pages under the model, query strings and fragments are dropped.
			"https://www.printables.com/model/1939421/edit": "https://www.printables.com/model/1939421",
			"https://www.printables.com/model/12345-cool-thing/files": "https://www.printables.com/model/12345-cool-thing",
			"https://www.printables.com/model/12345-cool-thing/comments?sort=new#c1": "https://www.printables.com/model/12345-cool-thing",
			"https://www.printables.com/model/12345-cool-thing?lang=cs": "https://www.printables.com/model/12345-cool-thing",
			"https://www.printables.com/model/12345-cool-thing#files": "https://www.printables.com/model/12345-cool-thing",
			"https://www.printables.com/model/12345-cool-thing/": "https://www.printables.com/model/12345-cool-thing",
			"https://www.printables.com/model/12345-/edit": "https://www.printables.com/model/12345",
			# Host, scheme, port, case and whitespace variants.
			"https://printables.com/model/12345-cool-thing": "https://www.printables.com/model/12345-cool-thing",
			"http://www.printables.com/model/12345-cool-thing": "https://www.printables.com/model/12345-cool-thing",
			"http://printables.com:80/model/12345/edit": "https://www.printables.com/model/12345",
			"HTTPS://printables.com:443/model/1939421-Cool-Thing/edit?x=1": "https://www.printables.com/model/1939421-cool-thing",
			"www.printables.com/model/12345-cool-thing/files": "https://www.printables.com/model/12345-cool-thing",
			"printables.com/model/12345": "https://www.printables.com/model/12345",
			"  https://www.printables.com/model/12345-cool-thing  ": "https://www.printables.com/model/12345-cool-thing",
			# Locale prefixes.
			"https://www.printables.com/cs/model/12345-cool-thing/files": "https://www.printables.com/model/12345-cool-thing",
			"https://www.printables.com/pt-BR/model/12345": "https://www.printables.com/model/12345",
			# Leading zeros in the ID, and a slug that isn't one Printables makes.
			"https://www.printables.com/model/0042-thing": "https://www.printables.com/model/42-thing",
			"https://www.printables.com/model/12345-a%22b": "https://www.printables.com/model/12345",
		}
		for url, canonical in cases.items():
			with self.subTest(url):
				self.assertEqual(helpers.normalize_printables_url(url), canonical)

	def test_normalize_printables_url_refuses_other_links(self):
		for url in (
			"https://printables.com/",
			"https://thingiverse.com/model/1",
			"https://www.printables.com/search/model/12",
			"https://www.printables.com/english/model/12",
			"ftp://printables.com/model/1",
			"javascript://printables.com/model/1",
			"http://printables.com:443/model/1",
			"",
			None,
		):
			with self.subTest(url):
				self.assertIsNone(helpers.normalize_printables_url(url))

	def test_normalize_printables_url_fits_the_column(self):
		# Adding https://www. to a link that is just under the limit must not
		# push it over: the slug goes before the ID does.
		url = "printables.com/model/12345-" + "a" * (helpers.MAX_URL_LENGTH - 27)
		self.assertLessEqual(len(url), helpers.MAX_URL_LENGTH)
		self.assertEqual(helpers.normalize_printables_url(url), "https://www.printables.com/model/12345")

	def test_invalid_printables_urls(self):
		self.assertFalse(is_valid_printables_url("https://thingiverse.com/thing/1"))
		self.assertFalse(is_valid_printables_url("https://evil.com/https://printables.com"))
		self.assertFalse(is_valid_printables_url(""))
		self.assertFalse(is_valid_printables_url(None))

	def test_printables_host_must_match_exactly(self):
		# A lookalike host that merely starts with printables.com must not pass.
		self.assertFalse(is_valid_printables_url("https://printables.com.evil.com/model/1"))
		self.assertFalse(is_valid_printables_url("https://printables.computer/model/1"))
		self.assertFalse(is_valid_printables_url("https://printables.com./model/1"))

	def test_printables_lookalike_in_userinfo_is_rejected(self):
		# The real host here is evil.com; printables.com is only the credentials.
		self.assertFalse(is_valid_printables_url("https://printables.com@evil.com/"))
		self.assertFalse(is_valid_printables_url("https://www.printables.com@evil.com/x"))

	def test_printables_off_default_port_is_rejected(self):
		self.assertFalse(is_valid_printables_url("https://printables.com:22/x"))

	def test_printables_url_length_is_capped(self):
		# Guards the validator against being handed an unbounded string to walk.
		self.assertFalse(is_valid_printables_url(
			"https://printables.com/" + "a" * helpers.MAX_URL_LENGTH
		))

	def test_printables_validation_is_linear(self):
		# The old regex ended in `.*$`, which backtracks across the whole input
		# when the tail cannot match.
		bait = "https://printables.com/" + "a" * 200_000 + "\n!"
		started = time.perf_counter()
		self.assertFalse(is_valid_printables_url(bait))
		self.assertLess(time.perf_counter() - started, 1.0)

	def test_valid_editor_model_urls(self):
		# An uploaded file, stored as a private-bucket object key with a known
		# CAD extension.
		self.assertTrue(is_valid_editor_model_url("editor_models/abc123.f3d"))
		# A link to a supported editor.
		self.assertTrue(is_valid_editor_model_url("https://cad.onshape.com/documents/abc123"))
		# An uploaded archive — no editor name, but still a source file.
		self.assertTrue(is_valid_editor_model_url("editor_models/abc123.zip"))

	def test_invalid_editor_model_urls(self):
		# Unknown host and no CAD extension.
		self.assertFalse(is_valid_editor_model_url("https://evil.example.com/model"))
		# A key without a recognised editor extension.
		self.assertFalse(is_valid_editor_model_url("editor_models/notes.txt"))
		self.assertFalse(is_valid_editor_model_url(""))


class LayersForMinutesTests(TestCase):
	def test_conversion_table(self):
		# Eight pearls an hour, prorated over six-minute buckets: 0.8 a bucket.
		cases = {
			0: 0,
			5: 0,
			6: 1,
			12: 2,
			29: 3,
			30: 4,
			36: 5,
			60: 8,
			120: 16,
			240: 32,
		}
		for minutes, layers in cases.items():
			with self.subTest(minutes=minutes):
				self.assertEqual(layers_for_minutes(minutes), layers)

	def test_multiplier_scales_the_payout(self):
		cases = {
			("0.5", 120): 8,
			("1.0", 120): 16,
			("1.5", 120): 24,
			("2.0", 120): 32,
			("3.0", 120): 48,
			("2.0", 0): 0,
			# 29 minutes is 4 buckets, i.e. 3.2 pearls flat; 1.5x lands on 4.8.
			("1.5", 29): 5,
		}
		for (multiplier, minutes), layers in cases.items():
			with self.subTest(multiplier=multiplier, minutes=minutes):
				self.assertEqual(
					layers_for_minutes(minutes, Decimal(multiplier)), layers
				)

	def test_part_buckets_round_to_nearest(self):
		# Time is only ever worth whole pearls, and a fraction of a bucket is
		# worth nothing: five minutes buys no bucket at all.
		self.assertEqual(layers_for_minutes(5), 0)
		self.assertEqual(layers_for_minutes(11), 1)
		self.assertEqual(layers_for_minutes(18), 2)


class BuildJournalTimelineTests(TestCase):
	def setUp(self):
		self.user = make_user("timeline")
		self.project = make_project(self.user)

	def test_events_sorted_newest_first(self):
		j1 = make_journal(self.project, time_spent=60)
		ship = make_ship(self.project, journal_minutes=(90, 45))
		j2 = make_journal(self.project, time_spent=30)

		events = build_journal_timeline(
			self.project.journals.filter(ship__isnull=True), [ship]
		)

		self.assertEqual([e["type"] for e in events], ["journal", "ship", "journal"])
		keys = [e["sort_key"] for e in events]
		self.assertEqual(keys, sorted(keys, reverse=True))

	def test_ship_event_totals_journal_time(self):
		ship = make_ship(self.project, journal_minutes=(90, 45))
		events = build_journal_timeline([], [ship])
		self.assertEqual(events[0]["time_spent"], 135)
		self.assertEqual(events[0]["time_display"], "2h 15m")

	def test_ship_event_feedback_defaults_to_empty(self):
		ship = make_ship(self.project, journal_minutes=())
		events = build_journal_timeline([], [ship])
		self.assertEqual(events[0]["feedback"], "")

	def test_internal_comments_never_reach_the_journal_timeline(self):
		ship = make_ship(self.project, journal_minutes=())
		InternalComment.objects.create(ship=ship, author=self.user, text="sus")

		events = build_journal_timeline([], [ship])

		self.assertEqual([e["type"] for e in events], ["ship"])

	def test_empty_inputs(self):
		self.assertEqual(build_journal_timeline([], []), [])


class InternalCommentsForProjectTests(TestCase):
	def test_covers_every_ship_of_the_project_only(self):
		user = make_user("commenter")
		project = make_project(user)
		other_project = make_project(user)
		first = make_ship(project, journal_minutes=())
		second = make_ship(project, journal_minutes=())
		elsewhere = make_ship(other_project, journal_minutes=())

		older = InternalComment.objects.create(ship=first, author=user, text="first ship")
		newer = InternalComment.objects.create(ship=second, author=user, text="second ship")
		InternalComment.objects.create(ship=elsewhere, author=user, text="other project")

		self.assertEqual(list(internal_comments_for_project(project)), [newer, older])


class BuildReviewHistoryTests(TestCase):
	def setUp(self):
		self.user = make_user("historian", slack_username="Historian")
		self.project = make_project(self.user)
		self.ship = make_ship(self.project, journal_minutes=())

	def test_actions_and_comments_interleave_oldest_first(self):
		t1 = T1.objects.create(
			ship=self.ship, reviewer=self.user, feedback="ok", internal_notes="hmm", approved=True
		)
		comment = InternalComment.objects.create(
			ship=self.ship, author=self.user, text="checking the remix claim"
		)
		t2 = T2.objects.create(
			ship=self.ship, reviewer=self.user, feedback="good", justification="solid"
		)

		events = build_review_history(self.ship)

		self.assertEqual([e["type"] for e in events], ["t1", "comment", "t2"])
		self.assertEqual([e["label"] for e in events],
						 ["T1 Review", "Internal comment", "T2 Review"])
		self.assertEqual([e["at"] for e in events],
						 [t1.reviewed_at, comment.created_at, t2.reviewed_at])
		self.assertEqual({e["actor"] for e in events}, {"Historian"})

	def test_comments_from_other_ships_of_the_project_are_flagged(self):
		earlier_ship = make_ship(self.project, journal_minutes=())
		InternalComment.objects.create(ship=earlier_ship, author=self.user, text="from the last ship")
		InternalComment.objects.create(ship=self.ship, author=self.user, text="on this ship")

		events = build_review_history(self.ship)

		self.assertEqual([e["other_ship"] for e in events], [True, False])

	def test_reviews_of_earlier_ships_of_the_project_are_included(self):
		earlier_ship = make_ship(self.project, journal_minutes=())
		T1.objects.create(
			ship=earlier_ship, reviewer=self.user, feedback="no", internal_notes="thin", approved=False
		)
		T2.objects.create(
			ship=earlier_ship, reviewer=self.user, feedback="back to T1",
			justification="needs work", decision=T2.Decision.RETURN_T1
		)
		T1.objects.create(
			ship=self.ship, reviewer=self.user, feedback="ok", internal_notes="better", approved=True
		)

		events = build_review_history(self.ship)

		self.assertEqual([e["type"] for e in events], ["t1", "t2", "t1"])
		self.assertEqual([e["other_ship"] for e in events], [True, True, False])
		self.assertEqual(
			[e["ship_id"] for e in events],
			[earlier_ship.id, earlier_ship.id, self.ship.id],
		)

	def test_t3_returns_are_included(self):
		T1.objects.create(
			ship=self.ship, reviewer=self.user, feedback="ok", internal_notes="fine", approved=True
		)
		T2.objects.create(ship=self.ship, reviewer=self.user, feedback="good", justification="solid")
		t3 = T3.objects.create(
			ship=self.ship, reviewer=self.user, decision=T3.Decision.RETURN_T1,
			internal_notes="timelapse gaps", payout_time=0, airtable_time=0,
		)

		events = build_review_history(self.ship)

		self.assertEqual([e["type"] for e in events], ["t1", "t2", "t3"])
		self.assertEqual(events[-1]["review"], t3)
		self.assertEqual(events[-1]["label"], "T3 Review")

	def test_timelapse_pass_notes_are_one_event_per_pass(self):
		first = make_journal(self.project, ship=self.ship)
		second = make_journal(self.project, ship=self.ship)
		approve_timelapse(first, reviewer=self.user, internal_notes="screen is blank half the time")
		approve_timelapse(second, reviewer=self.user, internal_notes="screen is blank half the time")
		T1.objects.create(
			ship=self.ship, reviewer=self.user, feedback="ok", internal_notes="fine", approved=True
		)

		events = build_review_history(self.ship)

		self.assertEqual([e["type"] for e in events], ["timelapse", "t1"])
		self.assertEqual(events[0]["notes"], "screen is blank half the time")
		self.assertEqual(events[0]["actor"], "Historian")
		self.assertFalse(events[0]["other_ship"])

	def test_timelapse_passes_without_notes_are_left_out(self):
		approve_timelapse(make_journal(self.project, ship=self.ship), internal_notes="")
		self.assertEqual(build_review_history(self.ship), [])

	def test_other_projects_are_untouched(self):
		other_ship = make_ship(make_project(self.user), journal_minutes=())
		InternalComment.objects.create(ship=other_ship, author=self.user, text="elsewhere")
		T1.objects.create(
			ship=other_ship, reviewer=self.user, feedback="nope", internal_notes="no", approved=False
		)
		self.assertEqual(build_review_history(self.ship), [])


class GetClientIpTests(TestCase):
	def setUp(self):
		self.factory = RequestFactory()

	def test_uses_first_forwarded_ip(self):
		request = self.factory.get("/", HTTP_X_FORWARDED_FOR="1.2.3.4, 5.6.7.8")
		self.assertEqual(get_client_ip(request), "1.2.3.4")

	def test_falls_back_to_remote_addr(self):
		request = self.factory.get("/")
		self.assertEqual(get_client_ip(request), "127.0.0.1")


class RecordAuditTests(TestCase):
	def setUp(self):
		self.factory = RequestFactory()
		self.user = make_user("auditor")

	def _post_request(self, data=None, user=None):
		request = self.factory.post("/some/path/", data or {})
		request.user = user or self.user
		return request

	def test_creates_audit_log_with_form_data(self):
		request = self._post_request({"field": "value", "csrfmiddlewaretoken": "secret"})
		record_audit(request, "test_action", target="Thing #1", metadata={"a": 1})

		log = AuditLog.objects.get()
		self.assertEqual(log.actor, self.user)
		self.assertEqual(log.action, "test_action")
		self.assertEqual(log.target, "Thing #1")
		self.assertEqual(log.path, "/some/path/")
		self.assertEqual(log.method, "POST")
		self.assertEqual(log.metadata, {"a": 1})
		self.assertEqual(log.form_data, {"field": "value"})
		self.assertNotIn("csrfmiddlewaretoken", log.form_data)

	def test_multi_value_fields_stored_as_lists(self):
		request = self._post_request({"groups": ["1", "2"]})
		record_audit(request, "test_action")
		self.assertEqual(AuditLog.objects.get().form_data, {"groups": ["1", "2"]})

	def test_anonymous_actor_is_null(self):
		from django.contrib.auth.models import AnonymousUser
		request = self._post_request()
		request.user = AnonymousUser()
		record_audit(request, "anon_action")
		self.assertIsNone(AuditLog.objects.get().actor)

	def test_uploaded_file_names_recorded(self):
		upload = SimpleUploadedFile("photo.png", b"data")
		request = self.factory.post("/p/", {"image": upload})
		request.user = self.user
		record_audit(request, "upload_action")
		log = AuditLog.objects.get()
		self.assertEqual(log.form_data["_uploaded_files"], {"image": ["photo.png"]})

	def test_long_target_truncated(self):
		request = self._post_request()
		record_audit(request, "test_action", target="x" * 500)
		self.assertEqual(len(AuditLog.objects.get().target), 255)


class FileValidationTests(TestCase):
	def test_validate_file_size_boundaries(self):
		exactly_1mb = SimpleUploadedFile("f", b"\0" * (1024 * 1024))
		over_1mb = SimpleUploadedFile("f", b"\0" * (1024 * 1024 + 1))
		self.assertTrue(validate_file_size(exactly_1mb, 1))
		self.assertFalse(validate_file_size(over_1mb, 1))

	def test_sniff_image_extension_formats(self):
		self.assertEqual(sniff_image_extension(image_upload(fmt="PNG")), ".png")
		self.assertEqual(sniff_image_extension(image_upload(fmt="JPEG")), ".jpg")
		self.assertEqual(sniff_image_extension(image_upload(fmt="GIF")), ".gif")
		self.assertEqual(sniff_image_extension(image_upload(fmt="WEBP")), ".webp")

	def test_sniff_image_extension_rejects_non_images(self):
		fake = SimpleUploadedFile("fake.png", b"not an image at all")
		self.assertIsNone(sniff_image_extension(fake))

	def test_sniff_image_extension_rejects_disallowed_format(self):
		buf = io.BytesIO()
		from PIL import Image
		Image.new("RGB", (2, 2)).save(buf, format="BMP")
		bmp = SimpleUploadedFile("image.bmp", buf.getvalue())
		self.assertIsNone(sniff_image_extension(bmp))

	def test_sniff_resets_file_position(self):
		upload = image_upload()
		sniff_image_extension(upload)
		self.assertEqual(upload.tell(), 0)

	def test_random_storage_key_format(self):
		key = random_storage_key("images", ".png")
		self.assertRegex(key, r"^images/[0-9a-f]{32}\.png$")
		self.assertNotEqual(key, random_storage_key("images", ".png"))


class SsrfGuardTests(TestCase):
	"""Tests for the private-network guards around outbound HEAD requests."""

	def test_is_public_ip(self):
		public = ["8.8.8.8", "1.1.1.1", "2606:4700:4700::1111"]
		private = ["10.0.0.1", "192.168.1.1", "172.16.0.1", "127.0.0.1",
				   "169.254.1.1", "224.0.0.1", "0.0.0.0", "::1"]
		for ip in public:
			self.assertTrue(helpers._is_public_ip(ipaddress.ip_address(ip)), ip)
		for ip in private:
			self.assertFalse(helpers._is_public_ip(ipaddress.ip_address(ip)), ip)

	@patch("atlantis_site.views.helpers.socket.getaddrinfo")
	def test_host_resolving_to_private_ip_rejected(self, mock_dns):
		mock_dns.return_value = [(None, None, None, None, ("127.0.0.1", 0))]
		self.assertFalse(helpers._host_resolves_to_public("internal.example.com"))

	@patch("atlantis_site.views.helpers.socket.getaddrinfo")
	def test_host_resolving_to_public_ip_accepted(self, mock_dns):
		mock_dns.return_value = [(None, None, None, None, ("93.184.216.34", 0))]
		self.assertTrue(helpers._host_resolves_to_public("example.com"))

	@patch("atlantis_site.views.helpers.socket.getaddrinfo")
	def test_unresolvable_host_rejected(self, mock_dns):
		import socket
		mock_dns.side_effect = socket.gaierror
		self.assertFalse(helpers._host_resolves_to_public("nope.invalid"))

	def test_empty_host_rejected(self):
		self.assertFalse(helpers._host_resolves_to_public(""))

	@patch("atlantis_site.views.helpers.socket.getaddrinfo")
	def test_ipv4_mapped_ipv6_unwrapped(self, mock_dns):
		mock_dns.return_value = [(None, None, None, None, ("::ffff:127.0.0.1", 0))]
		self.assertFalse(helpers._host_resolves_to_public("sneaky.example.com"))


def _response(status=200, headers=None, redirect=False):
	response = MagicMock()
	response.headers = headers or {}
	response.is_redirect = redirect
	response.is_permanent_redirect = False
	return response


@patch("atlantis_site.views.helpers._validated_public_ip", return_value="93.184.216.34")
class SafeHeadTests(TestCase):
	def test_rejects_non_http_schemes(self, _ip):
		self.assertIsNone(helpers._safe_head("ftp://example.com/file"))
		self.assertIsNone(helpers._safe_head("file:///etc/passwd"))
		self.assertIsNone(helpers._safe_head("not a url"))

	@patch("atlantis_site.views.helpers._pinned_head")
	def test_returns_response_for_plain_url(self, mock_head, _ip):
		mock_head.return_value = _response(headers={"Content-Type": "image/png"})
		response = helpers._safe_head("https://example.com/a.png")
		self.assertIsNotNone(response)

	@patch("atlantis_site.views.helpers._pinned_head")
	def test_follows_redirects_manually(self, mock_head, _ip):
		final = _response(headers={"Content-Type": "image/png"})
		hop = _response(headers={"Location": "https://example.com/real.png"}, redirect=True)
		mock_head.side_effect = [hop, final]
		self.assertIs(helpers._safe_head("https://example.com/a"), final)
		self.assertEqual(mock_head.call_count, 2)

	@patch("atlantis_site.views.helpers._pinned_head")
	def test_gives_up_after_max_redirects(self, mock_head, _ip):
		hop = _response(headers={"Location": "https://example.com/loop"}, redirect=True)
		mock_head.return_value = hop
		self.assertIsNone(helpers._safe_head("https://example.com/a", max_redirects=3))

	@patch("atlantis_site.views.helpers._pinned_head")
	def test_redirect_to_private_host_blocked(self, mock_head, _ip):
		_ip.side_effect = ["93.184.216.34", None]
		hop = _response(headers={"Location": "http://169.254.169.254/meta"}, redirect=True)
		mock_head.return_value = hop
		self.assertIsNone(helpers._safe_head("https://example.com/a"))

	def test_rejects_off_default_ports(self, _ip):
		# Otherwise a caller-supplied URL turns this into a port prober for any
		# public host.
		self.assertIsNone(helpers._safe_head("http://example.com:22/"))
		self.assertIsNone(helpers._safe_head("https://example.com:6379/"))
		self.assertIsNone(helpers._safe_head("http://example.com:443/"))

	@patch("atlantis_site.views.helpers._pinned_head")
	def test_allows_explicit_default_ports(self, mock_head, _ip):
		mock_head.return_value = _response(headers={"Content-Type": "image/png"})
		self.assertIsNotNone(helpers._safe_head("https://example.com:443/a.png"))
		self.assertIsNotNone(helpers._safe_head("http://example.com:80/a.png"))

	def test_rejects_overlong_urls(self, _ip):
		self.assertIsNone(
			helpers._safe_head("https://example.com/" + "a" * helpers.MAX_URL_LENGTH)
		)

	@patch("atlantis_site.views.helpers._pinned_head")
	def test_redirect_to_off_default_port_blocked(self, mock_head, _ip):
		hop = _response(headers={"Location": "http://example.com:6379/"}, redirect=True)
		mock_head.return_value = hop
		self.assertIsNone(helpers._safe_head("https://example.com/a"))

	@patch("atlantis_site.views.helpers._pinned_head")
	def test_head_is_pinned_to_validated_ip(self, mock_head, _ip):
		# DNS-rebinding guard: the HEAD must target the IP we validated, never
		# re-resolve the hostname.
		mock_head.return_value = _response(headers={"Content-Type": "image/png"})
		helpers._safe_head("https://example.com/a.png")
		url_arg, ip_arg = mock_head.call_args.args[:2]
		self.assertEqual(url_arg, "https://example.com/a.png")
		self.assertEqual(ip_arg, "93.184.216.34")


class PinnedIPAdapterTests(TestCase):
	"""The adapter must connect to the vetted IP while keeping TLS identity."""

	@patch("atlantis_site.views.helpers.HTTPAdapter.send")
	def test_https_pins_ip_and_preserves_sni(self, mock_super_send):
		import requests as _requests
		adapter = helpers._PinnedIPAdapter("93.184.216.34")
		request = _requests.Request("HEAD", "https://example.com/a.png").prepare()
		adapter.send(request)
		sent = mock_super_send.call_args.args[0]
		self.assertEqual(sent.url, "https://93.184.216.34/a.png")
		self.assertEqual(sent.headers["Host"], "example.com")
		self.assertEqual(adapter.poolmanager.connection_pool_kw["server_hostname"], "example.com")
		self.assertEqual(adapter.poolmanager.connection_pool_kw["assert_hostname"], "example.com")

	@patch("atlantis_site.views.helpers.HTTPAdapter.send")
	def test_ipv6_target_is_bracketed(self, mock_super_send):
		import requests as _requests
		adapter = helpers._PinnedIPAdapter("2606:2800:220:1:248:1893:25c8:1946")
		request = _requests.Request("HEAD", "https://example.com/a.png").prepare()
		adapter.send(request)
		sent = mock_super_send.call_args.args[0]
		self.assertEqual(sent.url, "https://[2606:2800:220:1:248:1893:25c8:1946]/a.png")


class ContentTypeValidatorTests(TestCase):
	@patch("atlantis_site.views.helpers._safe_head")
	def test_is_valid_image_url(self, mock_head):
		mock_head.return_value = _response(headers={"Content-Type": "image/png"})
		self.assertTrue(is_valid_image_url("https://example.com/a.png"))

		mock_head.return_value = _response(headers={"Content-Type": "text/html"})
		self.assertFalse(is_valid_image_url("https://example.com/page"))

		mock_head.return_value = None
		self.assertFalse(is_valid_image_url("https://example.com/blocked"))

		mock_head.side_effect = Exception("boom")
		self.assertFalse(is_valid_image_url("https://example.com/error"))

	@patch("atlantis_site.views.helpers._safe_head")
	def test_is_valid_stl_url_content_types(self, mock_head):
		for content_type in ("model/stl", "model/x.stl-ascii", "model/x.stl-binary", "application/sla"):
			mock_head.return_value = _response(headers={"Content-Type": content_type})
			self.assertTrue(is_valid_stl_url("https://example.com/m"), content_type)

	@patch("atlantis_site.views.helpers._safe_head")
	def test_is_valid_stl_url_octet_stream_requires_stl_path(self, mock_head):
		mock_head.return_value = _response(headers={"Content-Type": "application/octet-stream"})
		self.assertTrue(is_valid_stl_url("https://example.com/model.STL"))
		self.assertFalse(is_valid_stl_url("https://example.com/model.zip"))

	@patch("atlantis_site.views.helpers._safe_head")
	def test_is_valid_stl_url_rejects_other_types(self, mock_head):
		mock_head.return_value = _response(headers={"Content-Type": "text/html"})
		self.assertFalse(is_valid_stl_url("https://example.com/model.stl"))


class SlackDmTests(TestCase):
	@patch("atlantis_site.views.helpers.slack_client.chat_postMessage")
	def test_returns_true_on_success(self, mock_post):
		self.assertTrue(send_slack_dm("hello", "U123"))
		mock_post.assert_called_once_with(channel="U123", text="hello")

	@patch("atlantis_site.views.helpers.slack_client.chat_postMessage")
	def test_returns_false_on_slack_error(self, mock_post):
		mock_post.side_effect = SlackApiError("nope", {"ok": False})
		self.assertFalse(send_slack_dm("hello", "U123"))

	@staticmethod
	def _rate_limited(retry_after="7"):
		response = MagicMock(status_code=429, headers={"Retry-After": retry_after})
		return SlackApiError("ratelimited", response)

	@patch("atlantis_site.views.helpers.time.sleep")
	@patch("atlantis_site.views.helpers.slack_client.chat_postMessage")
	def test_waits_out_a_rate_limit_when_asked(self, mock_post, sleep):
		mock_post.side_effect = [self._rate_limited("7"), self._rate_limited("500"), {"ts": "1.0"}]
		self.assertEqual(send_slack_dm("hello", "U123", rate_limit_retries=3), "1.0")
		# As long as Slack asked, but never longer than the cap.
		self.assertEqual([call.args[0] for call in sleep.call_args_list], [7, helpers.SLACK_RETRY_AFTER_MAX])

	@patch("atlantis_site.views.helpers.time.sleep")
	@patch("atlantis_site.views.helpers.slack_client.chat_postMessage")
	def test_gives_up_after_its_retries_and_by_default(self, mock_post, sleep):
		mock_post.side_effect = self._rate_limited()
		self.assertFalse(send_slack_dm("hello", "U123", rate_limit_retries=2))
		self.assertEqual(mock_post.call_count, 3)
		mock_post.reset_mock()
		sleep.reset_mock()
		self.assertFalse(send_slack_dm("hello", "U123"))
		self.assertEqual(mock_post.call_count, 1)
		sleep.assert_not_called()

	@patch("atlantis_site.views.helpers.time.sleep")
	@patch("atlantis_site.views.helpers.slack_client.chat_postMessage")
	def test_other_errors_are_not_retried(self, mock_post, sleep):
		mock_post.side_effect = SlackApiError("channel_not_found", MagicMock(status_code=200, headers={}))
		self.assertFalse(send_slack_dm("hello", "U123", rate_limit_retries=3))
		self.assertEqual(mock_post.call_count, 1)


class PrintablesFilesTests(TestCase):
	def test_lists_every_file_with_its_preview_link(self):
		# The shape Printables answers with: files grouped by kind, a folder's
		# contents in the same lists with the folder named, "" or null at the top.
		model = {
			"id": "1871222",
			"slug": "waste-bin",
			"stls": [
				{"id": "7819260", "name": "waste bin - top.step", "folder": "CAD"},
				{"id": "7819259", "name": "waste bin - top.stl", "folder": ""},
			],
			"gcodes": [{"id": "8204771", "name": "base.gcode", "folder": None}],
			"slas": [],
			"otherFiles": [{"id": "8197062", "name": "README", "folder": "docs"}],
		}
		files = helpers.printables_files(model)
		self.assertEqual(
			[(f["folder"], f["name"], f["type"]) for f in files],
			[
				("", "base.gcode", "GCODE"),
				("", "waste bin - top.stl", "STL"),
				("CAD", "waste bin - top.step", "STEP"),
				("docs", "README", ""),
			],
		)
		# The link Printables itself gives file 7819259.
		self.assertEqual(
			files[1]["url"],
			"https://www.printables.com/model/1871222-waste-bin/files#preview.file.u0bgT",
		)


class PrintablesFileTreeTests(TestCase):
	def test_groups_files_into_folders_with_counts(self):
		files = [
			{"name": "a.stl", "folder": ""},
			{"name": "b.step", "folder": "CAD"},
			{"name": "c.stl", "folder": "CAD/old"},
			{"name": "d.3mf", "folder": "Prints"},
		]
		tree = helpers.printables_file_tree(files)
		self.assertEqual(tree["count"], 4)
		self.assertEqual([f["name"] for f in tree["files"]], ["a.stl"])
		cad, prints = tree["folders"]
		self.assertEqual((cad["name"], cad["count"], prints["name"], prints["count"]), ("CAD", 2, "Prints", 1))
		self.assertEqual([f["name"] for f in cad["files"]], ["b.step"])
		self.assertEqual([(f["name"], [x["name"] for x in f["files"]]) for f in cad["folders"]], [("old", ["c.stl"])])


class PrintablesLicenseTermsTests(TestCase):
	def test_reads_the_ticks_and_crosses_from_the_license_html(self):
		# Printables' own content for CC BY-NC, trimmed: a mix of marks.
		content = (
			'<hr>\r\n'
			'<div><span style="color:#cb2c2c; font-weight:bold;">✖ </span> | Sharing without ATTRIBUTION  </div>\r\n'
			'<div><span style="color:#5daf0b; font-weight:bold;">✔ </span> | Remix Culture allowed  </div>\r\n'
			'<div><span style="color:#cb2c2c; font-weight:bold;">✖ </span> | Non-commercial Use (only for personal use)  </div>\r\n'
			# The GPL's note, which comes without a span.
			'&nbspℹ&nbsp&nbsp| Share under the same license  </div>'
		)
		self.assertEqual(helpers.printables_license_terms(content), [
			{"mark": "no", "text": "Sharing without ATTRIBUTION"},
			{"mark": "yes", "text": "Remix Culture allowed"},
			{"mark": "no", "text": "Non-commercial Use (only for personal use)"},
			{"mark": "info", "text": "Share under the same license"},
		])
		self.assertEqual(helpers.printables_license_terms(None), [])


class GetModelInfoTests(TestCase):
	@patch("atlantis_site.views.helpers.requests.post")
	def test_returns_print_payload(self, mock_post):
		mock_post.return_value.json.return_value = {
			"data": {"print": {"id": "1", "makesCount": 3}}
		}
		self.assertEqual(helpers.get_model_info("1"), {"id": "1", "makesCount": 3})

	@patch("atlantis_site.views.helpers.requests.post")
	def test_raises_on_graphql_errors(self, mock_post):
		mock_post.return_value.json.return_value = {"errors": [{"message": "bad"}], "data": None}
		with self.assertRaises(ValueError):
			helpers.get_model_info("1")

	@patch("atlantis_site.views.helpers.requests.post")
	def test_raises_when_printables_has_no_such_model(self, mock_post):
		# Printables answers an unknown ID with a null print and no errors.
		mock_post.return_value.json.return_value = {"data": {"print": None}}
		with self.assertRaises(ValueError):
			helpers.get_model_info("1")

	@patch("atlantis_site.views.helpers.requests.post")
	def test_answer_is_cached(self, mock_post):
		mock_post.return_value.json.return_value = {
			"data": {"print": {"id": "1", "makesCount": 3}}
		}
		helpers.get_model_info("1")
		self.assertEqual(helpers.get_model_info("1"), {"id": "1", "makesCount": 3})
		mock_post.assert_called_once()

	@patch("atlantis_site.views.helpers.requests.post")
	def test_failure_is_remembered_briefly(self, mock_post):
		mock_post.side_effect = ConnectionError("printables down")
		with self.assertRaises(ConnectionError):
			helpers.get_model_info("1")
		# The second page view fails fast instead of waiting on another timeout.
		with self.assertRaises(ValueError):
			helpers.get_model_info("1")
		mock_post.assert_called_once()


class RunInBackgroundTests(TestCase):
	def test_runs_inline_under_the_test_runner(self):
		job = MagicMock()
		helpers.run_in_background(job, "a", b=2)
		job.assert_called_once_with("a", b=2)

	def test_hands_the_job_to_the_pool_outside_tests(self):
		job = MagicMock()
		with self.settings(RUN_BACKGROUND_INLINE=False), \
				patch.object(helpers, "_background") as pool:
			helpers.run_in_background(job, "a")
		job.assert_not_called()
		pool.submit.assert_called_once()
		# What the pool would run calls the job.
		fn, *args = pool.submit.call_args.args
		with patch.object(helpers.connections, "close_all") as close_all:
			fn(*args)
		job.assert_called_once_with("a")
		close_all.assert_called_once()

	def test_a_failing_job_is_logged_not_raised(self):
		job = MagicMock(side_effect=RuntimeError("slack down"))
		with self.assertLogs("atlantis_site.views.helpers", level="ERROR"):
			helpers.run_in_background(job)


class DisplayNameTests(TestCase):
	def test_none_user(self):
		self.assertEqual(display_name(None), "deleted user")

	def test_prefers_slack_username(self):
		user = make_user("subname", slack_username="cool-slack-name")
		self.assertEqual(display_name(user), "cool-slack-name")

	def test_falls_back_to_username_when_no_slack_name(self):
		user = make_user("subname2", slack_username="")
		self.assertEqual(display_name(user), "subname2")

	def test_falls_back_to_username_when_no_profile(self):
		user = User.objects.create_user(username="noprofile", password="pw")
		self.assertEqual(display_name(user), "noprofile")


class AddBarsTests(TestCase):
	def test_scales_to_largest_value(self):
		rows = add_bars([{"value": 10}, {"value": 5}, {"value": 0}])
		self.assertEqual([r["bar"] for r in rows], [100.0, 50.0, 0.0])

	def test_all_zero_values_do_not_divide_by_zero(self):
		rows = add_bars([{"value": 0}, {"value": 0}])
		self.assertEqual([r["bar"] for r in rows], [0.0, 0.0])

	def test_empty_rows(self):
		self.assertEqual(add_bars([]), [])

	def test_custom_value_key(self):
		rows = add_bars([{"n": 4}, {"n": 2}], value_key="n")
		self.assertEqual([r["bar"] for r in rows], [100.0, 50.0])


class ReviewerLeaderboardTests(TestCase):
	def test_ranks_reviewers_by_count(self):
		from ..models import T1
		author = make_user("author")
		project = make_project(author)
		busy = make_user("busy", slack_username="Busy Reviewer")
		quiet = make_user("quiet")
		idle = make_user("idle")

		for _ in range(3):
			ship = make_ship(project, journal_minutes=())
			T1.objects.create(ship=ship, reviewer=busy, feedback="", internal_notes="", approved=True)
		ship = make_ship(project, journal_minutes=())
		T1.objects.create(ship=ship, reviewer=quiet, feedback="", internal_notes="", approved=True)

		rows = reviewer_leaderboard("t1_reviews")
		self.assertEqual(rows[0], {"label": "Busy Reviewer", "value": 3, "bar": 100.0})
		self.assertEqual(rows[1]["value"], 1)
		self.assertNotIn("idle", [r["label"] for r in rows])

	def test_limit(self):
		from ..models import T1
		author = make_user("author")
		project = make_project(author)
		for i in range(4):
			reviewer = make_user(f"reviewer{i}")
			ship = make_ship(project, journal_minutes=())
			T1.objects.create(ship=ship, reviewer=reviewer, feedback="", internal_notes="", approved=True)
		self.assertEqual(len(reviewer_leaderboard("t1_reviews", limit=2)), 2)

	def test_since_counts_only_recent_reviews(self):
		from datetime import timedelta
		from django.utils import timezone
		from ..models import T1
		author = make_user("author")
		project = make_project(author)
		reviewer = make_user("reviewer")
		old = T1.objects.create(ship=make_ship(project, journal_minutes=()), reviewer=reviewer, feedback="", internal_notes="", approved=True)
		T1.objects.filter(pk=old.pk).update(reviewed_at=timezone.now() - timedelta(days=30))
		T1.objects.create(ship=make_ship(project, journal_minutes=()), reviewer=reviewer, feedback="", internal_notes="", approved=True)

		self.assertEqual(reviewer_leaderboard("t1_reviews")[0]["value"], 2)
		since = timezone.now() - timedelta(days=7)
		self.assertEqual(reviewer_leaderboard("t1_reviews", since=since)[0]["value"], 1)

	def test_timelapse_board_scores_hours_reviewed(self):
		author = make_user("author")
		project = make_project(author)
		long_haul = make_user("long_haul")
		many_short = make_user("many_short")
		approve_timelapse(make_journal(project, time_spent=150), reviewer=long_haul)
		for _ in range(3):
			approve_timelapse(make_journal(project, time_spent=10), reviewer=many_short)

		rows = reviewer_leaderboard("timelapse_reviews", hours=True)
		self.assertEqual([r["label"] for r in rows], ["long_haul", "many_short"])
		self.assertEqual(rows[0]["value"], "2h 30m")
		self.assertEqual(rows[0]["bar"], 100.0)
		self.assertEqual(rows[1]["value"], "0h 30m")
		self.assertEqual(rows[1]["bar"], 20.0)

	def test_boards_split_all_time_and_this_week(self):
		from datetime import timedelta
		from django.utils import timezone
		from ..models import T2
		author = make_user("author")
		project = make_project(author)
		reviewer = make_user("reviewer")
		old = T2.objects.create(ship=make_ship(project, journal_minutes=()), reviewer=reviewer, feedback="", justification="")
		T2.objects.filter(pk=old.pk).update(reviewed_at=timezone.now() - timedelta(days=30))

		boards = reviewer_leaderboards("t2_reviews")
		self.assertEqual(boards["all"][0]["value"], 1)
		self.assertEqual(boards["week"], [])
		self.assertEqual(boards["unit"], "Reviews")
