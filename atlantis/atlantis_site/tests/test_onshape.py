import base64
from unittest.mock import patch

from django.core.cache import cache
from django.test import override_settings
from django.urls import reverse

from .. import onshape
from ..models import OnshapeAccount
from .base import BaseTestCase, grant_perms, make_project, make_ship, make_user

DID = "0123456789abcdef01234567"
WID = "89abcdef0123456789abcdef"
PS = "fedcba9876543210fedcba98"
ASM = "1a2b3c4d5e6f7a8b9c0d1e2f"
LINK = f"https://cad.onshape.com/documents/{DID}/w/{WID}/e/{PS}"

KEYS = dict(
	ONSHAPE_CLIENT_ID="client", ONSHAPE_CLIENT_SECRET="secret",
	ONSHAPE_REDIRECT_URI="https://testserver/root/onshape/callback",
	ONSHAPE_ACCESS_KEY="", ONSHAPE_SECRET_KEY="",
)

TRIANGLE = {"vertices": [[0, 0, 0], [0.01, 0, 0], [0, 0.01, 0]], "vertexNormals": [[0, 0, 1]] * 3}
ELEMENTS = [
	{"id": PS, "name": "Part Studio 1", "elementType": "PARTSTUDIO", "microversionId": "a" * 24, "lengthUnits": "millimeter"},
	{"id": ASM, "name": "Assembly 1", "elementType": "ASSEMBLY", "microversionId": "b" * 24, "lengthUnits": "millimeter"},
	{"id": "c" * 24, "name": "Drawing 1", "elementType": "DRAWING", "microversionId": "c" * 24},
]
FACES = [{"id": "JHD", "name": "Part 1", "color": base64.b64encode(bytes([255, 0, 0, 255])).decode(),
	"faces": [{"id": "F1", "facets": [TRIANGLE]}]}]
PARTS = [{"partId": "JHD", "name": "Bracket", "isHidden": False, "appearance": {"color": [0, 0, 255]},
	"material": {"displayName": "PLA", "properties": [{"name": "DENSITY", "value": 1240, "units": "kg/m^3"}]}}]
FEATURES = {"features": [
	{"btType": "BTMSketch-151", "featureType": "newSketch", "featureId": "S1", "name": "Sketch 1", "parameters": []},
	{"btType": "BTMFeature-134", "featureType": "extrude", "featureId": "E1", "name": "Extrude 1", "parameters": [
		{"btType": "BTMParameterEnum-145", "parameterId": "operationType", "value": "NEW"},
		{"btType": "BTMParameterQuantity-147", "parameterId": "depth", "expression": "25 mm"},
	]},
], "featureStates": {"E1": {"featureStatus": "OK"}}}
ASSEMBLY = {"rootAssembly": {
	"instances": [{"id": "I1", "name": "Bracket <1>", "type": "Part", "partId": "JHD", "elementId": PS,
		"documentId": DID, "documentMicroversion": "d" * 24, "configuration": "default"}],
	"occurrences": [{"path": ["I1"], "transform": [1, 0, 0, 0.1, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1]}],
	"features": [{"featureType": "mate", "featureData": {"name": "Fastened 1", "mateType": "FASTENED"}}],
}, "subAssemblies": []}


def answer(path, params=None):
	"""Stand-in Onshape answers, by path."""
	if path.endswith("/elements"):
		return ELEMENTS
	if path.endswith("/tessellatedfaces"):
		return FACES
	if path.startswith("/parts/"):
		return PARTS
	if path.endswith("/features"):
		return FEATURES
	if path.startswith("/assemblies/"):
		return ASSEMBLY
	return onshape.OnshapeError("missing", path)


class Answers:
	"""Stands in for Caller.many, counting the GETs it answers."""

	def __init__(self):
		self.paths = []

	def __call__(self, requests_):
		self.paths += [path for path, _ in requests_]
		return [answer(path, params) for path, params in requests_]


class OnshapeLinkTests(BaseTestCase):
	def test_reads_a_document_link(self):
		self.assertEqual(onshape.parse_document_link(LINK), {"did": DID, "wvm": "w", "wvmid": WID, "eid": PS})

	def test_refuses_anything_that_isnt_cad_onshape(self):
		for value in (
			f"https://cad.onshape.com@example.com/documents/{DID}/w/{WID}",
			f"http://cad.onshape.com/documents/{DID}/w/{WID}",
			f"https://example.onshape.com/documents/{DID}/w/{WID}",
			"https://cad.onshape.com/documents/abc/w/def",
			"editor_models/abc.f3d",
			"",
		):
			with self.subTest(value=value):
				self.assertIsNone(onshape.parse_document_link(value))


