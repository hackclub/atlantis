"""Organizers acting on the site as one of its users.

An organizer starts it from the users page with a reason. Their own sign-in is
left alone: the session only gains a note of who they are acting as and why,
and this middleware swaps that user into request.user for the length of each
request. Stopping drops the note, and they are back where they were without
signing in again.

Everything the user could do, the organizer can do as them, staff permissions
included: what they create, decide or buy is theirs, exactly as if they had
done it. So every write made this way is audit-logged under the organizer's
own name, with the user and the reason, alongside the start and the end.

Only organizers can start it, and it lapses after MAX_DURATION. Each request
checks again, so taking away an organizer's group ends it on the next page
load.
"""

from datetime import timedelta

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.urls import resolve, Resolver404
from django.utils import timezone
from django.utils.dateparse import parse_datetime

SESSION_KEY = "impersonation"
MAX_DURATION = timedelta(hours=1)
REASON_MAX_LENGTH = 500
ORGANIZER_PERM = "atlantis_site.organizer"
SAFE_METHODS = ("GET", "HEAD", "OPTIONS")
# POSTs that aren't anything done as the user: ending it (logged on their own)
# and the review desk's keep-alive, which fires every few seconds.
UNLOGGED_VIEWS = {"stop_impersonation", "logout", "review_heartbeat"}


def can_impersonate(user):
    return user.is_authenticated and user.has_perm(ORGANIZER_PERM)


def refusal(impersonator, target):
    """Why `impersonator` may not act as `target`, or None."""
    if not can_impersonate(impersonator):
        return "Only organizers can impersonate users."
    if target.pk == impersonator.pk:
        return "You can't impersonate yourself."
    return None


def start(request, target, reason):
    request.session[SESSION_KEY] = {
        "user_id": target.pk,
        "reason": reason,
        "started_at": timezone.now().isoformat(),
    }


def end(request, ended_by):
    """Drop the session's impersonation and log why. The caller has put the
    organizer back in request.user, so the entry is under their name."""
    from .views.helpers import record_audit

    state = request.session.pop(SESSION_KEY, None)
    if not state:
        return
    started_at = parse_datetime(state.get("started_at") or "")
    record_audit(request, "stop_impersonation", target=f"User #{state.get('user_id')}", metadata={
        "user_id": state.get("user_id"),
        "reason": state.get("reason", ""),
        "ended_by": ended_by,
        "seconds": int((timezone.now() - started_at).total_seconds()) if started_at else None,
    })


def _view_name(path):
    try:
        return resolve(path).url_name
    except Resolver404:
        return None


class ImpersonationMiddleware:
    """Swaps the impersonated user into request.user, and logs their writes.

    Behind the auth, ban and presence middleware, so those see the organizer:
    the ban screen isn't theirs to get, and the visit is theirs, not the
    user's, so it mustn't count towards the user's activity.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        state = request.session.get(SESSION_KEY)
        if not state:
            return self.get_response(request)

        impersonator = request.user
        target = get_user_model().objects.filter(pk=state.get("user_id")).first()
        started_at = parse_datetime(state.get("started_at") or "")
        if target is None or refusal(impersonator, target):
            if impersonator.is_authenticated:
                end(request, "no_longer_allowed")
            else:
                request.session.pop(SESSION_KEY, None)
            return self.get_response(request)
        if started_at is None or timezone.now() - started_at > MAX_DURATION:
            end(request, "expired")
            messages.info(request, "Impersonation ended after an hour. Start it again if you still need it.")
            return self.get_response(request)

        if request.method not in SAFE_METHODS and _view_name(request.path_info) not in UNLOGGED_VIEWS:
            # Logged before the view runs, with request.user still the
            # organizer: a write that fails or 500s was still attempted.
            from .views.helpers import record_audit
            record_audit(request, "impersonated_request", target=f"User #{target.pk}", metadata={
                "user_id": target.pk,
                "reason": state.get("reason", ""),
            })

        request.user = target
        request.impersonator = impersonator
        request.impersonation = state
        try:
            return self.get_response(request)
        finally:
            request.user = impersonator
