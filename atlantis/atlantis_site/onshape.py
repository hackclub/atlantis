"""Reading an Onshape document for the review pages' Onshape preview.

An Onshape link is not a file: every byte of the design lives behind Onshape's
REST API, and every call there needs a signed-in identity, public documents
included. So the preview asks Onshape for what it would draw itself — each
tab's faces, already tessellated, and its feature list — and hands the page a
compact copy of that.

Whose identity: a pool's. Anyone signed in to the site can add their Onshape
account by pasting in an API key pair that may only read documents, and the
preview takes the
accounts in turn, so its calls are spread over everyone's plan allowance
rather than one shared key's. The site counts the calls each account makes
against its allowance, without asking Onshape. A site-wide API key pair, if
one is configured, stands in when the pool has nothing left.

What a call costs is the reason for the cache. Onshape gives every tab an
element microversion that changes whenever the tab does, and anything read at
a given microversion can never change. So a tab is fetched once per
microversion and kept, and the next reviewer to open the same ship — or the
same reviewer reloading — costs no calls at all. Only the list of tabs (which
is where the microversions come from) is re-read, and that only every few
minutes for a workspace; a version or microversion link never changes, so its
list is kept as long as anything else. The meshes and shapes, which can run to
hundreds of megabytes, are kept in R2 (mesh_store.py); the rest is small and
in the site's cache.

Everything here is read-only: nothing in this module sends the API anything
but GETs and the read-only FeatureScript evaluation (a POST that runs a
script against the model and changes nothing). Keys are stored the way the
Lapse and HCA tokens are — Fernet-encrypted at rest, never rendered, never
sent anywhere: they only sign requests. Accounts connected earlier with an
OAuth token keep it, renewed as before.
"""

import base64
import hashlib
import hmac
import logging
import math
import re
import secrets
import struct
import time
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import timedelta
from email.utils import formatdate
from urllib.parse import quote, urlencode, urlparse

import requests
from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from . import mesh_store

logger = logging.getLogger(__name__)

_TIMEOUT = 25
# How long one page request may spend waiting on Onshape in all, so it
# answers well inside the web server's own limit (60 s) instead of being cut
# off there. What isn't back by then is reported as still loading ("slow")
# and isn't remembered as a failure, so opening the tab again finishes it.
_BUDGET = 40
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
	allowance is spent), "slow" (Onshape didn't answer in the time a page
	request has; not remembered, so trying again can finish it) or "failed".
	"""

	def __init__(self, kind, message):
		super().__init__(message)
		self.kind = kind


# ---------- configuration ----------

def oauth_configured():
	return bool(settings.ONSHAPE_CLIENT_ID and settings.ONSHAPE_CLIENT_SECRET and settings.ONSHAPE_REDIRECT_URI)


def keys_configured():
	return bool(settings.ONSHAPE_ACCESS_KEY and settings.ONSHAPE_SECRET_KEY)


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


# ---------- OAuth (accounts connected before keys were asked for) ----------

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


def refresh(refresh_token):
	return _token_request({"grant_type": "refresh_token", "refresh_token": refresh_token})


# An API key pair from Onshape's developer portal, often with a prefix such
# as "on_". This only turns away what plainly isn't a key (spaces, slashes,
# a line of text); the call to Onshape decides whether it works.
_KEY = re.compile(r"[A-Za-z0-9_-]{8,200}")


def clean_keys(access_key, secret_key):
	"""The pasted pair with spaces around it removed, or None if either
	doesn't look like an Onshape key."""
	access = (access_key or "").strip()
	secret = (secret_key or "").strip()
	if not _KEY.fullmatch(access) or not _KEY.fullmatch(secret) or access == secret:
		return None
	return access, secret


def check_keys(access, secret):
	"""Whether Onshape takes this key pair for reading documents: one GET
	of a single document's listing, signed with the pair. Raises
	OnshapeError: "reconnect" for keys Onshape doesn't know, "forbidden" for
	keys that may not read documents, anything else as it came."""
	caller = Caller(None)
	path = f"/api/{API_VERSION}/documents"
	query = urlencode({"limit": "1"})
	headers = {"Accept": _ACCEPT, **caller._signed(path, query, "get", (access, secret))}
	response = Caller._fetch(f"{_api_base()}{path}?{query}", headers)
	if not isinstance(response, Exception) and response.status_code == 401:
		raise OnshapeError("reconnect", "Onshape doesn't know these keys")
	result = Caller._result(path, response)
	if isinstance(result, OnshapeError):
		raise result
	return True


# ---------- calling the API ----------