@override_settings(**KEYS)
class OnshapePreviewTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		cache.clear()
		self.reviewer = grant_perms(make_user("t1rev"), "t1_review")
		self.client.force_login(self.reviewer)
		self.project = make_project(make_user("author"), shippable=True, editor_model_url=LINK)
		self.ship = make_ship(self.project, journal_minutes=(60,))

	def connect(self):
		account = OnshapeAccount.objects.create(user=self.reviewer)
		account.save_token({"access_token": "token", "refresh_token": "refresh", "expires_in": 3600})
		account.save()
		return account

	def test_the_review_page_shows_the_card_for_an_onshape_link(self):
		response = self.client.get(reverse("review_project", args=[self.ship.id]))
		self.assertContains(response, f'data-onshape-url="{reverse("onshape_document", args=[self.project.id])}"')

	def test_without_a_connection_the_reviewer_is_asked_to_connect(self):
		response = self.client.get(reverse("onshape_document", args=[self.project.id]))
		self.assertEqual(response.status_code, 401)
		self.assertEqual(response.json()["error"], "connect")
		self.assertTrue(response.json()["canConnect"])

	def test_tabs_and_a_part_studio_are_read_as_the_reviewer_once(self):
		self.connect()
		answers = Answers()
		with patch.object(onshape.Caller, "many", side_effect=answers):
			document = self.client.get(reverse("onshape_document", args=[self.project.id])).json()
			self.assertEqual(len(answers.paths), 1)
			tab = self.client.get(reverse("onshape_tab", args=[self.project.id, PS])).json()
			self.assertEqual(len(answers.paths), 3)
			self.client.get(reverse("onshape_tab", args=[self.project.id, PS]))
			self.assertEqual(len(answers.paths), 3)
		self.assertNotIn("name", document)
		self.assertEqual([t["id"] for t in document["tabs"]], [PS, ASM])
		self.assertEqual(document["start"], PS)
		self.assertEqual(tab["bodies"][0]["name"], "Bracket")
		self.assertEqual(tab["bodies"][0]["material"], "PLA")
		self.assertAlmostEqual(tab["bodies"][0]["density"], 1.24)
		self.assertIsNone(tab["features"])

	def test_the_feature_list_is_read_only_when_asked_for(self):
		self.connect()
		answers = Answers()
		with patch.object(onshape.Caller, "many", side_effect=answers):
			document = self.client.get(reverse("onshape_document", args=[self.project.id])).json()
			self.assertNotIn("featuresUrl", document["tabs"][1])
			features = self.client.get(document["tabs"][0]["featuresUrl"]).json()
			self.client.get(document["tabs"][0]["featuresUrl"])
		self.assertEqual([f["name"] for f in features["features"]], ["Sketch 1", "Extrude 1"])
		self.assertEqual(sum(path.endswith("/features") for path in answers.paths), 1)

	def test_an_assembly_shares_the_part_studio_its_tab_read(self):
		self.connect()
		answers = Answers()
		with patch.object(onshape.Caller, "many", side_effect=answers):
			self.client.get(reverse("onshape_tab", args=[self.project.id, PS]))
			before = len(answers.paths)
			self.client.get(reverse("onshape_tab", args=[self.project.id, ASM]))
		self.assertEqual([p for p in answers.paths[before:] if not p.endswith("/elements")], [p for p in answers.paths[before:] if p.startswith("/assemblies/")])

	def test_the_preview_is_sent_compressed(self):
		self.connect()
		with patch.object(onshape.Caller, "many", side_effect=Answers()):
			response = self.client.get(reverse("onshape_tab", args=[self.project.id, PS]), HTTP_ACCEPT_ENCODING="gzip")
		self.assertEqual(response.get("Content-Encoding"), "gzip")

	def test_an_assembly_places_its_parts(self):
		self.connect()
		with patch.object(onshape.Caller, "many", side_effect=Answers()):
			tab = self.client.get(reverse("onshape_tab", args=[self.project.id, ASM])).json()
		self.assertEqual(tab["occurrences"][0]["path"], ["Bracket <1>"])
		self.assertEqual(tab["occurrences"][0]["transform"][3], 0.1)
		self.assertEqual(tab["features"][0]["name"], "Fastened 1")

	def test_only_the_documents_own_tabs_are_read(self):
		self.connect()
		with patch.object(onshape.Caller, "many", side_effect=Answers()):
			response = self.client.get(reverse("onshape_tab", args=[self.project.id, "e" * 24]))
		self.assertEqual(response.status_code, 404)

	def test_connecting_sends_the_reviewer_to_onshape_and_back(self):
		response = self.client.post(reverse("onshape_connect"), {"next": "/root/review/1"})
		self.assertTrue(response["Location"].startswith("https://oauth.onshape.com/oauth/authorize?"))
		state = self.client.session["onshape_oauth"]["state"]
		with patch.object(onshape, "exchange_code", return_value={"access_token": "t", "refresh_token": "r", "expires_in": 3600}), \
				patch.object(onshape.Caller, "get", return_value={"id": "u1", "name": "Reviewer"}):
			back = self.client.get(reverse("onshape_callback"), {"code": "c", "state": state})
		self.assertRedirects(back, "/root/review/1", fetch_redirect_response=False)
		account = OnshapeAccount.objects.get(user=self.reviewer)
		self.assertEqual(account.name, "Reviewer")
		self.assertEqual(account.token()["access_token"], "t")

	def test_a_code_from_another_browser_is_refused(self):
		self.client.post(reverse("onshape_connect"), {"next": "/root/review/1"})
		with patch.object(onshape, "exchange_code") as exchange:
			self.client.get(reverse("onshape_callback"), {"code": "c", "state": "not-ours"})
		exchange.assert_not_called()
		self.assertFalse(OnshapeAccount.objects.filter(user=self.reviewer).exists())

	def test_someone_without_review_access_gets_nothing(self):
		self.client.force_login(make_user("nobody"))
		response = self.client.get(reverse("onshape_document", args=[self.project.id]))
		self.assertNotEqual(response.status_code, 200)
