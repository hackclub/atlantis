"""Reading an Onshape document for the review pages' Onshape preview.

An Onshape link is not a file: every byte of the design lives behind Onshape's
REST API, and every call there needs a signed-in identity, public documents
included. So the preview asks Onshape for what it would draw itself — each
tab's faces, already tessellated, and its feature list — and hands the page a
compact copy of that.

Whose identity: the reviewer's own, by default. Each reviewer connects their
Onshape account once (OAuth2, the app registered read-only), so the calls a
preview makes count against their own plan's allowance rather than one shared
key's. A site-wide API key pair can stand in for reviewers who haven't
connected, if one is configured.

What a call costs is the reason for the cache. Onshape gives every tab an
element microversion that changes whenever the tab does, and anything read at
a given microversion can never change. So a tab is fetched once per
microversion and kept, and the next reviewer to open the same ship — or the
same reviewer reloading — costs no calls at all. Only the list of tabs (which
is where the microversions come from) is re-read, and that only every few
minutes for a workspace; a version or microversion link never changes, so its
list is kept as long as anything else.

Everything here is read-only. The OAuth app should be registered with only
the read scope, and nothing in this module sends anything but GETs to the API.
Tokens are stored the way the Lapse and HCA ones are — Fernet-encrypted at
rest, never rendered, never sent anywhere but Onshape.
"""

import base64
import hashlib
import hmac
import logging
import re
import secrets
import struct
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from email.utils import formatdate
from urllib.parse import urlencode, urlparse

import requests
from django.conf import settings
from django.core.cache import cache
from django.utils import timezone

logger = logging.getLogger(__name__)

_TIMEOUT = 25
API_VERSION = "v9"
# Onshape's own advice for versioned endpoints: ask for JSON at a low quality
# so a redirect to a file download still comes back as one.
_ACCEPT = "application/json;charset=UTF-8; qs=0.09"

# A document link: /documents/<did>/<w|v|m>/<id>/e/<eid>, every id 24 hex.
_ID = r"[0-9a-f]{24}"
_LINK = re.compile(rf"^/documents/({_ID})/([wvm])/({_ID})(?:/e/({_ID}))?/?$")

# How long the list of a workspace's tabs is trusted. It is what notices a
# tab has changed, so it can't be kept for long, but every reviewer who opens
# the ship inside this window shares one read of it.
TABS_TTL = 5 * 60
# Anything read at a fixed microversion never changes; it is only dropped to
# keep the cache table from growing without end.
FROZEN_TTL = 60 * 60 * 24 * 60
# A failure is remembered briefly so a broken document doesn't spend a call
# on every page load.
FAILURE_TTL = 60

# How many GETs one request makes at once. Onshape's per-second limit is
# per account, so this stays small.
_PARALLEL = 6

PART_STUDIO = "PARTSTUDIO"
ASSEMBLY = "ASSEMBLY"


class OnshapeError(Exception):
	"""A call to Onshape that didn't give us what we asked for.

	`kind` says what the page should tell the reviewer: "connect" (no identity
	to call with), "reconnect" (the token was refused), "forbidden" (this
	identity can't open the document), "missing", "limited" (Onshape's API
	allowance is spent) or "failed".
	"""

	def __init__(self, kind, message):
		super().__init__(message)
		self.kind = kind


# ---------- configuration ----------

def oauth_configured():
	return bool(settings.ONSHAPE_CLIENT_ID and settings.ONSHAPE_CLIENT_SECRET and settings.ONSHAPE_REDIRECT_URI)


def keys_configured():
	return bool(settings.ONSHAPE_ACCESS_KEY and settings.ONSHAPE_SECRET_KEY)


def is_configured():
	return oauth_configured() or keys_configured()


def _api_base():
	return settings.ONSHAPE_API_BASE_URL.rstrip("/")


def _oauth_base():
	return settings.ONSHAPE_OAUTH_BASE_URL.rstrip("/")


# ---------- links ----------