class Caller:
	"""Makes signed GETs against the API as one identity.

	`account` is a pooled OnshapeAccount, or None to use the site's keys. An
	account's own API keys sign each request; an account connected earlier
	with an OAuth token has it refreshed when it has run out, and once more
	if Onshape refuses it anyway. Calls Onshape charges for are added to the
	account's count as they are made.
	"""

	def __init__(self, account=None, started=None):
		self.account = account
		self.calls = 0
		self.started = time.monotonic() if started is None else started

	def _left(self):
		"""Seconds this request still has for Onshape."""
		return _BUDGET - (time.monotonic() - self.started)

	def _account_keys(self):
		"""The pooled account's API keys, if it was added with keys."""
		if not self.account or not getattr(self.account, "encrypted_keys", ""):
			return None
		if not hasattr(self, "_keys"):
			self._keys = self.account.keys()
		return self._keys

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

	def _signed(self, path, query, method="get", keys=None):
		"""Onshape's HMAC request signature, with `keys` (access, secret) or
		the site's own."""
		access, secret = keys or (settings.ONSHAPE_ACCESS_KEY, settings.ONSHAPE_SECRET_KEY)
		nonce = secrets.token_hex(13)
		date = formatdate(usegmt=True)
		content_type = "application/json"
		text = "\n".join([method, nonce, date, content_type, path, query, ""]).lower()
		digest = hmac.new(secret.encode(), text.encode(), hashlib.sha256).digest()
		signature = base64.b64encode(digest).decode()
		return {
			"Date": date,
			"On-Nonce": nonce,
			"Content-Type": content_type,
			"Authorization": f"On {access}:HmacSHA256:{signature}",
		}

	def _headers(self, full_path, query, bearer, method="get"):
		headers = {"Accept": _ACCEPT}
		keys = self._account_keys()
		if keys:
			headers.update(self._signed(full_path, query, method, keys))
		elif bearer:
			headers["Authorization"] = bearer
			if method != "get":
				headers["Content-Type"] = "application/json"
		else:
			headers.update(self._signed(full_path, query, method))
		return headers

	@staticmethod
	def _fetch(url, headers, timeout=_TIMEOUT, body=None):
		try:
			if body is not None:
				return requests.post(url, headers=headers, json=body, timeout=timeout, allow_redirects=False)
			return requests.get(url, headers=headers, timeout=timeout, allow_redirects=False)
		except requests.RequestException as exc:
			return exc

	@staticmethod
	def _result(full_path, response):
		"""The JSON of one answer, or the OnshapeError it stands for."""
		if isinstance(response, OnshapeError):
			return response
		if isinstance(response, requests.Timeout):
			return OnshapeError("slow", f"Onshape GET {full_path} took too long")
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
		one's JSON or the OnshapeError it stands for; a (path, params, body)
		POSTs the body instead (Onshape's read-only FeatureScript evaluation
		is a POST). Only the HTTP runs in threads; the token, the counting and
		any database writes stay here."""
		if not requests_:
			return []
		prepared = []
		bodies = []
		for request in requests_:
			path, params = request[0], request[1]
			bodies.append(request[2] if len(request) > 2 else None)
			full_path = f"/api/{API_VERSION}{path}"
			query = urlencode(params or {})
			prepared.append((full_path, query, f"{_api_base()}{full_path}" + (f"?{query}" if query else "")))
		bearer = self._bearer() if self.account and not self._account_keys() else None
		pending = list(range(len(prepared)))
		answers = [None] * len(prepared)
		for attempt in (0, 1):
			left = self._left()
			if left < 2:
				for k in pending:
					answers[k] = OnshapeError("slow", f"No time left to ask Onshape for {prepared[k][0]}")
				break
			timeout = min(_TIMEOUT, left)
			jobs = [(k, self._headers(prepared[k][0], prepared[k][1], bearer, "get" if bodies[k] is None else "post")) for k in pending]
			if len(jobs) == 1:
				self.calls += 1
				k, headers = jobs[0]
				answers[k] = self._fetch(prepared[k][2], headers, timeout, bodies[k])
			else:
				# Waits no longer than the time left: what is still running
				# then is reported as slow, and its thread finishes on its own.
				pool = ThreadPoolExecutor(max_workers=min(_PARALLEL, len(jobs)))
				futures = {k: pool.submit(self._fetch, prepared[k][2], headers, timeout, bodies[k]) for k, headers in jobs}
				wait(list(futures.values()), timeout=left)
				pool.shutdown(wait=False, cancel_futures=True)
				# Only the requests that were sent count against the allowance.
				self.calls += sum(1 for future in futures.values() if not future.cancelled())
				for k, future in futures.items():
					if future.done() and not future.cancelled():
						answers[k] = future.result()
					else:
						answers[k] = OnshapeError("slow", f"Onshape GET {prepared[k][0]} took too long")
			refused = [k for k in pending if not isinstance(answers[k], Exception) and answers[k].status_code == 401]
			if not refused:
				break
			if not self.account:
				for k in refused:
					answers[k] = OnshapeError("failed", f"Onshape refused the site's keys for {prepared[k][0]}")
				break
			if self._account_keys():
				# Keys don't renew: they were deleted or revoked in Onshape.
				self.account.forget_keys()
				for k in refused:
					answers[k] = OnshapeError("reconnect", f"Onshape refused the keys for {prepared[k][0]}")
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
		# Onshape charges only for answers it gave without an error.
		self._count(sum(1 for answer in answers if not isinstance(answer, Exception) and answer.status_code < 400))
		return [
			answer if isinstance(answer, OnshapeError) else self._result(prepared[k][0], answer)
			for k, answer in enumerate(answers)
		]

	def _count(self, charged):
		if self.account and charged:
			from .models import OnshapeAccount
			OnshapeAccount.objects.filter(pk=self.account.pk).update(used=F("used") + charged)


	def get(self, path, params=None):
		"""GET /api/<version><path> and return its JSON."""
		result = self.many([(path, params)])[0]
		if isinstance(result, OnshapeError):
			raise result
		return result



# ---------- the pool of accounts ----------

# How many pooled accounts a read tries before giving up on the pool: the
# next one is tried when one can't open the document or is out of calls.
POOL_TRIES = 3
_NEXT_ACCOUNT = ("forbidden", "reconnect", "limited")


def next_pooled_account(exclude=()):
	"""The pooled account whose turn it is: of those with calls left, the
	one called as longest ago. Taking it marks it used now, under a row lock
	where the database has them, so two reads at once take different ones."""
	from .models import OnshapeAccount

	with transaction.atomic():
		account = (
			OnshapeAccount.objects.select_for_update(skip_locked=True)
			.available().exclude(pk__in=list(exclude))
			.order_by(F("last_used_at").asc(nulls_first=True), "pk")
			.first()
		)
		if account:
			account.last_used_at = timezone.now()
			account.save(update_fields=["last_used_at"])
	return account


def pool_is_empty():
	from .models import OnshapeAccount

	return not (keys_configured() or OnshapeAccount.objects.available().exists())


def with_pool(read):
	"""Run read(caller) as the next pooled account, moving to another one
	when Onshape won't open the document for it or it is out of calls, and
	to the site's keys, if set, when the pool has none left to try. Returns
	what read returned and the caller that read it."""
	tried = set()
	error = None
	started = time.monotonic()
	for _ in range(POOL_TRIES):
		account = next_pooled_account(exclude=tried)
		if account is None:
			break
		tried.add(account.pk)
		caller = Caller(account, started)
		try:
			return read(caller), caller
		except OnshapeError as exc:
			if exc.kind not in _NEXT_ACCOUNT:
				raise
			if exc.kind == "limited":
				type(account).objects.filter(pk=account.pk).update(limited_at=timezone.now())
			error = exc
	if keys_configured():
		caller = Caller(None, started)
		return read(caller), caller
	if error and error.kind == "forbidden":
		raise error
	raise OnshapeError("connect", "No pooled Onshape account has calls left")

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


def _appearance(value):
	"""(colour, opacity 0..1) from an appearance object, as the tessellation
	gives it ({color: base64 RGB, opacity: 0..255}) or the parts list does
	({color: {red, green, blue}, opacity: 0..255}); a bare colour too."""
	if not isinstance(value, dict) or "color" not in value:
		return _colour(value), None
	opacity = None
	try:
		if value.get("opacity") is not None:
			opacity = max(0.0, min(1.0, float(value["opacity"]) / 255))
	except (TypeError, ValueError):
		opacity = None
	return _colour(value.get("color")), opacity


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
	# With outputIndexTable, the corners are listed once in "facetPoints"
	# (the answer's, or a body's own) and each facet names three of them.
	shared = []
	if isinstance(faces, dict):
		shared = faces.get("facetPoints") or []
		faces = faces.get("bodies") or []
	bodies = []
	for body in faces if isinstance(faces, list) else []:
		if not isinstance(body, dict) or not body.get("id"):
			continue
		table = body.get("facetPoints") or shared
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
			# A face's own appearance; the tessellation names it
			# "appearance" (null when the face has none), older answers "color".
			face_colours.append((_appearance(face["appearance"])[0] if face.get("appearance") else _colour(face.get("color"))) or None)
			normals_from = len(normals)
			smooth = {}
			for facet in facets:
				corners = facet.get("vertices") or []
				indices = facet.get("indices") or []
				if len(corners) != 3 and len(indices) == 3 and all(isinstance(k, int) and 0 <= k < len(table) for k in indices):
					corners = [table[k] for k in indices]
				if len(corners) != 3:
					continue
				points = [_point(corner) for corner in corners]
				for point in points:
					positions.extend(v * 100 for v in point)
				vertex_normals = facet.get("vertexNormals") or facet.get("normals") or []
				if len(vertex_normals) == 3:
					for normal in vertex_normals:
						normals.extend(_point(normal))
				elif len(indices) == 3 and len(facet.get("vertices") or []) != 3:
					# No normals asked for: each corner's is the mean of its
					# facets' within this face, so a curved face shades
					# smoothly and the edges between faces stay sharp.
					a, b, c = points
					u = [b[i] - a[i] for i in range(3)]
					w = [c[i] - a[i] for i in range(3)]
					n = [u[1] * w[2] - u[2] * w[1], u[2] * w[0] - u[0] * w[2], u[0] * w[1] - u[1] * w[0]]
					for k in indices:
						total = smooth.setdefault(k, [0.0, 0.0, 0.0])
						for i in range(3):
							total[i] += n[i]
					normals.extend(("index", k) for k in indices)
				elif facet.get("normal"):
					normals.extend(_point(facet["normal"]) * 3)
				else:
					normals.extend([0, 0, 0] * 3)
			if smooth:
				# Turn the placeholders into the summed, unit normals.
				resolved = []
				for item in normals[normals_from:]:
					if isinstance(item, tuple):
						n = smooth[item[1]]
						length = math.sqrt(n[0] * n[0] + n[1] * n[1] + n[2] * n[2]) or 1.0
						resolved.extend(v / length for v in n)
					else:
						resolved.append(item)
				normals[normals_from:] = resolved
		if not positions:
			continue
		colour, opacity = _appearance(body["appearance"]) if body.get("appearance") else (_colour(body.get("color")), None)
		bodies.append({
			"id": str(body["id"])[:40],
			"name": str(body.get("name") or "")[:200],
			"color": colour,
			"opacity": opacity,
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
		colour, opacity = _appearance(part.get("appearance") or {})
		details[str(part["partId"])] = {
			"name": str(part.get("name") or "")[:200],
			"hidden": bool(part.get("isHidden")),
			"color": colour,
			"opacity": opacity,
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
	# Each corner once, in a table the facets index, and no normals: the
	# reader works them out per face (see _bodies_from_faces). About a third
	# of the JSON of corners and normals written out per facet.
	"outputVertexNormals": "false",
	"outputFacetNormals": "false",
	"outputTextureCoordinates": "false",
	"outputIndexTable": "true",
	"outputErrorFaces": "false",
	"combineCompositePartConstituents": "false",
	# Onshape's own display meshes are much finer than a preview needs: a
	# small threaded part came back as 8.7 MB of JSON. Within 0.1 mm of the
	# true surface and 15 degrees between facets it was 1.9 MB with the
	# index table, and the gears and threads still read as they are.
	"chordTolerance": "0.0001",
	"angleTolerance": "0.26",
}


def _default_configuration(configuration):
	return "" if configuration in ("", None, "default") else configuration


def _mesh_key(did, eid, configuration, version):
	"""Where a Part Studio's meshed parts are kept: one entry per element,
	configuration and version, shared by the Part Studio's own tab and every
	assembly that uses it."""
	config = hashlib.sha1(_default_configuration(configuration).encode()).hexdigest()[:12]
	return f"onshape:mesh2:{did}:{eid}:{config}:{version}"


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
		if detail.get("opacity") is not None:
			body["opacity"] = detail["opacity"]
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


def _failure(exc):
	"""What to cache in place of a failure, or None to not remember it. Who
	can open a document is per reviewer, so only failures that would be the
	same for anyone are remembered."""
	if exc.kind in ("missing", "failed"):
		return {"error": exc.kind, "message": str(exc)}
	return None


def _remember_failure(key, exc):
	if failure := _failure(exc):
		cache.set(key, failure, FAILURE_TTL)


def _fetch_meshes(caller, wanted):
	"""Meshed parts for each {key: (did, wvm, wvmid, eid, configuration,
	link)} not cached yet, all fetched at once (two calls each). Returns
	{key: bodies}, with [] for a source that couldn't be read; a failure that
	is about the reviewer's connection is raised instead. The keys of sources
	Onshape was too slow with are in found["slow"], and what is remembered
	about each one that failed is in found["failures"]."""
	found = {"slow": [], "failures": {}}
	missing = []
	# One cache query for every source: an assembly can use dozens of Part
	# Studios, and the database cache spends a query on each read. It has
	# only the failures: migration 0097 deleted the meshes it used to hold,
	# since one read of a dozen of them could take Postgres down.
	remembered = cache.get_many(list(wanted))
	remembered.update(mesh_store.get_many(key for key in wanted if key not in remembered))
	for key, source in wanted.items():
		cached = remembered.get(key)
		if cached is None:
			missing.append((key, source))
		elif cached.get("error"):
			found[key] = []
			found["failures"][key] = cached
		else:
			found[key] = cached["bodies"]
	requests_ = [request for _, source in missing for request in _mesh_requests(*source)]
	results = caller.many(requests_)
	# Written together at the end, as reads are: the meshes side by side, and
	# the failures in one query.
	meshed, failed = {}, {}
	try:
		for k, (key, _) in enumerate(missing):
			faces, parts = results[2 * k], results[2 * k + 1]
			for result in (faces, parts):
				if isinstance(result, OnshapeError) and result.kind in ("connect", "reconnect", "limited"):
					raise result
			if isinstance(faces, OnshapeError):
				if failure := _failure(faces):
					failed[key] = found["failures"][key] = failure
				found[key] = []
				if faces.kind == "slow":
					found["slow"].append(key)
				continue
			if isinstance(parts, OnshapeError) and parts.kind == "slow":
				# The meshes came back but not the names: keep them for now,
				# and don't remember them without names.
				found[key] = _meshed_parts(faces, [])
				found["slow"].append(key)
				continue
			# A parts list that fails only costs the names and materials.
			bodies = _meshed_parts(faces, parts if not isinstance(parts, OnshapeError) else [])
			meshed[key] = {"bodies": bodies}
			found[key] = bodies
	finally:
		# Even when a failure about the connection cuts the loop short, the
		# Part Studios read before it are kept.
		if meshed:
			mesh_store.set_many(meshed)
		if failed:
			cache.set_many(failed, FAILURE_TTL)
	return found


def part_studio(caller, ref, tab):
	"""A Part Studio tab's meshed parts. Two calls, made together, the first
	time anyone opens it (or an assembly using it) at this version; none
	after. The feature list is fetched apart, when it is asked for."""
	key = _mesh_key(ref["did"], tab["id"], "", tab["microversion"] or ref["wvmid"])
	found = _fetch_meshes(caller, {key: (ref["did"], ref["wvm"], ref["wvmid"], tab["id"], "", "")})
	bodies = found[key]
	if not bodies and found["slow"]:
		raise OnshapeError("slow", "Onshape took too long to mesh this Part Studio")
	if not bodies:
		failure = found["failures"].get(key)
		if failure:
			raise OnshapeError(failure["error"], failure.get("message", ""))
	return {"kind": PART_STUDIO, "bodies": bodies, "features": None}


# The furthest back a Part Studio can be rolled: a feature list longer than
# this is rolled only within its first features.
ROLLBACK_LIMIT = 2000


def part_studio_rollback(caller, ref, tab, index):
	"""A Part Studio's parts as they were with the rollback bar after its
	first `index` features, as Onshape's own rollback bar shows them.

	Onshape's meshes ignore the rollback bar, so this reads the parts' exact
	shapes there instead (their faces' surfaces, the edges round each face
	and the loops they make) and the page meshes them, reusing the meshes of
	faces that are still the same at the end. One call, the first time
	anyone rolls to that place at this version; none after. Names,
	materials and hidden parts come from the parts as they are now, where
	the part is the same."""
	index = max(0, min(int(index), ROLLBACK_LIMIT))
	version = tab["microversion"] or ref["wvmid"]
	key = f"onshape:rollback:{ref['did']}:{tab['id']}:{version}:{index}"
	cached = _remembered(key) or mesh_store.get(key)
	if cached is not None:
		return {"bodies": cached["bodies"], "index": index}
	base = f"{_wvm_path(ref['did'], ref['wvm'], ref['wvmid'])}/e/{tab['id']}"
	at = {"rollbackBarIndex": str(index)}
	details, splines = caller.many([
		(f"/partstudios{base}/bodydetails", {**at, "includeGeometricData": "true", "includeSurfaces": "true"}),
		(f"/partstudios{base}/featurescript", at, {"script": _SPLINES_SCRIPT, "queries": {}}),
	])
	if isinstance(details, OnshapeError):
		_remember_failure(key, details)
		raise details
	bodies = _shapes_from_details(details)
	# The free-form faces' and curves' splines are a nicety: without them
	# those faces are filled from their edges.
	if not isinstance(splines, OnshapeError):
		_add_splines(bodies, splines)
	mesh_key = _mesh_key(ref["did"], tab["id"], "", version)
	now = mesh_store.get(mesh_key) or {}
	known = {body.get("id"): body for body in now.get("bodies") or [] if isinstance(body, dict)}
	for body in bodies:
		same = known.get(body["id"])
		if same:
			for field in ("name", "hidden", "material", "density", "color", "opacity"):
				if field in same:
					body[field] = same[field]
	mesh_store.set(key, {"bodies": bodies})
	return {"bodies": bodies, "index": index}


# FeatureScript, run read-only at the rollback bar, that gives the splines
# Onshape's body details leave out: each face whose surface isn't a plane,
# cylinder, cone, sphere or torus, as its B-spline surface, and each edge on
# a spline or a curve of no named kind, as its B-spline curve. One line per
# face or edge, numbers in metres:
#   F id uDegree vDegree rational uPeriodic vPeriodic uCount vCount; uKnots; vKnots; x y z [w] ...
#   E id degree rational periodic count; knots; x y z [w] ...
_SPLINES_SCRIPT = """function(context is Context, queries) {
	var out = [];
	var named = [SurfaceType.PLANE, SurfaceType.CYLINDER, SurfaceType.CONE, SurfaceType.SPHERE, SurfaceType.TORUS];
	for (var f in evaluateQuery(context, qOwnedByBody(qAllModifiableSolidBodies(), EntityType.FACE))) {
		var d;
		try silent { d = evSurfaceDefinition(context, { "face" : f }); }
		if (d != undefined && isIn(d.surfaceType, named)) continue;
		var a;
		try silent { a = evApproximateBSplineSurface(context, { "face" : f }).bSplineSurface; }
		if (a == undefined) continue;
		var line = "F " ~ transientQueriesToStrings(f) ~ " " ~ toString(a.uDegree) ~ " " ~ toString(a.vDegree) ~ " " ~ (a.isRational ? "1" : "0") ~ " " ~ (a.isUPeriodic ? "1" : "0") ~ " " ~ (a.isVPeriodic ? "1" : "0") ~ " " ~ toString(size(a.controlPoints)) ~ " " ~ toString(size(a.controlPoints[0])) ~ ";";
		for (var k in a.uKnots) line ~= " " ~ toString(k);
		line ~= ";";
		for (var k in a.vKnots) line ~= " " ~ toString(k);
		line ~= ";";
		for (var i = 0; i < size(a.controlPoints); i += 1) {
			for (var j = 0; j < size(a.controlPoints[i]); j += 1) {
				var p = a.controlPoints[i][j];
				line ~= " " ~ toString(p[0] / meter) ~ " " ~ toString(p[1] / meter) ~ " " ~ toString(p[2] / meter);
				if (a.isRational) line ~= " " ~ toString(a.weights[i][j]);
			}
		}
		out = append(out, line);
	}
	for (var e in evaluateQuery(context, qOwnedByBody(qAllModifiableSolidBodies(), EntityType.EDGE))) {
		var c;
		try silent { c = evCurveDefinition(context, { "edge" : e }); }
		if (c != undefined && c.curveType != CurveType.SPLINE && c.curveType != CurveType.OTHER) continue;
		var b;
		try silent { b = evApproximateBSplineCurve(context, { "edge" : e }); }
		if (b == undefined) continue;
		var line = "E " ~ transientQueriesToStrings(e) ~ " " ~ toString(b.degree) ~ " " ~ (b.isRational ? "1" : "0") ~ " " ~ (b.isPeriodic ? "1" : "0") ~ " " ~ toString(size(b.controlPoints)) ~ ";";
		for (var k in b.knots) line ~= " " ~ toString(k);
		line ~= ";";
		for (var i = 0; i < size(b.controlPoints); i += 1) {
			var p = b.controlPoints[i];
			line ~= " " ~ toString(p[0] / meter) ~ " " ~ toString(p[1] / meter) ~ " " ~ toString(p[2] / meter);
			if (b.isRational) line ~= " " ~ toString(b.weights[i]);
		}
		out = append(out, line);
	}
	return out;
}"""


# Where the given features' construction planes lie, one line each, in metres:
#   P index originX originY originZ normalX normalY normalZ xX xY xZ
# Only _plane_ids' checked ids are written into it.
_PLANES_SCRIPT = """function(context is Context, queries) {
	var out = [];
	var ids = [%s];
	for (var i = 0; i < size(ids); i += 1) {
		var p;
		try silent { p = evPlane(context, { "face" : qCreatedBy(makeId(ids[i]), EntityType.FACE) }); }
		if (p == undefined) continue;
		var line = "P " ~ toString(i);
		for (var k = 0; k < 3; k += 1) line ~= " " ~ toString(p.origin[k] / meter);
		for (var k = 0; k < 3; k += 1) line ~= " " ~ toString(p.normal[k]);
		for (var k = 0; k < 3; k += 1) line ~= " " ~ toString(p.x[k]);
		out = append(out, line);
	}
	return out;
}"""
# A Part Studio's first this many planes.
_PLANE_LIMIT = 100


def _plane_ids(response):
	"""The (feature id, name) of each construction plane that is there."""
	found = []
	for feature in (response.get("features") if isinstance(response, dict) else None) or []:
		if not isinstance(feature, dict) or feature.get("featureType") != "cPlane" or feature.get("suppressed"):
			continue
		fid = str(feature.get("featureId") or "")
		if re.fullmatch(r"[A-Za-z0-9_+/-]{1,64}", fid):
			found.append((fid, str(feature.get("name") or "Plane")[:120]))
	return found[:_PLANE_LIMIT]


def _planes(planes, answer):
	"""Those planes with the origin (metres), normal and x direction that
	_PLANES_SCRIPT gave; one it couldn't place is left out."""
	out = []
	for line in _spline_lines(answer):
		words = line.split()
		try:
			index, numbers = int(words[1]), [float(v) for v in words[2:]]
		except (ValueError, IndexError):
			continue
		if words[0] == "P" and 0 <= index < len(planes) and len(numbers) == 9 and all(math.isfinite(v) for v in numbers):
			out.append({"name": planes[index][1], "origin": numbers[:3], "normal": numbers[3:6], "x": numbers[6:]})
	return out


