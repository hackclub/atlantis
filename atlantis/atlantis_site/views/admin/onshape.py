"""The Onshape preview on the review pages: connecting a reviewer's Onshape
account, and the JSON the viewer runs on.

Connecting is OAuth2's authorization-code flow against oauth.onshape.com. The
`state` kept in the session is what proves a code came back to the browser
that asked for it; the reviewer who started is sent back to the page they
started from, checked against this host.

The two JSON views read only the project's own Onshape link: the page names
the project and, for a tab, the tab's id, which must be one of that
document's tabs. So a reviewer can't use these views to have the site read
any other document, and the calls are made with their own Onshape identity
(see onshape.py), which Onshape itself checks against the document's sharing.
"""

import logging
import secrets

from django.contrib import messages
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.gzip import gzip_page
from django.views.decorators.http import require_GET, require_POST

from ... import onshape
from ...models import OnshapeAccount, Project
from ..helpers import check_perms, fit, rate_limit, staff_member_required
from .review import T1_VIEW_PERMS

logger = logging.getLogger(__name__)

SESSION_KEY = "onshape_oauth"

# What the card says for each way a read can fail. Shown as is, so none of
# them carries anything Onshape sent back.
MESSAGES = {
	"connect": "Connect your Onshape account to preview this document.",
	"reconnect": "Onshape turned down your connection. Connect your Onshape account again.",
	"forbidden": "Your Onshape account can't open this document. It may not be shared with you or with everyone.",
	"missing": "Onshape couldn't find this document or tab. The link may be out of date.",
	"limited": "Onshape says the API allowance for your account is used up for now.",
	"failed": "Couldn't read this document from Onshape. Try again in a moment.",
	"slow": "Onshape is taking a while to prepare this tab. Open it again in a moment and it will pick up where it left off.",
}
STATUS = {"connect": 401, "reconnect": 401, "forbidden": 403, "missing": 404, "limited": 429, "failed": 502, "slow": 503}


