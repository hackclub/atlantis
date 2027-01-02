from django.http import FileResponse, Http404, HttpResponse
from django.shortcuts import render, redirect, get_object_or_404
from django.urls import reverse
from django.views.decorators.http import require_POST
from django.contrib import messages
from django.conf import settings
from django.core.files.storage import default_storage
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from datetime import timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN

import json

from ...models import (
    AirtableSubmission, AuditLog, InternalComment, PrintablesListing, PrintablesUpload, Profile, Project, Ship,
    T1, T2, T3,
    PAYOUT_MULTIPLIER_DEFAULT, PAYOUT_MULTIPLIER_MAX, PAYOUT_MULTIPLIER_MIN,
    PAYOUT_MULTIPLIER_STEP, PEARLS_PER_HOUR, REVIEW_FEEDBACK_MAX_LENGTH, media_url,
)
from ...checklists import T1_CHECKLIST, T3_CHECKLIST, ticked, unticked, unticked_message
from ...returned import APPROVED_AT, overturned_approval, return_reasons
from ...submissions import build_generated_justification, build_override_justification, submit_ship
from ..helpers import check_perms, staff_member_required, run_in_background, send_slack_dm, send_slack_message, slack_permalink, find_slack_message, slack_mention, record_audit, record_audits, get_model_info, printables_model_id, printables_files, printables_files_of_type, UPLOADABLE_FILE_TYPES, PRINTABLES_FILE_LISTS, printables_files_updated, printables_file_tree, printables_license_terms, build_journal_timeline, reviewer_leaderboards, approved_minutes_for_journals, build_review_history, carried_deductions_for_ship, payable_minutes_for_ship, payout_buckets, ship_payout, rate_limit, safe_redirect_back, display_name, is_valid_image_url, random_storage_key, sniff_image_extension, validate_file_size, INT_FIELD_MAX, INT_FIELD_MIN
from ...challenge import brackets_for, draw_brackets, drawn_from_breakdown, release_brackets
from .streak import record_decision
from .queue import (
    QUEUES, annotate_recordings, dash_context, decorate_rows, filter_rows, forget_pending_counts,
    go_to_next, is_own_item, journal_stats, owner_snapshot, parse_skip,
    preflight_checks, refuse_own_item, review_context, ship_snapshot,
    sibling_reviews,
)

INTERNAL_COMMENT_MAX_LENGTH = 1000
T1_FIELD_MAX_LENGTH = 1000
T2_FIELD_MAX_LENGTH = 1000
AIRTABLE_SCREENSHOT_MAX_MB = 5
AIRTABLE_SCREENSHOT_URL_MAX_LENGTH = 2048
# Room for a long T2 justification plus the timelapse audit of a ship with many
# Lookouts, which is what the T3 field starts out holding.
T3_JUSTIFICATION_MAX_LENGTH = 20000

TIMELAPSE_PENDING_MESSAGE = (
    "That ship's timelapses haven't finished internal review yet. It'll appear "
    "in the queue once they have."
)

# The T1 desk and a ship's T1 page, which a reviewer lead can read (it is where
# rollbacks are made from) without being able to decide anything on them.
T1_VIEW_PERMS = [
    "atlantis_site.t1_review",
    "atlantis_site.t2_review",
    "atlantis_site.baller",
    "atlantis_site.organizer",
    "atlantis_site.t3_review",
    "atlantis_site.reviewer_lead",
]

T1_DECIDE_PERMS = [
    "atlantis_site.t1_review",
    "atlantis_site.t2_review",
    "atlantis_site.baller",
    "atlantis_site.organizer",
    "atlantis_site.t3_review",
]

# The T2 desk and a ship's T2 page, read by a reviewer lead the same way they
# read T1's.
T2_DECIDE_PERMS = [
    "atlantis_site.t2_review",
    "atlantis_site.baller",
    "atlantis_site.organizer",
    "atlantis_site.t3_review",
]

T2_VIEW_PERMS = T2_DECIDE_PERMS + ["atlantis_site.reviewer_lead"]

# The T3 desk and a ship's T3 page, read by a reviewer lead the same way again:
# undoing an approval is made from the desk.
T3_DECIDE_PERMS = ["atlantis_site.organizer", "atlantis_site.t3_review"]

T3_VIEW_PERMS = T3_DECIDE_PERMS + ["atlantis_site.reviewer_lead"]

ROLLBACK_PERMS = ["atlantis_site.reviewer_lead", "atlantis_site.organizer"]

# Leaves room in the InternalComment the rollback writes for the line that says
# whose review it was.
ROLLBACK_REASON_MAX_LENGTH = 800
# Undoing a finalization is the same call as making one, so it belongs to the
# same people, and to a reviewer lead, who can roll back every tier.
T3_UNDO_PERMS = T3_DECIDE_PERMS + ["atlantis_site.reviewer_lead"]

COMMENT_PERMS = [
    "atlantis_site.t1_review",
    "atlantis_site.t2_review",
    "atlantis_site.baller",
    "atlantis_site.t3_review",
    "atlantis_site.organizer",
]

# Who may flag a project for a closer look, and take the flag down again. The
# same people who leave internal comments: a flag is a louder one.
FLAG_PERMS = COMMENT_PERMS
FLAG_REASON_MAX_LENGTH = 500

# Locking is T2's call and up, the same list lock_project enforces. A T1
# reviewer only sees the button when they also hold one of these.
LOCK_PERMS = [
    "atlantis_site.organizer",
    "atlantis_site.t2_review",
    "atlantis_site.baller",
    "atlantis_site.t3_review",
]

def has_any_perm(user, perms):
    return any(user.has_perm(perm) for perm in perms)

def parse_payout_multiplier(raw):
    """
    Read the T3 pearl-multiplier slider. Returns (multiplier, error); the
    multiplier is snapped to the slider's step so a hand-crafted POST can't
    store a value the form could never produce.
    """
    raw = (raw or "").strip()
    if not raw:
        return PAYOUT_MULTIPLIER_DEFAULT, None

    try:
        multiplier = Decimal(raw)
    except InvalidOperation:
        return None, f"Expected a number for the pearl multiplier, got {raw}"

    # Decimal happily parses "NaN" and "Infinity", and quantize() raises on
    # the latter — neither may reach the comparison below.
    if not multiplier.is_finite():
        return None, f"Expected a number for the pearl multiplier, got {raw}"

    multiplier = multiplier.quantize(PAYOUT_MULTIPLIER_STEP, rounding=ROUND_HALF_EVEN)
    if not PAYOUT_MULTIPLIER_MIN <= multiplier <= PAYOUT_MULTIPLIER_MAX:
        return None, (
            f"Pearl multiplier must be between {PAYOUT_MULTIPLIER_MIN}x and "
            f"{PAYOUT_MULTIPLIER_MAX}x. (got: {multiplier}x)"
        )
    return multiplier, None

def project_link(project):
    return f"<https://atlantis.hackclub.com/projects/{project.id}|{project.title}>"

def feedback_line(feedback):
    """
    Slack's italics don't survive a line break, so feedback written as more
    than one paragraph came out wrapped in literal underscores. Quote it
    instead: `>>>` blockquotes everything after it, newlines and all, which
    is why this has to be the last thing in the message.
    """
    feedback = (feedback or "").strip()
    if not feedback:
        return "They didn't leave any feedback."
    return f"Here's what they said about it:\n>>> {feedback}"

def post_checkpoint(content, channel, review_model, review_id):
    """
    The background half of a checkpoint ping: post it, then keep a link to
    the post on the review so the review pages can open it. The review row
    was committed before this was queued; a rollback that has since deleted
    it just leaves nothing to update.
    """
    ts = send_slack_message(content, channel)
    permalink = slack_permalink(channel, ts) if ts else ""
    if permalink:
        review_model.objects.filter(pk=review_id).update(checkpoint_permalink=permalink)

def ping_review_checkpoint(review, tier, outcome):
    """
    Every T1/T2 decision is posted in the review checkpoint channel with the
    shipper and the reviewer both pinged, so the two can talk it over. This is
    the only notification a review sends the shipper — nothing about T1 or T2
    is DM'd to them, so a decision they want to argue with always lands
    somewhere they can reply. Only T3, which ends the ship's journey, DMs them.
    """
    if not settings.REVIEW_CHECKPOINT_ID:
        return False

    project = review.ship.project
    run_in_background(
        post_checkpoint,
        f"{slack_mention(project.owner)} your project {project_link(project)} has been "
        f"{tier} reviewed by {slack_mention(review.reviewer)} and {outcome}. {feedback_line(review.feedback)}",
        settings.REVIEW_CHECKPOINT_ID,
        type(review),
        review.pk,
    )
    return True

def ping_changes_requested(review, tier="T1"):
    """
    The checkpoint post for a reviewer asking for changes. Worded apart from
    ping_review_checkpoint's so it doesn't read as a verdict: nothing has been
    decided yet, and the shipper needs to know the ship is waiting on them.
    Whichever tier asked, the resubmission goes back to T1.
    """
    if not settings.REVIEW_CHECKPOINT_ID:
        return False

    project = review.ship.project
    run_in_background(
        post_checkpoint,
        f"{slack_mention(project.owner)} {slack_mention(review.reviewer)} has requested changes to your "
        f"project {project_link(project)} during {tier} review. It hasn't been rejected: make the "
        f"changes, then resubmit it from the project page and it'll go back into the T1 queue. "
        f"{feedback_line(review.feedback)}",
        settings.REVIEW_CHECKPOINT_ID,
        type(review),
        review.pk,
    )
    return True