def _spline_lines(answer):
	"""The lines _SPLINES_SCRIPT returned, from Onshape's FeatureScript answer."""
	result = answer.get("result") if isinstance(answer, dict) else None
	values = result.get("value") if isinstance(result, dict) else None
	return [str(item.get("value")) for item in values or [] if isinstance(item, dict) and isinstance(item.get("value"), str)]


def _read_spline(line):
	"""One line of _SPLINES_SCRIPT's answer as (kind, id, spline), or None."""
	try:
		head, *parts = line.split(";")
		words = head.split()
		kind, entity = words[0], words[1]
		numbers = [[float(v) for v in part.split()] for part in parts]
		if kind == "F" and len(numbers) == 3:
			du, dv, rational, up, vp, nu, nv = (int(v) for v in words[2:9])
			stride = 4 if rational else 3
			if len(numbers[2]) != nu * nv * stride:
				return None
			return kind, entity, {"du": du, "dv": dv, "rational": bool(rational), "periodic": [bool(up), bool(vp)], "nu": nu, "nv": nv, "uKnots": numbers[0], "vKnots": numbers[1], "points": numbers[2]}
		if kind == "E" and len(numbers) == 2:
			degree, rational, periodic, count = (int(v) for v in words[2:6])
			if len(numbers[1]) != count * (4 if rational else 3):
				return None
			return kind, entity, {"type": "BCURVE", "degree": degree, "rational": bool(rational), "periodic": bool(periodic), "knots": numbers[0], "controlPoints": numbers[1]}
	except (ValueError, IndexError):
		return None
	return None


