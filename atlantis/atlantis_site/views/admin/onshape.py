"""The Onshape preview on the review pages: the pool of Onshape accounts it
calls as, and the JSON the viewer runs on.

Any signed-in user can add their Onshape account to the pool, from the pool
page, by pasting in an API key pair that may read documents; the pair is
checked with Onshape and kept encrypted. Organisers see every pooled account
on their own page, with the site's count of its calls and the access key's
last four characters, and can change or remove any of them.

The JSON views read only the project's own Onshape link: the page names the
project and, for a tab, the tab's id, which must be one of that document's
tabs. So a reviewer can't use these views to have the site read any other
document. The calls are made as the pooled accounts in turn (see
onshape.with_pool), and Onshape checks each against the document's sharing.
"""

import logging

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Count, Q, Sum
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.templatetags.static import static
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.gzip import gzip_page
from django.views.decorators.http import require_GET, require_POST

from ... import onshape
from ...models import OnshapeAccount, Project
from ..helpers import check_perms, rate_limit, record_audit, staff_member_required
from .review import T1_VIEW_PERMS

logger = logging.getLogger(__name__)

# What the card says for each way a read can fail. Shown as is, so none of
# them carries anything Onshape sent back.
MESSAGES = {
	"connect": "The Onshape pool has no calls left. Add an account to keep previews going.",
	"reconnect": "The Onshape pool has no calls left. Add an account to keep previews going.",
	"forbidden": "This document isn't shared with the pooled Onshape accounts.",
	"missing": "Onshape couldn't find this document or tab. The link may be out of date.",
	"limited": "The Onshape pool has no calls left. Add an account to keep previews going.",
	"failed": "Couldn't read this document from Onshape. Try again in a moment.",
	"slow": "Onshape is still preparing this tab. Open it again in a moment.",
}
STATUS = {"connect": 401, "reconnect": 401, "forbidden": 403, "missing": 404, "limited": 429, "failed": 502, "slow": 503}