def ping_returned_approver(review, tier):
    """
    DM whoever approved the ship that this T2 or T3 return just sent back, with
    why. See returned.py for whose approval a return answers to.

    Nobody is DM'd about their own return. Nor is anyone who can't open the
    review pages any more: the reasons are internal, and the page the DM is
    turned off from would be closed to them.
    """
    approval = overturned_approval(review, tier)
    if approval is None or approval.reviewer_id == review.reviewer_id:
        return False
    approver = approval.reviewer
    profile = getattr(approver, "hackclub_profile", None)
    if profile is None or not profile.slack_id or not profile.return_dms or profile.banned:
        return False
    if not has_any_perm(approver, T1_VIEW_PERMS):
        return False

    reasons = "\n\n".join(f"*{label}:* {text}" for label, text in return_reasons(review, tier))
    run_in_background(
        send_slack_dm,
        f"{project_link(review.ship.project)}, which you approved at {APPROVED_AT[tier]}, has been "
        f"returned to {review.decision} by {slack_mention(review.reviewer)} during {tier} review. "
        f"<https://atlantis.hackclub.com/root/review/returned/|See all your returned approvals or "
        f"turn these DMs off>. "
        # Last, because the blockquote runs to the end of the message.
        + (f"Here's why:\n>>> {reasons}" if reasons else "They didn't say why."),
        profile.slack_id,
    )
    return True

# How far either side of a review's time its checkpoint post is looked for.
# The post goes out in the background as soon as the review is saved.
CHECKPOINT_SEARCH_WINDOW = timedelta(minutes=1)

def is_checkpoint_post(text, review, tier):
    """Whether this checkpoint channel message is the one posted for review.

    Matches the project link and the tier as ping_review_checkpoint and
    ping_changes_requested word them, which leaves out the rollback notices
    that name the same project.
    """
    return f"/projects/{review.ship.project_id}|" in text and (
        f"{tier} reviewed by" in text or f"during {tier} review" in text
    )

@staff_member_required
@check_perms(T1_VIEW_PERMS)
def review_checkpoint_post(request, tier, review_id):
    """Open a T1 or T2 review's post in the checkpoint channel.

    Reviews from before checkpoint_permalink existed have no link stored, so
    the post is found in the channel here, when the button is clicked rather
    than while the review page renders, and its link kept for next time.
    """
    model = {"t1": T1, "t2": T2}.get(tier)
    if model is None:
        raise Http404
    review = get_object_or_404(model.objects.select_related("ship"), pk=review_id)
    label = tier.upper()

    permalink = review.checkpoint_permalink
    channel = settings.REVIEW_CHECKPOINT_ID
    if not permalink and channel:
        ts = find_slack_message(
            channel, review.reviewed_at, CHECKPOINT_SEARCH_WINDOW,
            lambda text: is_checkpoint_post(text, review, label),
        )
        permalink = slack_permalink(channel, ts) if ts else ""
        if permalink:
            model.objects.filter(pk=review.pk).update(checkpoint_permalink=permalink)

    if not permalink:
        messages.error(request, f"Couldn't find this {label} review's post in the checkpoint channel.")
        return safe_redirect_back(request)
    return redirect(permalink)

# What a T3 reviewer is told on approving. The Airtable record goes out after
# they've moved on to the next ship, so this can only say where its outcome
# will turn up, not what it was.
AIRTABLE_QUEUED_MESSAGE = "Finalized."


def submit_finalized_ship(ship_id):
    """The background half of a T3 approval: send the ship to Airtable.

    Handed an id rather than the ship and re-read here, because submit_ship
    reads half the database (the payable lapses, the T2 and T3 rows, the
    shipper's HCA token) to build the payload, and an HCA round trip besides.
    Building that on the request would leave the slow half of the wait in
    place. It is safe to read here: the finalization was committed before
    this was queued, so there is nothing half-written to see.

    Whatever happens is recorded on the AirtableSubmission row, which is what
    the T3 page, the metrics page and submit_airtable all read. A job that is
    dropped before it runs (a worker killed outright) leaves that row pending,
    and pending is exactly what submit_airtable picks up.
    """
    submit_ship(Ship.objects.get(pk=ship_id))

def airtable_screenshot_choice(request):
    """(file, extension, url, error) for the T2 and T3 forms' Airtable screenshot.

    At most one of the file and the url comes back; neither means the
    project's own screenshot goes to Airtable. The file isn't stored here, so
    a decision that bounces leaves nothing behind in the bucket.
    """
    image_file = request.FILES.get("airtable_screenshot_file")
    url = request.POST.get("airtable_screenshot_url", "").strip()
    if image_file and url:
        return None, None, "", "Upload a screenshot or paste a link for Airtable, not both."
    if image_file:
        if not validate_file_size(image_file, AIRTABLE_SCREENSHOT_MAX_MB):
            return None, None, "", f"Max file size for the Airtable screenshot is {AIRTABLE_SCREENSHOT_MAX_MB}MB."
        ext = sniff_image_extension(image_file)
        if not ext:
            return None, None, "", "The Airtable screenshot must be a valid PNG, JPEG, GIF, or WEBP file."
        return image_file, ext, "", None
    if url:
        if (
            len(url) > AIRTABLE_SCREENSHOT_URL_MAX_LENGTH
            or not url.startswith(("http://", "https://"))
            or not is_valid_image_url(url)
        ):
            return None, None, "", "The Airtable screenshot link has to be a reachable image URL."
    return None, None, url, None

def latest_review(reviews):
    """The newest of a ship's reviews at one tier, or None.

    Read off `.all()` so a desk that prefetched every row's reviews (see
    ROLLBACK_PREFETCH) checks all of them without a query each; a single
    review being rolled back costs the one query it always did.
    """
    return max(reviews.all(), key=lambda review: (review.reviewed_at, review.id), default=None)


def reviewed_since(reviews, moment):
    return any(review.reviewed_at >= moment for review in reviews.all())


# What the rollback and undo checks read, loaded once for a whole desk page.
ROLLBACK_PREFETCH = (
    "ship__t1_reviews", "ship__t2_reviews", "ship__t3_reviews", "ship__project__ships",
)


def t1_rollback_block(t1):
    """Why this T1 review can't be rolled back, or None when it can.

    A rollback undoes one decision and puts the ship back in the T1 queue as if
    it had never been made. That is only honest while nothing has been built on
    top of the decision: once the ship has moved on, been looked at by a later
    tier, or been reshipped, putting it back would undo other people's work
    too, and that is a different conversation.
    """
    ship = t1.ship
    if t1.approved:
        expected = Ship.ShipStatus.T2_QUEUE
    elif t1.changes_requested:
        expected = Ship.ShipStatus.CHANGES_REQUESTED
    else:
        expected = Ship.ShipStatus.REJECTED
    if ship.status != expected:
        return f"the ship is now {ship.get_status_display().lower()}"

    if latest_review(ship.t1_reviews).id != t1.id:
        return "a later T1 review has replaced it"

    if (
        reviewed_since(ship.t2_reviews, t1.reviewed_at)
        or reviewed_since(ship.t3_reviews, t1.reviewed_at)
    ):
        return "a later tier has reviewed the ship since"

    if t1.verdict == "rejected" and any(other.id > ship.id for other in ship.project.ships.all()):
        return "the project has been reshipped since"

    return None

def printables_listing(ship):
    """What the review pages show of the ship's Printables model, or None.

    None when nothing is published or Printables can't be reached; the page
    says which, since a missing listing is itself something to review.

    Asked afresh on every open, so the owner's uploaded copies
    (printables_uploads) are rechecked against the files as they are on
    Printables now.
    """
    model_id = printables_model_id(ship.project.printablesUrl)
    if not model_id:
        return None
    try:
        model = get_model_info(model_id, fresh=True)
    except Exception:
        return None
    license = model.get("license") or {}
    return {
        "makes": model.get("makesCount") or 0,
        "updated": parse_datetime(model["modified"]) if model.get("modified") else None,
        "files_updated": printables_files_updated(model),
        "license": license.get("name") or "",
        "license_terms": printables_license_terms(license.get("content")),
        "files": printables_file_tree(printables_files(model)),
        "model": model,
    }