def _add_splines(bodies, answer):
	"""Puts the splines _SPLINES_SCRIPT found on the faces and edges they
	belong to: a face gets "spline", an edge's curve becomes the spline."""
	faces = {}
	edges = {}
	for line in _spline_lines(answer):
		read = _read_spline(line)
		if read:
			(faces if read[0] == "F" else edges)[read[1]] = read[2]
	for body in bodies:
		brep = body["brep"]
		for face in brep["faces"]:
			if face["id"] in faces:
				face["spline"] = faces[face["id"]]
		for edge in brep["edges"]:
			if edge.get("id") in edges:
				edge["curve"] = edges[edge["id"]]


def _vector(value):
	"""A BTVector3d as [x, y, z] in metres, or None."""
	if not isinstance(value, dict):
		return None
	try:
		return [float(value.get("x", 0)), float(value.get("y", 0)), float(value.get("z", 0))]
	except (TypeError, ValueError):
		return None


def _numbers(values, limit=60000):
	"""A list of plain numbers, at most `limit` of them."""
	out = []
	for value in (values or [])[:limit] if isinstance(values, list) else []:
		try:
			out.append(float(value))
		except (TypeError, ValueError):
			return []
	return out


_GEOMETRY_NUMBERS = ("radius", "halfAngle", "majorRadius", "minorRadius")
_GEOMETRY_VECTORS = ("origin", "normal", "axis", "direction", "majorAxis")


