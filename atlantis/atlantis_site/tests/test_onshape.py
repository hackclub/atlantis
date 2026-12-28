import base64
import math
from unittest.mock import patch

from botocore.exceptions import ClientError
from django.core.cache import cache
from django.core.files.storage import default_storage
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from .. import mesh_store, onshape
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


def forget():
	"""Empties both places the preview keeps what it has read."""
	cache.clear()
	default_storage.delete(mesh_store.PREFIX)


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
		forget()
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

	def test_with_an_empty_pool_the_card_points_to_the_pool_page(self):
		response = self.client.get(reverse("onshape_document", args=[self.project.id]))
		self.assertEqual(response.status_code, 401)
		self.assertEqual(response.json()["error"], "connect")
		self.assertEqual(response.json()["poolUrl"], reverse("onshape_pool"))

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

	def test_the_feature_list_brings_the_sketches_or_says_they_failed(self):
		self.connect()
		sketches = {"sketches": [_sketch("Sketch 1", _segment("skLineSegment", (0, 0, 0), (0.01, 0, 0)))]}
		# Curves with nothing in them that is known, as after another change to the API.
		unread = {"sketches": [_sketch("Sketch 1", {"sketchEntityType": "skLineSegment", "from": [0, 0], "to": [1, 0]})]}
		url = reverse("onshape_features", args=[self.project.id, PS])
		for given, names, failed in ((onshape.OnshapeError("slow", "late"), [], True), (sketches, ["Sketch 1"], False),
				(unread, [], True), ({"sketches": []}, [], False)):
			forget()
			def many(requests_):
				return [given if path.endswith("/sketches") else answer(path, params) for path, params in requests_]
			with self.subTest(failed=failed), patch.object(onshape.Caller, "many", side_effect=many):
				history = self.client.get(url).json()
				self.assertEqual([s["name"] for s in history["sketches"]], names)
				self.assertEqual(history["sketchesFailed"], failed)
				self.assertEqual(len(history["features"]), 2)

	def test_the_feature_list_places_its_construction_planes(self):
		self.connect()
		features = {"features": [
			{"featureType": "cPlane", "featureId": "FqT1_0", "name": "Plane 1"},
			{"featureType": "cPlane", "featureId": "off", "name": "Off", "suppressed": True},
			{"featureType": "cPlane", "featureId": 'x"]; bad', "name": "Odd id"},
			{"featureType": "cPlane", "featureId": "Gone", "name": "Not placed"},
		]}
		placed = {"result": {"value": [{"value": "P 0 0 0 0.01 0 0 1 1 0 0"}, {"value": "P 7 0 0 0 0 0 1 1 0 0"}, {"value": "P 1 nan"}]}}
		url = reverse("onshape_features", args=[self.project.id, PS])
		late = onshape.OnshapeError("slow", "late")
		plane = {"name": "Plane 1", "origin": [0, 0, 0.01], "normal": [0, 0, 1], "x": [1, 0, 0]}
		for given, expected in ((late, []), (placed, [plane])):
			forget()
			scripts = []

			def many(requests_):
				out = []
				for path, params, *body in requests_:
					if path.endswith("/featurescript"):
						scripts.append(body[0]["script"])
						out.append(given)
					else:
						out.append(features if path.endswith("/features") else answer(path, params))
				return out
			with self.subTest(expected=expected), patch.object(onshape.Caller, "many", side_effect=many):
				history = self.client.get(url).json()
				self.assertEqual(history["planes"], expected)
				self.assertEqual(len(history["features"]), 4)
				self.assertEqual(len(scripts), 1)
				self.assertIn('var ids = ["FqT1_0", "Gone"];', scripts[0])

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

	def test_mate_limits_are_counted_from_where_the_parts_are_drawn(self):
		"""Onshape counts a mate's limits from where its connectors meet, and
		its mate values from the first connector against the second; the
		viewer counts from as drawn, for the second against the first."""
		self.connect()
		def limit(pid, expression, null=""):
			return {"btType": "BTMParameterNullableQuantity-807", "parameterId": pid, "expression": expression, "isNull": False, "nullValue": null}
		features = {"features": [
			{"btType": "BTMMate-64", "featureType": "mate", "featureId": "M1", "name": "Revolute 1", "parameters": [
				{"btType": "BTMParameterBoolean-144", "parameterId": "limitsEnabled", "value": True},
				limit("limitAxialZMin", "-45 deg"), limit("limitAxialZMax", "90 deg"),
				limit("limitZMin", "0 mm", "No minimum"), limit("limitZMax", "0 mm", "No maximum"),
			]},
			{"btType": "BTMMate-64", "featureType": "mate", "featureId": "M2", "name": "Revolute 2", "parameters": [
				{"btType": "BTMParameterBoolean-144", "parameterId": "limitsEnabled", "value": True},
				limit("limitAxialZMin", "0.0*deg", "No minimum"), limit("limitAxialZMax", "20 deg"),
			]},
		]}
		values = {"mateValues": [{"featureId": "M1", "rotationZ": math.radians(30)}, {"featureId": "M2", "rotationZ": 0.0}]}

		def many(requests_):
			out = []
			for path, params in requests_:
				if path.endswith("/matevalues"):
					out.append(values)
				elif path.startswith("/assemblies/") and path.endswith("/features"):
					out.append(features)
				elif path.startswith("/assemblies/"):
					out.append(GEARED)
				else:
					out.append(answer(path, params))
			return out
		with patch.object(onshape.Caller, "many", side_effect=many):
			tab = self.client.get(reverse("onshape_tab", args=[self.project.id, ASM])).json()
		joints = {j["name"]: j for j in tab["joints"]}
		low, high = joints["Revolute 1"]["limits"]["turn"]
		self.assertAlmostEqual(math.degrees(low), -60)
		self.assertAlmostEqual(math.degrees(high), 75)
		self.assertIsNone(joints["Revolute 1"]["limits"]["slide"])
		low, high = joints["Revolute 2"]["limits"]["turn"]
		self.assertAlmostEqual(math.degrees(low), -20)
		self.assertIsNone(high)
		self.assertNotIn("limits", joints["Fastened 1"])

	def test_the_tab_list_is_read_once_when_the_pool_moves_on(self):
		"""An account Onshape turns away mid-read hands the tab to the next
		one, which works from the tab list already read."""
		accounts = [pooled(f"pool{n}") for n in range(3)]
		with patch.object(onshape.Caller, "many", side_effect=Answers()):
			self.client.get(reverse("onshape_document", args=[self.project.id]))  # warm the tab list
		meshes_asked = []

		def many(requests_):
			if any(path.endswith("/tessellatedfaces") for path, _ in requests_):
				meshes_asked.append(1)
				if len(meshes_asked) < len(accounts):
					return [onshape.OnshapeError("limited", "used up") for _ in requests_]
			return [answer(path, params) for path, params in requests_]

		key = f"onshape:tabs:{DID}:w:{WID}"
		with patch.object(onshape.Caller, "many", side_effect=many), \
				patch.object(onshape.cache, "get", wraps=onshape.cache.get) as get:
			tab = self.client.get(reverse("onshape_tab", args=[self.project.id, PS])).json()
		self.assertEqual(tab["bodies"][0]["name"], "Bracket")
		self.assertEqual(len(meshes_asked), len(accounts))
		self.assertEqual(sum(c.args[:1] == (key,) for c in get.call_args_list), 1)
	def test_an_assembly_keeps_its_part_studios_out_of_the_database(self):
		"""However many Part Studios an assembly uses, looking for them costs
		one cache query between them, and their meshes are written to storage
		and never to the database, which a big one can take down."""
		self.connect()
		other = "9" * 24
		two_sources = {**ASSEMBLY, "rootAssembly": {**ASSEMBLY["rootAssembly"], "instances": [
			*ASSEMBLY["rootAssembly"]["instances"],
			{"id": "I2", "name": "Lid <1>", "type": "Part", "partId": "JHD", "elementId": other,
				"documentId": DID, "documentMicroversion": "d" * 24, "configuration": "default"},
		], "occurrences": [
			*ASSEMBLY["rootAssembly"]["occurrences"],
			{"path": ["I2"], "transform": [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1]},
		]}}
		def many(requests_):
			return [two_sources if path.startswith("/assemblies/") else answer(path, params) for path, params in requests_]
		url = reverse("onshape_tab", args=[self.project.id, ASM])
		mesh_queries = lambda queries: [q["sql"] for q in queries.captured_queries if "onshape:mesh2" in q["sql"]]
		with patch.object(onshape.Caller, "many", side_effect=many):
			with CaptureQueriesContext(connection) as cold:
				self.assertEqual(len(self.client.get(url).json()["occurrences"]), 2)
			with CaptureQueriesContext(connection) as warm:
				self.assertEqual(len(self.client.get(url).json()["occurrences"]), 2)
		self.assertEqual([sql.split()[0] for sql in mesh_queries(cold)], ["SELECT"])
		self.assertEqual([sql.split()[0] for sql in mesh_queries(warm)], ["SELECT"])

	def test_a_mesh_the_cache_still_has_is_used(self):
		"""Meshes cached before they went to storage cost no new calls."""
		self.connect()
		url = reverse("onshape_tab", args=[self.project.id, PS])
		key = onshape._mesh_key(DID, PS, "", "a" * 24)
		answers = Answers()
		with patch.object(onshape.Caller, "many", side_effect=answers):
			first = self.client.get(url).json()
			cache.set(key, mesh_store.get(key))
			default_storage.delete(mesh_store.PREFIX)
			asked = len(answers.paths)
			self.assertEqual(self.client.get(url).json()["bodies"], first["bodies"])
		self.assertEqual(len(answers.paths), asked)

	def test_storage_failing_only_costs_the_calls(self):
		self.connect()
		url = reverse("onshape_tab", args=[self.project.id, PS])
		answers = Answers()
		broken = ClientError({"Error": {"Code": "500"}}, "PutObject")
		with patch.object(onshape.Caller, "many", side_effect=answers), \
				patch.object(mesh_store, "default_storage") as storage, \
				self.assertLogs(mesh_store.logger, "WARNING"):
			storage.open.side_effect = storage.save.side_effect = broken
			for _ in range(2):
				self.assertEqual(self.client.get(url).json()["bodies"][0]["name"], "Bracket")
		self.assertEqual(sum(path.endswith("/tessellatedfaces") for path in answers.paths), 2)

	def test_only_the_documents_own_tabs_are_read(self):
		self.connect()
		with patch.object(onshape.Caller, "many", side_effect=Answers()):
			response = self.client.get(reverse("onshape_tab", args=[self.project.id, "e" * 24]))
		self.assertEqual(response.status_code, 404)

	def test_a_sketch_with_a_spline_asks_for_its_points(self):
		self.connect()
		sketches = {"sketches": [
			_sketch("Sketch 1", _segment("skLineSegment", (0, 0, 0), (0.01, 0, 0))),
			_sketch("Sketch 2", {"sketchEntityType": "skEllipse", "sketchEntityId": "e", "geometry": {"center3d": _vector(0, 0, 0)}}),
		]}
		points = {"sketchEntities": [{"entityId": "e", "tessellationPoints": [[0.02, 0, 0], [0, 0.01, 0], [-0.02, 0, 0]]}]}
		asked = []
		def many(requests_):
			asked.extend(path for path, _ in requests_)
			return [sketches if path.endswith("/sketches") else points if path.endswith("/tessellatedentities") else answer(path, params)
				for path, params in requests_]
		with patch.object(onshape.Caller, "many", side_effect=many):
			history = self.client.get(reverse("onshape_features", args=[self.project.id, PS])).json()
		self.assertEqual([path.split("/")[-2] for path in asked if path.endswith("/tessellatedentities")], ["id of Sketch 2".replace(" ", "%20")])
		self.assertEqual(history["sketches"][1]["lines"], [2, 0, 0, 0, 1, 0, 0, 1, 0, -2, 0, 0])

	def test_someone_without_review_access_gets_nothing(self):
		self.client.force_login(make_user("nobody"))
		response = self.client.get(reverse("onshape_document", args=[self.project.id]))
		self.assertNotEqual(response.status_code, 200)