def printables_file_rows(ship, printables):
    """Every file on the ship's Printables page, as the Printables files
    card lists them, each with its `state`:

    - "matches": the owner uploaded this version, and `url` downloads it;
    - "stale": the owner uploaded a version Printables has since replaced;
    - "missing": a STEP, STL or 3MF file the owner hasn't uploaded;
    - "no_etag": one of those that Printables gives no ETag for (an older
      upload), so no copy of it can be matched;
    - "unsupported": any other type of file, which isn't uploaded here.

    An uploaded copy of a file no longer on the page is listed as "stale"
    too. Without a listing (Printables couldn't be reached) only the uploads
    are listed, as "unchecked", and still download.
    """
    uploads = list(ship.project.printables_uploads.order_by("folder", "name"))
    model = printables.get("model") if printables else None

    def row(path, size, state, upload=None):
        url = reverse("review_printables_file", args=[upload.id, upload.name]) if state in ("matches", "unchecked") else ""
        return {"path": path, "size": size, "state": state, "url": url}

    def path_of(item):
        return f"{item['folder']}/{item['name']}" if item.get("folder") else item["name"]

    if model is None:
        return [row(path_of({"folder": u.folder, "name": u.name}), u.size, "unchecked", u) for u in uploads]

    by_file = {}
    for upload in uploads:
        by_file.setdefault(upload.printables_file_id, []).append(upload)
    uploadable = {file["id"] for file in printables_files_of_type(model, UPLOADABLE_FILE_TYPES)}
    rows, listed = [], set()
    for kind in PRINTABLES_FILE_LISTS:
        for file in model.get(kind) or []:
            listed.add(file["id"])
            path, size, copies = path_of(file), file.get("fileSize") or 0, by_file.get(file["id"], [])
            match = next((u for u in copies if file.get("etag") and u.etag == file["etag"]), None)
            if match:
                rows.append(row(path, size, "matches", match))
            elif file["id"] not in uploadable:
                rows.append(row(path, size, "unsupported"))
            elif not file.get("etag"):
                rows.append(row(path, size, "no_etag"))
            elif copies:
                rows.append(row(path, size, "stale"))
            else:
                rows.append(row(path, size, "missing"))
    for upload in uploads:
        if upload.printables_file_id not in listed:
            rows.append(row(path_of({"folder": upload.folder, "name": upload.name}), upload.size, "stale"))
    rows.sort(key=lambda r: r["path"].lower())
    return rows


def printables_context(ship, printables):
    """The Printables part of a review page: the listing, and every file on
    it with what the owner has uploaded of it, which the Printables files
    card lists."""
    return {"printables": printables, "printables_files_json": printables_file_rows(ship, printables)}


def can_roll_back(user):
    return any(user.has_perm(perm) for perm in ROLLBACK_PERMS)

@staff_member_required
@check_perms(T1_VIEW_PERMS)
def review_dash(request):
    ships = decorate_rows("t1", QUEUES["t1"].pending(request.user))
    context = dash_context(request, "t1", ships)
    ships, filters = filter_rows(request, "t1", ships)
    context.update(filters, pending_count=len(ships))

    # Only worked out for someone who can act on it: it is a few queries a row.
    if can_roll_back(request.user):
        reviews = T1.objects.select_related("ship", "ship__project").prefetch_related(*ROLLBACK_PREFETCH).in_bulk(
            [row["id"] for row in context["all_reviews"]]
        )
        for row in context["all_reviews"]:
            t1 = reviews.get(row["id"])
            row["rollback_block"] = t1_rollback_block(t1) if t1 else "it no longer exists"
            row["rollback_url"] = reverse("t1_rollback", args=[row["id"]])

    return render(request, "root/review.html", {
        "ships": ships,
        "leaderboard": reviewer_leaderboards("t1_reviews"),
        "can_roll_back": can_roll_back(request.user),
        "rollback_reason_max": ROLLBACK_REASON_MAX_LENGTH,
        **context,
    })

@staff_member_required
@check_perms(T1_DECIDE_PERMS)
def review_next(request):
    """Open the next T1 ship, or return to the desk when the queue is clear."""
    return go_to_next(request, "t1", parse_skip(request))

@staff_member_required
@check_perms(T1_VIEW_PERMS)
def review_project(request, ship_id):
    ship = get_object_or_404(
        Ship.objects.select_related("project", "project__owner", "project__owner__hackclub_profile"),
        id=ship_id,
    )
    if is_own_item("t1", ship, request.user):
        return refuse_own_item(request, "t1")
    if not ship.timelapse_cleared:
        messages.error(request, TIMELAPSE_PENDING_MESSAGE)
        return redirect("review_dash")
    journals = annotate_recordings(ship.project.journals.order_by('-id'))
    timeline = build_journal_timeline(journals, ship.project.ships.all())
    printables = printables_listing(ship)
    hasMake = bool(printables and printables["makes"])

    owner = owner_snapshot(ship.project.owner)
    subject = ship_snapshot(ship, journals)
    review_history = build_review_history(ship)
    return render(request, "root/review_project.html", {
        "ship": ship,
        "journals": journals,
        "timeline": timeline,
        "review_history": review_history,
        "hasMake": hasMake,
        **printables_context(ship, printables),
        "owner": owner,
        # The same figure the header strip shows, already summed there.
        "logged_time": subject["approved"],
        "subject": subject,
        "siblings": sibling_reviews(ship, review_history),
        "journal_stats": journal_stats(journals),
        "preflight": preflight_checks(ship, subject, owner, has_make=hasMake),
        "t1_checklist": T1_CHECKLIST,
        # A T1 reviewer can't lock; one who also reviews at T2 can, from here.
        "can_lock": has_any_perm(request.user, LOCK_PERMS),
        "can_flag": has_any_perm(request.user, FLAG_PERMS),
        "flag_reason_max": FLAG_REASON_MAX_LENGTH,
        "feedback_max": REVIEW_FEEDBACK_MAX_LENGTH,
        # A lead who can't decide is only reading, and shouldn't hold a claim
        # that turns the reviewers who can away.
        **review_context(request, "t1", ship, claimable=(
            ship.status == Ship.ShipStatus.T1_QUEUE
            and any(request.user.has_perm(perm) for perm in T1_DECIDE_PERMS)
        )),
    })

@require_POST
@staff_member_required
@check_perms(T1_DECIDE_PERMS)
def t1_decision(request, ship_id): 
    reviewer = request.user
    feedback = request.POST.get("feedback", "").strip()
    internal_notes = request.POST.get("internal_notes", "").strip()

    if len(feedback) > REVIEW_FEEDBACK_MAX_LENGTH or len(internal_notes) > T1_FIELD_MAX_LENGTH:
        messages.error(
            request,
            f"Feedback (max {REVIEW_FEEDBACK_MAX_LENGTH} char) or internal notes "
            f"(max {T1_FIELD_MAX_LENGTH} char) too long",
        )
        return redirect("review_project", ship_id=ship_id)

    approved_raw = request.POST.get("approved", "").strip()

    if approved_raw not in ("approved", "changes", "denied"):
        messages.error(request, f"How did we get here? (approved: {approved_raw})")
        return redirect("review_project", ship_id=ship_id)

    approved = approved_raw == "approved"
    changes_requested = approved_raw == "changes"

    # Asking for changes is only useful if the shipper is told which ones.
    if changes_requested and not feedback:
        messages.error(request, "Say what needs changing in the feedback before requesting changes.")
        return redirect("review_project", ship_id=ship_id)

    # An approval speaks for itself; any other verdict needs a reason on file.
    if not approved and not internal_notes:
        messages.error(request, "Write internal notes before rejecting or requesting changes.")
        return redirect("review_project", ship_id=ship_id)

    with transaction.atomic():
        ship = get_object_or_404(Ship.objects.select_for_update(), id=ship_id)

        if is_own_item("t1", ship, reviewer):
            return refuse_own_item(request, "t1")

        if not ship.status == Ship.ShipStatus.T1_QUEUE:
            messages.error(request, "ship not in T1 queue")
            return redirect("review_dash")

        if not ship.timelapse_cleared:
            messages.error(request, TIMELAPSE_PENDING_MESSAGE)
            return redirect("review_dash")

        # Only an approval is held to the checklist. A rejection or a request
        # for changes is already a reviewer saying something is wrong, and
        # making them tick eight boxes to say so would only teach them to tick
        # eight boxes. Last of the
        # gates, so a ship that was never reviewable here is told that rather
        # than sent off to read a checklist about it.
        if approved:
            missing = unticked(T1_CHECKLIST, request)
            if missing:
                messages.error(request, unticked_message(
                    missing,
                    "Work through the review checklist before approving; still unchecked:",
                ))
                return redirect("review_project", ship_id=ship_id)
            ship.status = Ship.ShipStatus.T2_QUEUE
        elif changes_requested:
            # Not a rejection: the ship stays open with its journals, and the
            # shipper resubmits it once it's fixed (see ship_project).
            ship.status = Ship.ShipStatus.CHANGES_REQUESTED
        else:
            ship.status = Ship.ShipStatus.REJECTED

        ship.save()

        t1 = T1.objects.create(
            reviewer=reviewer,
            ship=ship,
            feedback=feedback,
            internal_notes=internal_notes,
            approved=approved,
            changes_requested=changes_requested,
        )

    if changes_requested:
        ping_changes_requested(t1)
    else:
        ping_review_checkpoint(t1, "T1", t1.verdict)

    record_audit(request, "t1_decision", target=f"Ship #{ship.id} ({ship.project.title})", metadata={
        "ship_id": ship.id,
        "t1_id": t1.id,
        "project": ship.project.title,
        "approved": approved,
        "changes_requested": changes_requested,
        "new_ship_status": ship.status,
        # What the reviewer confirmed they looked at. On an approval this is
        # the whole list by definition; it is recorded anyway so a ship that
        # turns out to be bad can be traced back to a reviewer who said they
        # checked, rather than to nothing at all.
        "checklist": ticked(T1_CHECKLIST, request),
    })

    record_decision(request, approved=approved, daily=True)
    # Straight on to the next ship in the queue rather than back to the desk:
    # the desk is a place to start from, not somewhere to pass through between
    # every review.
    return go_to_next(request, "t1", parse_skip(request) + [ship.id])