def _geometry(value):
	"""A surface's or curve's description, kept to what meshing it needs:
	its type, points, directions and sizes, and a spline's control points
	and knots (a swept surface's profile is such a spline)."""
	if not isinstance(value, dict):
		return None
	out = {"type": str(value.get("type") or "")[:20]}
	for field in _GEOMETRY_VECTORS:
		vector = _vector(value.get(field))
		if vector:
			out[field] = vector
	for field in _GEOMETRY_NUMBERS:
		try:
			if value.get(field) is not None:
				out[field] = float(value[field])
		except (TypeError, ValueError):
			pass
	if value.get("controlPoints"):
		out["controlPoints"] = _numbers(value.get("controlPoints"))
		out["knots"] = _numbers(value.get("knots"), 5000)
		try:
			out["degree"] = int(value.get("degree") or 0)
		except (TypeError, ValueError):
			out["degree"] = 0
		out["rational"] = bool(value.get("isRational"))
		out["periodic"] = bool(value.get("isPeriodic"))
	if isinstance(value.get("profile"), dict):
		out["profile"] = _geometry(value["profile"])
	return out


def _shapes_from_details(details):
	"""Each part's exact shape from a bodydetails answer: per face its
	surface, area, box and loops (edges by their place in the part's list,
	and whether each runs the edge's way); per edge its curve and where it
	starts, passes half and a quarter way, and ends. All in metres."""
	bodies = []
	for body in (details.get("bodies") if isinstance(details, dict) else None) or []:
		if not isinstance(body, dict) or not body.get("id") or str(body.get("type") or "SOLID").upper() != "SOLID":
			continue
		edges = []
		edge_at = {}
		for edge in body.get("edges") or []:
			if not isinstance(edge, dict) or not edge.get("id"):
				continue
			geometry = edge.get("geometry") or {}
			entry = {"id": str(edge["id"])[:40], "curve": _geometry(edge.get("curve"))}
			for field, name in (("startPoint", "start"), ("endPoint", "end"), ("midPoint", "mid"), ("quarterPoint", "quarter")):
				vector = _vector(geometry.get(field))
				if vector:
					entry[name] = vector
			if geometry.get("arcSweep") is not None:
				try:
					entry["sweep"] = float(geometry["arcSweep"])
				except (TypeError, ValueError):
					pass
			edge_at[str(edge["id"])] = len(edges)
			edges.append(entry)
		faces = []
		for face in body.get("faces") or []:
			if not isinstance(face, dict):
				continue
			loops = []
			for loop in face.get("loops") or []:
				ring = []
				for coedge in (loop or {}).get("coedges") or []:
					at = edge_at.get(str((coedge or {}).get("edgeId")))
					if at is not None:
						ring.append([at, 1 if coedge.get("orientation", True) else 0])
				if ring:
					loops.append(ring)
			box = face.get("box") or {}
			low, high = _vector(box.get("minCorner")), _vector(box.get("maxCorner"))
			try:
				area = float(face.get("area") or 0)
			except (TypeError, ValueError):
				area = 0.0
			faces.append({
				"id": str(face.get("id") or "")[:40],
				"area": area,
				"box": low + high if low and high else None,
				"surface": _geometry(face.get("surface")),
				"loops": loops,
			})
		properties = body.get("properties") or {}
		colour, opacity = _appearance(properties.get("appearance"))
		bodies.append({
			"id": str(body["id"])[:40],
			"name": str(properties.get("name") or "")[:200],
			"color": colour,
			"opacity": opacity,
			"hidden": str(properties.get("visibility") or "").upper() == "HIDDEN",
			"brep": {"faces": faces, "edges": edges},
		})
	return bodies


