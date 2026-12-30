from authlib.integrations.base_client.errors import OAuthError
from django.contrib import messages
from django.shortcuts import redirect
from django.contrib.auth import login, logout, get_user_model
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from ... import airtable, impersonation
from ...models import Profile
from ...crypto import encrypt_token
from ...hca import extract_verification, oauth, storable_token
from ..helpers import slack_client, rate_limit, fit, invite_to_autojoin_channels_in_background

import os

FORCE_REAUTH_COOKIE = "hca_force_reauth"
# Where to land after signing in, when the page that started it asked to
# come back. Kept in the session across the trip to HCA.
NEXT_SESSION_KEY = "login_next"


def _local_next(request, raw):
    """`raw` if it is a path on this site, else None: never another host,
    so a link can't use the sign-in to send someone elsewhere."""
    if raw and raw.startswith("/") and not raw.startswith("//") and url_has_allowed_host_and_scheme(
            raw, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        return raw
    return None

@require_POST
@rate_limit("login", 2)
def login_view(request):
    next_path = _local_next(request, request.POST.get("next", ""))
    if request.user.is_authenticated:
        return redirect(next_path or "dashboard")
    if next_path:
        request.session[NEXT_SESSION_KEY] = next_path
    else:
        request.session.pop(NEXT_SESSION_KEY, None)

    redirect_uri = os.environ["HCA_CALLBACK_URI"]

    authorize_kwargs = {}
    if request.COOKIES.get(FORCE_REAUTH_COOKIE) == "1":
        authorize_kwargs["prompt"] = "login"

    response = oauth.hackclub.authorize_redirect(request, redirect_uri, **authorize_kwargs)
    response.delete_cookie(FORCE_REAUTH_COOKIE)
    return response

def auth_callback(request):
    try:
        token = oauth.hackclub.authorize_access_token(request)
    except OAuthError:
        # No sign-in to finish: the callback was reloaded or reopened after
        # its state was used up, reached without one (a HEAD, an OPTIONS, a
        # bookmark), or HCA sent back an error such as access_denied. Each
        # was a 500; send them where a fresh sign-in starts instead.
        return redirect("dashboard" if request.user.is_authenticated else "/")

    userinfo = token.get("userinfo")
    
    if not userinfo:
        userinfo = oauth.hackclub.userinfo(token=token)

    email = userinfo.get("email", "hackclubber@example.com")
    name = userinfo.get("name", "")
    sub = userinfo.get("sub")
    if not sub:
        # Nothing to key an account on. Better a trip back to the front page
        # than an AttributeError on the next line.
        return redirect("/")
    clean_sub = sub.replace("!", "_")
    slack_id = userinfo.get("slack_id", "")
    verification_status, ysws_eligible = extract_verification(userinfo)

    user_model = get_user_model()
    user, created = user_model.objects.get_or_create(
        username=fit(clean_sub, user_model, "username"),
        defaults={
            "email": fit(email, user_model, "email"),
            "first_name": fit(userinfo.get("given_name", ""), user_model, "first_name"),
            "last_name": fit(userinfo.get("family_name", ""), user_model, "last_name"),
        },
    )  

    # Bound before the branch, not inside it: an identity with no Slack id
    # never entered it, and the defaults block below read two names that were
    # never assigned — a NameError, which is a 500 on somebody's login.
    display_name = name
    avatar_url = os.environ.get("DEFAULT_PFP", "")
    slack_tz = ""

    if slack_id:
        try:
            slack_user = slack_client.users_info(user=slack_id)["user"]
            slack_profile = slack_user["profile"]

            display_name = (
                slack_profile.get("display_name")
                or slack_profile.get("real_name")
                or name
            )
            avatar_url = slack_profile.get("image_512") or avatar_url
            # Where the daily review streak's midnight falls for them
            # (daily_streak.py). Refreshed every login, so it follows
            # somebody who moves.
            slack_tz = slack_user.get("tz") or ""

        except Exception as e:
            print("Slack profile fetch failed", e)

    # Trimmed rather than validated: none of this is ours to bounce a form
    # over — it is what HCA and Slack call this person — and a name longer than
    # its column is a DataError that would lock them out of the site entirely.
    defaults = {
        "verification_status": fit(verification_status, Profile, "verification_status"),
        "ysws_eligible": ysws_eligible,
        "slack_id": fit(slack_id, Profile, "slack_id"),
        "slack_username": fit(display_name, Profile, "slack_username"),
        "slack_pfp_url": fit(avatar_url, Profile, "slack_pfp_url"),
    }

    # Only when Slack said: a failed lookup leaves the zone we already had.
    if slack_tz:
        defaults["timezone"] = fit(slack_tz, Profile, "timezone")

    stored_token = storable_token(token)
    if stored_token:
        defaults["encrypted_hca_token"] = encrypt_token(stored_token)

    Profile.objects.update_or_create(
        user=user,
        defaults=defaults,
    )

    if created and airtable.emails_configured():
        contact = airtable.email_contact(user, fallback_name=name)
        if contact:
            airtable.upsert_emails_in_background([contact], f"signup for user #{user.id}")

    if created and slack_id:
        invite_to_autojoin_channels_in_background([slack_id], f"signup for user #{user.id}")

    next_path = _local_next(request, request.session.pop(NEXT_SESSION_KEY, ""))
    login(request, user)
    response = redirect(next_path or "dashboard")
    response.delete_cookie(FORCE_REAUTH_COOKIE)
    return response

@require_POST
def logout_view(request):
    response = redirect("/")
    response.set_cookie(FORCE_REAUTH_COOKIE, "1", max_age=60 * 60 * 24, samesite="Lax")

    # Signing out signs the organizer out, so the impersonation ends with it
    # and is logged as ending, rather than vanishing with the session.
    impersonator = getattr(request, "impersonator", None)
    if impersonator:
        request.user = impersonator
        impersonation.end(request, "logout")

    logout(request)
    
    return response

@require_POST
def stop_impersonation(request):
    """Back to being the organizer. Not behind the staff checks: while
    impersonating, request.user is the user being viewed."""
    impersonator = getattr(request, "impersonator", None)
    if not impersonator:
        return redirect("dashboard")
    request.user = impersonator
    impersonation.end(request, "organizer")
    messages.success(request, "Stopped impersonating.")
    return redirect("users")