@require_POST
@staff_member_required
@check_perms(ROLLBACK_PERMS)
def t1_rollback(request, t1_id):
    """Undo a T1 decision and put the ship back in the T1 queue.

    The review row is deleted rather than marked, so nothing downstream — the
    shipper's feedback, the leaderboard, the desk stats — goes on counting a
    decision that was taken back. What it said is not lost: the audit entry
    carries all of it, and an internal comment on the ship tells the next
    reviewer that there was one and why it went.
    """
    reason = request.POST.get("reason", "").strip()
    if not reason:
        messages.error(request, "Say why the review is being rolled back.")
        return safe_redirect_back(request)
    if len(reason) > ROLLBACK_REASON_MAX_LENGTH:
        messages.error(request, f"Rollback reason too long (max {ROLLBACK_REASON_MAX_LENGTH} characters).")
        return safe_redirect_back(request)

    with transaction.atomic():
        # The ship is locked before the review is read, so two leads rolling
        # back the same review can't both get past the checks below.
        ship = get_object_or_404(Ship.objects.select_for_update(), t1_reviews__id=t1_id)
        t1 = get_object_or_404(
            T1.objects.select_related("reviewer", "reviewer__hackclub_profile"), id=t1_id, ship=ship,
        )

        block = t1_rollback_block(t1)
        if block:
            messages.error(request, f"That T1 review can't be rolled back: {block}.")
            return safe_redirect_back(request)

        previous_status = ship.status
        verdict = {
            "approved": "approval",
            "changes requested": "request for changes",
            "rejected": "rejection",
        }[t1.verdict]
        snapshot = {
            "ship_id": ship.id,
            "t1_id": t1.id,
            "project": ship.project.title,
            "reviewer": t1.reviewer.username,
            "reviewed_at": t1.reviewed_at.isoformat(),
            "approved": t1.approved,
            "changes_requested": t1.changes_requested,
            "feedback": t1.feedback,
            "internal_notes": t1.internal_notes,
            "reason": reason,
            "previous_ship_status": previous_status,
            "new_ship_status": Ship.ShipStatus.T1_QUEUE,
        }

        reviewed_on = timezone.localtime(t1.reviewed_at)
        InternalComment.objects.create(
            ship=ship,
            author=request.user,
            text=(
                f"Rolled back {display_name(t1.reviewer)}'s T1 {verdict} "
                f"from {reviewed_on:%b} {reviewed_on.day}, {reviewed_on.year}: {reason}"
            ),
        )
        t1.delete()
        ship.status = Ship.ShipStatus.T1_QUEUE
        ship.save()

    record_audit(request, "t1_rollback", target=f"Ship #{ship.id} ({ship.project.title})", metadata=snapshot)

    # The shipper was told about the decision in the checkpoint channel, so
    # they are told there that it no longer stands.
    if settings.REVIEW_CHECKPOINT_ID:
        run_in_background(
            send_slack_message,
            f"{slack_mention(ship.project.owner)} the T1 {verdict} of your project "
            f"{project_link(ship.project)} has been rolled back by {slack_mention(request.user)}. "
            f"It's back in the T1 queue and will be reviewed again.",
            settings.REVIEW_CHECKPOINT_ID,
        )

    messages.success(request, f"Rolled back the T1 {verdict} of {ship.project.title}. It's back in the T1 queue.")
    return safe_redirect_back(request)

T2_ROLLBACK_VERDICTS = {
    T2.Decision.APPROVE: "approval",
    T2.Decision.RETURN_T1: "return to T1",
    T2.Decision.CHANGES: "request for changes",
}

def t2_rollback_block(t2):
    """Why this T2 review can't be rolled back, or None when it can.

    The same rule as t1_rollback_block: only while the ship is still where the
    decision left it and nobody has reviewed it since.
    """
    ship = t2.ship
    expected = {
        T2.Decision.APPROVE: Ship.ShipStatus.T3_QUEUE,
        T2.Decision.RETURN_T1: Ship.ShipStatus.T1_QUEUE,
        T2.Decision.CHANGES: Ship.ShipStatus.CHANGES_REQUESTED,
    }.get(t2.decision)
    if expected is None:
        return "its decision isn't one that can be rolled back"
    if ship.status != expected:
        return f"the ship is now {ship.get_status_display().lower()}"

    if latest_review(ship.t2_reviews).id != t2.id:
        return "a later T2 review has replaced it"

    if (
        reviewed_since(ship.t1_reviews, t2.reviewed_at)
        or reviewed_since(ship.t3_reviews, t2.reviewed_at)
    ):
        return "the ship has been reviewed again since"

    # Leaving the T1 queue is refused while a lapse waits on timelapse review
    # (see Ship.save), and a return to T1 may have been made for one.
    if t2.decision == T2.Decision.RETURN_T1 and not ship.timelapse_cleared:
        return "its timelapses haven't finished internal review"

    return None

@staff_member_required
@check_perms(T2_VIEW_PERMS)
def ysws_review_dash(request):
    ships = decorate_rows("t2", QUEUES["t2"].pending(request.user))
    context = dash_context(request, "t2", ships)
    ships, filters = filter_rows(request, "t2", ships)
    context.update(filters, pending_count=len(ships))

    if can_roll_back(request.user):
        reviews = T2.objects.select_related("ship", "ship__project").prefetch_related(*ROLLBACK_PREFETCH).in_bulk(
            [row["id"] for row in context["all_reviews"]]
        )
        for row in context["all_reviews"]:
            t2 = reviews.get(row["id"])
            row["rollback_block"] = t2_rollback_block(t2) if t2 else "it no longer exists"
            row["rollback_url"] = reverse("t2_rollback", args=[row["id"]])
            if t2:
                row["rollback_label"] = (
                    f"the T2 {T2_ROLLBACK_VERDICTS.get(t2.decision, 'decision')} "
                    f"of {row['project']} by {row['reviewer']}"
                )

    return render(request, "root/ysws_review.html", {
        "ships": ships,
        "leaderboard": reviewer_leaderboards("t2_reviews"),
        "can_roll_back": can_roll_back(request.user),
        "rollback_reason_max": ROLLBACK_REASON_MAX_LENGTH,
        "rollback_title": "Roll back a T2 review",
        "rollback_blurb": "Deletes the review and returns the ship to T2. Your reason is saved as an internal comment.",
        **context,
    })

@staff_member_required
@check_perms(T2_DECIDE_PERMS)
def ysws_review_next(request):
    return go_to_next(request, "t2", parse_skip(request))

@staff_member_required
@check_perms(T2_VIEW_PERMS)
def ysws_review_project(request, ship_id):
    ship = get_object_or_404(
        Ship.objects.select_related("project", "project__owner", "project__owner__hackclub_profile"),
        id=ship_id,
    )
    if is_own_item("t2", ship, request.user):
        return refuse_own_item(request, "t2")
    journals = annotate_recordings(ship.project.journals.order_by('-id'))
    timeline = build_journal_timeline(journals, ship.project.ships.all())
    # The unpaid work this ship is answerable for, matching what t2_decision
    # validates the deduction against — the sidebar's pearl preview has to
    # agree with the ceiling the POST handler will enforce.
    logged_time = payable_minutes_for_ship(ship)
    base_layers, payout_lines, _drawn = ship_payout(ship, logged_time)
    owner = owner_snapshot(ship.project.owner)
    subject = ship_snapshot(ship, journals)
    review_history = build_review_history(ship)
    return render(request, "root/ysws_review_project.html", {
        "ship": ship,
        "journals": journals,
        "timeline": timeline,
        "review_history": review_history,
        "logged_time": logged_time,
        # What an earlier T2 pass already took off, prefilled so returning the
        # ship doesn't hand the time back. See carried_deductions_for_ship.
        "carried_deductions": carried_deductions_for_ship(ship),
        "base_layers": base_layers,
        "payout_lines": payout_lines,
        "payout_buckets": json.dumps(payout_buckets(ship)),
        "pearls_per_hour": PEARLS_PER_HOUR,
        "owner": owner,
        "subject": subject,
        "siblings": sibling_reviews(ship, review_history),
        "journal_stats": journal_stats(journals),
        "preflight": preflight_checks(ship, subject, owner),
        **printables_context(ship, printables_listing(ship)),
        "can_lock": has_any_perm(request.user, LOCK_PERMS),
        "can_flag": has_any_perm(request.user, FLAG_PERMS),
        "flag_reason_max": FLAG_REASON_MAX_LENGTH,
        "feedback_max": REVIEW_FEEDBACK_MAX_LENGTH,
        # Optional at T2: shown under the verdicts, never gating them.
        "t1_checklist": T1_CHECKLIST,
        # As on the T1 page: a lead reading it doesn't hold a claim.
        **review_context(request, "t2", ship, claimable=(
            ship.status == Ship.ShipStatus.T2_QUEUE
            and any(request.user.has_perm(perm) for perm in T2_DECIDE_PERMS)
        )),
    })