def parse_document_link(url):
	"""The ids in an Onshape document link, or None for anything else.

	Only cad.onshape.com: an Enterprise domain has its own API and its own
	sign-in, which a connection here can't reach. Parsed, not matched against
	the raw string, so `https://cad.onshape.com@elsewhere/` isn't taken for it.
	"""
	if not url or len(url) > 500:
		return None
	try:
		parsed = urlparse(url.strip())
	except ValueError:
		return None
	if parsed.scheme.lower() != "https" or (parsed.hostname or "").lower() != "cad.onshape.com":
		return None
	if parsed.username or parsed.password or parsed.port not in (None, 443):
		return None
	match = _LINK.match(parsed.path.lower())
	if not match:
		return None
	did, wvm, wvmid, eid = match.groups()
	return {"did": did, "wvm": wvm, "wvmid": wvmid, "eid": eid or ""}


def document_url(ref, eid=None):
	"""The document's own page, for an "Open in Onshape" link."""
	tail = f"/e/{eid}" if eid else (f"/e/{ref['eid']}" if ref.get("eid") else "")
	return f"https://cad.onshape.com/documents/{ref['did']}/{ref['wvm']}/{ref['wvmid']}{tail}"


# ---------- OAuth ----------

def authorize_url(state):
	"""Where to send a reviewer to connect their Onshape account."""
	query = urlencode({
		"response_type": "code",
		"client_id": settings.ONSHAPE_CLIENT_ID,
		"redirect_uri": settings.ONSHAPE_REDIRECT_URI,
		"state": state,
	})
	return f"{_oauth_base()}/oauth/authorize?{query}"


def _token_request(fields):
	"""POST to the token endpoint, form-encoded as Onshape documents it."""
	payload = {
		**fields,
		"client_id": settings.ONSHAPE_CLIENT_ID,
		"client_secret": settings.ONSHAPE_CLIENT_SECRET,
	}
	try:
		response = requests.post(
			f"{_oauth_base()}/oauth/token",
			data=payload,
			headers={"Accept": "application/json"},
			timeout=_TIMEOUT,
		)
	except requests.RequestException as exc:
		raise OnshapeError("failed", f"Onshape token request failed: {exc}") from exc
	if response.status_code in (400, 401):
		# A spent or revoked code or refresh token. Only the status is kept:
		# the body can echo what was sent.
		raise OnshapeError("reconnect", f"Onshape refused the token request ({response.status_code})")
	if not response.ok:
		raise OnshapeError("failed", f"Onshape token request returned {response.status_code}")
	try:
		token = response.json()
	except ValueError as exc:
		raise OnshapeError("failed", "Onshape's token response wasn't JSON") from exc
	if not token.get("access_token"):
		raise OnshapeError("failed", "Onshape's token response had no access token")
	return token


def exchange_code(code):
	return _token_request({
		"grant_type": "authorization_code",
		"code": code,
		"redirect_uri": settings.ONSHAPE_REDIRECT_URI,
	})


def refresh(refresh_token):
	return _token_request({"grant_type": "refresh_token", "refresh_token": refresh_token})


def new_state():
	return secrets.token_urlsafe(32)


# ---------- calling the API ----------

