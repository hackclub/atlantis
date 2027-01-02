from datetime import timedelta

from django.contrib import messages
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.contrib.auth.decorators import login_required
from django.template.loader import render_to_string
from django.utils import timezone
from django.views.decorators.http import require_POST

from ... import challenge, weeks
from ...models import BoostCodeword, MakeupDeferral, QueueBoost
from ..helpers import rate_limit


def index(request):
    return render(request, "atlantis_site/home.html")


def challenge_context(user):
    """What the deck's streak panel needs, shared with anywhere else showing it.

    The deadline goes out as an ISO instant rather than a number of seconds
    left: a page can sit open for hours, and a countdown ticking down from a
    figure baked in at render time would drift away from the real one. The
    browser subtracts from its own clock instead.
    """
    state = challenge.standing(user)
    live = state.current
    now = timezone.now()
    unshipped = challenge.unshipped_minutes(user, state.extension_days) if state.started else 0
    # The last minute anything can be shipped, as the deck words a deadline.
    prep_extra = challenge.prep_extension_days(user)
    closes_at = weeks.shipping_closes_at(state.extension_days, prep_extra)
    shipping_closes = (
        (closes_at - timedelta(seconds=1))
        .astimezone(weeks.zone()).strftime("%a %b %-d, %-I:%M %p")
    )

    return {
        "standing": state,
        "week": live,
        # The week's own deadline, which for someone with an extension on
        # the last week is later than everyone else's.
        "week_deadline": live.deadline.isoformat() if live else "",
        "weekly_hours": weeks.WEEKLY_HOURS,
        "printer_hours_total": weeks.printer_hours(),
        "program_starts": weeks.starts_at().isoformat(),
        "dropped_reason": challenge.elimination_reason(user, state=state),
        # During the prep weeks after the program, when they end.
        "post_prep_ends": shipping_closes if weeks.is_post_prep(now, prep_extra) else "",
        # The shipped panel: the forty hours passing is judged on, and what's
        # logged inside the weeks but not shipped yet, which shipping would add.
        "unshipped_minutes": unshipped,
        "unshipped_display": challenge.format_minutes(unshipped),
        "shipping_closes": shipping_closes,
        "shipping_open": now < closes_at,
        "week_count": weeks.week_count(),
    }


@login_required
def dashboard(request):
    profile = request.user.hackclub_profile
    return render(request, "atlantis_site/dashboard.html", {
        "profile": profile,
        **challenge_context(request.user),
    })


@login_required
@require_POST
def defer_makeup(request):
    """Choose whether this week's deflations are made up this week or next.

    Only the week in progress can be changed, and only to the week straight
    after it: a closed week's bar is settled, and makeup pushed further than
    one week would just pile up at the end.
    """
    week = challenge.standing(request.user).current
    if week is None or not week.can_defer_makeup:
        messages.error(request, "There's no makeup this week you can move.")
        return redirect("dashboard")

    if request.POST.get("when") == "next":
        MakeupDeferral.objects.get_or_create(user=request.user, week_index=week.index)
        # Only what this week hasn't already made up moves, so ask again.
        moved = challenge.standing(request.user).current
        messages.success(
            request,
            f"{moved.deferred_makeup_display} of makeup moved to week {week.index + 1}."
            if moved.deferred_makeup_minutes else
            f"You've already made up this week's {week.own_makeup_display}, so nothing moves.",
        )
    else:
        MakeupDeferral.objects.filter(user=request.user, week_index=week.index).delete()
        messages.success(request, f"{week.own_makeup_display} of makeup is due this week.")
    return redirect("dashboard")


@login_required
@require_POST
@rate_limit("redeem_codeword", 1, json=True)
def redeem_codeword(request):
    """Answer the monocle's pop-up with the form's next state, which
    atlantis.js swaps in. The right word boosts the user's projects on the
    review desks (QueueBoost), once: after that the dashboard drops the
    monocle, and sending it again from a page still open changes nothing."""
    word = BoostCodeword.objects.values_list("word", flat=True).first()
    if not word or request.POST.get("codeword", "").strip().lower() != word.lower():
        result = "wrong"
    else:
        boost, _ = QueueBoost.objects.get_or_create(user=request.user)
        # A boost removed for good can't be redeemed from a page still open.
        result = "wrong" if boost.removed_at else "boosted"
    return JsonResponse({
        "ok": True,
        "html": render_to_string("atlantis_site/_codeword_form.html", {"result": result}, request),
    })