@require_POST
@staff_member_required
@check_perms(T2_DECIDE_PERMS)
def t2_decision(request, ship_id):
    reviewer = request.user
    decision = request.POST.get("decision", "").strip()

    # A mistake in the form sends the reviewer back to the item they were on,
    # not to the desk to find it again; their draft is kept in the browser
    # (review.js), so what they wrote is still there.
    def back_to_item():
        return redirect("ysws_review_project", ship_id=ship_id)
    deductions = request.POST.get("deductions", "0").strip()

    try:
        deductions = int(deductions) if deductions else 0
    except ValueError:
        messages.error(request, f"Expected integer, got {deductions}")
        return back_to_item()

    if deductions < 0:
        messages.error(request, f"Deductions can't be negative. (deductions: {deductions})")
        return back_to_item()

    feedback = request.POST.get("feedback", "").strip()
    justification = request.POST.get("justification", "").strip()

    if len(feedback) > REVIEW_FEEDBACK_MAX_LENGTH or len(justification) > T2_FIELD_MAX_LENGTH:
        messages.error(
            request,
            f"Feedback (max {REVIEW_FEEDBACK_MAX_LENGTH} char) or justification "
            f"(max {T2_FIELD_MAX_LENGTH} char) too long",
        )
        return back_to_item()

    # Only an approval goes on to Airtable, so the other decisions ignore it.
    screenshot_file, screenshot_ext, screenshot_url = None, None, ""
    if decision == T2.Decision.APPROVE:
        screenshot_file, screenshot_ext, screenshot_url, error = airtable_screenshot_choice(request)
        if error:
            messages.error(request, error)
            return back_to_item()

    with transaction.atomic():
        ship = get_object_or_404(Ship.objects.select_for_update(), id=ship_id)

        if is_own_item("t2", ship, reviewer):
            return refuse_own_item(request, "t2")

        total_time = payable_minutes_for_ship(ship)
        if total_time < deductions:
            messages.error(request, f"Deduction too large. (total_time: {total_time}, deductions: {deductions})")
            return back_to_item()

        if not ship.status == Ship.ShipStatus.T2_QUEUE:
            messages.error(request, "ship not in T2 queue")
            return redirect("ysws_review_dash")

        match decision:
            case T2.Decision.APPROVE:
                ship.status = Ship.ShipStatus.T3_QUEUE
                message = "approved"
            case T2.Decision.RETURN_T1:
                ship.status = Ship.ShipStatus.T1_QUEUE
                message = "returned to T1 reviewers"
            case T2.Decision.CHANGES:
                # Asking for changes is only useful if the shipper is told
                # which ones.
                if not feedback:
                    messages.error(request, "Say what needs changing in the feedback before requesting changes.")
                    return redirect("ysws_review_project", ship_id=ship_id)
                # Back to the shipper, the way a T1 request for changes is.
                # Their resubmission lands in the T1 queue (see ship_project),
                # since what they changed hasn't been through T1 yet.
                ship.status = Ship.ShipStatus.CHANGES_REQUESTED
                message = "changes requested"
            case _:
                messages.error(request, f"How did we get here? (decision: {decision})")
                return back_to_item()

        ship.save()

        # Stored like Project.image_url: an object key in the private bucket,
        # or the link as pasted.
        airtable_screenshot = screenshot_url
        if screenshot_file:
            airtable_screenshot = default_storage.save(
                random_storage_key("images", screenshot_ext), screenshot_file
            )

        t2 = T2.objects.create(
            ship=ship,
            reviewer=reviewer,
            decision=decision,
            deductions=deductions,
            feedback=feedback,
            justification=justification,
            airtable_screenshot=airtable_screenshot,
        )

    if decision == T2.Decision.CHANGES:
        ping_changes_requested(t2, tier="T2")
    else:
        ping_review_checkpoint(t2, "T2", message)
    if decision == T2.Decision.RETURN_T1:
        ping_returned_approver(t2, "T2")

    record_audit(request, "t2_decision", target=f"Ship #{ship.id} ({ship.project.title})", metadata={
        "ship_id": ship.id,
        "t2_id": t2.id,
        "project": ship.project.title,
        "decision": decision,
        "deductions": deductions,
        "custom_airtable_screenshot": bool(t2.airtable_screenshot),
        "new_ship_status": ship.status,
        "checklist": ticked(T1_CHECKLIST, request),
    })

    record_decision(request, approved=decision == T2.Decision.APPROVE, daily=True)
    return go_to_next(request, "t2", parse_skip(request) + [ship.id])

@require_POST
@staff_member_required
@check_perms(ROLLBACK_PERMS)
def t2_rollback(request, t2_id):
    """Undo a T2 decision and put the ship back in the T2 queue.

    Works as t1_rollback does: the review row goes, the audit entry keeps what
    it said, and an internal comment tells the next reviewer why.
    """
    reason = request.POST.get("reason", "").strip()
    if not reason:
        messages.error(request, "Say why the review is being rolled back.")
        return safe_redirect_back(request)
    if len(reason) > ROLLBACK_REASON_MAX_LENGTH:
        messages.error(request, f"Rollback reason too long (max {ROLLBACK_REASON_MAX_LENGTH} characters).")
        return safe_redirect_back(request)

    with transaction.atomic():
        ship = get_object_or_404(Ship.objects.select_for_update(), t2_reviews__id=t2_id)
        t2 = get_object_or_404(
            T2.objects.select_related("reviewer", "reviewer__hackclub_profile"), id=t2_id, ship=ship,
        )

        block = t2_rollback_block(t2)
        if block:
            messages.error(request, f"That T2 review can't be rolled back: {block}.")
            return safe_redirect_back(request)

        previous_status = ship.status
        verdict = T2_ROLLBACK_VERDICTS[t2.decision]
        snapshot = {
            "ship_id": ship.id,
            "t2_id": t2.id,
            "project": ship.project.title,
            "reviewer": t2.reviewer.username,
            "reviewed_at": t2.reviewed_at.isoformat(),
            "decision": t2.decision,
            "deductions": t2.deductions,
            "feedback": t2.feedback,
            "justification": t2.justification,
            "airtable_screenshot": t2.airtable_screenshot,
            "reason": reason,
            "previous_ship_status": previous_status,
            "new_ship_status": Ship.ShipStatus.T2_QUEUE,
        }

        reviewed_on = timezone.localtime(t2.reviewed_at)
        InternalComment.objects.create(
            ship=ship,
            author=request.user,
            text=(
                f"Rolled back {display_name(t2.reviewer)}'s T2 {verdict} "
                f"from {reviewed_on:%b} {reviewed_on.day}, {reviewed_on.year}: {reason}"
            ),
        )
        t2.delete()
        ship.status = Ship.ShipStatus.T2_QUEUE
        ship.save()

    forget_pending_counts()
    record_audit(request, "t2_rollback", target=f"Ship #{ship.id} ({ship.project.title})", metadata=snapshot)

    if settings.REVIEW_CHECKPOINT_ID:
        run_in_background(
            send_slack_message,
            f"{slack_mention(ship.project.owner)} the T2 {verdict} of your project "
            f"{project_link(ship.project)} has been rolled back by {slack_mention(request.user)}. "
            f"It's back in the T2 queue and will be reviewed again.",
            settings.REVIEW_CHECKPOINT_ID,
        )

    messages.success(request, f"Rolled back the T2 {verdict} of {ship.project.title}. It's back in the T2 queue.")
    return safe_redirect_back(request)

@staff_member_required
@check_perms(T3_VIEW_PERMS)
def fraud_review_dash(request):
    ships = decorate_rows("t3", QUEUES["t3"].pending(request.user))
    context = dash_context(request, "t3", ships)
    ships, filters = filter_rows(request, "t3", ships)
    context.update(filters, pending_count=len(ships))

    # Only approvals can be undone, so only their rows get a button or a
    # reason; returns to T1/T2 are left as they are.
    can_undo = can_undo_t3(request.user)
    if can_undo:
        reviews = T3.objects.select_related("ship", "ship__project").prefetch_related(
            "ship__t3_reviews",
        ).in_bulk([row["id"] for row in context["all_reviews"]])
        # Each approval's audit entry, newest first, in one query for the page.
        audits = {}
        for audit in (
            AuditLog.objects
            .filter(action="t3_decision", metadata__t3_id__in=list(reviews))
            .order_by("-created_at")
        ):
            audits.setdefault(audit.metadata.get("t3_id"), audit)
        for row in context["all_reviews"]:
            t3 = reviews.get(row["id"])
            if t3 is None or t3.decision != T3.Decision.APPROVE:
                continue
            row["rollback_block"] = t3_undo_block(t3, audits.get(t3.id))
            row["rollback_url"] = reverse("t3_undo", args=[t3.id])
            row["rollback_label"] = (
                f"the finalization of {row['project']} by {row['reviewer']} "
                f"({t3.payout_layers} pearls)"
            )

    return render(request, "root/fraud_review.html", {
        "ships": ships,
        "leaderboard": reviewer_leaderboards("t3_reviews"),
        "can_roll_back": can_undo,
        "rollback_reason_max": ROLLBACK_REASON_MAX_LENGTH,
        "rollback_column": "Undo",
        "rollback_title": "Undo a T3 approval",
        "rollback_blurb": (
            "Puts the ship back in the T3 queue, takes back the pearls it paid and frees the "
            "week allowance it used. A record already sent to Airtable stays there, and "
            "approving the ship again sends a new one. "
            "Your reason is saved as an internal comment."
        ),
        "rollback_button": "Undo approval",
        **context,
    })

@staff_member_required
@check_perms(T3_DECIDE_PERMS)
def fraud_review_next(request):
    return go_to_next(request, "t3", parse_skip(request))