def _safe_next(request, raw):
	if raw and url_has_allowed_host_and_scheme(raw, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
		return raw
	return ""


def _error(exc, **extra):
	kind = exc.kind if exc.kind in MESSAGES else "failed"
	if kind in ("connect", "reconnect", "limited"):
		extra.setdefault("poolUrl", reverse("onshape_pool"))
	return JsonResponse({"ok": False, "error": kind, "message": MESSAGES[kind], **extra}, status=STATUS[kind])


@require_POST
@login_required
@rate_limit("onshape_connect", 2)
def onshape_connect(request):
	"""Add someone's Onshape account to the pool from an API key pair they
	pasted in. The pair is checked with Onshape first (one call, counted on
	the account), so a mistyped or under-permitted key is turned away here
	rather than failing a reviewer's preview later. Neither key is logged
	or shown again."""
	destination = reverse("onshape_pool")
	keys = onshape.clean_keys(request.POST.get("access_key", ""), request.POST.get("secret_key", ""))
	if not keys:
		messages.error(request, "Those don't look like Onshape API keys. Paste the access key and the secret key Onshape showed you.")
		return redirect(destination)
	try:
		onshape.check_keys(*keys)
	except onshape.OnshapeError as exc:
		if exc.kind == "reconnect":
			messages.error(request, "Onshape didn't accept those keys. Check you pasted both in full.")
		elif exc.kind == "forbidden":
			messages.error(request, "Those keys can't read documents. Make a key with \"Application can read your documents\" ticked.")
		else:
			logger.info("Onshape key check failed for user %s: %s", request.user.pk, exc.kind)
			messages.error(request, "Couldn't reach Onshape to check those keys. Try again in a moment.")
		return redirect(destination)
	account, _ = OnshapeAccount.objects.get_or_create(user=request.user)
	account.save_keys(*keys)
	# New keys put the account back in the pool; the check was one call.
	account.limited_at = None
	account.used += 1
	account.save()
	messages.success(request, "Added your Onshape account to the pool. Thank you!")
	return redirect(destination)


@require_POST
@login_required
@rate_limit("onshape_disconnect", 2)
def onshape_disconnect(request):
	OnshapeAccount.objects.filter(user=request.user).delete()
	messages.success(request, "Removed your Onshape account from the pool.")
	return redirect(_safe_next(request, request.POST.get("next", "")) or reverse("onshape_pool"))


def _pool_totals():
	return OnshapeAccount.objects.aggregate(
		accounts=Count("pk"),
		allowance=Sum("allowance"),
		used=Sum("used"),
		active=Count("pk", filter=Q(pk__in=OnshapeAccount.objects.available().values("pk"))),
	)


@require_GET
def onshape_pool(request):
	"""Where anyone signed in adds their Onshape account to the pool and
	sees what of theirs has been used. Open to everyone, so a shared link
	shows its preview card; someone signed out is asked to sign in first."""
	signed_in = request.user.is_authenticated
	account = OnshapeAccount.objects.filter(user=request.user).first() if signed_in else None
	others = OnshapeAccount.objects.exclude(user=request.user) if signed_in else OnshapeAccount.objects.all()
	return render(request, "atlantis_site/onshape_pool.html", {
		"account": account,
		"guide_image": static("atlantis_site/assets/img/onshape/create-api-key.png"),
		"others": others.count(),
		"totals": _pool_totals(),
		"page_url": request.build_absolute_uri(reverse("onshape_pool")),
		"share_image": request.build_absolute_uri(static("atlantis_site/assets/img/og/onshape-pool.jpg")),
	})


@require_GET
@staff_member_required
@check_perms(["atlantis_site.organizer"])
def onshape_pool_admin(request):
	"""Every account in the pool, with the site's count of its calls."""
	accounts = OnshapeAccount.objects.select_related("user__hackclub_profile").order_by("-connected_at")
	return render(request, "root/onshape_pool.html", {
		"accounts": accounts,
		"totals": _pool_totals(),
	})


def _count(raw, fallback):
	try:
		value = int(str(raw).strip().replace(",", ""))
	except ValueError:
		return fallback
	return max(0, min(value, 2_000_000_000))


@require_POST
@staff_member_required
@check_perms(["atlantis_site.organizer"])
def onshape_pool_edit(request, account_id):
	account = get_object_or_404(OnshapeAccount, pk=account_id)
	account.allowance = _count(request.POST.get("allowance", ""), account.allowance)
	account.used = _count(request.POST.get("used", ""), account.used)
	account.paused = request.POST.get("paused") == "on"
	account.limited_at = None
	account.save(update_fields=["allowance", "used", "paused", "limited_at", "updated_at"])
	record_audit(request, "onshape_pool_edit", target=f"OnshapeAccount {account.pk}")
	messages.success(request, f"Saved {account.name or 'the Onshape account'}.")
	return redirect("onshape_pool_admin")


@require_POST
@staff_member_required
@check_perms(["atlantis_site.organizer"])
def onshape_pool_delete(request, account_id):
	account = get_object_or_404(OnshapeAccount, pk=account_id)
	name = account.name or "the Onshape account"
	record_audit(request, "onshape_pool_delete", target=f"OnshapeAccount {account.pk}")
	account.delete()
	messages.success(request, f"Removed {name} from the pool.")
	return redirect("onshape_pool_admin")


def _project_document(project_id):
	project = get_object_or_404(Project, pk=project_id)
	return project.onshape_document


@require_GET
@staff_member_required
@check_perms(T1_VIEW_PERMS)
def onshape_document(request, project_id):
	"""The project's Onshape document: its tabs and links to read each."""
	ref = _project_document(project_id)
	if not ref:
		return JsonResponse({"ok": False, "error": "missing", "message": "This project has no Onshape link."}, status=404)
	try:
		document, caller = onshape.with_pool(lambda caller: onshape.document_tabs(caller, ref))
	except onshape.OnshapeError as exc:
		return _error(exc, link=onshape.document_url(ref))
	tabs = [tab for tab in document["tabs"] if tab["type"] in (onshape.PART_STUDIO, onshape.ASSEMBLY)]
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
		"poolUrl": reverse("onshape_pool"),
		"calls": caller.calls,
	})


def _tab_request(request, project_id, element_id, read):
	ref = _project_document(project_id)
	if not ref:
		return JsonResponse({"ok": False, "error": "missing", "message": MESSAGES["missing"]}, status=404)
	# with_pool runs `run` again as the next account when one can't read the
	# tab, and the tab list it already has is the same for every account.
	document = None

	def run(caller):
		nonlocal document
		if document is None:
			document = onshape.document_tabs(caller, ref)
		tab = next((t for t in document["tabs"] if t["id"] == element_id), None)
		if not tab:
			raise onshape.OnshapeError("missing", "No such tab in the document")
		return tab, read(caller, ref, tab, document["tabs"])

	try:
		(tab, data), caller = onshape.with_pool(run)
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