class Caller:
	"""Makes signed GETs against the API as one identity.

	`account` is a reviewer's OnshapeAccount, or None to use the site's keys.
	A reviewer's token is refreshed when it has run out, and once more if
	Onshape refuses it anyway.
	"""

	def __init__(self, account=None):
		self.account = account
		self.calls = 0

	@classmethod
	def for_user(cls, user):
		from .models import OnshapeAccount

		account = OnshapeAccount.objects.filter(user=user).first() if oauth_configured() else None
		if account and account.has_token():
			return cls(account)
		if keys_configured():
			return cls(None)
		raise OnshapeError("connect", "No Onshape connection to call with")

	def _bearer(self, force_refresh=False):
		account = self.account
		if force_refresh or account.is_expired():
			token = account.token()
			if not token.get("refresh_token"):
				raise OnshapeError("reconnect", "The Onshape token ran out and can't be renewed")
			try:
				fresh = refresh(token["refresh_token"])
			except OnshapeError as exc:
				if exc.kind == "reconnect":
					account.forget_token()
				raise
			# Onshape may not send a new refresh token; the old one stays good.
			fresh.setdefault("refresh_token", token["refresh_token"])
			account.save_token(fresh)
			account.save(update_fields=["encrypted_token", "expires_at", "updated_at"])
		return f"Bearer {account.token().get('access_token', '')}"

	def _signed(self, path, query):
		"""Onshape's HMAC request signature for the site's API keys."""
		nonce = secrets.token_hex(13)
		date = formatdate(usegmt=True)
		content_type = "application/json"
		text = "\n".join(["get", nonce, date, content_type, path, query, ""]).lower()
		digest = hmac.new(settings.ONSHAPE_SECRET_KEY.encode(), text.encode(), hashlib.sha256).digest()
		signature = base64.b64encode(digest).decode()
		return {
			"Date": date,
			"On-Nonce": nonce,
			"Content-Type": content_type,
			"Authorization": f"On {settings.ONSHAPE_ACCESS_KEY}:HmacSHA256:{signature}",
		}

	def _headers(self, full_path, query, bearer):
		headers = {"Accept": _ACCEPT}
		if bearer:
			headers["Authorization"] = bearer
		else:
			headers.update(self._signed(full_path, query))
		return headers

	@staticmethod
	def _fetch(url, headers):
		try:
			return requests.get(url, headers=headers, timeout=_TIMEOUT, allow_redirects=False)
		except requests.RequestException as exc:
			return exc

	@staticmethod
	def _result(full_path, response):
		"""The JSON of one answer, or the OnshapeError it stands for."""
		if isinstance(response, Exception):
			return OnshapeError("failed", f"Onshape GET {full_path} failed: {response}")
		status = response.status_code
		if status == 403:
			return OnshapeError("forbidden", f"Onshape won't open {full_path} for this account")
		if status == 404:
			return OnshapeError("missing", f"Onshape has no {full_path}")
		if status == 429:
			return OnshapeError("limited", "Onshape's API allowance is used up for now")
		if not response.ok:
			return OnshapeError("failed", f"Onshape GET {full_path} returned {status}")
		try:
			return response.json()
		except ValueError:
			return OnshapeError("failed", f"Onshape GET {full_path} wasn't JSON")

	def many(self, requests_):
		"""GET each (path, params) at the same time and return, in order, each
		one's JSON or the OnshapeError it stands for. Only the HTTP runs in
		threads; the token, the counting and any database writes stay here."""
		if not requests_:
			return []
		prepared = []
		for path, params in requests_:
			full_path = f"/api/{API_VERSION}{path}"
			query = urlencode(params or {})
			prepared.append((full_path, query, f"{_api_base()}{full_path}" + (f"?{query}" if query else "")))
		bearer = self._bearer() if self.account else None
		pending = list(range(len(prepared)))
		answers = [None] * len(prepared)
		for attempt in (0, 1):
			jobs = [(k, self._headers(prepared[k][0], prepared[k][1], bearer)) for k in pending]
			self.calls += len(jobs)
			if len(jobs) == 1:
				k, headers = jobs[0]
				answers[k] = self._fetch(prepared[k][2], headers)
			else:
				with ThreadPoolExecutor(max_workers=min(_PARALLEL, len(jobs))) as pool:
					futures = {k: pool.submit(self._fetch, prepared[k][2], headers) for k, headers in jobs}
				for k, future in futures.items():
					answers[k] = future.result()
			refused = [k for k in pending if not isinstance(answers[k], Exception) and answers[k].status_code == 401]
			if not refused:
				break
			if not self.account:
				for k in refused:
					answers[k] = OnshapeError("failed", f"Onshape refused the site's keys for {prepared[k][0]}")
				break
			if attempt == 0:
				# Onshape may have ended the token early: renew it once and
				# ask again for only what it refused.
				try:
					bearer = self._bearer(force_refresh=True)
				except OnshapeError as exc:
					for k in refused:
						answers[k] = exc
					break
				pending = refused
				continue
			self.account.forget_token()
			for k in refused:
				answers[k] = OnshapeError("reconnect", f"Onshape refused the credentials for {prepared[k][0]}")
		return [
			answer if isinstance(answer, OnshapeError) else self._result(prepared[k][0], answer)
			for k, answer in enumerate(answers)
		]

	def get(self, path, params=None):
		"""GET /api/<version><path> and return its JSON."""
		result = self.many([(path, params)])[0]
		if isinstance(result, OnshapeError):
			raise result
		return result


# ---------- reading a document ----------

def _wvm_path(did, wvm, wvmid):
	return f"/d/{did}/{wvm}/{wvmid}"