@staff_member_required
@check_perms(T3_VIEW_PERMS)
def fraud_review_project(request, ship_id):
    ship = get_object_or_404(
        Ship.objects.select_related("project", "project__owner", "project__owner__hackclub_profile"),
        id=ship_id,
    )
    journals = annotate_recordings(ship.project.journals.order_by('-id'))
    timeline = build_journal_timeline(journals, ship.project.ships.all())
    logged_time = payable_minutes_for_ship(ship)

    latest_t2 = ship.t2_reviews.order_by('-id').first()
    deductions = latest_t2.deductions if latest_t2 else 0
    total_time = max(logged_time - deductions, 0)
    base_layers, payout_lines, _drawn = ship_payout(ship, total_time)
    approving_t3 = (
        ship.t3_reviews.filter(decision=T3.Decision.APPROVE).order_by('-id').first()
        if ship.status == Ship.ShipStatus.FINALIZED else None
    )

    owner = owner_snapshot(ship.project.owner)
    subject = ship_snapshot(ship, journals)
    review_history = build_review_history(ship)
    generated_justification = build_generated_justification(ship, latest_t2)
    return render(request, "root/fraud_review_project.html", {
        "ship": ship,
        "journals": journals,
        "timeline": timeline,
        "review_history": review_history,
        "logged_time": logged_time,
        "deductions": deductions,
        "total_time": total_time,
        "base_layers": base_layers,
        "payout_lines": payout_lines,
        "payout_buckets": json.dumps(payout_buckets(ship)),
        "pearls_per_hour": PEARLS_PER_HOUR,
        "multiplier_min": PAYOUT_MULTIPLIER_MIN,
        "multiplier_max": PAYOUT_MULTIPLIER_MAX,
        "multiplier_step": PAYOUT_MULTIPLIER_STEP,
        "multiplier_default": PAYOUT_MULTIPLIER_DEFAULT,
        # The screenshot the T2 reviewer picked for Airtable, if they did.
        "custom_airtable_screenshot": media_url(latest_t2.airtable_screenshot) if latest_t2 else "",
        # And the one the approving T3 reviewer sent instead, once approved.
        "t3_airtable_screenshot": media_url(approving_t3.airtable_screenshot) if approving_t3 else "",
        # Airtable's override-hours justification: the T2 reviewer's words,
        # then every Lookout on the ship with the ranges cut from it and why.
        # Nothing else shows a T3 reviewer the timelapse review in full.
        "override_justification": build_override_justification(ship, generated=generated_justification),
        # What the T3 form's justification starts out as. The reviewer edits it
        # there, and the approval sends their version.
        "generated_justification": generated_justification,
        "justification_max": T3_JUSTIFICATION_MAX_LENGTH,
        "feedback_max": REVIEW_FEEDBACK_MAX_LENGTH,
        "airtable_submission": AirtableSubmission.objects.filter(ship=ship).first(),
        "owner": owner,
        "subject": subject,
        "siblings": sibling_reviews(ship, review_history),
        "journal_stats": journal_stats(journals),
        "preflight": preflight_checks(ship, subject, owner),
        **printables_context(ship, printables_listing(ship)),
        "can_lock": has_any_perm(request.user, LOCK_PERMS),
        "can_flag": has_any_perm(request.user, FLAG_PERMS),
        "flag_reason_max": FLAG_REASON_MAX_LENGTH,
        "t3_checklist": T3_CHECKLIST,
        "t3_return": t3_return(ship),
        # As on the T1 page: a lead reading it doesn't hold a claim.
        **review_context(request, "t3", ship, claimable=(
            ship.status == Ship.ShipStatus.T3_QUEUE
            and any(request.user.has_perm(perm) for perm in T3_DECIDE_PERMS)
        )),
    })

@require_POST
@staff_member_required
@check_perms(T3_DECIDE_PERMS)
def t3_decision(request, ship_id):
    reviewer = request.user
    decision = request.POST.get("decision", "").strip()
    internal_notes = request.POST.get("internal_notes", "").strip()
    # The note to the shipper. Only a return sends it; an approval drops it.
    feedback = request.POST.get("feedback", "").replace("\r\n", "\n").strip()
    # Textareas post CRLF; the generated text, and Airtable, use LF.
    justification = request.POST.get("justification", "").replace("\r\n", "\n").strip()

    if len(justification) > T3_JUSTIFICATION_MAX_LENGTH:
        messages.error(request, f"Justification too long (max {T3_JUSTIFICATION_MAX_LENGTH} char)")
        return redirect("fraud_review_project", ship_id=ship_id)

    if len(feedback) > REVIEW_FEEDBACK_MAX_LENGTH:
        messages.error(request, f"Note to the shipper too long (max {REVIEW_FEEDBACK_MAX_LENGTH} char)")
        return redirect("fraud_review_project", ship_id=ship_id)

    # An approval speaks for itself; a return needs a reason on file.
    if decision in (T3.Decision.RETURN_T1, T3.Decision.RETURN_T2) and not internal_notes:
        messages.error(request, "Write internal notes before returning this ship.")
        return redirect("fraud_review_project", ship_id=ship_id)

    payout_time_raw = request.POST.get("payout_time", "0").strip()
    airtable_time_raw = request.POST.get("airtable_time", "0").strip()

    try:
        payout_time = int(payout_time_raw)
    except ValueError:
        messages.error(request, f"Expected integer, receieved {payout_time_raw}")
        return redirect("fraud_review_project", ship_id=ship_id)

    try:
        airtable_time = int(airtable_time_raw)
    except ValueError:
        messages.error(request, f"Expected integer, receieved {airtable_time_raw}")
        return redirect("fraud_review_project", ship_id=ship_id)

    # Both land in plain integer columns, and payout_time is multiplied up into
    # a pearl balance that lands in a third. Past the range the driver raises
    # NumericValueOutOfRange, which is a 500 rather than a number to correct.
    for label, value in (("Payout time", payout_time), ("Airtable time", airtable_time)):
        if not INT_FIELD_MIN <= value <= INT_FIELD_MAX:
            messages.error(request, f"{label} is out of range.")
            return redirect("fraud_review_project", ship_id=ship_id)

    payout_multiplier, multiplier_error = parse_payout_multiplier(request.POST.get("payout_multiplier"))
    if multiplier_error:
        messages.error(request, multiplier_error)
        return redirect("fraud_review_project", ship_id=ship_id)

    # As on T2: only an approval goes on to Airtable, so a return ignores it.
    screenshot_file, screenshot_ext, screenshot_url = None, None, ""
    if decision == T3.Decision.APPROVE:
        screenshot_file, screenshot_ext, screenshot_url, error = airtable_screenshot_choice(request)
        if error:
            messages.error(request, error)
            return redirect("fraud_review_project", ship_id=ship_id)

    with transaction.atomic():
        ship = get_object_or_404(Ship.objects.select_for_update(), id=ship_id)

        previous_status = ship.status
        # A ship T3 sent back can still be approved from T3 wherever it is
        # waiting now, as though it had never been sent; returning it again
        # from there would mean nothing.
        returned = t3_return(ship)
        if ship.status != Ship.ShipStatus.T3_QUEUE and not (returned and decision == T3.Decision.APPROVE):
            if returned:
                messages.error(request, "This ship isn't in the T3 queue, so it can only be approved from here.")
                return redirect("fraud_review_project", ship_id=ship_id)
            messages.error(request, "ship not in T3 queue")
            return redirect("fraud_review_dash")
        # Ship.save refuses to move a ship out of T1 with lapses nobody has
        # signed off; say so rather than let it raise.
        if returned and not ship.timelapse_cleared:
            messages.error(request, "This ship has lapses that haven't passed timelapse review yet.")
            return redirect("fraud_review_project", ship_id=ship_id)

        payout_layers = 0
        payout_detail = []
        match decision:
            case T3.Decision.RETURN_T1:
                ship.status = Ship.ShipStatus.T1_QUEUE
                message = "returned to T1 reviewers"
            case T3.Decision.RETURN_T2:
                ship.status = Ship.ShipStatus.T2_QUEUE
                message = "returned to T2 reviewers"
            case T3.Decision.APPROVE:
                # HQ's guidelines make the justification required, and a blank
                # one here would quietly send the generated text instead.
                if not justification:
                    messages.error(request, "The justification sent to HQ can't be empty.")
                    return redirect("fraud_review_project", ship_id=ship_id)
                # A shipper who never came through the HCA login has no profile
                # row; paying them out used to be a DoesNotExist.
                owner_profile, _ = Profile.objects.get_or_create(user=ship.project.owner)
                profile = Profile.objects.select_for_update().get(pk=owner_profile.pk)
                # Priced inside the lock and against brackets read inside it:
                # two ships of the same shipper finalizing at once must not
                # both spend the same week's base-rate allowance.
                payout_layers, payout_lines, drawn = ship_payout(
                    ship,
                    payout_time,
                    payout_multiplier,
                    brackets_for(ship.project.owner),
                )
                if not INT_FIELD_MIN <= profile.layers + payout_layers <= INT_FIELD_MAX:
                    messages.error(request, "That payout would put the shipper's pearl balance out of range.")
                    return redirect("fraud_review_project", ship_id=ship_id)
                ship.status = Ship.ShipStatus.FINALIZED
                profile.layers += payout_layers
                profile.save(update_fields=["layers"])
                draw_brackets(ship.project.owner, drawn)
                payout_detail = [
                    {"week": line.label, "minutes": line.minutes, "rate": str(line.rate)}
                    for line in payout_lines
                ]
            case _:
                messages.error(request, f"Invalid decision (received decision: {decision})")
                return redirect("fraud_review_dash")

        ship.save()

        # Stored as T2 stores it.
        airtable_screenshot = screenshot_url
        if screenshot_file:
            airtable_screenshot = default_storage.save(
                random_storage_key("images", screenshot_ext), screenshot_file
            )

        t3 = T3.objects.create(
            ship=ship,
            reviewer=reviewer,
            decision=decision,
            internal_notes=internal_notes,
            payout_time=payout_time,
            airtable_time=airtable_time,
            payout_multiplier=payout_multiplier,
            payout_layers=payout_layers,
            # Only an approval sends anything, so a return keeps none.
            justification=justification if decision == T3.Decision.APPROVE else "",
            # And the other way round: the note goes out with a return only.
            feedback=feedback if decision != T3.Decision.APPROVE else "",
            airtable_screenshot=airtable_screenshot,
        )

        # The pending row goes in with the finalization, so a finalized ship
        # is never without one: the T3 page and the metrics' unsent count see
        # it as owed from the moment it is, not once the send gets round to it.
        if decision == T3.Decision.APPROVE:
            AirtableSubmission.objects.get_or_create(ship=ship)

    # Outside the transaction on purpose: the ship is committed as finalized
    # before anything is sent to Airtable, so a submission that fails leaves a
    # finalized ship and a retryable row rather than rolling the finalization
    # back. submit_ship is safe to call again and refuses to send twice — its
    # claim is one conditional UPDATE, so this racing a submit_airtable run
    # still sends one record. In the background because it is an HCA call and
    # an Airtable call back to back, which the reviewer has no reason to wait
    # through on their way to the next ship.
    if decision == T3.Decision.APPROVE:
        run_in_background(submit_finalized_ship, ship.id)

    owner_profile = getattr(ship.project.owner, "hackclub_profile", None)
    owner_slack_id = owner_profile.slack_id if owner_profile else ""
    project_ref = f"<https://atlantis.hackclub.com/projects/{ship.project.id}|{ship.project.title}>"
    if decision == T3.Decision.APPROVE:
        dm = f"Your project {project_ref} has been finalized and you've received {payout_layers} pearls for it!"
    else:
        dm = f"Your project {project_ref} has been {message}!"
        # Last, because feedback_line's blockquote runs to the end of the message.
        if t3.feedback:
            dm += f" {feedback_line(t3.feedback)}"
    run_in_background(send_slack_dm, dm, owner_slack_id)
    if decision != T3.Decision.APPROVE:
        ping_returned_approver(t3, "T3")

    record_audit(request, "t3_decision", target=f"Ship #{ship.id} ({ship.project.title})", metadata={
        "ship_id": ship.id,
        "t3_id": t3.id,
        "project": ship.project.title,
        "decision": decision,
        "payout_time": payout_time,
        "airtable_time": airtable_time,
        # str: metadata is a plain JSONField and Decimal isn't serialisable.
        "payout_multiplier": str(payout_multiplier),
        "payout_layers": payout_layers,
        # Which weeks the pearls came out of and at what rate — the only
        # record of how a split payout was arrived at.
        "payout_breakdown": payout_detail,
        "previous_ship_status": previous_status,
        "new_ship_status": ship.status,
        "checklist": ticked(T3_CHECKLIST, request),
        # Whether HQ was sent something other than what T2 and the timelapse
        # review wrote. The text itself is on the T3 row.
        "justification_edited": bool(t3.justification)
            and t3.justification != build_generated_justification(ship),
        "custom_airtable_screenshot": bool(t3.airtable_screenshot),
        # Only that it was sent for: the send finishes after this is written,
        # and its outcome (record id, error, attempts) lives on the ship's
        # AirtableSubmission row.
        "airtable_status": "queued" if decision == T3.Decision.APPROVE else "",
    })

    if decision == T3.Decision.APPROVE:
        messages.info(request, AIRTABLE_QUEUED_MESSAGE)
    record_decision(request, approved=decision == T3.Decision.APPROVE, daily=True)
    return go_to_next(request, "t3", parse_skip(request) + [ship.id])