def part_studio_features(caller, ref, tab):
	"""A Part Studio's feature list (see part_studio_history)."""
	return part_studio_history(caller, ref, tab)["features"]


def part_studio_history(caller, ref, tab):
	"""A Part Studio's feature list and its sketches' curves: two calls made
	at the same time, only when a reviewer opens the timeline, kept per
	version like everything else. One with construction planes takes a third,
	for where they lie, and a sketch with splines or ellipses takes one for
	their points. Sketches and planes are a nicety, so a failed read leaves
	them out (saying so for sketches) rather than failing the feature list."""
	key = f"onshape:history:4:{ref['did']}:{tab['id']}:{tab['microversion'] or ref['wvmid']}"
	cached = _remembered(key)
	if cached is not None:
		return cached
	base = f"{_wvm_path(ref['did'], ref['wvm'], ref['wvmid'])}/e/{tab['id']}"
	features_answer, sketches_answer = caller.many([
		(f"/partstudios{base}/features", {"rollbackBarIndex": "-1", "noSketchGeometry": "true"}),
		(f"/partstudios{base}/sketches", {"output3D": "true", "curvePoints": "true", "includeGeometry": "true"}),
	])
	if isinstance(features_answer, OnshapeError):
		_remember_failure(key, features_answer)
		raise features_answer
	sketches_failed = isinstance(sketches_answer, OnshapeError)
	planes = _plane_ids(features_answer)
	asked = []
	if planes:
		script = _PLANES_SCRIPT % ", ".join(f'"{fid}"' for fid, _ in planes)
		asked.append((f"/partstudios{base}/featurescript", {"rollbackBarIndex": "-1"}, {"script": script, "queries": {}}))
	loose = [] if sketches_failed else _loose_sketches(sketches_answer)
	asked += [(f"/partstudios{base}/sketches/{quote(fid, safe='')}/tessellatedentities", {}) for fid in loose]
	answers = caller.many(asked)
	planes_answer = answers.pop(0) if planes else None
	planes_failed = isinstance(planes_answer, OnshapeError)
	sketches, unread = ([], []) if sketches_failed else _sketches(sketches_answer, dict(zip(loose, answers)))
	if unread:
		logger.warning("Onshape sketch curves that couldn't be read: %s", ", ".join(sorted(set(unread))))
	history = {
		"features": _features(features_answer),
		"sketches": sketches,
		# None of its curves could be read: said, not passed off as a Part
		# Studio with no sketches.
		"sketchesFailed": sketches_failed or bool(unread and not sketches),
		"planes": _planes(planes, planes_answer),
	}
	# Without its sketches or planes (a refusal or a slow answer), kept only
	# briefly, so the next look tries them again.
	retry = sketches_failed or planes_failed or any(isinstance(a, OnshapeError) and a.kind in ("slow", "limited") for a in answers)
	cache.set(key, history, FAILURE_TTL if retry else FROZEN_TTL)
	return history


# Sketch curves, drawn as line pieces: a full circle in this many.
SKETCH_SEGMENTS = 48
# At most this many coordinates of sketch lines per Part Studio, so a sketch
# of thousands of curves (engraved text, imported drawings) can't swell the
# answer; the sketches after the limit are left out.
_SKETCH_LIMIT = 300_000


# Sketches with curves that take a call of their own (see _loose_sketches), at
# most this many per Part Studio.
_LOOSE_LIMIT = 10
# Sketch entities that aren't curves.
_NOT_CURVES = {"point", "text", "curvedtext", "image", "imageentity"}


def _sketch_point(value):
	"""[x, y, z] as the sketches call gives it, or None: {"x", "y", "z"}, or a
	list before version 7 of the API."""
	if isinstance(value, dict):
		value = [value.get(axis) for axis in "xyz"]
	if isinstance(value, (list, tuple)) and len(value) == 3 and all(isinstance(v, (int, float)) for v in value):
		return [float(v) for v in value]
	return None


def _sketch_kind(entity):
	"""What a sketch entity is, as "linesegment" for an skLineSegment."""
	kind = str(entity.get("sketchEntityType") or entity.get("entityType") or "").replace("_", "").lower()
	return kind.removeprefix("sk")


def _sketch_curves(sketch):
	"""A sketch's entities that are drawn: its curves, without construction."""
	return [entity for entity in sketch.get("entities") or sketch.get("geomEntities") or []
		if isinstance(entity, dict) and not entity.get("isConstruction") and _sketch_kind(entity) not in _NOT_CURVES]


def _loose_sketches(answer):
	"""The ids of the sketches with curves that the sketches call doesn't give
	in full: it has no radii for an ellipse and no shape for most splines, so
	their points are asked for."""
	found = []
	for sketch in (answer or {}).get("sketches") or []:
		if isinstance(sketch, dict) and sketch.get("featureId") \
				and any(_sketch_kind(entity) not in ("linesegment", "circle", "arc") for entity in _sketch_curves(sketch)):
			found.append(str(sketch["featureId"]))
	return found[:_LOOSE_LIMIT]


def _sampled(answer):
	"""{entity id: points} from a sketch's tessellatedentities call, in metres
	in the Part Studio's frame."""
	found = {}
	for entity in (answer.get("sketchEntities") if isinstance(answer, dict) else None) or []:
		if not isinstance(entity, dict):
			continue
		points = [_sketch_point(p) for p in entity.get("tessellationPoints") or []]
		if len(points) >= 2 and all(points):
			found[entity.get("entityId") or entity.get("sketchEntityId")] = points
	return found


def _round_points(entity, axes):
	"""Points round a circle or an arc, or []. `axes` are the sketch's x and y
	directions, for a circle, which says only its centre and radius."""
	shape = entity.get("geometry") or {}
	centre, radius = _sketch_point(shape.get("center3d") or entity.get("center")), shape.get("radius") or entity.get("radius")
	if not centre or not isinstance(radius, (int, float)) or radius <= 0:
		return []
	start = _sketch_point(entity.get("startPosition3d") or entity.get("startPoint"))
	tangent = _sketch_point(entity.get("startTangent3d") or entity.get("startVector"))
	if start and tangent:
		size = math.sqrt(sum(v * v for v in tangent)) or 1.0
		out, along = [s - c for s, c in zip(start, centre)], [v / size * radius for v in tangent]
	elif axes and _sketch_kind(entity) == "circle":
		out, along = ([v * radius for v in axis] for axis in axes)
	else:
		return []
	sweep = 2 * math.pi
	if _sketch_kind(entity) == "arc":
		# From its length where Onshape gives it, else from where its end lies
		# against the start and the direction it sets off in.
		end = _sketch_point(entity.get("endPosition3d") or entity.get("endPoint"))
		length = entity.get("length") or entity.get("curveLength")
		if isinstance(length, (int, float)) and length > 0:
			sweep = float(length) / radius
			# Which way round is told by its middle, wherever the tangent points.
			middle = _sketch_point(entity.get("midPosition3d") or entity.get("midPoint"))
			if middle and sum((m - c) * a for m, c, a in zip(middle, centre, along)) * math.sin(sweep / 2) < 0:
				along = [-v for v in along]
		elif end:
			to_end = [e - c for e, c in zip(end, centre)]
			sweep = math.atan2(sum(a * b for a, b in zip(to_end, along)), sum(a * b for a, b in zip(to_end, out)))
			sweep = sweep if sweep > 1e-9 else sweep + 2 * math.pi
		else:
			return []
	pieces = max(2, math.ceil(SKETCH_SEGMENTS * sweep / (2 * math.pi)))
	return [[centre[i] + math.cos(a) * out[i] + math.sin(a) * along[i] for i in range(3)]
		for a in (sweep * k / pieces for k in range(pieces + 1))]