def document_tabs(caller, ref):
	"""The document's tabs, newest read within TABS_TTL. One call.

	Each tab: id, name, type (PARTSTUDIO, ASSEMBLY or anything else Onshape
	has), and its microversion, which is what the tab's own cache is keyed by.
	"""
	key = f"onshape:tabs:{ref['did']}:{ref['wvm']}:{ref['wvmid']}"
	cached = cache.get(key)
	if cached is not None:
		return cached
	elements = caller.get(f"/documents{_wvm_path(ref['did'], ref['wvm'], ref['wvmid'])}/elements")
	if not isinstance(elements, list):
		raise OnshapeError("failed", "Onshape's tab list wasn't a list")
	tabs = []
	for element in elements:
		if not isinstance(element, dict) or not element.get("id"):
			continue
		tabs.append({
			"id": str(element["id"])[:24],
			"name": str(element.get("name") or "")[:200],
			"type": str(element.get("elementType") or "").upper()[:40],
			"microversion": str(element.get("microversionId") or "")[:40],
			"units": str(element.get("lengthUnits") or "")[:20],
		})
	result = {"tabs": tabs}
	cache.set(key, result, TABS_TTL if ref["wvm"] == "w" else FROZEN_TTL)
	return result


def _floats(values):
	"""A list of numbers as base64 little-endian float32, which the page reads
	straight into a Float32Array."""
	return base64.b64encode(struct.pack(f"<{len(values)}f", *values)).decode("ascii")


def _point(value):
	"""[x, y, z] or {x, y, z} (both seen from different API versions)."""
	if isinstance(value, dict):
		return [float(value.get("x", 0)), float(value.get("y", 0)), float(value.get("z", 0))]
	return [float(value[0]), float(value[1]), float(value[2])]


def _colour(value):
	"""An appearance colour as sRGB 0..1, from Onshape's base64 RGBA, a list of
	0..255 numbers, or {red, green, blue}."""
	try:
		if isinstance(value, str) and value:
			raw = base64.b64decode(value)
			if len(raw) >= 3:
				return [raw[0] / 255, raw[1] / 255, raw[2] / 255]
		if isinstance(value, (list, tuple)) and len(value) >= 3:
			rgb = [float(v) for v in value[:3]]
			return rgb if max(rgb) <= 1 else [v / 255 for v in rgb]
		if isinstance(value, dict) and "red" in value:
			return [float(value["red"]) / 255, float(value["green"]) / 255, float(value["blue"]) / 255]
	except (TypeError, ValueError):
		return None
	return None