def t3_return(ship):
    """The T3 return that put this ship back in T1 or T2, or None.

    Only while the ship is still waiting there: once a later review moves it on
    (to T3 again, or out to the shipper), there is nothing left to override.
    """
    if ship.status not in (Ship.ShipStatus.T1_QUEUE, Ship.ShipStatus.T2_QUEUE):
        return None
    latest = ship.t3_reviews.order_by("-reviewed_at", "-id").first()
    if latest is None or latest.decision == T3.Decision.APPROVE:
        return None
    return latest

def can_undo_t3(user):
    return any(user.has_perm(perm) for perm in T3_UNDO_PERMS)


def t3_finalization_audit(t3):
    """The audit entry the approval wrote, which is the only record of which
    weeks' allowance its payout drew on."""
    return (
        AuditLog.objects
        .filter(action="t3_decision", metadata__t3_id=t3.id)
        .order_by("-created_at")
        .first()
    )


_LOOK_UP = object()


def t3_undo_block(t3, audit=_LOOK_UP):
    """Why this T3 approval can't be undone, or None when it can.

    Undoing puts the ship back in the T3 queue as though it had never been
    approved, which is only honest while nothing has been built on the
    approval and everything it paid can be worked out to be taken back.
    """
    if t3.decision != T3.Decision.APPROVE:
        return "only an approval can be undone"
    ship = t3.ship
    if ship.status != Ship.ShipStatus.FINALIZED:
        return f"the ship is now {ship.get_status_display().lower()}"
    if latest_review(ship.t3_reviews).id != t3.id:
        return "a later T3 review has replaced it"
    if t3.payout_layers is None:
        return "it was paid before payouts were recorded"
    # A desk passes what it found for the whole page, None included.
    if audit is _LOOK_UP:
        audit = t3_finalization_audit(t3)
    if audit is None or "payout_breakdown" not in audit.metadata:
        return "its payout breakdown wasn't recorded"
    return None


@require_POST
@staff_member_required
@check_perms(T3_UNDO_PERMS)
def t3_undo(request, t3_id):
    """Undo a T3 approval: the ship goes back to the T3 queue, the pearls it
    paid come back off the shipper, and the weeks' base-rate allowance it
    drew is freed for the next finalization.

    Airtable itself is left alone: a record already sent stays in HQ's table.
    The ship's AirtableSubmission row goes, though, so approving it again sends
    a fresh record for the new decision rather than submit_ship finding the old
    record_id and treating the ship as done. The old row's record id is kept
    in the audit entry, so the first copy can still be found.

    The review row is deleted, as a T1 rollback's is, so the leaderboard and
    the desk's stats stop counting it; the audit entry keeps all of it.
    """
    reason = request.POST.get("reason", "").strip()
    if not reason:
        messages.error(request, "Say why the approval is being undone.")
        return safe_redirect_back(request)
    if len(reason) > ROLLBACK_REASON_MAX_LENGTH:
        messages.error(request, f"Reason too long (max {ROLLBACK_REASON_MAX_LENGTH} characters).")
        return safe_redirect_back(request)

    with transaction.atomic():
        # Ship first, as t3_decision locks it, so an undo and a decision on the
        # same ship queue up behind each other rather than interleaving.
        ship = get_object_or_404(Ship.objects.select_for_update(), t3_reviews__id=t3_id)
        t3 = get_object_or_404(
            T3.objects.select_related("reviewer", "reviewer__hackclub_profile"), id=t3_id, ship=ship,
        )
        audit = t3_finalization_audit(t3)
        block = t3_undo_block(t3, audit)
        if block:
            messages.error(request, f"That T3 approval can't be undone: {block}.")
            return safe_redirect_back(request)

        owner = ship.project.owner
        owner_profile, _ = Profile.objects.get_or_create(user=owner)
        profile = Profile.objects.select_for_update().get(pk=owner_profile.pk)
        pearls = t3.payout_layers
        # It can go below zero: they may have spent the pearls already. That
        # is a debt like a loan's, and the next payout clears it.
        if not INT_FIELD_MIN <= profile.layers - pearls <= INT_FIELD_MAX:
            messages.error(request, "Taking that payout back would put the shipper's pearl balance out of range.")
            return safe_redirect_back(request)
        balance_before = profile.layers
        profile.layers -= pearls
        profile.save(update_fields=["layers"])

        drawn = drawn_from_breakdown(audit.metadata["payout_breakdown"])
        release_brackets(owner, drawn)

        snapshot = {
            "ship_id": ship.id,
            "t3_id": t3.id,
            "project": ship.project.title,
            "reviewer": t3.reviewer.username,
            "reviewed_at": t3.reviewed_at.isoformat(),
            "payout_time": t3.payout_time,
            "airtable_time": t3.airtable_time,
            "payout_multiplier": str(t3.payout_multiplier),
            "payout_layers": pearls,
            "internal_notes": t3.internal_notes,
            "justification": t3.justification,
            "airtable_screenshot": t3.airtable_screenshot,
            "brackets_released": {str(week): minutes for week, minutes in drawn.items()},
            "balance_before": balance_before,
            "balance_after": profile.layers,
            "reason": reason,
            "previous_ship_status": ship.status,
            "new_ship_status": Ship.ShipStatus.T3_QUEUE,
        }

        submission = AirtableSubmission.objects.filter(ship=ship).first()
        if submission is not None:
            snapshot["airtable_submission"] = {
                "status": submission.status,
                "record_id": submission.record_id,
                "attempts": submission.attempts,
                "submitted_at": submission.submitted_at.isoformat() if submission.submitted_at else None,
            }
            submission.delete()

        reviewed_on = timezone.localtime(t3.reviewed_at)
        InternalComment.objects.create(
            ship=ship,
            author=request.user,
            text=(
                f"Undid {display_name(t3.reviewer)}'s T3 approval from {reviewed_on:%b} "
                f"{reviewed_on.day}, {reviewed_on.year} and took back its {pearls} pearls: {reason}"
            )[:INTERNAL_COMMENT_MAX_LENGTH],
        )
        t3.delete()
        ship.status = Ship.ShipStatus.T3_QUEUE
        ship.save()

    forget_pending_counts()
    record_audit(request, "t3_undo", target=f"Ship #{ship.id} ({ship.project.title})", metadata=snapshot)

    # They were DMed the payout, so they are DMed that it was taken back.
    owner_profile = getattr(owner, "hackclub_profile", None)
    run_in_background(
        send_slack_dm,
        f"The finalization of your project {project_link(ship.project)} has been undone, "
        f"and the {pearls} pearls it paid have been taken back. It's back in final review "
        f"and will be looked at again.",
        owner_profile.slack_id if owner_profile else "",
    )

    messages.success(
        request,
        f"Undid the T3 approval of {ship.project.title}: {pearls} pearls taken back, and it's back in the T3 queue.",
    )
    return safe_redirect_back(request)