def _curve_points(entity, axes=None, sampled=None):
	"""Points along one sketch curve, in metres in the Part Studio's frame
	(the sketches call gives them that way with output3D). Each field has the
	name it got in version 7 of the API, then the one it had before."""
	kind = _sketch_kind(entity)
	start = _sketch_point(entity.get("startPosition3d") or entity.get("startPoint"))
	end = _sketch_point(entity.get("endPosition3d") or entity.get("endPoint"))
	if kind == "linesegment":
		return [start, end] if start and end else []
	if kind in ("circle", "arc"):
		points = _round_points(entity, axes)
		if points:
			return points
	points = (sampled or {}).get(entity.get("sketchEntityId"))
	if points:
		return points
	# Without them, the start, quarter, middle and end that Onshape gives for
	# any curve with ends.
	quarter = _sketch_point(entity.get("quarterPosition3d") or entity.get("quarterPoint"))
	middle = _sketch_point(entity.get("midPosition3d") or entity.get("midPoint"))
	return [p for p in (start, quarter, middle, end) if p]


def _sketches(answer, sampled=None):
	"""Each sketch as its name, its curves as line pieces in centimetres
	(x1, y1, z1, x2, y2, z2, ...) and where each curve's pieces start, as
	the viewer draws a sketch; and the kinds of the curves that couldn't be
	read. Construction curves are left out. `sampled` has the
	tessellatedentities answers there are, by sketch id."""
	out = []
	unread = []
	total = 0
	for sketch in (answer or {}).get("sketches") or []:
		if not isinstance(sketch, dict):
			continue
		# By rows: the sketch's x, y and normal are its first three columns.
		matrix = sketch.get("sketchMatrix")
		axes = None
		if isinstance(matrix, list) and len(matrix) == 16 and all(isinstance(v, (int, float)) for v in matrix):
			axes = (matrix[0:12:4], matrix[1:12:4])
		points_of = _sampled((sampled or {}).get(sketch.get("featureId")))
		lines = []
		starts = []
		for entity in _sketch_curves(sketch):
			points = _curve_points(entity, axes, points_of)
			if len(points) < 2:
				unread.append(_sketch_kind(entity) or "unnamed")
				continue
			starts.append(len(lines) // 6)
			for a, b in zip(points, points[1:]):
				lines.extend(round(v * 100, 4) for v in (*a, *b))
		if not lines:
			continue
		total += len(lines)
		if total > _SKETCH_LIMIT:
			break
		out.append({"name": str(sketch.get("name") or sketch.get("sketch") or ""), "lines": lines, "starts": starts})
	return out, unread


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
	relations = []
	transforms = {tuple(o.get("path") or []): o.get("transform") for o in root.get("occurrences") or []}
	name_of = lambda step: str((instances.get(step) or {}).get("name") or "")[:120]
	for feature in root.get("features") or []:
		data = feature.get("featureData") or {}
		kind = str(feature.get("featureType") or "").lower()
		if kind == "materelation":
			relation = _relation(feature)
			mates.append({
				"name": str(data.get("name") or "Relation")[:120],
				"type": "mate",
				"suppressed": bool(feature.get("suppressed")),
				"failed": False,
				"parameters": [],
				"settings": [["Relation", _word(data.get("relationType"))]] + [[label, value] for label, value in (
					("Ratio", _number(data.get("relationRatio"))),
					("Distance", _length(data.get("relationLength"))),
					("Direction", "Reversed" if data.get("reverseDirection") else ""),
				) if value],
			})
			if relation and not feature.get("suppressed"):
				relations.append(relation)
			continue
		if kind != "mate":
			continue
		joint = _joint(data, transforms, name_of)
		mates.append({
			"name": str(data.get("name") or "Mate")[:120],
			"type": "mate",
			"suppressed": bool(feature.get("suppressed")),
			# Onshape leaves out the side of a mate whose part it can't
			# find; such a mate shows an error there and holds nothing.
			"failed": not feature.get("suppressed") and joint is None and len(data.get("matedEntities") or []) < 2,
			"parameters": [],
			"settings": [["Mate type", _word(data.get("mateType"))]] if data.get("mateType") else [],
		})
		if joint and not feature.get("suppressed"):
			joint["id"] = str(feature.get("id") or "")[:40]
			joints.append(joint)
	# The top-level instances Onshape holds still ("fixed").
	fixed = sorted({name_of(o["path"][0]) for o in root.get("occurrences") or [] if o.get("fixed") and o.get("path")})
	return {"sources": sources, "occurrences": occurrences, "features": mates, "joints": joints,
		"relations": relations, "fixed": fixed}


# Onshape's mate relations as the viewer's: a gear turns one hinge with
# another, a linear relation slides one slider with another, a rack and
# pinion slides with a turn, and a screw slides by its lead each turn.
_RELATIONS = {"GEAR": "gear", "LINEAR": "linear", "RACK_AND_PINION": "rack", "SCREW": "screw"}


def _relation(feature):
	data = feature.get("featureData") or {}
	kind = _RELATIONS.get(str(data.get("relationType") or "").upper())
	ids = [str((mate or {}).get("featureId") or "")[:40] for mate in data.get("mates") or []]
	if not kind or len(ids) != 2 or not all(ids):
		return None
	# Only relations between mates in this assembly itself.
	if any((mate or {}).get("occurrence") for mate in data.get("mates") or []):
		return None
	sign = -1.0 if data.get("reverseDirection") else 1.0
	try:
		ratio = float(data.get("relationRatio")) if data.get("relationRatio") is not None else None
		length = float(data.get("relationLength")) if data.get("relationLength") is not None else None
	except (TypeError, ValueError):
		return None
	out = {"name": str(data.get("name") or "Relation")[:120], "kind": kind, "first": ids[0], "second": ids[1]}
	if ratio is not None and math.isfinite(ratio):
		out["ratio"] = sign * ratio
	if length is not None and math.isfinite(length):
		# Metres, as Onshape gives them; the viewer works in centimetres.
		out["length"] = sign * length
	if "ratio" not in out and "length" not in out:
		return None
	return out


def _number(value):
	try:
		number = float(value)
	except (TypeError, ValueError):
		return ""
	return f"{number:g}" if math.isfinite(number) else ""


def _length(value):
	number = _number(value)
	return f"{float(number) * 1000:g} mm" if number else ""


# Onshape's mate types as the viewer's joint types; any other mate (parallel,
# tangent, ...) is listed but not followed.
_JOINTS = {
	"FASTENED": "fastened", "REVOLUTE": "revolute", "SLIDER": "slider", "CYLINDRICAL": "cylindrical",
	"PIN_SLOT": "pinSlot", "PLANAR": "planar", "BALL": "ball",
}


def _joint(data, transforms, name_of):
	"""A mate as a joint between the top-level instances it joins, with its
	frame in the assembly's coordinates (metres): a mated entity's mate
	connector, placed by that occurrence's transform. A side with no
	occurrence is the assembly's own origin, which never moves; its name is
	None."""
	entities = data.get("matedEntities") or []
	if len(entities) != 2:
		return None
	sides = [entity.get("matedOccurrence") or [] for entity in entities]
	if not any(sides):
		return None
	# The frame comes from a side on a part; on the origin's side the
	# connector is already in the assembly's coordinates.
	which = 0 if sides[0] else 1
	cs = entities[which].get("matedCS") or {}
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
	m = transforms.get(tuple(sides[which]))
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
		"a": name_of(sides[0][0]) if sides[0] else None,
		"b": name_of(sides[1][0]) if sides[1] else None,
		"origin": point(origin),
		"x": turn(x_axis),
		"z": turn(z_axis),
	}