def _bodies_from_faces(faces):
	"""Each part's triangles from a tessellatedfaces response, in centimetres
	(what the viewer measures in), with where each face starts and the face's
	own colour where it has one."""
	if isinstance(faces, dict):
		faces = faces.get("bodies") or []
	bodies = []
	for body in faces if isinstance(faces, list) else []:
		if not isinstance(body, dict) or not body.get("id"):
			continue
		positions = []
		normals = []
		face_starts = []
		face_ids = []
		face_colours = []
		for face in body.get("faces") or []:
			facets = face.get("facets") or []
			if not facets:
				continue
			face_starts.append(len(positions) // 9)
			face_ids.append(str(face.get("id") or "")[:40])
			face_colours.append(_colour(face.get("color")) or None)
			for facet in facets:
				corners = facet.get("vertices") or []
				if len(corners) != 3:
					continue
				for corner in corners:
					positions.extend(v * 100 for v in _point(corner))
				vertex_normals = facet.get("vertexNormals") or facet.get("normals") or []
				if len(vertex_normals) == 3:
					for normal in vertex_normals:
						normals.extend(_point(normal))
				else:
					flat = _point(facet["normal"]) if facet.get("normal") else [0, 0, 0]
					normals.extend(flat * 3)
		if not positions:
			continue
		bodies.append({
			"id": str(body["id"])[:40],
			"name": str(body.get("name") or "")[:200],
			"color": _colour(body.get("color")),
			"positions": _floats(positions),
			"normals": _floats(normals) if len(normals) == len(positions) else None,
			"faceStarts": face_starts,
			"faceIds": face_ids,
			"faceColors": face_colours if any(face_colours) else None,
		})
	return bodies


_DENSITY_UNITS = {"kg/m^3": 0.001, "kg/m3": 0.001, "g/cm^3": 1.0, "g/cm3": 1.0, "lb/in^3": 27.679904710191, "lb/in3": 27.679904710191}


def _part_details(parts):
	"""What the parts list adds to each part: its name, appearance, whether it
	is hidden, and its material and density (g/cm³) where it has one."""
	details = {}
	for part in parts if isinstance(parts, list) else []:
		if not isinstance(part, dict) or not part.get("partId"):
			continue
		material = part.get("material") or {}
		density = None
		for prop in material.get("properties") or []:
			if str(prop.get("name", "")).upper() != "DENSITY":
				continue
			scale = _DENSITY_UNITS.get(str(prop.get("units", "")).replace(" ", "").lower())
			try:
				density = float(prop.get("value")) * scale if scale else None
			except (TypeError, ValueError):
				density = None
		appearance = part.get("appearance") or {}
		details[str(part["partId"])] = {
			"name": str(part.get("name") or "")[:200],
			"hidden": bool(part.get("isHidden")),
			"color": _colour(appearance.get("color")),
			"material": str(material.get("displayName") or "")[:120],
			"density": density,
			"bodyType": str(part.get("bodyType") or "")[:20],
		}
	return details


# Readable names for the parameter values worth showing as settings.
_ENUM_WORDS = {
	"NEW": "New", "ADD": "Join", "REMOVE": "Remove", "INTERSECT": "Intersect",
	"BLIND": "Blind", "SYMMETRIC": "Symmetric", "THROUGH_ALL": "Through All",
	"UP_TO_NEXT": "Up To Next", "UP_TO_SURFACE": "Up To Face", "UP_TO_BODY": "Up To Part",
	"UP_TO_VERTEX": "Up To Vertex", "SOLID": "Solid", "THIN": "Thin", "SURFACE": "Surface",
	"FULL": "Full", "ONE_DIRECTION": "One Direction", "TWO_DIRECTIONS": "Two Directions",
}


def _label(parameter_id):
	"""A parameter's id as a dialog label: "depthOffset" -> "Depth offset"."""
	words = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", parameter_id).replace("_", " ").strip()
	return (words[:1].upper() + words[1:].lower())[:60] if words else "Value"


def _word(value):
	text = str(value or "")
	return _ENUM_WORDS.get(text, text.replace("_", " ").title())[:60]


def _features(response):
	"""The feature list as the viewer's timeline: name, type, whether it is
	suppressed or failed, its quantities and its settings."""
	if not isinstance(response, dict):
		return []
	states = response.get("featureStates") or {}
	steps = []
	for feature in response.get("features") or []:
		if not isinstance(feature, dict):
			continue
		parameters = []
		settings_ = []
		for parameter in feature.get("parameters") or []:
			kind = str(parameter.get("btType") or "")
			pid = str(parameter.get("parameterId") or "")[:60]
			if "Quantity" in kind and parameter.get("expression") not in (None, ""):
				parameters.append({"name": "", "expression": str(parameter["expression"])[:80], "role": _label(pid)})
			elif "Enum" in kind and parameter.get("value"):
				settings_.append([_label(pid), _word(parameter["value"])])
			elif "Boolean" in kind and pid and parameter.get("value") is not None:
				settings_.append([_label(pid), "Yes" if parameter.get("value") else "No"])
			elif "String" in kind and parameter.get("value"):
				settings_.append([_label(pid), str(parameter["value"])[:80]])
		state = states.get(feature.get("featureId") or "") or {}
		steps.append({
			"name": str(feature.get("name") or feature.get("featureType") or "Feature")[:120],
			"type": str(feature.get("featureType") or "")[:60],
			"suppressed": bool(feature.get("suppressed")),
			"failed": str(state.get("featureStatus") or "OK").upper() not in ("OK", "INFO"),
			"parameters": parameters,
			"settings": settings_[:12],
		})
	return steps


_FACE_PARAMS = {
	"outputFaceAppearances": "true",
	"outputVertexNormals": "true",
	"outputFacetNormals": "false",
	"outputTextureCoordinates": "false",
	"outputIndexTable": "false",
	"outputErrorFaces": "false",
	"combineCompositePartConstituents": "false",
}


def _default_configuration(configuration):
	return "" if configuration in ("", None, "default") else configuration


def _mesh_key(did, eid, configuration, version):
	"""Where a Part Studio's meshed parts are kept: one entry per element,
	configuration and version, shared by the Part Studio's own tab and every
	assembly that uses it."""
	config = hashlib.sha1(_default_configuration(configuration).encode()).hexdigest()[:12]
	return f"onshape:mesh:{did}:{eid}:{config}:{version}"


def _mesh_requests(did, wvm, wvmid, eid, configuration="", link=""):
	"""The two GETs behind a Part Studio's meshed parts: its faces and its
	parts list (names, colours, hidden parts, materials)."""
	extra = {}
	configuration = _default_configuration(configuration)
	if configuration:
		extra["configuration"] = configuration
	if link and link != did:
		extra["linkDocumentId"] = link
	base = f"{_wvm_path(did, wvm, wvmid)}/e/{eid}"
	return [
		(f"/partstudios{base}/tessellatedfaces", {**_FACE_PARAMS, **extra}),
		(f"/parts{base}", {"includePropertyDefaults": "true", **extra}),
	]


def _meshed_parts(faces, parts):
	bodies = _bodies_from_faces(faces)
	details = _part_details(parts)
	for body in bodies:
		detail = details.get(body["id"]) or {}
		body["name"] = detail.get("name") or body["name"]
		body["hidden"] = detail.get("hidden", False)
		body["color"] = detail.get("color") or body["color"]
		body["material"] = detail.get("material", "")
		body["density"] = detail.get("density")
	return bodies


def _remembered(key):
	"""A cached value, or raises the failure cached in its place."""
	value = cache.get(key)
	if value is not None and value.get("error"):
		raise OnshapeError(value["error"], value.get("message", ""))
	return value


def _remember(key, value):
	cache.set(key, value, FROZEN_TTL)


def _remember_failure(key, exc):
	# Who can open a document is per reviewer, so only failures that would
	# be the same for anyone are remembered.
	if exc.kind in ("missing", "failed"):
		cache.set(key, {"error": exc.kind, "message": str(exc)}, FAILURE_TTL)


def _fetch_meshes(caller, wanted):
	"""Meshed parts for each {key: (did, wvm, wvmid, eid, configuration,
	link)} not cached yet, all fetched at once (two calls each). Returns
	{key: bodies}, with [] for a source that couldn't be read; a failure that
	is about the reviewer's connection is raised instead."""
	found = {}
	missing = []
	for key, source in wanted.items():
		try:
			cached = _remembered(key)
		except OnshapeError:
			found[key] = []
			continue
		if cached is not None:
			found[key] = cached["bodies"]
		else:
			missing.append((key, source))
	requests_ = [request for _, source in missing for request in _mesh_requests(*source)]
	results = caller.many(requests_)
	for k, (key, _) in enumerate(missing):
		faces, parts = results[2 * k], results[2 * k + 1]
		for result in (faces, parts):
			if isinstance(result, OnshapeError) and result.kind in ("connect", "reconnect", "limited"):
				raise result
		if isinstance(faces, OnshapeError):
			_remember_failure(key, faces)
			found[key] = []
			continue
		# A parts list that fails only costs the names and materials.
		bodies = _meshed_parts(faces, parts if not isinstance(parts, OnshapeError) else [])
		_remember(key, {"bodies": bodies})
		found[key] = bodies
	return found


def part_studio(caller, ref, tab):
	"""A Part Studio tab's meshed parts. Two calls, made together, the first
	time anyone opens it (or an assembly using it) at this version; none
	after. The feature list is fetched apart, when it is asked for."""
	key = _mesh_key(ref["did"], tab["id"], "", tab["microversion"] or ref["wvmid"])
	bodies = _fetch_meshes(caller, {key: (ref["did"], ref["wvm"], ref["wvmid"], tab["id"], "", "")})[key]
	if not bodies:
		failure = cache.get(key)
		if failure and failure.get("error"):
			raise OnshapeError(failure["error"], failure.get("message", ""))
	return {"kind": PART_STUDIO, "bodies": bodies, "features": None}


def part_studio_features(caller, ref, tab):
	"""A Part Studio's feature list: one call, only when a reviewer opens the
	timeline, kept per version like everything else."""
	key = f"onshape:features:{ref['did']}:{tab['id']}:{tab['microversion'] or ref['wvmid']}"
	cached = _remembered(key)
	if cached is not None:
		return cached["features"]
	base = f"{_wvm_path(ref['did'], ref['wvm'], ref['wvmid'])}/e/{tab['id']}"
	try:
		features = _features(caller.get(f"/partstudios{base}/features", {"rollbackBarIndex": "-1", "noSketchGeometry": "true"}))
	except OnshapeError as exc:
		_remember_failure(key, exc)
		raise
	_remember(key, {"features": features})
	return features


def _instances(definition):
	"""Every instance in the definition by id, subassemblies' included."""
	found = {}
	for holder in [definition.get("rootAssembly") or {}, *(definition.get("subAssemblies") or [])]:
		for instance in holder.get("instances") or []:
			if isinstance(instance, dict) and instance.get("id"):
				found[instance["id"]] = instance
	return found


def _assembly_structure(definition, ref):
	"""What an assembly definition says, without any meshes: its Part Studio
	sources, every part occurrence (placed) by source and part id, and its
	mates."""
	instances = _instances(definition)
	sources = []
	seen = set()
	occurrences = []
	root = definition.get("rootAssembly") or {}

	def source_of(instance):
		return [instance.get("documentId") or ref["did"], instance.get("documentMicroversion") or "",
			instance.get("elementId") or "", _default_configuration(instance.get("configuration") or "")]

	for instance in instances.values():
		if str(instance.get("type", "")).lower() == "part" and instance.get("partId"):
			source = source_of(instance)
			if tuple(source) not in seen and re.fullmatch(_ID, source[0]) and re.fullmatch(_ID, source[2]):
				seen.add(tuple(source))
				sources.append(source)
	for occurrence in root.get("occurrences") or []:
		path = occurrence.get("path") or []
		transform = occurrence.get("transform") or []
		if not path or len(transform) != 16:
			continue
		leaf = instances.get(path[-1]) or {}
		if str(leaf.get("type", "")).lower() != "part" or not leaf.get("partId"):
			continue
		source = source_of(leaf)
		if tuple(source) not in seen:
			continue
		occurrences.append({
			"path": [str((instances.get(step) or {}).get("name") or "")[:120] for step in path],
			"source": sources.index(source),
			"partId": str(leaf["partId"])[:40],
			# Row-major, in metres; the viewer turns it into centimetres.
			"transform": [float(v) for v in transform],
			"hidden": bool(occurrence.get("hidden")),
		})
	mates = []
	joints = []
	transforms = {tuple(o.get("path") or []): o.get("transform") for o in root.get("occurrences") or []}
	name_of = lambda step: str((instances.get(step) or {}).get("name") or "")[:120]
	for feature in root.get("features") or []:
		data = feature.get("featureData") or {}
		if str(feature.get("featureType") or "").lower() != "mate":
			continue
		mates.append({
			"name": str(data.get("name") or "Mate")[:120],
			"type": "mate",
			"suppressed": bool(feature.get("suppressed")),
			"failed": False,
			"parameters": [],
			"settings": [["Mate type", _word(data.get("mateType"))]] if data.get("mateType") else [],
		})
		joint = _joint(data, transforms, name_of)
		if joint and not feature.get("suppressed"):
			joints.append(joint)
	# The top-level instances Onshape holds still ("fixed").
	fixed = sorted({name_of(o["path"][0]) for o in root.get("occurrences") or [] if o.get("fixed") and o.get("path")})
	return {"sources": sources, "occurrences": occurrences, "features": mates, "joints": joints, "fixed": fixed}


# Onshape's mate types as the viewer's joint types; any other mate (parallel,
# tangent, ...) is listed but not followed.
_JOINTS = {
	"FASTENED": "fastened", "REVOLUTE": "revolute", "SLIDER": "slider", "CYLINDRICAL": "cylindrical",
	"PIN_SLOT": "pinSlot", "PLANAR": "planar", "BALL": "ball",
}


def _joint(data, transforms, name_of):
	"""A mate as a joint between the top-level instances it joins, with its
	frame in the assembly's coordinates (metres): the first mated entity's
	mate connector, placed by that occurrence's transform."""
	entities = data.get("matedEntities") or []
	if len(entities) != 2:
		return None
	sides = []
	for entity in entities:
		path = entity.get("matedOccurrence") or []
		if not path:
			return None
		sides.append(path)
	cs = entities[0].get("matedCS") or {}
	# Onshape's examples name the axes xAxis and zAxis; its published schema
	# names them getxAxis and getzAxis, so either is taken.
	try:
		origin = [float(v) for v in cs["origin"]]
		x_axis = [float(v) for v in (cs.get("xAxis") or cs["getxAxis"])]
		z_axis = [float(v) for v in (cs.get("zAxis") or cs["getzAxis"])]
	except (KeyError, TypeError, ValueError):
		return None
	if len(origin) != 3 or len(x_axis) != 3 or len(z_axis) != 3:
		return None
	m = transforms.get(tuple(sides[0]))
	if not m or len(m) != 16:
		return None
	m = [float(v) for v in m]
	point = lambda p: [m[r * 4] * p[0] + m[r * 4 + 1] * p[1] + m[r * 4 + 2] * p[2] + m[r * 4 + 3] for r in range(3)]
	turn = lambda v: [m[r * 4] * v[0] + m[r * 4 + 1] * v[1] + m[r * 4 + 2] * v[2] for r in range(3)]
	kind = _JOINTS.get(str(data.get("mateType") or "").upper(), "other")
	return {
		"name": str(data.get("name") or "Mate")[:120],
		"type": kind,
		"label": _word(data.get("mateType")) if data.get("mateType") else "",
		"a": name_of(sides[0][0]),
		"b": name_of(sides[1][0]),
		"origin": point(origin),
		"x": turn(x_axis),
		"z": turn(z_axis),
	}


def assembly(caller, ref, tab, tabs):
	"""An Assembly tab: every part occurrence, placed, with the parts' meshes
	from the Part Studios they come from. One call for the definition, kept
	per version; then two for each Part Studio it uses that nobody has read
	at that version yet, all at once. A Part Studio in this document is the
	same entry its own tab uses, so opening both costs its calls once."""
	key = f"onshape:asm2:{ref['did']}:{tab['id']}:{tab['microversion'] or ref['wvmid']}"
	structure = _remembered(key)
	if structure is None:
		base = f"{_wvm_path(ref['did'], ref['wvm'], ref['wvmid'])}/e/{tab['id']}"
		try:
			definition = caller.get(f"/assemblies{base}", {"includeMateFeatures": "true", "excludeSuppressed": "true"})
			if not isinstance(definition, dict):
				raise OnshapeError("failed", "Onshape's assembly definition wasn't an object")
		except OnshapeError as exc:
			_remember_failure(key, exc)
			raise
		structure = _assembly_structure(definition, ref)
		_remember(key, structure)

	versions = {t["id"]: t["microversion"] for t in tabs if t["type"] == PART_STUDIO}
	keys = []
	wanted = {}
	for did, mv, eid, configuration in structure["sources"]:
		if did == ref["did"] and eid in versions and not configuration:
			# The same parts its own tab shows, at the version the tab list
			# gives for it.
			source_key = _mesh_key(did, eid, "", versions[eid] or ref["wvmid"])
			source = (did, ref["wvm"], ref["wvmid"], eid, "", "")
		else:
			wvm, wvmid = ("m", mv) if re.fullmatch(_ID, mv or "") else (ref["wvm"], ref["wvmid"])
			source_key = _mesh_key(did, eid, configuration, wvmid)
			source = (did, wvm, wvmid, eid, configuration, ref["did"])
		keys.append(source_key)
		wanted[source_key] = source
	meshes = _fetch_meshes(caller, wanted)

	parts = []
	index = {}
	for k, source_key in enumerate(keys):
		for body in meshes.get(source_key) or []:
			index[(k, body["id"])] = len(parts)
			parts.append(body)
	occurrences = [
		{"path": o["path"], "part": index[(o["source"], o["partId"])], "transform": o["transform"], "hidden": o["hidden"]}
		for o in structure["occurrences"] if (o["source"], o["partId"]) in index
	]
	return {"kind": ASSEMBLY, "parts": parts, "occurrences": occurrences, "features": structure["features"],
		"joints": structure.get("joints", []), "fixed": structure.get("fixed", [])}


def read_tab(caller, ref, tab, tabs):
	if tab["type"] == PART_STUDIO:
		return part_studio(caller, ref, tab)
	if tab["type"] == ASSEMBLY:
		return assembly(caller, ref, tab, tabs)
	raise OnshapeError("missing", "That tab isn't a Part Studio or an Assembly")


def token_expires_at(token):
	"""When a token response says it runs out, a minute early."""
	try:
		seconds = int(token.get("expires_in"))
	except (TypeError, ValueError):
		seconds = 3600
	return timezone.now() + timedelta(seconds=max(seconds - 60, 0))