def _safe_next(request, raw):
	if raw and url_has_allowed_host_and_scheme(raw, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
		return raw
	return ""


def _error(exc, **extra):
	kind = exc.kind if exc.kind in MESSAGES else "failed"
	return JsonResponse({"ok": False, "error": kind, "message": MESSAGES[kind], **extra}, status=STATUS[kind])


@require_POST
@staff_member_required
@check_perms(T1_VIEW_PERMS)
@rate_limit("onshape_connect", 2)
def onshape_connect(request):
	"""Send the reviewer to Onshape to let the preview read as them."""
	destination = _safe_next(request, request.POST.get("next", "")) or reverse("review_dash")
	if not onshape.oauth_configured():
		messages.error(request, "Connecting Onshape isn't set up on this site yet.")
		return redirect(destination)
	state = onshape.new_state()
	request.session[SESSION_KEY] = {"state": state, "next": destination}
	return redirect(onshape.authorize_url(state))


@require_GET
@staff_member_required
@check_perms(T1_VIEW_PERMS)
def onshape_callback(request):
	"""Finish a connection Onshape has sent back here. Always ends in a
	redirect, so a reload can't replay a spent code."""
	pending = request.session.pop(SESSION_KEY, None) or {}
	destination = pending.get("next") or reverse("review_dash")

	if request.GET.get("error"):
		messages.error(request, "Onshape didn't connect. You can try again from the Onshape preview.")
		return redirect(destination)
	state = request.GET.get("state", "")
	code = request.GET.get("code", "")
	if not code or not pending.get("state") or not secrets.compare_digest(state, pending["state"]):
		messages.error(request, "That Onshape sign-in didn't match the one this browser started. Try again.")
		return redirect(destination)

	try:
		token = onshape.exchange_code(code)
	except onshape.OnshapeError as exc:
		logger.warning("Onshape token exchange failed for user %s: %s", request.user.pk, exc)
		messages.error(request, "Couldn't finish connecting to Onshape. Try again in a moment.")
		return redirect(destination)

	account, _ = OnshapeAccount.objects.get_or_create(user=request.user)
	account.save_token(token)
	account.save()
	# Who the token is for, read with it: proof it works, and a name for the
	# card. A failure here leaves the token in place, since it may only be
	# this one call that failed.
	try:
		who = onshape.Caller(account).get("/users/sessioninfo") or {}
		account.onshape_user_id = fit(str(who.get("id") or ""), OnshapeAccount, "onshape_user_id")
		account.name = fit(str(who.get("name") or ""), OnshapeAccount, "name")
		account.save(update_fields=["onshape_user_id", "name", "updated_at"])
	except onshape.OnshapeError as exc:
		logger.info("Onshape session lookup failed for user %s: %s", request.user.pk, exc)
	messages.success(request, f"Connected your Onshape account{f' ({account.name})' if account.name else ''}.")
	return redirect(destination)


@require_POST
@staff_member_required
@check_perms(T1_VIEW_PERMS)
@rate_limit("onshape_disconnect", 2)
def onshape_disconnect(request):
	OnshapeAccount.objects.filter(user=request.user).delete()
	messages.success(request, "Disconnected your Onshape account.")
	return redirect(_safe_next(request, request.POST.get("next", "")) or reverse("review_dash"))


def _project_document(project_id):
	project = get_object_or_404(Project, pk=project_id)
	return project.onshape_document


@require_GET
@staff_member_required
@check_perms(T1_VIEW_PERMS)
def onshape_document(request, project_id):
	"""The project's Onshape document: its tabs, and who the preview reads
	it as."""
	ref = _project_document(project_id)
	if not ref:
		return JsonResponse({"ok": False, "error": "missing", "message": "This project has no Onshape link."}, status=404)
	if not onshape.is_configured():
		return JsonResponse({"ok": False, "error": "unconfigured", "message": "Onshape previews aren't set up on this site yet.",
			"link": onshape.document_url(ref)}, status=503)
	try:
		caller = onshape.Caller.for_user(request.user)
		document = onshape.document_tabs(caller, ref)
	except onshape.OnshapeError as exc:
		return _error(exc, canConnect=onshape.oauth_configured(), link=onshape.document_url(ref))
	tabs = [tab for tab in document["tabs"] if tab["type"] in (onshape.PART_STUDIO, onshape.ASSEMBLY)]
	account = caller.account
	return JsonResponse({
		"ok": True,
		"link": onshape.document_url(ref),
		"start": ref["eid"] if any(tab["id"] == ref["eid"] for tab in tabs) else (tabs[0]["id"] if tabs else ""),
		"tabs": [
			{**tab, "url": reverse("onshape_tab", args=[project_id, tab["id"]]), "link": onshape.document_url(ref, tab["id"]),
				**({"featuresUrl": reverse("onshape_features", args=[project_id, tab["id"]]),
					"rollbackUrl": reverse("onshape_rollback", args=[project_id, tab["id"], 0])} if tab["type"] == onshape.PART_STUDIO else {})}
			for tab in tabs
		],
		"otherTabs": len(document["tabs"]) - len(tabs),
		"as": account.name if account else "the site's Onshape key",
		"calls": caller.calls,
	})


def _tab_request(request, project_id, element_id, read):
	ref = _project_document(project_id)
	if not ref or not onshape.is_configured():
		return JsonResponse({"ok": False, "error": "missing", "message": MESSAGES["missing"]}, status=404)
	try:
		caller = onshape.Caller.for_user(request.user)
		document = onshape.document_tabs(caller, ref)
		tab = next((t for t in document["tabs"] if t["id"] == element_id), None)
		if not tab:
			return JsonResponse({"ok": False, "error": "missing", "message": MESSAGES["missing"]}, status=404)
		data = read(caller, ref, tab, document["tabs"])
	except onshape.OnshapeError as exc:
		return _error(exc)
	return JsonResponse({"ok": True, "tab": {"id": tab["id"], "name": tab["name"], "type": tab["type"], "units": tab["units"]},
		**data, "calls": caller.calls})


@require_GET
@staff_member_required
@check_perms(T1_VIEW_PERMS)
@gzip_page
def onshape_tab(request, project_id, element_id):
	"""One Part Studio's or Assembly's meshes (and an assembly's mates)."""
	return _tab_request(request, project_id, element_id, onshape.read_tab)


@require_GET
@staff_member_required
@check_perms(T1_VIEW_PERMS)
@gzip_page
def onshape_features(request, project_id, element_id):
	"""A Part Studio's feature list, asked for when a reviewer opens its
	timeline."""
	def read(caller, ref, tab, tabs):
		if tab["type"] != onshape.PART_STUDIO:
			raise onshape.OnshapeError("missing", "Only a Part Studio has a feature list")
		return onshape.part_studio_history(caller, ref, tab)
	return _tab_request(request, project_id, element_id, read)


@require_GET
@staff_member_required
@check_perms(T1_VIEW_PERMS)
@gzip_page
def onshape_rollback(request, project_id, element_id, index):
	"""A Part Studio's parts with its rollback bar after its first `index`
	features, asked for when a reviewer drags the timeline back."""
	def read(caller, ref, tab, tabs):
		if tab["type"] != onshape.PART_STUDIO:
			raise onshape.OnshapeError("missing", "Only a Part Studio can be rolled back")
		return onshape.part_studio_rollback(caller, ref, tab, index)
	return _tab_request(request, project_id, element_id, read)