# A mate's limits, by the parameter each end is in: how far its second
# connector may turn about (radians) and slide along (metres) the shared z
# axis, counted from where the connectors meet. Revolute mates have the turn,
# sliders the slide, cylindrical mates both.
_LIMITS = {"turn": ("limitAxialZMin", "limitAxialZMax"), "slide": ("limitZMin", "limitZMax")}
_LIMITED = {"revolute": ("turn",), "slider": ("slide",), "cylindrical": ("turn", "slide")}
_UNITS = {"deg": math.pi / 180, "degree": math.pi / 180, "rad": 1.0, "radian": 1.0, "m": 1.0, "meter": 1.0,
	"cm": 0.01, "centimeter": 0.01, "mm": 0.001, "millimeter": 0.001, "in": 0.0254, "inch": 0.0254,
	"ft": 0.3048, "foot": 0.3048, "yd": 0.9144, "yard": 0.9144}


def _quantity(expression):
	"""A plain quantity such as "45 deg", "-0.25 in" or "0.0*deg", in radians
	or metres; None for anything else (a variable, a sum)."""
	match = re.fullmatch(r"\s*([-+]?(?:\d+\.?\d*|\.\d+)(?:e[-+]?\d+)?)\s*\*?\s*([a-z]+)\s*", str(expression or "").lower())
	if not match or match.group(2) not in _UNITS:
		return None
	value = float(match.group(1)) * _UNITS[match.group(2)]
	return value if math.isfinite(value) else None


def _mate_limits(features):
	"""Each mate's limits from the assembly's feature list, by feature id:
	{"turn": [min, max], "slide": [min, max]}, an end None where it has none.
	A limit set by a configuration or a variable is left out."""
	out = {}
	for feature in (features or {}).get("features") or [] if isinstance(features, dict) else []:
		feature = feature.get("message", feature) if isinstance(feature, dict) else {}
		if str(feature.get("featureType") or "") != "mate":
			continue
		parameters = {}
		for parameter in feature.get("parameters") or []:
			parameter = parameter.get("message", parameter) if isinstance(parameter, dict) else {}
			if parameter.get("parameterId"):
				parameters[parameter["parameterId"]] = parameter
		enabled = parameters.get("limitsEnabled") or {}
		if enabled.get("value") is not True:
			continue

		def end(pid):
			parameter = parameters.get(pid) or {}
			# Onshape names an end that isn't set ("No minimum") in nullValue.
			if parameter.get("isNull") or parameter.get("nullValue"):
				return None
			return _quantity(parameter.get("expression"))

		limits = {}
		for kind, (low, high) in _LIMITS.items():
			pair = [end(low), end(high)]
			if pair != [None, None]:
				limits[kind] = pair
		if limits and feature.get("featureId"):
			out[str(feature["featureId"])[:40]] = limits
	return out


def _add_limits(joints, limits, values):
	"""Puts each joint's limits on it as the viewer counts them: from where
	the parts are drawn, for its second side against its first. Onshape's
	mate values say where the first connector is against the second, the
	other way round, so each end is the drawn value less the limit."""
	drawn = {}
	for value in (values or {}).get("mateValues") or [] if isinstance(values, dict) else []:
		if isinstance(value, dict) and value.get("featureId"):
			drawn[str(value["featureId"])[:40]] = value
	for joint in joints:
		found = limits.get(joint.get("id"))
		now = drawn.get(joint.get("id"))
		if not found or not now:
			continue
		out = {}
		for kind in _LIMITED.get(joint.get("type"), ()):
			pair = found.get(kind)
			current = now.get("rotationZ" if kind == "turn" else "translationZ")
			if not pair or not isinstance(current, (int, float)) or not math.isfinite(current):
				continue
			low, high = pair
			if low is not None and high is not None and low > high:
				low, high = high, low
			out[kind] = [None if high is None else current - high, None if low is None else current - low]
		if out:
			joint["limits"] = {"turn": out.get("turn"), "slide": out.get("slide")}


def assembly(caller, ref, tab, tabs):
	"""An Assembly tab: every part occurrence, placed, with the parts' meshes
	from the Part Studios they come from. One call for the definition, kept
	per version; then two for each Part Studio it uses that nobody has read
	at that version yet, all at once. A Part Studio in this document is the
	same entry its own tab uses, so opening both costs its calls once."""
	key = f"onshape:asm4:{ref['did']}:{tab['id']}:{tab['microversion'] or ref['wvmid']}"
	structure = _remembered(key)
	if structure is None:
		base = f"{_wvm_path(ref['did'], ref['wvm'], ref['wvmid'])}/e/{tab['id']}"
		# The definition, and the feature list for the mates' limits, which
		# the definition leaves out.
		definition, features = caller.many([
			(f"/assemblies{base}", {"includeMateFeatures": "true", "excludeSuppressed": "true"}),
			(f"/assemblies{base}/features", {}),
		])
		try:
			if isinstance(definition, OnshapeError):
				raise definition
			if not isinstance(definition, dict):
				raise OnshapeError("failed", "Onshape's assembly definition wasn't an object")
		except OnshapeError as exc:
			_remember_failure(key, exc)
			raise
		structure = _assembly_structure(definition, ref)
		limits = {} if isinstance(features, OnshapeError) else _mate_limits(features)
		# Where each limited mate is as drawn, to count its limits from.
		# Onshape gives mate values for a workspace or a version only.
		if any(j.get("id") in limits for j in structure["joints"]) and ref["wvm"] in ("w", "v"):
			values = caller.many([(f"/assemblies{base}/matevalues", {})])[0]
			if not isinstance(values, OnshapeError):
				_add_limits(structure["joints"], limits, values)
		# Not kept when the feature list was only late or refused for now, so
		# the next read tries again for the limits.
		if not (isinstance(features, OnshapeError) and features.kind in ("connect", "reconnect", "limited", "slow")):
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
		# Part Studios Onshape was too slow with this time; opening the tab
		# again reads just those.
		"pending": len(meshes["slow"]),
		"joints": structure.get("joints", []), "relations": structure.get("relations", []),
		"fixed": structure.get("fixed", [])}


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