class OnshapeAppearanceTests(BaseTestCase):
	def test_face_and_part_appearances_are_read_as_onshape_sends_them(self):
		vector = lambda x, y, z: {"btType": "BTVector3d-389", "x": x, "y": y, "z": z}
		faces = {"bodies": [{"id": "P1", "name": "Part 1", "appearance": {"color": "O2G0", "opacity": 255}, "faces": [
			{"id": "F1", "appearance": None, "facets": [{"vertices": [vector(0, 0, 0), vector(0.01, 0, 0), vector(0, 0.01, 0)], "normals": [vector(0, 0, 1)] * 3}]},
			{"id": "F2", "appearance": {"color": "/wAA", "opacity": 255}, "facets": [{"vertices": [vector(0, 0, 0), vector(0.01, 0, 0), vector(0, 0, 0.01)], "normals": [vector(0, -1, 0)] * 3}]},
		]}]}
		parts = [{"partId": "P1", "name": "Lens", "appearance": {"color": {"red": 59, "green": 97, "blue": 180}, "opacity": 128}}]
		body = onshape._meshed_parts(faces, parts)[0]
		self.assertEqual(body["name"], "Lens")
		self.assertAlmostEqual(body["color"][0], 59 / 255)
		self.assertAlmostEqual(body["opacity"], 128 / 255)
		self.assertEqual(body["faceColors"], [None, [1.0, 0.0, 0.0]])

	def test_meshes_are_asked_for_at_preview_detail(self):
		faces, _ = onshape._mesh_requests("d" * 24, "w", "w" * 24, "e" * 24)
		self.assertEqual(faces[1]["chordTolerance"], "0.0001")
		self.assertEqual(faces[1]["angleTolerance"], "0.26")

	def test_meshes_with_an_index_table_read_the_same_triangles(self):
		vector = lambda x, y, z: {"btType": "BTVector3d-389", "x": x, "y": y, "z": z}
		faces = {"facetPoints": [vector(0, 0, 0), vector(0.01, 0, 0), vector(0, 0.01, 0)], "bodies": [{"id": "P1", "facetPoints": [],
			"faces": [{"id": "F1", "facets": [{"indices": [0, 1, 2], "normals": [], "vertices": []}]}]}]}
		body = onshape._bodies_from_faces(faces)[0]
		positions = base64.b64decode(body["positions"])
		self.assertEqual(len(positions), 9 * 4)
		normals = __import__("struct").unpack("<9f", base64.b64decode(body["normals"]))
		self.assertAlmostEqual(normals[2], 1.0)

	def test_sketch_curves_are_drawn_as_line_pieces(self):
		# On a plane facing along X, whose own x is Y and own y is Z.
		on_side = [0, 0, 1, 0.03, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 0, 1]
		answer = {"sketches": [_sketch("Sketch 1",
			{"sketchEntityType": "skPoint", "position3d": _vector(0.03, 0, 0)},
			_segment("skLineSegment", (0.03, 0, 0), (0.03, 0.01, 0)),
			{"sketchEntityType": "skCircle", "isConstruction": False, "geometry": {"center3d": _vector(0.03, 0, 0), "radius": 0.01, "clockWise": False}},
			_segment("skLineSegment", (0.03, 0, 0), (0.03, 0, 0.01), isConstruction=True),
			{"sketchEntityType": "skText", "textString": "Hi"},
			matrix=on_side)]}
		[sketch], unread = onshape._sketches(answer)
		self.assertEqual(unread, [])
		self.assertEqual(sketch["name"], "Sketch 1")
		self.assertEqual(sketch["starts"], [0, 1])
		self.assertEqual(sketch["lines"][:6], [3, 0, 0, 3, 1, 0])
		self.assertEqual(len(sketch["lines"]) // 6, 1 + onshape.SKETCH_SEGMENTS)
		circle = sketch["lines"][6:]
		self.assertEqual(circle[:3], [3, 1, 0])
		for x, y, z in zip(circle[::3], circle[1::3], circle[2::3]):
			self.assertAlmostEqual(x, 3)
			self.assertAlmostEqual(math.hypot(y, z), 1, places=3)

	def test_an_arc_goes_the_way_its_middle_lies(self):
		half = math.sqrt(0.5)
		for tangent in ((0, 1, 0), (0, -1, 0)):
			arc = _segment("skArc", (1, 0, 0), (0, 1, 0), length=math.pi / 2, startTangent3d=_vector(*tangent), midPosition3d=_vector(half, half, 0),
				geometry={"center3d": _vector(0, 0, 0), "radius": 1, "clockWise": False})
			points = onshape._curve_points(arc)
			with self.subTest(tangent=tangent):
				self.assertAlmostEqual(points[len(points) // 2][0], half)
				self.assertAlmostEqual(points[len(points) // 2][1], half)

	def test_sketches_from_before_the_apis_version_7_still_read(self):
		answer = {"sketches": [{"sketch": "Sketch 1", "geomEntities": [
			{"entityType": "lineSegment", "startPoint": [0, 0, 0], "endPoint": [0.01, 0, 0]},
			{"entityType": "circle", "center": [0, 0, 0], "radius": 0.01, "startPoint": [0.01, 0, 0], "startVector": [0, 1, 0]},
		]}]}
		[sketch], unread = onshape._sketches(answer)
		self.assertEqual((sketch["name"], sketch["starts"], unread), ("Sketch 1", [0, 1], []))

	def test_an_arc_without_its_length_takes_its_angle_from_its_ends(self):
		arc = {"entityType": "arc", "center": [0, 0, 0], "radius": 1, "startPoint": [1, 0, 0],
			"endPoint": [0, 1, 0], "startVector": [0, -1, 0]}
		points = onshape._curve_points(arc)
		# Setting off downwards, it goes the long way round: three quarters.
		self.assertAlmostEqual(points[len(points) // 2][0], -0.7071, places=3)
		self.assertAlmostEqual(points[-1][1], 1.0)


def _vector(x, y, z):
	return {"btType": "BTVector3d-389", "x": x, "y": y, "z": z}


def _segment(kind, start, end, **rest):
	"""A curve with ends, as the sketches call gives one with output3D."""
	return {"jsonType": "BTSketchCurveSegmentInfo", "sketchEntityType": kind, "isConstruction": False,
		"startPosition3d": _vector(*start), "endPosition3d": _vector(*end), **rest}


def _sketch(name, *entities, matrix=(1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1)):
	return {"jsonType": "BTSketchInfoEntry", "name": name, "featureId": f"id of {name}", "sketchMatrix": list(matrix), "entities": list(entities)}


def _entity(occurrence, origin, z):
	return {"matedOccurrence": [occurrence] if occurrence else [], "matedCS": {"origin": origin, "xAxis": [1, 0, 0], "zAxis": z}}


GEARED = {"rootAssembly": {
	"instances": [
		{"id": "B", "name": "Base <1>", "type": "Part", "partId": "JHD", "elementId": PS, "documentId": DID, "documentMicroversion": "d" * 24},
		{"id": "G1", "name": "Gear <1>", "type": "Part", "partId": "JHD", "elementId": PS, "documentId": DID, "documentMicroversion": "d" * 24},
		{"id": "G2", "name": "Gear <2>", "type": "Part", "partId": "JHD", "elementId": PS, "documentId": DID, "documentMicroversion": "d" * 24},
	],
	"occurrences": [{"path": [k], "transform": [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0.5, 0, 0, 0, 1]} for k in ("B", "G1", "G2")],
	"features": [
		{"id": "M0", "featureType": "mate", "featureData": {"name": "Fastened 1", "mateType": "FASTENED",
			"matedEntities": [_entity("B", [0, 0, -0.5], [0, 0, 1]), _entity(None, [0, 0, 0], [0, 0, 1])]}},
		{"id": "M1", "featureType": "mate", "featureData": {"name": "Revolute 1", "mateType": "REVOLUTE",
			"matedEntities": [_entity("G1", [0, 0, 0], [0, 0, 1]), _entity("B", [0, 0, 0], [0, 0, 1])]}},
		{"id": "M2", "featureType": "mate", "featureData": {"name": "Revolute 2", "mateType": "REVOLUTE",
			"matedEntities": [_entity("G2", [0.03, 0, 0], [0, 0, 1]), _entity("B", [0.03, 0, 0], [0, 0, 1])]}},
		{"id": "M3", "featureType": "mate", "featureData": {"name": "Revolute 3", "mateType": "REVOLUTE",
			"matedEntities": [_entity("B", [0.06, 0, 0], [0, 0, 1])]}},
		{"id": "R1", "featureType": "mateRelation", "featureData": {"name": "Gear 1", "relationType": "GEAR",
			"relationRatio": 2.0, "reverseDirection": True, "mates": [{"featureId": "M1"}, {"featureId": "M2"}]}},
		{"id": "R2", "featureType": "mateRelation", "featureData": {"name": "Rack 1", "relationType": "RACK_AND_PINION",
			"relationLength": 0.01, "mates": [{"featureId": "M1"}, {"featureId": "M2"}]}},
	],
}, "subAssemblies": []}


class OnshapeMateTests(BaseTestCase):
	def structure(self):
		return onshape._assembly_structure(GEARED, {"did": DID})

	def test_a_mate_to_the_origin_holds_its_part_to_the_ground(self):
		fastened = next(j for j in self.structure()["joints"] if j["name"] == "Fastened 1")
		self.assertEqual(fastened["a"], "Base <1>")
		self.assertIsNone(fastened["b"])
		self.assertEqual(fastened["origin"], [0, 0, 0])

	def test_gear_and_rack_relations_are_read_with_their_direction(self):
		relations = {r["name"]: r for r in self.structure()["relations"]}
		self.assertEqual(relations["Gear 1"], {"name": "Gear 1", "kind": "gear", "first": "M1", "second": "M2", "ratio": -2.0})
		self.assertEqual(relations["Rack 1"]["kind"], "rack")
		self.assertEqual(relations["Rack 1"]["length"], 0.01)

	def test_a_mate_onshape_lost_a_side_of_is_shown_failed_and_not_followed(self):
		structure = self.structure()
		self.assertNotIn("Revolute 3", [j["name"] for j in structure["joints"]])
		self.assertTrue(next(f for f in structure["features"] if f["name"] == "Revolute 3")["failed"])
		self.assertEqual(next(f for f in structure["features"] if f["name"] == "Gear 1")["settings"][0], ["Relation", "Gear"])

	@override_settings(ONSHAPE_ACCESS_KEY="key", ONSHAPE_SECRET_KEY="secret")
	def test_onshape_too_slow_is_reported_as_still_loading_and_not_remembered(self):
		import requests

		caller = onshape.Caller(None)
		with patch.object(onshape.Caller, "_fetch", return_value=requests.Timeout("read timed out")):
			result = caller.many([("/partstudios/d/x/w/y/e/z/tessellatedfaces", None)])[0]
		self.assertIsInstance(result, onshape.OnshapeError)
		self.assertEqual(result.kind, "slow")
		onshape._remember_failure("onshape:test:slow", result)
		self.assertIsNone(cache.get("onshape:test:slow"))


def pooled(username, **fields):
	account = OnshapeAccount.objects.create(user=make_user(username), **fields)
	account.save_token({"access_token": username, "refresh_token": "refresh", "expires_in": 3600})
	account.save()
	return account


ACCESS = "on_AbCdEfGhIjKlMnOpQrStU"
SECRET = "on_sEcReT0123456789-sEcReT0123456789_sEcReT01"


def keyed(username):
	account = OnshapeAccount.objects.create(user=make_user(username))
	account.save_keys(ACCESS, SECRET)
	account.save()
	return account


@override_settings(**KEYS)
class OnshapePoolTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		forget()

	def test_calls_take_the_pooled_accounts_in_turn(self):
		first, second = pooled("first"), pooled("second")
		turns = [onshape.next_pooled_account().pk for _ in range(4)]
		self.assertEqual(turns, [first.pk, second.pk, first.pk, second.pk])

	def test_accounts_without_calls_left_are_skipped(self):
		pooled("spent", used=2000)
		pooled("paused", paused=True)
		pooled("refused", limited_at=timezone.now())
		live = pooled("live")
		self.assertEqual({onshape.next_pooled_account().pk for _ in range(3)}, {live.pk})

	def test_a_read_moves_on_when_an_account_cant_open_the_document(self):
		first, second = pooled("first"), pooled("second")
		seen = []

		def read(caller):
			seen.append(caller.account.pk)
			if caller.account.pk == first.pk:
				raise onshape.OnshapeError("forbidden", "not shared")
			return "parts"

		result, caller = onshape.with_pool(read)
		self.assertEqual(result, "parts")
		self.assertEqual(seen, [first.pk, second.pk])

	def test_an_account_onshape_says_is_used_up_leaves_the_pool(self):
		account = pooled("spent")

		def read(caller):
			raise onshape.OnshapeError("limited", "used up")

		with self.assertRaises(onshape.OnshapeError):
			onshape.with_pool(read)
		account.refresh_from_db()
		self.assertIsNotNone(account.limited_at)
		self.assertEqual(account.state, "used up")

	def test_charged_calls_are_counted_on_the_account(self):
		account = pooled("counted")
		onshape.Caller(account)._count(3)
		account.refresh_from_db()
		self.assertEqual(account.used, 3)
		self.assertEqual(account.remaining, 1997)

	def test_anyone_signed_in_can_add_their_account_with_keys(self):
		user = make_user("maker")
		self.client.force_login(user)
		page = self.client.get(reverse("onshape_pool"))
		self.assertContains(page, "https://cad.onshape.com/user/developer/apiKeys/createApiKey")
		self.assertContains(page, "assets/img/onshape/create-api-key.png")
		with patch.object(onshape, "check_keys") as check:
			response = self.client.post(reverse("onshape_connect"), {"access_key": f" {ACCESS} ", "secret_key": SECRET})
		check.assert_called_once_with(ACCESS, SECRET)
		self.assertRedirects(response, reverse("onshape_pool"), fetch_redirect_response=False)
		account = OnshapeAccount.objects.get(user=user)
		self.assertEqual(account.keys(), (ACCESS, SECRET))
		self.assertEqual(account.key_hint, ACCESS[-4:])
		self.assertNotIn(SECRET, account.encrypted_keys)
		self.assertNotIn(ACCESS, account.encrypted_keys)
		self.assertEqual(account.state, "active")
		self.assertIn(account, OnshapeAccount.objects.available())

	def test_keys_that_dont_look_right_are_refused_without_a_call(self):
		self.client.force_login(make_user("maker"))
		with patch.object(onshape, "check_keys") as check:
			for pair in [("", SECRET), ("short", SECRET), ("on_key/with/slashes", SECRET), (ACCESS, ACCESS), (ACCESS, "has spaces in it really")]:
				self.client.post(reverse("onshape_connect"), {"access_key": pair[0], "secret_key": pair[1]})
		check.assert_not_called()
		self.assertFalse(OnshapeAccount.objects.exists())

	def test_keys_onshape_refuses_are_not_saved(self):
		for n, (kind, words) in enumerate([("reconnect", "didn&#x27;t accept"), ("forbidden", "can&#x27;t read documents"), ("network", "Couldn&#x27;t reach")]):
			# One person each, as the page is rate limited.
			self.client.force_login(make_user(f"maker{n}"))
			with patch.object(onshape, "check_keys", side_effect=onshape.OnshapeError(kind, "no")):
				response = self.client.post(reverse("onshape_connect"), {"access_key": ACCESS, "secret_key": SECRET}, follow=True)
			self.assertContains(response, words)
			self.assertNotContains(response, SECRET)
		self.assertFalse(OnshapeAccount.objects.exists())

	def test_the_key_check_reads_one_document_signed_with_the_keys(self):
		class Reply:
			status_code = 200
			ok = True
			content = b"{}"
			headers = {}

			def json(self):
				return {"items": []}

		with patch.object(onshape.Caller, "_fetch", return_value=Reply()) as fetch:
			onshape.check_keys(ACCESS, SECRET)
		url, headers = fetch.call_args.args[:2]
		self.assertIn("/documents?limit=1", url)
		self.assertTrue(headers["Authorization"].startswith(f"On {ACCESS}:HmacSHA256:"))
		self.assertNotIn(SECRET, str(headers))

	def test_a_keyed_account_signs_its_calls_with_its_own_keys(self):
		account = keyed("donor")
		headers = onshape.Caller(account)._headers("/api/v9/documents/d/x", "", "Bearer ignored")
		self.assertTrue(headers["Authorization"].startswith(f"On {ACCESS}:HmacSHA256:"))

	def test_keys_onshape_stops_accepting_take_the_account_out_of_the_pool(self):
		account = keyed("donor")
		account.forget_keys()
		account.refresh_from_db()
		self.assertIsNone(account.keys())
		self.assertEqual(account.state, "reconnect")
		self.assertNotIn(account, OnshapeAccount.objects.available())

	def test_organisers_see_only_the_end_of_a_key(self):
		keyed("donor")
		self.client.force_login(grant_perms(make_user("org"), "organizer"))
		response = self.client.get(reverse("onshape_pool_admin"))
		self.assertContains(response, ACCESS[-4:])
		self.assertNotContains(response, ACCESS)
		self.assertNotContains(response, SECRET)

	def test_the_donate_page_opens_signed_out_with_its_preview_card(self):
		response = self.client.get(reverse("onshape_pool"))
		self.assertContains(response, 'property="og:title" content="Donate your Onshape token"')
		self.assertContains(response, "assets/img/og/onshape-pool.jpg")
		self.assertContains(response, reverse("login"))

	def test_only_organisers_see_and_change_the_pool(self):
		account = pooled("shared")
		self.client.force_login(grant_perms(make_user("rev"), "t1_review"))
		self.assertNotEqual(self.client.get(reverse("onshape_pool_admin")).status_code, 200)
		self.client.post(reverse("onshape_pool_delete", args=[account.pk]))
		self.assertTrue(OnshapeAccount.objects.filter(pk=account.pk).exists())

		self.client.force_login(grant_perms(make_user("org"), "organizer"))
		self.assertContains(self.client.get(reverse("onshape_pool_admin")), "shared")
		self.client.post(reverse("onshape_pool_edit", args=[account.pk]), {"allowance": "4000", "used": "120"})
		account.refresh_from_db()
		self.assertEqual((account.allowance, account.used, account.paused), (4000, 120, False))
		self.client.post(reverse("onshape_pool_delete", args=[account.pk]))
		self.assertFalse(OnshapeAccount.objects.filter(pk=account.pk).exists())


def _vec(x, y, z):
	return {"btType": "BTVector3d-389", "x": x, "y": y, "z": z}


# A disc with a hole, as Onshape's bodydetails describes it: two circular
# edges per rim, planes top and bottom, cylinders round the outside and the
# hole; and a part whose side is a free-form surface.
DETAILS = {"bodies": [
	{
		"id": "B1", "type": "SOLID",
		"properties": {"name": "Disc", "visibility": "VISIBLE", "appearance": {"color": "oKCm", "opacity": 255}},
		"faces": [
			{"id": "F1", "area": 0.0098, "surface": {"type": "PLANE", "origin": _vec(0, 0, 0), "normal": _vec(0, 0, 1)},
			 "box": {"minCorner": _vec(-0.05, -0.05, 0), "maxCorner": _vec(0.05, 0.05, 0)},
			 "loops": [{"coedges": [{"edgeId": "E1", "orientation": True}]}, {"coedges": [{"edgeId": "E2", "orientation": False}]}]},
			{"id": "F2", "area": 0.0035, "surface": {"type": "CYLINDER", "origin": _vec(0, 0, -0.01), "axis": _vec(0, 0, 1), "radius": 0.05},
			 "loops": [{"coedges": [{"edgeId": "E1", "orientation": False}]}]},
			{"id": "F3", "area": 0.0001, "surface": {"type": "BSURFACE"}, "loops": []},
		],
		"edges": [
			{"id": "E1", "curve": {"type": "CIRCLE", "origin": _vec(0, 0, 0), "normal": _vec(0, 0, 1), "radius": 0.05},
			 "geometry": {"startPoint": _vec(0.05, 0, 0), "endPoint": _vec(0.05, 0, 0), "midPoint": _vec(-0.05, 0, 0), "arcSweep": 6.283185307179586}},
			{"id": "E2", "curve": {"type": "OTHER"}, "geometry": {"startPoint": _vec(0.01, 0, 0), "endPoint": _vec(0.01, 0, 0)}},
		],
	},
	{"id": "W1", "type": "WIRE", "faces": [], "edges": []},
]}

SPLINES = {"result": {"btType": "com.belmonttech.serialize.fsvalue.BTFSValueArray", "value": [
	{"value": "F F3 1 1 0 0 0 2 2; 0 0 1 1; 0 0 1 1; 0 0 0 0 1 0 1 0 0 1 1 0"},
	{"value": "E E2 1 0 0 2; 0 0 1 1; 0.01 0 0 0 0.01 0"},
	{"value": "F broken 1 1 0 0 0 2 2; 0 0 1 1; 0 0 1 1; 0 0"},
]}}


class OnshapeRollbackTests(BaseTestCase):
	def setUp(self):
		super().setUp()
		forget()

	def test_a_part_is_read_with_its_faces_edges_and_loops(self):
		(body,) = onshape._shapes_from_details(DETAILS)
		self.assertEqual(body["name"], "Disc")
		self.assertFalse(body["hidden"])
		faces = {face["id"]: face for face in body["brep"]["faces"]}
		edges = body["brep"]["edges"]
		self.assertEqual(faces["F1"]["surface"], {"type": "PLANE", "origin": [0, 0, 0], "normal": [0, 0, 1]})
		self.assertEqual(faces["F1"]["box"], [-0.05, -0.05, 0, 0.05, 0.05, 0])
		# Loops name edges by their place in the part's list, and whether
		# each runs the edge's own way.
		self.assertEqual(faces["F1"]["loops"], [[[0, 1]], [[1, 0]]])
		self.assertEqual(faces["F2"]["surface"]["radius"], 0.05)
		self.assertEqual(edges[0]["curve"]["type"], "CIRCLE")
		self.assertEqual(edges[0]["sweep"], 6.283185307179586)
		self.assertEqual(edges[0]["mid"], [-0.05, 0, 0])

	def test_free_form_faces_and_curves_take_the_splines_featurescript_gives(self):
		bodies = onshape._shapes_from_details(DETAILS)
		onshape._add_splines(bodies, SPLINES)
		faces = {face["id"]: face for face in bodies[0]["brep"]["faces"]}
		self.assertEqual(faces["F3"]["spline"]["nu"], 2)
		self.assertEqual(len(faces["F3"]["spline"]["points"]), 12)
		self.assertNotIn("spline", faces["F1"])
		curve = bodies[0]["brep"]["edges"][1]["curve"]
		self.assertEqual(curve["type"], "BCURVE")
		self.assertEqual(curve["controlPoints"], [0.01, 0, 0, 0, 0.01, 0])
		# A line whose numbers don't add up is left out.
		self.assertIsNone(onshape._read_spline("F broken 1 1 0 0 0 2 2; 0 0 1 1; 0 0 1 1; 0 0"))

	def test_rolling_back_asks_for_the_shapes_and_their_splines_at_once(self):
		asked = []

		def many(requests_):
			asked.extend(requests_)
			return [DETAILS, SPLINES]

		caller = type("Caller", (), {"many": staticmethod(many)})()
		tab = {"id": "e" * 24, "microversion": "m1"}
		ref = {"did": "d" * 24, "wvm": "w", "wvmid": "w" * 24}
		result = onshape.part_studio_rollback(caller, ref, tab, 3)
		self.assertEqual(result["index"], 3)
		self.assertEqual([body["name"] for body in result["bodies"]], ["Disc"])
		self.assertEqual(len(asked), 2)
		self.assertTrue(asked[0][0].endswith("/bodydetails"))
		self.assertEqual(asked[0][1]["rollbackBarIndex"], "3")
		self.assertTrue(asked[1][0].endswith("/featurescript"))
		self.assertEqual(asked[1][1], {"rollbackBarIndex": "3"})
		self.assertIn("evApproximateBSplineSurface", asked[1][2]["script"])
		# Asked once: the second look comes from storage.
		self.assertEqual(onshape.part_studio_rollback(caller, ref, tab, 3), result)
		self.assertEqual(len(asked), 2)

	def test_a_post_is_signed_as_a_post(self):
		signed = []
		real = onshape.hmac.new

		def record(key, message, digest):
			signed.append(message.decode().split("\n")[0])
			return real(key, message, digest)

		with override_settings(ONSHAPE_ACCESS_KEY="key", ONSHAPE_SECRET_KEY="secret"), patch.object(onshape.hmac, "new", record):
			caller = onshape.Caller(None)
			caller._headers("/api/v9/x", "", None)
			caller._headers("/api/v9/x", "", None, "post")
		self.assertEqual(signed, ["get", "post"])