@staff_member_required
@require_POST
@check_perms(COMMENT_PERMS)
@rate_limit("internal_comment", 2)
def add_internal_comment(request, ship_id):
    ship = get_object_or_404(
        Ship.objects.select_related("project", "project__owner", "project__owner__hackclub_profile"),
        id=ship_id,
    )
    text = request.POST.get("text", "").strip()

    if not text:
        messages.error(request, "An internal comment can't be empty.")
        return safe_redirect_back(request)

    if len(text) > INTERNAL_COMMENT_MAX_LENGTH:
        messages.error(request, f"Internal comment too long (max {INTERNAL_COMMENT_MAX_LENGTH} characters).")
        return safe_redirect_back(request)

    comment = InternalComment.objects.create(ship=ship, author=request.user, text=text)

    record_audit(request, "internal_comment", target=f"Ship #{ship.id} ({ship.project.title})", metadata={
        "ship_id": ship.id,
        "comment_id": comment.id,
        "project": ship.project.title,
    })

    messages.success(request, "Internal comment added.")
    return safe_redirect_back(request)

@staff_member_required
@require_POST
@check_perms(FLAG_PERMS)
def flag_project(request, project_id):
    """Flag a project for a closer look, or update the reason on its flag."""
    project = get_object_or_404(Project, id=project_id, deleted=False)
    reason = request.POST.get("reason", "").strip()

    if not reason:
        messages.error(request, "Say why the project is being flagged.")
        return safe_redirect_back(request)
    if len(reason) > FLAG_REASON_MAX_LENGTH:
        messages.error(request, f"Flag reason too long (max {FLAG_REASON_MAX_LENGTH} characters).")
        return safe_redirect_back(request)

    # Written as one update so a flag raised from two tabs at once can't leave
    # one reviewer's reason under the other's name.
    Project.objects.filter(pk=project.pk).update(
        flagged=True,
        flag_reason=reason,
        flagged_by=request.user,
        flagged_at=timezone.now(),
    )

    record_audit(request, "flag_project", target=f"Project #{project.id} ({project.title})", metadata={
        "project_id": project.id,
        "project": project.title,
        "reason": reason,
        "previous_reason": project.flag_reason if project.flagged else "",
    })

    # No message to the owner: a flag is a note between reviewers.
    messages.success(request, f"Flagged {project.title}.")
    return safe_redirect_back(request)

@staff_member_required
@require_POST
@check_perms(FLAG_PERMS)
def unflag_project(request, project_id):
    project = get_object_or_404(Project, id=project_id, deleted=False)
    if not project.flagged:
        messages.info(request, "That project isn't flagged.")
        return safe_redirect_back(request)

    Project.objects.filter(pk=project.pk).update(
        flagged=False, flag_reason="", flagged_by=None, flagged_at=None,
    )

    record_audit(request, "unflag_project", target=f"Project #{project.id} ({project.title})", metadata={
        "project_id": project.id,
        "project": project.title,
        # What the flag said, which the row no longer does.
        "reason": project.flag_reason,
        "flagged_by": project.flagged_by.username if project.flagged_by else "",
    })

    messages.success(request, f"Removed the flag on {project.title}.")
    return safe_redirect_back(request)

@staff_member_required
@require_POST
@check_perms(LOCK_PERMS)
def lock_project(request, project_id):
    project = get_object_or_404(Project, id=project_id, deleted=False)
    
    project.locked = True
    project.save()

    record_audit(request, "lock_project", target=f"Project #{project.id} ({project.title})", metadata={
        "project_id": project.id,
        "project": project.title,
        "owner": project.owner.username,
    })

    owner_profile = getattr(project.owner, "hackclub_profile", None)
    owner_slack_id = owner_profile.slack_id if owner_profile else ""
    if owner_slack_id:
        run_in_background(send_slack_dm, f"Your project <https://atlantis.hackclub.com/projects/{project_id}|{project.title}> has been locked.", owner_slack_id)

    return safe_redirect_back(request)

@staff_member_required
@require_POST
@check_perms(LOCK_PERMS)
def unlock_project(request, project_id):
    project = get_object_or_404(Project, id=project_id, deleted=False)
    
    project.locked = False
    project.save()

    record_audit(request, "unlock_project", target=f"Project #{project.id} ({project.title})", metadata={
        "project_id": project.id,
        "project": project.title,
        "owner": project.owner.username,
    })

    owner_profile = getattr(project.owner, "hackclub_profile", None)
    owner_slack_id = owner_profile.slack_id if owner_profile else ""
    if owner_slack_id:
        run_in_background(send_slack_dm, f"Your project <https://atlantis.hackclub.com/projects/{project_id}|{project.title}> has been unlocked.", owner_slack_id)

    return safe_redirect_back(request)
@staff_member_required
@require_POST
@check_perms(LOCK_PERMS)
def lock_projects(request):
    project_ids = []
    for raw_id in request.POST.getlist("project_ids"):
        try:
            project_ids.append(int(raw_id))
        except (ValueError, TypeError):
            continue

    if not project_ids:
        messages.error(request, "No projects selected")
        return safe_redirect_back(request)

    # The popup's "lock without DMing the owners" box.
    notify = request.POST.get("skip_dm") != "1"

    # Already-locked projects are left alone so their owners aren't told twice.
    projects = list(
        Project.objects.filter(id__in=project_ids, deleted=False, locked=False)
        .select_related("owner", "owner__hackclub_profile")
    )
    Project.objects.filter(id__in=[project.id for project in projects]).update(locked=True)

    # Same action as a single lock, so the audit log reads the same either way.
    record_audits(request, "lock_project", [
        (f"Project #{project.id} ({project.title})", {
            "project_id": project.id,
            "project": project.title,
            "owner": project.owner.username,
            "bulk": True,
            "batch_ids": project_ids,
            "owner_notified": notify,
        })
        for project in projects
    ])

    for project in projects:
        if not notify:
            continue
        owner_profile = getattr(project.owner, "hackclub_profile", None)
        owner_slack_id = owner_profile.slack_id if owner_profile else ""
        if owner_slack_id:
            run_in_background(send_slack_dm, f"Your project <https://atlantis.hackclub.com/projects/{project.id}|{project.title}> has been locked.", owner_slack_id)

    skipped = len(set(project_ids)) - len(projects)
    if projects:
        messages.success(request, f"Locked {len(projects)} project(s)" + ("" if notify else " without DMing the owners") + (f", skipped {skipped} already locked or missing" if skipped else ""))
    else:
        messages.info(request, "All selected projects were already locked or no longer exist")
    return safe_redirect_back(request)


@staff_member_required
@check_perms(T1_VIEW_PERMS)
def review_printables_file(request, upload_id, name=""):
    """An owner's uploaded copy of one of their Printables files, for the
    review pages' download links and file viewer, under the name it has on
    Printables. Refused once the stored listing (which opening a review page
    refreshes) shows a different version of the file, or no such file."""
    upload = get_object_or_404(PrintablesUpload.objects.select_related("project"), id=upload_id)
    model_id = printables_model_id(upload.project.printablesUrl)
    listing = PrintablesListing.objects.filter(model_id=model_id).first() if model_id else None
    if listing is not None and [upload.printables_file_id, upload.etag] not in listing.files:
        raise Http404("That copy no longer matches the file on Printables.")
    if request.method == "HEAD":
        response = HttpResponse(content_type="application/octet-stream")
        response["Content-Length"] = str(upload.size)
    else:
        try:
            file = default_storage.open(upload.storage_key)
            file.read(1)
            file.seek(0)
        except Exception:
            raise Http404
        response = FileResponse(
            file, as_attachment=True, filename=upload.name, content_type="application/octet-stream",
        )
    # Never rendered, whatever it holds; kept briefly by this browser only.
    response["Content-Security-Policy"] = "default-src 'none'; sandbox"
    response["Cache-Control"] = "private, max-age=3600"
    return response
