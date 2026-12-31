import json
from collections import Counter, defaultdict
from datetime import datetime, time, timedelta

from django.core.serializers.json import DjangoJSONEncoder
from django.http import Http404
from django.shortcuts import get_object_or_404, render
from django.conf import settings
from django.db.models import Count, Sum, Avg, Q
from django.db.models.functions import TruncDate, TruncWeek
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.utils import timezone
from django.utils.dateparse import parse_date

from ...models import (
    ActiveDay,
    AirtableSubmission,
    AuditLog,
    Permissions,
    Profile,
    Project,
    Ship,
    Journal,
    T1,
    T2,
    T3,
    Item,
    MetricsSnapshot,
    Order,
    SaverCredit,
    Timelapse,
    PAYOUT_MULTIPLIER_DEFAULT,
    detect_editor,
)
from ... import challenge, weeks
from ...returned import return_dms_on
from .review import T1_DECIDE_PERMS, T2_DECIDE_PERMS
from ..helpers import (
    add_bars,
    approved_minutes_for_journals,
    check_perms,
    display_name,
    format_minutes,
    layers_for_minutes,
    payable_minutes_by_ship,
    reviewer_leaderboard,
    split_t2_deductions,
    timelapse_cleared_ships,
    tracked_minutes_for_journals,
    staff_member_required,
)

# How recently a user has to have been seen to count as here *now*. Presence is
# written at most once a minute per user (see presence.py), so this is
# comfortably wider than the staleness that introduces.
ACTIVE_NOW_WINDOW = timedelta(minutes=5)

# The weekly minimum each review desk asks of its reviewers, highest desk
# first. A reviewer only owes the first one they hold. The timelapse goal is in
# minutes of footage signed off; the others are reviews written.
REVIEW_QUOTAS = [
    {"key": "t2", "perm": "t2_review", "label": "T2", "goal": 10},
    {"key": "t1", "perm": "t1_review", "label": "T1", "goal": 10},
    {"key": "lapse", "perm": "timelapse_review", "label": "Timelapse", "goal": 10 * 60},
]

# Who no desk asks a minimum of, whatever else they hold.
QUOTA_EXEMPT = {"baller", "organizer"}

# The window every "per day" average on this page is taken over, and the one
# the 30-day totals are cut to.
WINDOW_DAYS = 30

# The shorter window, for the averages that should react to this week rather
# than to the trailing month.
SHORT_WINDOW_DAYS = 7

# The buckets the "this week so far" chart sorts people still in into, as
# (label, upper bound in minutes, exclusive). The last is open-ended, and is
# exactly the people who are done.
STREAK_BUCKETS = [
    ("Nothing yet", 1),
    ("Under 1h", 60),
    ("1-2h", 120),
    ("2-3h", 180),
    ("3-4h", 240),
    ("4-5h", weeks.WEEKLY_MINUTES),
    ("Done (5h+)", None),
]

# How many days the daily bar charts go back. Short enough that each bar is
# still readable in a column of them.
TREND_DAYS = 14

# How many calendar weeks (Mon-Sun, this one included) the weekly builders
# chart goes back — enough to see a drop-off across the challenge.
TREND_WEEKS = 8

# The days the review queues' rates (resubmissions, reviews, and where reviews
# send ships) are measured over to forecast when each empties: recent enough
# to follow a change of pace, long enough to ride out a weekend.
QUEUE_TREND_DAYS = 14

# How far past today the queue chart draws its forecast. A date further out
# than this is still given, just not drawn, so it can't squash the history.
QUEUE_PROJECTION_DAYS = 45

# How far ahead the queue forecast runs before calling a queue "not emptying".
QUEUE_FORECAST_HORIZON_DAYS = 365

# One colour per line on the trend charts (queue tier or baller), reused past
# the eighth.
SERIES_COLORS = [
    "#2a78d6", "#0ca30c", "#d98b00", "#d03b3b",
    "#7b4bd6", "#0f9c9c", "#c2459a", "#6b6a65",
]


def _pct(part, whole):
    return round(part / whole * 100, 1) if whole else 0.0


def _hours(minutes):
    """Minutes as the hours figure the stat cards are read in."""
    return round((minutes or 0) / 60, 1)


def _avg(total, count):
    return round(total / count, 1) if count else 0.0


def _submitted_minutes_by_ship(ships):
    """{ship id: minutes its Airtable record carries} for `ships`.

    The approving T3's airtable_time, picked the way submissions.approving_t3
    picks it (the latest approval, else the latest T3 of any kind), in one
    query rather than one per ship. A ship with no T3 at all submits nothing.
    """
    picked = {}
    for ship_id, decision, minutes in (
        T3.objects.filter(ship__in=ships)
        .order_by("id").values_list("ship_id", "decision", "airtable_time")
    ):
        approved = decision == T3.Decision.APPROVE
        if approved or not picked.get(ship_id, (False,))[0]:
            picked[ship_id] = (approved, minutes or 0)
    return {ship_id: minutes for ship_id, (_approved, minutes) in picked.items()}


def _projected_airtable_minutes(ships):
    """{ship id: what it would send Airtable} for `ships`, if every one of them
    passed review as it stands: the minutes the T3 form prefills, the ship's
    approved payable time less what its T2 passes deducted (see
    split_t2_deductions). A ship T2 hasn't seen yet has nothing deducted, so
    it is counted at its approved time.
    """
    reviews = {}
    for ship_id, *review in (
        T2.objects.filter(ship__in=ships).order_by("reviewed_at", "id")
        .values_list("ship_id", "decision", "deductions", "keeps_deduction")
    ):
        reviews.setdefault(ship_id, []).append(review)
    deductions = {ship_id: sum(split_t2_deductions(rows)) for ship_id, rows in reviews.items()}
    return {
        ship_id: max(minutes - deductions.get(ship_id, 0), 0)
        for ship_id, minutes in payable_minutes_by_ship(ships).items()
    }


def _daily_rows(counts, days, today, value=lambda n: n):
    """One chart row per day in the window, oldest first, gaps filled with zero.

    `counts` maps date -> raw number. Days nobody did anything on are absent
    from any aggregate query, and a chart that simply skipped them would draw a
    quiet week as a busy one.
    """
    return add_bars([
        {"label": day.strftime("%b %-d"), "value": value(counts.get(day, 0))}
        for day in (today - timedelta(days=offset) for offset in range(days - 1, -1, -1))
    ])


def _permission_holders():
    """Every (user id, codename) pair for the custom permissions.

    Counted off the grants themselves, through a group or given directly, so
    someone in two groups that both carry T1 review holds it once. A
    superuser's implicit everything isn't counted: it would add them to every
    role without them doing any of the jobs.
    """
    user_model = get_user_model()
    perms = Permission.objects.filter(content_type__app_label="atlantis_site")
    return set(
        user_model.objects.filter(groups__permissions__in=perms)
        .values_list("id", "groups__permissions__codename")
    ) | set(
        user_model.objects.filter(user_permissions__in=perms)
        .values_list("id", "user_permissions__codename")
    )


def _role_counts(holders):
    """How many people hold each of the custom permissions, in the order the
    model lists them. `holders` is what _permission_holders returned."""
    counts = Counter(codename for _, codename in holders)
    return [
        {"codename": codename, "name": codename.replace("_", " "), "description": description, "count": counts[codename]}
        for codename, description in Permissions._meta.permissions
    ]


def _behind_on_quota(now, holders):
    """The reviewers who haven't done their weekly minimum yet, as chart rows.

    Each reviewer owes the minimum for the highest desk they've unlocked and
    only that one: T2 beats T1 beats timelapse. Ballers owe nothing, and nor do
    organizers, who hold every permission without sitting on any desk. The week
    is the same one the "this week" reviewer boards count over. `holders` is
    what _permission_holders returned.
    """
    week_start, _ = weeks.current_week_bounds(now)
    codenames_by_user = {}
    for user_id, codename in holders:
        codenames_by_user.setdefault(user_id, set()).add(codename)

    desk_for = {}
    for user_id, codenames in codenames_by_user.items():
        if codenames & QUOTA_EXEMPT:
            continue
        desk = next((desk for desk in REVIEW_QUOTAS if desk["perm"] in codenames), None)
        if desk:
            desk_for[user_id] = desk

    User = get_user_model()
    reviewers = (
        User.objects.filter(pk__in=desk_for, is_active=True)
        .select_related("hackclub_profile")
        .annotate(
            t1=Count("t1_reviews", filter=Q(t1_reviews__reviewed_at__gte=week_start), distinct=True),
            t2=Count("t2_reviews", filter=Q(t2_reviews__reviewed_at__gte=week_start), distinct=True),
        )
    )
    # Summed on its own query: joined onto the counts above, every footage row
    # would multiply the review rows and the other way round.
    lapse_seconds = dict(
        User.objects.filter(pk__in=desk_for)
        .annotate(n=Sum(
            "timelapse_reviews__journal__timelapses__tracked_seconds",
            filter=Q(timelapse_reviews__reviewed_at__gte=week_start),
        ))
        .values_list("pk", "n")
    )

    rows = []
    for user in reviewers:
        desk = desk_for[user.pk]
        if desk["key"] == "lapse":
            done = (lapse_seconds.get(user.pk) or 0) // 60
            value = f"{format_minutes(done)} / {desk['goal'] // 60}h"
        else:
            done = getattr(user, desk["key"])
            value = f"{done} / {desk['goal']}"
        if done >= desk["goal"]:
            continue
        rows.append({
            "label": f"{display_name(user)} · {desk['label']}",
            "value": value,
            "desk": desk["label"],
            "bar": _pct(done, desk["goal"]),
        })
    order = [desk["label"] for desk in REVIEW_QUOTAS]
    rows.sort(key=lambda row: (order.index(row["desk"]), row["bar"], row["label"].lower()))
    return rows


def _week_elapsed(index, now):
    """How far through week `index` `now` is, 0-1."""
    start, end = weeks.week_bounds(index)
    return min(max((now - start) / (end - start), 0.0), 1.0)


def build_streak_stats(now):
    """Where the field stands in the weekly challenge.

    Counted over challenge.standings(), so a participant is anyone who has
    logged time or held a saver — not every account on the site. "Behind
    pace" is the dropping-out forecast: someone whose hours so far, carried on
    at the same rate to Sunday midnight, come up short of the five.
    """
    standings = challenge.standings(now)
    field = list(standings.values())
    still_in = [s for s in field if not s.eliminated]
    still_in_ids = [owner for owner, s in standings.items() if not s.eliminated]
    live_index = weeks.current_week(now)

    # What the people still in have built: their projects, deleted ones left
    # out, and how many of those have gone out in a ship at all, whatever
    # review made of it — the same "shipped" the funnel counts.
    their_projects = Project.objects.filter(owner_id__in=still_in_ids, deleted=False)
    still_in_projects = their_projects.count()
    still_in_shipped = their_projects.filter(ships__isnull=False).distinct().count()

    stats = {
        "started": weeks.has_started(now),
        "ended": weeks.has_ended(now),
        "participants": len(field),
        "still_in": len(still_in),
        "out": len(field) - len(still_in),
        "survival_rate": _pct(len(still_in), len(field)),
        "live_week": live_index,
        "live_label": weeks.week_label(live_index) if live_index else "",
        "weekly_hours": weeks.WEEKLY_HOURS,
        "printer_unlocked": sum(1 for s in still_in if s.printer_unlocked),
        "passed": sum(1 for s in still_in if s.passed),
        "printer_hours": weeks.printer_hours(),
        "still_in_projects": still_in_projects,
        "still_in_shipped": still_in_shipped,
        "avg_projects_still_in": _avg(still_in_projects, len(still_in)),
        "avg_shipped_still_in": _avg(still_in_shipped, len(still_in)),
    }

    # Weeks that closed short on logged time and were met anyway: savers,
    # bought or granted, or an organizer's pass.
    stats["weeks_rescued"] = sum(
        1 for s in field for w in s.weeks
        if w.closed and w.met and w.tracked_minutes < weeks.WEEKLY_MINUTES
    )

    closed = weeks.closed_weeks(now)
    stats["survived_by_week"] = add_bars([
        {
            "label": f"Week {index}",
            "value": sum(1 for s in field if s.weeks[index - 1].met),
            "sub": f"{sum(1 for s in field if s.weeks[index - 1].missed)} missed",
        }
        for index in closed
    ])

    # Who actually logged the week's hours themselves, week by week, the live
    # one included. Logged time only: a saver keeps someone in the program,
    # but it isn't five hours of work, and an average padded with bought
    # hours would say people built more than they did. Counted over the
    # whole field, so someone who has since dropped out still counts for the
    # weeks they did complete.
    started = closed + ([live_index] if live_index else [])
    completed_rows = []
    for index in started:
        completers = [
            s.weeks[index - 1].tracked_minutes for s in field
            if s.weeks[index - 1].tracked_minutes >= weeks.WEEKLY_MINUTES
        ]
        average = sum(completers) / len(completers) if completers else 0
        completed_rows.append({
            "label": f"Week {index}",
            "value": len(completers),
            "sub": (
                f"avg {format_minutes(average)}" if completers else "nobody yet"
            ) + (" so far" if index == live_index else ""),
            "average_minutes": average,
        })
    stats["completed_by_week"] = add_bars(completed_rows)

    if live_index is None:
        return stats

    elapsed = _week_elapsed(live_index, now)
    live = [s.current for s in still_in]
    done = [w for w in live if w.met]
    short = [w for w in live if not w.met]
    # Credited so far against the share of the five the elapsed part of the
    # week asks for: level with the clock is on pace, below it is not.
    behind = [w for w in short if w.credited_minutes < elapsed * weeks.WEEKLY_MINUTES]
    shortfall = sum(w.shortfall_minutes for w in short)

    counts = [0] * len(STREAK_BUCKETS)
    for w in live:
        for i, (_label, bound) in enumerate(STREAK_BUCKETS):
            if bound is None or w.credited_minutes < bound:
                counts[i] += 1
                break

    stats.update({
        "done": len(done),
        "done_rate": _pct(len(done), len(live)),
        "short": len(short),
        "on_pace": len(short) - len(behind),
        "behind_pace": len(behind),
        "behind_rate": _pct(len(behind), len(live)),
        "nothing_yet": sum(1 for w in live if not w.credited_minutes),
        "elapsed_pct": round(elapsed * 100),
        "pace_display": format_minutes(elapsed * weeks.WEEKLY_MINUTES),
        # Formatted here rather than in the template: a snapshot stores this
        # as JSON, and a datetime would come back a string |date can't read.
        "deadline_display": weeks.deadline(live_index).astimezone(weeks.zone()).strftime("%a %b %-d, %-I:%M%p ET"),
        "shortfall_hours": _hours(shortfall),
        "avg_shortfall_display": format_minutes(shortfall / len(short) if short else 0),
        "avg_credited_display": format_minutes(
            sum(w.credited_minutes for w in live) / len(live) if live else 0
        ),
        "saver_hours_this_week": SaverCredit.objects.filter(week_index=live_index).count(),
        # The same figure the chart's live row carries, as a card.
        "completed_this_week": completed_rows[-1]["value"],
        "avg_completed_display": format_minutes(completed_rows[-1]["average_minutes"]),
        "this_week": add_bars([
            {"label": label, "value": count}
            for (label, _bound), count in zip(STREAK_BUCKETS, counts)
        ]),
    })

    # Grace weeks are judged as a pair, which "done" can't show: in the
    # second week it counts five in that week alone, even from someone still
    # short on the first. While a pair is live, count who has the whole pair
    # settled — both weeks met, which comes to the ten between them or an
    # organizer's pass. Gone once the pair has closed.
    grace = weeks.grace_pair(live_index)
    if grace:
        secured = sum(1 for s in still_in if all(s.weeks[i - 1].met for i in grace))
        stats.update({
            "grace_live": True,
            "grace_label": " & ".join(str(index) for index in grace),
            "grace_hours": weeks.grace_minutes(live_index) // 60,
            "grace_secured": secured,
            "grace_secured_rate": _pct(secured, len(still_in)),
        })
    return stats


def _resubmitted_at(sent_back, before, lapse_times):
    """When a ship sent back for changes came back to the queue.

    Nothing records the resubmission itself. Its newest lapse is the best
    evidence: resubmitting sweeps the owner's new lapses onto the ship, so it
    went back no earlier than the last of them. With no lapse logged after the
    change request, it is counted back from the request.
    """
    return max([sent_back] + [t for t in lapse_times if sent_back < t <= before])


# The review queues, in the order the queue chart lists them, with the ship
# status each one is.
QUEUE_TIERS = [
    ("t1", "T1", Ship.ShipStatus.T1_QUEUE),
    ("t2", "T2", Ship.ShipStatus.T2_QUEUE),
    ("t3", "T3", Ship.ShipStatus.T3_QUEUE),
]

# Where each tier's review decision sends a ship: the queue it moves to, or
# None when it leaves the queues (rejected, sent back for changes, or finalized).
REVIEW_MOVES = {
    "t1": lambda approved: "t2" if approved else None,
    "t2": {T2.Decision.APPROVE: "t3", T2.Decision.RETURN_T1: "t1", T2.Decision.CHANGES: None}.get,
    "t3": {T3.Decision.APPROVE: None, T3.Decision.RETURN_T1: "t1", T3.Decision.RETURN_T2: "t2"}.get,
}


def _queue_spans(now):
    """Each ship's path through the T1, T2 and T3 queues, rebuilt from the
    review rows, as (spans, reviews):

    - spans [(tier, entered, left or None)]: each stretch a ship spent waiting
      in one queue;
    - reviews [(when, tier reviewed, tier it moved to or None)]: every review
      decision, None meaning it took the ship out of the queues;

    A ship joins T1 when it is made. Each review then moves it the way its
    decision moved the ship: on to the next tier, back to an earlier one, or
    out of the queues altogether (a T1 rejection or request for changes, a T2
    request for changes, a T3 approval). A ship sent back for changes rejoins
    T1 when it is resubmitted. A rolled-back review deletes its row, so it
    drops out of the history as it dropped out of the queue. Where the rows run
    out, the ship's status has the last word.
    """
    events = defaultdict(list)  # ship id -> [(when, tier reviewed, tier it moves to)]
    for tier, model, field in (("t1", T1, "approved"), ("t2", T2, "decision"), ("t3", T3, "decision")):
        for ship_id, at, decision in model.objects.filter(reviewed_at__lte=now).values_list("ship_id", "reviewed_at", field):
            events[ship_id].append((at, tier, REVIEW_MOVES[tier](decision)))
    lapses = defaultdict(list)
    for ship_id, at in Journal.objects.filter(ship__isnull=False).values_list("ship_id", "created_at"):
        lapses[ship_id].append(at)
    tier_for_status = {status: key for key, _label, status in QUEUE_TIERS}

    spans = []
    for ship_id, created_at, status in Ship.objects.filter(created_at__lte=now).values_list("id", "created_at", "status"):
        tier, entered, left, last = "t1", created_at, None, created_at
        for at, _reviewed, moves_to in sorted(events[ship_id]):
            if tier is None:
                tier, entered = "t1", _resubmitted_at(left, at, lapses[ship_id])
            spans.append((tier, entered, at))
            tier, entered, left, last = moves_to, at, at, at
        expected = tier_for_status.get(status)
        if expected is None:
            if tier is not None:
                # Left the queues some way no review recorded: as of its last one.
                spans.append((tier, entered, last))
        elif tier is None:
            entered = _resubmitted_at(left, now, lapses[ship_id])
            spans.append((expected, entered, None))
        elif tier == expected:
            spans.append((tier, entered, None))
        else:
            spans.append((tier, entered, last))
            spans.append((expected, last, None))
    reviews = [event for ship_events in events.values() for event in ship_events]
    return spans, reviews


def _end_of_day_counts(spans, days, now):
    """How many of `spans` [(entered, left or None)] were open at the end of
    each of `days`, today's at `now`."""
    changes = sorted(
        [(entered, 1) for entered, _ in spans]
        + [(left, -1) for _, left in spans if left is not None]
    )
    zone = timezone.get_current_timezone()
    values, size, i = [], 0, 0
    for day in days:
        cutoff = min(datetime.combine(day + timedelta(days=1), time.min, tzinfo=zone), now)
        # A ship counts at the cutoff if it entered before it and hadn't left.
        while i < len(changes) and changes[i][0] < cutoff:
            size += changes[i][1]
            i += 1
        values.append(size)
    return values


def _queue_rates(reviews, now, since):
    """Each tier's recent pace: reviews a day and the share of them that
    approved the ship on, over the QUEUE_TREND_DAYS before `now` (or since
    `since`, the first ship, when the queues are younger than that).

    Every ship is assumed to be reviewed until it passes, so it takes
    1 / approval rate reviews, and the tier clears reviewed x approval ships
    a day.
    """
    start = max(now - timedelta(days=QUEUE_TREND_DAYS), since)
    days = max((now - start) / timedelta(days=1), 1)
    order = [key for key, _name, _status in QUEUE_TIERS]
    reviewed, approved = Counter(), Counter()
    for at, tier, moves_to in reviews:
        if start < at <= now:
            reviewed[tier] += 1
            # A pass: on to the next queue, or out of T3 finalized.
            if (moves_to is None) if tier == "t3" else (moves_to and order.index(moves_to) > order.index(tier)):
                approved[tier] += 1
    return {
        tier: {
            "reviewed": reviewed[tier] / days,
            "approval": approved[tier] / reviewed[tier] if reviewed[tier] else 0.0,
            "cleared": approved[tier] / days,
        }
        for tier in order
    }


def _simulate_queues(current, rates):
    """The queues day by day from `current` ({tier: size}), with no new ships.

    Each day T1 passes on up to its cleared rate into T2, then T2 into T3,
    then T3 finalizes up to its rate. Returns [{tier: size}], one per day
    from tomorrow.
    """
    order = [key for key, _name, _status in QUEUE_TIERS]
    queue = dict(current)
    days = []
    for _ in range(QUEUE_FORECAST_HORIZON_DAYS):
        for index, tier in enumerate(order):
            done = min(queue[tier], rates[tier]["cleared"])
            queue[tier] -= done
            if index + 1 < len(order):
                queue[order[index + 1]] += done
        days.append(dict(queue))
    return days


def _forecast(index, name, current, projected, rates, today):
    """The forecast line under the chart for one queue, and how many days off
    it empties (None if not within the horizon). "Empty" is under one ship."""
    key = QUEUE_TIERS[index][0]
    sizes = [current] + [day[key] for day in projected]
    still_waiting = [d for d, size in enumerate(sizes) if round(size, 6) >= 1]
    rate = rates[key]
    detail = (
        f"{current} waiting, {rate['reviewed']:.1f} reviewed/day x "
        f"{rate['approval']:.0%} approved = {rate['cleared']:.1f} passed/day"
    )
    if not still_waiting:
        return {"label": f"{name} queue", "headline": "empty", "detail": detail}, None
    last = still_waiting[-1]
    if last == len(sizes) - 1:
        return {
            "label": f"{name} queue",
            "headline": "not emptying",
            "detail": f"{detail}; still waiting after {QUEUE_FORECAST_HORIZON_DAYS} days at this pace",
        }, None
    days_to_zero = last + 1
    zero_day = today + timedelta(days=days_to_zero)
    return {
        "label": f"{name} queue empty by",
        "headline": f"{zero_day:%b} {zero_day.day}, {zero_day.year}",
        "detail": detail,
    }, days_to_zero


def _queue_history(now, today):
    """Each review queue's size at the end of every day since the first ship,
    today's at `now`, as one series per tier, with a forecast of each.

    The forecast runs the queues forward at their recent rates (see
    _queue_rates and _simulate_queues) rather than extending each line on
    its own, so a backlog upstream holds back the queues below it.

    Returned as chart data the page draws with Chart.js: labels and plain
    lists of numbers, so it goes into a snapshot's JSON like the rest of the
    page. A forecast is its own dashed series, empty (None) until today.
    """
    spans, reviews = _queue_spans(now)
    if not spans:
        return None, None

    first = min(entered for _tier, entered, _left in spans)
    first_day = timezone.localdate(first)
    days = [first_day + timedelta(days=n) for n in range((today - first_day).days + 1)]
    history = {
        key: _end_of_day_counts([(entered, left) for tier, entered, left in spans if tier == key], days, now)
        for key, _name, _status in QUEUE_TIERS
    }
    rates = _queue_rates(reviews, now, first)
    # Each queue starts from today's count; ships waiting on changes aren't
    # counted.
    start = {key: values[-1] for key, values in history.items()}
    projected = _simulate_queues(start, rates)
    forecasts, ends = [], []
    for index, (key, name, _status) in enumerate(QUEUE_TIERS):
        forecast, days_to_zero = _forecast(index, name, start[key], projected, rates, today)
        forecast["color"] = SERIES_COLORS[index]
        if days_to_zero and days_to_zero > QUEUE_PROJECTION_DAYS:
            forecast["detail"] += "; past the end of the chart"
        forecasts.append(forecast)
        ends.append(days_to_zero)

    # Draw far enough to see every queue empty, up to the chart's limit; a
    # queue that isn't emptying is drawn to the limit too, so the climb shows.
    queued = any(start.values())
    needed = [QUEUE_PROJECTION_DAYS if end is None and start[key] else (end or 0)
              for end, (key, _name, _status) in zip(ends, QUEUE_TIERS)]
    reach = min(max(needed), QUEUE_PROJECTION_DAYS) if queued else 0
    span_days = days + [today + timedelta(days=n) for n in range(1, reach + 1)]
    datasets = []
    for forecast, (key, name, _status) in zip(forecasts, QUEUE_TIERS):
        datasets.append({"label": f"{name} queue", "data": history[key] + [None] * reach, "color": forecast["color"]})
        if reach:
            datasets.append({
                "label": f"{name} forecast",
                "data": [None] * (len(days) - 1) + [round(start[key], 1)]
                + [round(day[key], 1) for day in projected[:reach]],
                "color": forecast["color"],
                "dashed": True,
            })
    chart = {
        "labels": [f"{d:%b} {d.day}" + (" (today)" if d == today else "") for d in span_days],
        "datasets": datasets,
    }
    return chart, forecasts


# The review desks charted reviewer by reviewer, with the permissions that let
# someone review at each (the same lists the desks themselves check).
REVIEW_DESKS = [("t1", T1, T1_DECIDE_PERMS), ("t2", T2, T2_DECIDE_PERMS)]


def _reviewer_names():
    """{user id: display name} for everyone who has written a T1 or T2 review,
    which covers every reviewer _desk_reviews and _next_tier_approval chart,
    so the page looks the names up once for both."""
    return {
        user.pk: display_name(user)
        for user in get_user_model().objects.filter(
            Q(pk__in=T1.objects.values("reviewer")) | Q(pk__in=T2.objects.values("reviewer"))
        ).select_related("hackclub_profile")
    }


def _desk_reviews(now, today, holders, names):
    """T1 and T2 reviews written each day, one stacked chart per desk with a
    band per reviewer who may review at that desk and has written one there.

    Each band says whether its reviewer holds the baller role, so the page can
    show everyone, ballers only, or everyone else. Each reviewer keeps one
    colour across both charts, and the busiest overall sits at the bottom of
    each. Who may review, and who is a baller, is read as it stands now: the
    roles have no history of their own. `holders` is what _permission_holders
    returned, and `names` what _reviewer_names did.

    Returns the charts and the order the reviewers took their colours in, so
    other charts can give each of them the same one.
    """
    codenames_by_user = defaultdict(set)
    for user_id, codename in holders:
        codenames_by_user[user_id].add(codename)
    ballers = {uid for uid, codenames in codenames_by_user.items() if "baller" in codenames}

    counts = {}  # desk -> user id -> {day: reviews}
    for key, model, perms in REVIEW_DESKS:
        allowed = {perm.split(".", 1)[1] for perm in perms}
        reviewers = [uid for uid, codenames in codenames_by_user.items() if codenames & allowed]
        counts[key] = defaultdict(Counter)
        for row in (
            model.objects.filter(reviewer__in=reviewers, reviewed_at__lte=now)
            .annotate(day=TruncDate("reviewed_at"))
            .values("reviewer", "day").annotate(n=Count("id"))
        ):
            counts[key][row["reviewer"]][row["day"]] += row["n"]
    totals = Counter()
    for by_user in counts.values():
        for uid, by_day in by_user.items():
            totals[uid] += sum(by_day.values())
    if not totals:
        return {}, []

    order = sorted(totals, key=lambda uid: (-totals[uid], names[uid].lower()))
    colors = {uid: SERIES_COLORS[i % len(SERIES_COLORS)] for i, uid in enumerate(order)}
    first_day = min(day for by_user in counts.values() for by_day in by_user.values() for day in by_day)
    days = [first_day + timedelta(days=n) for n in range((today - first_day).days + 1)]
    labels = [f"{d:%b} {d.day}" for d in days]

    charts = {}
    for key, _model, _perms in REVIEW_DESKS:
        by_user = counts[key]
        desk_order = [uid for uid in order if by_user.get(uid)]
        charts[key] = {
            "labels": labels,
            "stacked": True,
            "datasets": [
                {
                    "label": f"{names[uid]} ({sum(by_user[uid].values())})",
                    "data": [by_user[uid][day] for day in days],
                    "color": colors[uid],
                    "baller": uid in ballers,
                }
                for uid in desk_order
            ],
        } if desk_order else None
    return charts, order


def _rate_row(label, counts):
    """One bar pair of the approval-rate charts from a reviewer's (or a
    group's) counts: how their approvals fared at the next desk, and how many
    of their own reviews were approvals."""
    approved, decided = counts["approved"], counts["approved"] + counts["not_approved"]
    sub = f"{approved} of {decided}"
    if counts["waiting"]:
        sub += f" · {counts['waiting']} waiting"
    return {
        "label": label,
        "sub": sub,
        # None draws no bar: nothing decided is not 0% approved.
        "rate": _pct(approved, decided) if decided else None,
        "approved": approved,
        "decided": decided,
        "waiting": counts["waiting"],
        "reviews": counts["reviews"],
        "own_rate": _pct(counts["own_approved"], counts["reviews"]),
        "own_sub": f"{counts['own_approved']} of {counts['reviews']} reviews",
    }


# How much a reviewer's review count weighs in the scatter fit, by default:
# halfway between every reviewer counting once and counting once per review.
REVIEW_WEIGHT_DEFAULT = 0.5

# The σ leaderboards badge reviewers with fewer approvals the next stage also
# approved than SIGMA_BOARD_FEW who are also in the bottom
# SIGMA_BOARD_FEW_SHARE of the board by that count: on so few, where someone
# sits says little about them.
SIGMA_BOARD_FEW, SIGMA_BOARD_FEW_SHARE = 12, 0.3


def _in_bottom(count, counts, share):
    """Whether `count` is in the bottom `share` of `counts`: fewer than that
    share of them are strictly below it. Only those below count against a
    reviewer, so a tie that straddles the boundary is in it whole."""
    return sum(c < count for c in counts) < share * len(counts)


def _rate_scatter(rows, review_weight=REVIEW_WEIGHT_DEFAULT, hide_few=False):
    """The approval-rate rows as points, x the share of a reviewer's own
    reviews that approve and y how often those approvals pass the next stage,
    with the least-squares line through them and Pearson's r. Only reviewers
    with a decided approval have a y. The line and r need three points and
    some spread on both axes; without them they are None. A row's "color",
    when it has one, is its reviewer's.

    Each reviewer is weighted by how many reviews they wrote at that stage in
    the range ("reviews"), in the means, the line, r and the residual spread,
    scaled by `review_weight` from 0 to 1: their weight is
    1 + review_weight * (reviews - 1). At 0 every reviewer counts once; at 1 a
    reviewer with forty reviews pulls the line forty times as hard as one
    with one.

    Each point's "sigma" is how far it sits above (positive) or below the
    line, in standard deviations of the residuals: their weighted mean
    square, scaled by n / (n - 2) for the line's two parameters. None without
    a line, or when every point is on it.

    "ranked" is the points with a sigma, furthest above the line first: the
    reviewers whose approvals pass more often than their approval rate
    predicts. Everyone with a sigma is on it; "few" marks those with under
    SIGMA_BOARD_FEW approvals the next stage also approved who are also in the
    bottom SIGMA_BOARD_FEW_SHARE of the board by that count; with `hide_few`
    they are left off it and off "points", and "hidden_few" says how many
    were; the line, r and sigmas still count them. Each carries its
    sigma as a half-width bar ("bar", a percentage of the furthest point's
    distance) for a chart centred on the line."""
    points = [
        {
            "label": row["label"], "x": row["own_rate"], "y": row["rate"], "decided": row["decided"],
            "approved": row["approved"], "reviews": row["reviews"], "color": row.get("color"), "sigma": None,
            "weight": 1 + review_weight * (row["reviews"] - 1),
        }
        for row in rows
        if row["rate"] is not None
    ]
    scatter = {
        "points": points, "fit": None, "ranked": [],
        "board_few": SIGMA_BOARD_FEW, "board_few_pct": round(SIGMA_BOARD_FEW_SHARE * 100),
    }
    n = len(points)
    if n < 3:
        return scatter
    total = sum(p["weight"] for p in points)
    mean_x = sum(p["weight"] * p["x"] for p in points) / total
    mean_y = sum(p["weight"] * p["y"] for p in points) / total
    sxx = sum(p["weight"] * (p["x"] - mean_x) ** 2 for p in points)
    syy = sum(p["weight"] * (p["y"] - mean_y) ** 2 for p in points)
    sxy = sum(p["weight"] * (p["x"] - mean_x) * (p["y"] - mean_y) for p in points)
    if not sxx or not syy:
        return scatter
    slope = sxy / sxx
    intercept = mean_y - slope * mean_x
    scatter["fit"] = {
        "slope": round(slope, 4),
        "intercept": round(intercept, 4),
        "r": round(sxy / (sxx * syy) ** 0.5, 2),
    }
    residuals = [p["y"] - (slope * p["x"] + intercept) for p in points]
    spread = (sum(p["weight"] * e * e for p, e in zip(points, residuals)) / total * n / (n - 2)) ** 0.5
    for point, residual in zip(points, residuals):
        point["sigma"] = round(residual / spread, 2) if spread > 1e-9 else None
    counts = [p["approved"] for p in points if p["sigma"] is not None]
    ranked = sorted(
        (p for p in points if p["sigma"] is not None),
        key=lambda p: (-p["sigma"], p["label"].lower()),
    )
    for p in ranked:
        p["few"] = p["approved"] < SIGMA_BOARD_FEW and _in_bottom(p["approved"], counts, SIGMA_BOARD_FEW_SHARE)
    if hide_few:
        # Off the board and off the plot, though the line, r and every
        # sigma above were worked out with them in.
        scatter["hidden_few"] = sum(p["few"] for p in ranked)
        ranked = [p for p in ranked if not p["few"]]
        scatter["points"] = [p for p in points if not p.get("few")]
    furthest = max((abs(p["sigma"]) for p in ranked), default=0)
    scatter["ranked"] = [
        {**p, "bar": round(abs(p["sigma"]) / furthest * 50, 1) if furthest else 0}
        for p in ranked
    ]
    return scatter


def _next_tier_approval(now, names, colour_order=(), since=None, review_weight=REVIEW_WEIGHT_DEFAULT, hide_few=False):
    """How often each reviewer's approvals are approved by the desk above:
    T1 approvals at T2, and T2 approvals at T3, one bar per reviewer. Beside
    it, how often they approve at all: the share of their own reviews that
    were approvals. `since` counts only reviews written from then on; the
    decisions that judge them are read whenever they came.

    An approval is judged by the next desk's first decision on the same ship
    after it: an approval there counts as approved, any other decision (a
    return or a request for changes) as not. An approval the next desk hasn't
    decided yet is waiting, and stays out of the percentage. One followed by
    another review at its own desk before the next desk decided is left out
    entirely, since nothing judged it. A rolled-back review is deleted, so it
    neither counts nor judges.

    Each row carries the counts as well as the percentages, so a reviewer
    with three decided approvals can't pass for one with thirty; the rows are
    sorted by how many have been decided, largest sample first. "t1_scatter"
    and "t2_scatter" plot the two rates against each other. "t1_dms" adds
    up the T1 rows into those who get the DM about a returned approval and
    those who don't. `names` is what _reviewer_names returned, and
    `colour_order` the order _desk_reviews gave out its colours in.
    """
    reviews_by_ship = defaultdict(list)  # ship id -> [(when, tier, reviewer id, approved)]
    for when, ship_id, reviewer_id, approved in T1.objects.filter(reviewed_at__lte=now).values_list(
        "reviewed_at", "ship_id", "reviewer_id", "approved",
    ):
        reviews_by_ship[ship_id].append((when, 1, reviewer_id, approved))
    for tier, model in ((2, T2), (3, T3)):
        for when, ship_id, reviewer_id, decision in model.objects.filter(reviewed_at__lte=now).values_list(
            "reviewed_at", "ship_id", "reviewer_id", "decision",
        ):
            reviews_by_ship[ship_id].append((when, tier, reviewer_id, decision == model.Decision.APPROVE))

    tallies = {1: defaultdict(Counter), 2: defaultdict(Counter)}  # tier -> reviewer id -> outcome counts
    for reviews in reviews_by_ship.values():
        reviews.sort(key=lambda review: review[:2])
        for index, (_when, tier, reviewer_id, approved) in enumerate(reviews):
            if tier == 3 or (since and _when < since):
                continue
            tallies[tier][reviewer_id]["reviews"] += 1
            if not approved:
                continue
            tallies[tier][reviewer_id]["own_approved"] += 1
            outcome = "waiting"
            for _later, later_tier, _reviewer, later_approved in reviews[index + 1:]:
                if later_tier == tier + 1:
                    outcome = "approved" if later_approved else "not_approved"
                    break
                if later_tier == tier:
                    outcome = None
                    break
            if outcome:
                tallies[tier][reviewer_id][outcome] += 1

    # One colour per reviewer, the same on both scatters: the one the
    # reviews-per-day charts give them. Anyone those charts leave out, such as
    # someone who can no longer review, takes the colours after theirs, most
    # decided approvals first.
    decided = Counter()
    for by_reviewer in tallies.values():
        for uid, counts in by_reviewer.items():
            decided[uid] += counts["approved"] + counts["not_approved"]
    plotted = list(colour_order) + sorted(
        (uid for uid, n in decided.items() if n and uid not in colour_order),
        key=lambda uid: (-decided[uid], names[uid].lower()),
    )
    colours = {
        uid: {"color": SERIES_COLORS[i % len(SERIES_COLORS)]}
        for i, uid in enumerate(plotted)
    }

    charts = {}
    for key, tier in (("t1", 1), ("t2", 2)):
        rows = [{**_rate_row(names[uid], counts), **colours.get(uid, {})} for uid, counts in tallies[tier].items()]
        rows.sort(key=lambda row: (-row["decided"], -(row["rate"] or 0), row["label"].lower()))
        charts[key] = rows
        charts[f"{key}_scatter"] = _rate_scatter(rows, review_weight, hide_few)

    dms_on = return_dms_on(tallies[1])
    groups = {True: Counter(), False: Counter()}
    reviewers = Counter()
    for uid, counts in tallies[1].items():
        groups[uid in dms_on].update(counts)
        reviewers[uid in dms_on] += 1
    charts["t1_dms"] = []
    for on in (True, False):
        if reviewers[on]:
            row = _rate_row(f"DMs {'on' if on else 'off'}", groups[on])
            row["sub"] = f"{reviewers[on]} reviewer{'' if reviewers[on] == 1 else 's'} · {row['sub']}"
            charts["t1_dms"].append(row)
    return charts


@timezone.override(settings.CHALLENGE_TIMEZONE)
def build_metrics(now, approvals_since=None, review_weight=REVIEW_WEIGHT_DEFAULT, hide_few=False):
    """Every figure on the metrics page, as it reads at `now`.

    All "today"/"per day" windows here are cut in CHALLENGE_TIMEZONE (US
    Eastern), not the server's UTC — the decorator above activates it for the
    whole build, so timezone.localdate()/localtime() and the TruncDate
    groupings all follow it."""
    User = get_user_model()
    last_7 = now - timedelta(days=7)
    last_30 = now - timedelta(days=30)
    last_24h = now - timedelta(hours=24)
    today = timezone.localdate(now)
    today_start = timezone.localtime(now).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    # The calendar week so far, Monday midnight local. Built from the local
    # date rather than by stepping back from today_start, which would land an
    # hour out on the Monday after a DST change.
    week_start_day = today - timedelta(days=today.weekday())
    week_start = datetime.combine(week_start_day, time.min, tzinfo=timezone.get_current_timezone())
    window_start_day = today - timedelta(days=WINDOW_DAYS - 1)
    trend_start_day = today - timedelta(days=TREND_DAYS - 1)

    # ---- who is here -----------------------------------------------------
    # Presence only exists from the day the middleware shipped, so the DAU
    # average is divided by the days actually on record rather than by a flat
    # 30 — otherwise the first month reads as a collapse in traffic.
    first_tracked_day = ActiveDay.objects.order_by("day").values_list("day", flat=True).first()
    dau_start_day = max(window_start_day, first_tracked_day) if first_tracked_day else None
    dau_days = (today - dau_start_day).days + 1 if dau_start_day else 0

    window_days = ActiveDay.objects.filter(day__gte=window_start_day)
    active_now = Profile.objects.filter(
        last_seen__gte=now - ACTIVE_NOW_WINDOW
    ).count()
    active_today = ActiveDay.objects.filter(day=today).count()
    user_days_in_window = window_days.count()
    active_in_window = window_days.values("user").distinct().count()

    # Every count over the same table in one query, a filtered Count per
    # window, rather than one query each; the same goes for the other
    # per-window figures below.
    signups = User.objects.aggregate(
        total=Count("id"),
        today=Count("id", filter=Q(date_joined__gte=today_start)),
        last_7=Count("id", filter=Q(date_joined__gte=last_7)),
        last_30=Count("id", filter=Q(date_joined__gte=last_30)),
    )
    total_users = signups["total"]
    signups_today = signups["today"]
    signups_last_7 = signups["last_7"]
    signups_last_30 = signups["last_30"]
    first_signup = User.objects.order_by("date_joined").values_list("date_joined", flat=True).first()
    signup_days = (today - timezone.localdate(first_signup)).days + 1 if first_signup else 0

    dau_counts = {
        row["day"]: row["n"]
        for row in window_days.filter(day__gte=trend_start_day)
        .values("day").annotate(n=Count("id"))
    }
    signup_counts = {
        row["day"]: row["n"]
        for row in User.objects.filter(date_joined__gte=today_start - timedelta(days=TREND_DAYS - 1))
        .annotate(day=TruncDate("date_joined"))
        .values("day").annotate(n=Count("id"))
    }

    activity_stats = {
        "active_now": active_now,
        "active_now_minutes": int(ACTIVE_NOW_WINDOW.total_seconds() // 60),
        "active_today": active_today,
        "avg_dau": _avg(user_days_in_window, dau_days),
        "dau_days": dau_days,
        "active_in_window": active_in_window,
        "window_days": WINDOW_DAYS,
        "total_users": total_users,
        "signups_today": signups_today,
        "signups_last_7": signups_last_7,
        "signups_last_30": signups_last_30,
        "avg_signups_window": _avg(signups_last_30, WINDOW_DAYS),
        "avg_signups_all_time": _avg(total_users, signup_days),
        "signup_days": signup_days,
        "daily_active": _daily_rows(dau_counts, TREND_DAYS, today),
        "daily_signups": _daily_rows(signup_counts, TREND_DAYS, today),
    }

    # ---- conversion funnel -----------------------------------------------
    # Each step is cut from the one before it, so the bars only ever shrink
    # and every percentage is a share of a set that contains it. A deleted
    # project still counts as having made one. Time is tracked time on a
    # lapse, the same footage "hours logged" adds up, and shipped is any ship
    # at all, whatever review made of it.
    made_project = User.objects.filter(projects__isnull=False)
    tracked_time = User.objects.filter(
        id__in=made_project,
        projects__journals__timelapses__tracked_seconds__gt=0,
    )
    shipped = User.objects.filter(id__in=tracked_time, projects__ships__isnull=False)
    funnel_steps = [
        ("Signed up", total_users),
        ("Made a project", made_project.distinct().count()),
        ("Tracked some time", tracked_time.distinct().count()),
        ("Shipped a project", shipped.distinct().count()),
    ]
    funnel_rows = []
    for index, (label, count) in enumerate(funnel_steps):
        row = {"label": label, "value": count}
        if index:
            row["sub"] = f"{_pct(count, total_users)}% of signups"
        if index > 1:
            row["sub"] += f" · {_pct(count, funnel_steps[index - 1][1])}% of previous"
        funnel_rows.append(row)
    funnel_stats = {
        "steps": add_bars(funnel_rows),
        "overall_rate": _pct(funnel_steps[-1][1], total_users),
    }

    # ---- hours logged ----------------------------------------------------
    # "Logged" is counted against the lapse the footage was attached to, not
    # against when it was recorded: that is the moment the time entered the
    # book and the moment it started costing a reviewer something.
    pending_journals = Journal.objects.filter(timelapse_review__isnull=True)
    reviewed_window = Journal.objects.filter(timelapse_review__reviewed_at__gte=last_30)

    # Tracked time per window, and all time, summed in one query rather than
    # one per window. "challenge" is the whole program, week 1's Monday up to
    # (not including) the midnight after the last Sunday — the span the
    # challenge rates are paid over. Each total is floored to minutes on its own, as
    # tracked_minutes_for_journals would.
    window_seconds = Timelapse.objects.filter(journal__isnull=False).aggregate(
        today=Sum("tracked_seconds", filter=Q(journal__created_at__gte=today_start)),
        window=Sum("tracked_seconds", filter=Q(journal__created_at__gte=last_30)),
        last_7=Sum("tracked_seconds", filter=Q(journal__created_at__gte=last_7)),
        this_week=Sum("tracked_seconds", filter=Q(journal__created_at__gte=week_start)),
        challenge=Sum("tracked_seconds", filter=Q(
            journal__created_at__gte=weeks.starts_at(), journal__created_at__lt=weeks.ends_at()
        )),
        all_time=Sum("tracked_seconds"),
    )
    minutes_today = (window_seconds["today"] or 0) // 60
    minutes_window = (window_seconds["window"] or 0) // 60
    minutes_last_7 = (window_seconds["last_7"] or 0) // 60
    minutes_this_week = (window_seconds["this_week"] or 0) // 60
    minutes_challenge = (window_seconds["challenge"] or 0) // 60
    total_time_minutes = (window_seconds["all_time"] or 0) // 60
    pending_minutes = tracked_minutes_for_journals(pending_journals)
    approved_minutes_window = approved_minutes_for_journals(reviewed_window)

    # Lapses and builders per window, in one query. Builders, not users:
    # whoever owns a project that got a lapse in the window. It is the
    # denominator the per-person average only makes sense against — dividing
    # by everyone who ever signed up would bury it.
    journal_windows = {
        "today": Q(created_at__gte=today_start),
        "window": Q(created_at__gte=last_30),
        "last_7": Q(created_at__gte=last_7),
        "this_week": Q(created_at__gte=week_start),
        "challenge": Q(created_at__gte=weeks.starts_at(), created_at__lt=weeks.ends_at()),
    }
    journal_counts = Journal.objects.aggregate(
        total=Count("id"),
        pending=Count("id", filter=Q(timelapse_review__isnull=True)),
        **{f"devlogs_{key}": Count("id", filter=when) for key, when in journal_windows.items()},
        **{
            f"builders_{key}": Count("project__owner", filter=when, distinct=True)
            for key, when in journal_windows.items()
        },
    )
    devlogs_today = journal_counts["devlogs_today"]
    devlogs_window = journal_counts["devlogs_window"]
    devlogs_last_7 = journal_counts["devlogs_last_7"]
    pending_devlogs = journal_counts["pending"]
    total_journals = journal_counts["total"]
    builders_window = journal_counts["builders_window"]
    builders_today = journal_counts["builders_today"]
    builders_last_7 = journal_counts["builders_last_7"]
    builders_this_week = journal_counts["builders_this_week"]

    # Builders per calendar week, the same count as builders_this_week for
    # each of the weeks before it. Grouped on the Monday each lapse's week
    # opened, in the zone activated above.
    first_week_day = week_start_day - timedelta(weeks=TREND_WEEKS - 1)
    weekly_builders = {
        timezone.localtime(row["week"]).date(): row["builders"]
        for row in Journal.objects
        .filter(created_at__gte=datetime.combine(first_week_day, time.min, tzinfo=timezone.get_current_timezone()))
        .annotate(week=TruncWeek("created_at"))
        .values("week").annotate(builders=Count("project__owner", distinct=True))
    }
    weekly_builder_rows = add_bars([
        {
            "label": f"Week of {monday:%b} {monday.day}",
            "value": weekly_builders.get(monday, 0),
            **({"sub": "so far"} if monday == week_start_day else {}),
        }
        for monday in (first_week_day + timedelta(weeks=n) for n in range(TREND_WEEKS))
    ])

    hours_counts = {
        row["day"]: row["seconds"]
        for row in Timelapse.objects
        .filter(journal__isnull=False, journal__created_at__gte=today_start - timedelta(days=TREND_DAYS - 1))
        .annotate(day=TruncDate("journal__created_at"))
        .values("day").annotate(seconds=Sum("tracked_seconds"))
    }

    hours_stats = {
        "today": _hours(minutes_today),
        "today_display": format_minutes(minutes_today),
        "devlogs_today": devlogs_today,
        "pending": _hours(pending_minutes),
        "pending_devlogs": pending_devlogs,
        "window": _hours(minutes_window),
        "window_days": WINDOW_DAYS,
        "devlogs_window": devlogs_window,
        "approved_window": _hours(approved_minutes_window),
        "avg_per_day": _avg(_hours(minutes_window), WINDOW_DAYS),
        "avg_per_day_7": _avg(_hours(minutes_last_7), SHORT_WINDOW_DAYS),
        "short_window_days": SHORT_WINDOW_DAYS,
        "last_7": _hours(minutes_last_7),
        "devlogs_last_7": devlogs_last_7,
        "this_week": _hours(minutes_this_week),
        "devlogs_this_week": journal_counts["devlogs_this_week"],
        "builders_this_week": builders_this_week,
        "weekly_builders": weekly_builder_rows,
        "week_start": week_start_day,
        "challenge": _hours(minutes_challenge),
        "devlogs_challenge": journal_counts["devlogs_challenge"],
        "builders_challenge": journal_counts["builders_challenge"],
        "challenge_start": weeks.start_date(),
        "challenge_end": weeks.ends_at().date() - timedelta(days=1),
        "all_time": _hours(total_time_minutes),
        "all_time_display": format_minutes(total_time_minutes),
        "devlogs_all_time": total_journals,
        "avg_per_builder": _avg(_hours(minutes_window), builders_window),
        "builders_window": builders_window,
        "builders_today": builders_today,
        "builders_last_7": builders_last_7,
        "avg_per_devlog_display": format_minutes(
            minutes_window / devlogs_window if devlogs_window else 0
        ),
        "avg_devlogs_per_day": _avg(devlogs_window, WINDOW_DAYS),
        "daily_hours": _daily_rows(
            hours_counts, TREND_DAYS, today, value=lambda seconds: round(seconds / 3600, 1)
        ),
    }

    project_counts = Project.objects.aggregate(
        n_total=Count("id"),
        n_active=Count("id", filter=Q(deleted=False)),
        n_deleted=Count("id", filter=Q(deleted=True)),
        n_locked=Count("id", filter=Q(locked=True, deleted=False)),
        n_last_7=Count("id", filter=Q(created_at__gte=last_7)),
        n_last_30=Count("id", filter=Q(created_at__gte=last_30)),
    )
    total_projects = project_counts["n_total"]
    active_projects = project_counts["n_active"]
    deleted_projects = project_counts["n_deleted"]
    locked_projects = project_counts["n_locked"]
    projects_last_7 = project_counts["n_last_7"]
    projects_last_30 = project_counts["n_last_30"]
    # Joined onto ships, so each project is counted once however many it has.
    shipped_counts = Project.objects.filter(ships__isnull=False).aggregate(
        any=Count("id", distinct=True),
        live=Count("id", filter=Q(deleted=False), distinct=True),
    )
    projects_with_ships = shipped_counts["any"]
    projects_no_ship = active_projects - shipped_counts["live"]

    editor_counts = {}
    for url in Project.objects.filter(deleted=False).values_list("editor_model_url", flat=True):
        editor = detect_editor(url) or "Unknown / other"
        editor_counts[editor] = editor_counts.get(editor, 0) + 1
    editor_breakdown = add_bars([
        {"label": name, "value": count}
        for name, count in sorted(editor_counts.items(), key=lambda kv: kv[1], reverse=True)
    ])

    avg_journal_minutes = (total_time_minutes / total_journals) if total_journals else 0
    avg_project_minutes = (total_time_minutes / active_projects) if active_projects else 0

    projects_stats = {
        "total": total_projects,
        "active": active_projects,
        "deleted": deleted_projects,
        "locked": locked_projects,
        "last_7": projects_last_7,
        "last_30": projects_last_30,
        "with_ships": projects_with_ships,
        "no_ship": projects_no_ship,
        "editor_breakdown": editor_breakdown,
        "total_journals": total_journals,
        "avg_journal_display": format_minutes(avg_journal_minutes),
        "avg_project_display": format_minutes(avg_project_minutes),
    }

    # Calendar windows, cut in the program's zone like every other "today" and
    # "this week" here. The month starts from the local date for the same DST
    # reason week_start does.
    month_start = datetime.combine(today.replace(day=1), time.min, tzinfo=timezone.get_current_timezone())
    # Each window runs up to `now`: build_metrics can be asked about a moment
    # other than the present, and a ship made after it isn't in its "today".
    so_far = Q(created_at__lte=now)
    ship_windows = {
        "today": so_far & Q(created_at__gte=today_start),
        "this_week": so_far & Q(created_at__gte=week_start),
        "this_month": so_far & Q(created_at__gte=month_start),
        "challenge": Q(created_at__gte=weeks.starts_at(), created_at__lt=weeks.ends_at()),
    }
    # One bar per program week, by when the ship was made. Weeks that haven't
    # opened yet are left off rather than drawn as zeros. Each week is counted
    # over its own bounds, since an extended week can run into the next.
    live_week = weeks.current_week(now)
    opened_weeks = [
        (index, opens, closes)
        for index in range(1, weeks.week_count() + 1)
        for opens, closes in [weeks.week_bounds(index)]
        if opens <= now
    ]
    # Every ship count on the page, the windows above and each program week,
    # in one query.
    ship_counts = Ship.objects.aggregate(
        total=Count("id"),
        last_7=Count("id", filter=Q(created_at__gte=last_7)),
        last_30=Count("id", filter=Q(created_at__gte=last_30)),
        finalized_challenge=Count(
            "id", filter=ship_windows["challenge"] & Q(status=Ship.ShipStatus.FINALIZED)
        ),
        **{key: Count("id", filter=when) for key, when in ship_windows.items()},
        **{
            f"shippers_{key}": Count("project__owner", filter=when, distinct=True)
            for key, when in ship_windows.items()
        },
        **{
            f"week_{index}": Count("id", filter=Q(created_at__gte=opens, created_at__lt=closes))
            for index, opens, closes in opened_weeks
        },
    )
    total_ships = ship_counts["total"]
    ships_last_7 = ship_counts["last_7"]
    ships_last_30 = ship_counts["last_30"]
    ships_per_week = []
    for index, _opens, _closes in opened_weeks:
        row = {
            "label": weeks.week_label(index),
            "value": ship_counts[f"week_{index}"],
        }
        if index == live_week:
            row["sub"] = "so far"
        ships_per_week.append(row)
    add_bars(ships_per_week)
    ship_day_counts = {
        row["day"]: row["n"]
        for row in Ship.objects
        .filter(created_at__gte=today_start - timedelta(days=TREND_DAYS - 1))
        .annotate(day=TruncDate("created_at"))
        .values("day").annotate(n=Count("id"))
    }
    status_counts = dict(
        Ship.objects.values_list("status").annotate(n=Count("id")).values_list("status", "n")
    )
    status_labels = dict(Ship.ShipStatus.choices)
    ship_by_status = add_bars([
        {"label": label, "value": status_counts.get(code, 0)}
        for code, label in status_labels.items()
    ])

    backlog = {
        "t1": status_counts.get(Ship.ShipStatus.T1_QUEUE, 0),
        "t2": status_counts.get(Ship.ShipStatus.T2_QUEUE, 0),
        "t3": status_counts.get(Ship.ShipStatus.T3_QUEUE, 0),
    }
    backlog_total = sum(backlog.values())

    pipeline = add_bars([
        {"label": "T1 review", "value": backlog["t1"]},
        {"label": "T2 review", "value": backlog["t2"]},
        {"label": "Fraud (T3)", "value": backlog["t3"]},
    ])

    finalized_ships = status_counts.get(Ship.ShipStatus.FINALIZED, 0)
    rejected_ships = status_counts.get(Ship.ShipStatus.REJECTED, 0)

    # Every lapse that has gone out in a ship, whatever became of the ship. A
    # rejected ship's lapses stay attached to it and are paid by the next one,
    # so they count as shipped here.
    shipped_journals = Journal.objects.filter(ship__isnull=False)
    # Shipped footage by where each ship stands now, summed once; the totals
    # below and the by-status chart further down are all read off it, each
    # floored to minutes on its own as tracked_minutes_for_journals would.
    shipped_seconds_by_status = dict(
        Timelapse.objects.filter(journal__ship__isnull=False)
        .values_list("journal__ship__status")
        .order_by()
        .annotate(total=Sum("tracked_seconds"))
    )
    shipped_minutes = sum(n or 0 for n in shipped_seconds_by_status.values()) // 60
    # The shipped hours still waiting on a reviewer, across every queue the
    # pipeline chart counts.
    queued_statuses = [Ship.ShipStatus.T1_QUEUE, Ship.ShipStatus.T2_QUEUE, Ship.ShipStatus.T3_QUEUE]
    queued_minutes = sum(shipped_seconds_by_status.get(status) or 0 for status in queued_statuses) // 60
    # The same hours tier by tier, so a pile-up at one desk isn't hidden in
    # the total.
    queued_hours_by_tier = [
        {"label": name, "hours": _hours((shipped_seconds_by_status.get(status) or 0) // 60)}
        for _key, name, status in QUEUE_TIERS
    ]
    # The same queues read as what Airtable would be told rather than as
    # footage: timelapse removals and T2 deductions come off, which is where
    # the T3 form's prefill starts. Only an estimate until T3 signs off — the
    # reviewer can still change it, or reject the ship outright. Split the way
    # the desks see it: a T1 ship with lapses still unreviewed isn't on the T1
    # desk yet, and its footage is counted whole, since nothing has been cut
    # from it. Deleted projects are left out, as the desks leave them out.
    # Projected once over every queued ship, then split into the stages.
    queued_ships = Ship.objects.filter(project__deleted=False, status__in=queued_statuses)
    projected = _projected_airtable_minutes(queued_ships)
    t1_cleared = set(
        timelapse_cleared_ships(queued_ships.filter(status=Ship.ShipStatus.T1_QUEUE))
        .values_list("id", flat=True)
    )
    stage_ship_ids = defaultdict(list)
    for ship_id, status in queued_ships.values_list("id", "status"):
        if status == Ship.ShipStatus.T1_QUEUE:
            stage = "T1 review" if ship_id in t1_cleared else "Held for timelapse review"
        else:
            stage = "T2 review" if status == Ship.ShipStatus.T2_QUEUE else "Fraud (T3)"
        stage_ship_ids[stage].append(ship_id)
    queued_airtable_rows = []
    queued_airtable_minutes = 0
    for label in ("Held for timelapse review", "T1 review", "T2 review", "Fraud (T3)"):
        minutes = sum(projected[ship_id] for ship_id in stage_ship_ids[label])
        queued_airtable_minutes += minutes
        n = len(stage_ship_ids[label])
        queued_airtable_rows.append({
            "label": label,
            "value": _hours(minutes),
            "sub": f"{n} ship{'' if n == 1 else 's'}",
        })
    add_bars(queued_airtable_rows)

    # The shipped hours split by where each ship stands now, so the cards
    # above can be read off it: every shipped lapse lands in exactly one row.
    shipped_devlogs_by_status = dict(
        shipped_journals.values_list("ship__status").order_by().annotate(n=Count("id"))
    )
    shipped_hours_by_status = []
    for code, label in status_labels.items():
        n = shipped_devlogs_by_status.get(code, 0)
        shipped_hours_by_status.append({
            "label": label,
            "value": _hours((shipped_seconds_by_status.get(code) or 0) // 60),
            "sub": f"{n} lapse{'' if n == 1 else 's'}",
        })
    add_bars(shipped_hours_by_status)

    # Hours finalized and hours pushed to Airtable are one figure read twice:
    # the hours each finalized ship's Airtable record carries, which is the
    # approving T3's airtable_time. So the two differ by exactly the ships
    # whose record hasn't gone out yet. Tracked footage can't be the finalized
    # figure: timelapse removals, T2 deductions and the T3 reviewer's own call
    # all sit between it and what HQ is sent.
    submitted_minutes = _submitted_minutes_by_ship(
        Ship.objects.filter(status=Ship.ShipStatus.FINALIZED)
    )
    pushed_ship_ids = set(
        AirtableSubmission.objects
        .filter(ship__status=Ship.ShipStatus.FINALIZED)
        .exclude(record_id="")
        .values_list("ship_id", flat=True)
    )
    finalized_hours = _hours(sum(submitted_minutes.values()))
    airtable_hours = _hours(sum(
        minutes for ship_id, minutes in submitted_minutes.items() if ship_id in pushed_ship_ids
    ))

    # Hours per project, averaged over the projects that have shipped at all
    # and over those T3 has approved (any finalized ship, the same projects the
    # "reviews to pass T3" cards count). Both read the footage that went out in
    # the project's ships, every ship included, the way "Hours shipped" adds it
    # up, so the two cards are one measure over two sets of projects. The T3
    # card also gives what those projects' Airtable records carry, the
    # "finalized" reading of the same hours.
    shipped_seconds_by_project = dict(
        Timelapse.objects.filter(journal__ship__isnull=False)
        .values_list("journal__ship__project_id")
        .order_by()
        .annotate(total=Sum("tracked_seconds"))
    )
    shipped_project_ids = set(Ship.objects.values_list("project_id", flat=True))
    finalized_ship_projects = dict(
        Ship.objects.filter(status=Ship.ShipStatus.FINALIZED).values_list("id", "project_id")
    )
    t3_approved_project_ids = set(finalized_ship_projects.values())

    def avg_shipped_hours(project_ids):
        if not project_ids:
            return None
        seconds = sum(shipped_seconds_by_project.get(pid) or 0 for pid in project_ids)
        return _hours(seconds / 60 / len(project_ids))

    avg_hours_t3_approved_finalized = (
        _hours(sum(
            minutes for ship_id, minutes in submitted_minutes.items()
            if ship_id in finalized_ship_projects
        ) / len(t3_approved_project_ids))
        if t3_approved_project_ids else None
    )

    queue_history, queue_forecasts = _queue_history(now, today)

    ships_stats = {
        "total": total_ships,
        "airtable_hours": airtable_hours,
        "airtable_ships": len(pushed_ship_ids),
        # Every finalized ship without a record: never attempted, failed, or
        # stuck mid-send. Its hours are taken off the two rounded figures so
        # the card's numbers add up exactly as printed.
        "airtable_unsent": finalized_ships - len(pushed_ship_ids),
        "airtable_unsent_hours": round(finalized_hours - airtable_hours, 1),
        "shipped_hours": _hours(shipped_minutes),
        "shipped_devlogs": sum(shipped_devlogs_by_status.values()),
        "finalized_hours": finalized_hours,
        "shipped_projects": len(shipped_project_ids),
        "avg_hours_per_shipped_project": avg_shipped_hours(shipped_project_ids),
        "t3_approved_projects": len(t3_approved_project_ids),
        "avg_hours_per_t3_approved_project": avg_shipped_hours(t3_approved_project_ids),
        "avg_finalized_hours_per_t3_approved_project": avg_hours_t3_approved_finalized,
        "last_7": ships_last_7,
        "last_30": ships_last_30,
        "today": ship_counts["today"],
        "this_week": ship_counts["this_week"],
        "shippers_this_week": ship_counts["shippers_this_week"],
        "week_start": week_start_day,
        "this_month": ship_counts["this_month"],
        "shippers_this_month": ship_counts["shippers_this_month"],
        "month_start": today.replace(day=1),
        "challenge": ship_counts["challenge"],
        "shippers_challenge": ship_counts["shippers_challenge"],
        "finalized_challenge": ship_counts["finalized_challenge"],
        "challenge_start": weeks.start_date(),
        "challenge_end": weeks.ends_at().date() - timedelta(days=1),
        "avg_per_day": _avg(ships_last_30, WINDOW_DAYS),
        "per_week": ships_per_week,
        "daily": _daily_rows(ship_day_counts, TREND_DAYS, today),
        "by_status": ship_by_status,
        "hours_by_status": shipped_hours_by_status,
        "finalized": finalized_ships,
        "rejected": rejected_ships,
        "backlog_total": backlog_total,
        "backlog": backlog,
        "queued_hours_by_tier": queued_hours_by_tier,
        "queued_hours": _hours(queued_minutes),
        "queued_devlogs": sum(shipped_devlogs_by_status.get(status, 0) for status in queued_statuses),
        "queued_airtable_hours": _hours(queued_airtable_minutes),
        "queued_airtable_by_stage": queued_airtable_rows,
        # Everything Airtable could still be sent: the queues as they'd pass,
        # plus the finalized ships whose record hasn't gone out yet.
        "airtable_backlog_hours": round(
            _hours(queued_airtable_minutes) + finalized_hours - airtable_hours, 1
        ),
        "pipeline": pipeline,
        "queue_history": queue_history,
        "queue_forecasts": queue_forecasts,
    }

    t1_total = T1.objects.count()
    t1_approved = T1.objects.filter(approved=True).count()
    t1_changes = T1.objects.filter(approved=False, changes_requested=True).count()
    t1_denied = T1.objects.filter(approved=False, changes_requested=False).count()

    t2_total = T2.objects.count()
    t2_decisions = dict(
        T2.objects.values_list("decision").annotate(n=Count("id")).values_list("decision", "n")
    )
    t2_decision_labels = dict(T2.Decision.choices)
    t2_breakdown = add_bars([
        {"label": label, "value": t2_decisions.get(code, 0)}
        for code, label in t2_decision_labels.items()
    ])
    t2_total_deductions = T2.objects.aggregate(t=Sum("deductions"))["t"] or 0

    t3_total = T3.objects.count()
    t3_decisions = dict(
        T3.objects.values_list("decision").annotate(n=Count("id")).values_list("decision", "n")
    )
    t3_decision_labels = dict(T3.Decision.choices)
    t3_breakdown = add_bars([
        {"label": label, "value": t3_decisions.get(code, 0)}
        for code, label in t3_decision_labels.items()
    ])
    # Approvals only: a return carries the form's prefilled airtable_time but
    # sends nothing, so counting it would put hours here HQ never saw.
    t3_total_airtable_minutes = T3.objects.filter(
        decision=T3.Decision.APPROVE
    ).aggregate(t=Sum("airtable_time"))["t"] or 0

    # What was paid is read off the decision rather than recomputed: an hour is
    # worth one of three rates depending on the week it was recorded in, so
    # minutes and a multiplier no longer determine the pearls. Rows written
    # before that was true carry no figure, and for those the flat rate is
    # still exactly what they paid.
    total_payout_minutes = 0
    total_layers_paid = 0
    # The multiplier averaged over approvals only: a return pays nothing, so
    # whatever its slider was left on never scaled a pearl.
    multipliers = []
    for payout_time, multiplier, paid in T3.objects.filter(
        decision=T3.Decision.APPROVE
    ).values_list("payout_time", "payout_multiplier", "payout_layers"):
        minutes = payout_time or 0
        multiplier = multiplier or PAYOUT_MULTIPLIER_DEFAULT
        multipliers.append(multiplier)
        total_payout_minutes += minutes
        total_layers_paid += (
            paid if paid is not None
            else layers_for_minutes(minutes, multiplier)
        )

    # Average number of reviews a project goes through before passing T3, per
    # tier: every T1, T2 and T3 review across all of a project's ships,
    # averaged across the projects with at least one finalized ship (i.e.
    # passed T3 approval).
    finalized_project_ids = (
        Ship.objects.filter(status=Ship.ShipStatus.FINALIZED)
        .values_list("project_id", flat=True)
        .distinct()
    )
    reviews_per_finalized_project = (
        Project.objects.filter(id__in=finalized_project_ids)
        .annotate(
            t1_count=Count("ships__t1_reviews", distinct=True),
            t2_count=Count("ships__t2_reviews", distinct=True),
            t3_count=Count("ships__t3_reviews", distinct=True),
        )
        .values_list("t1_count", "t2_count", "t3_count")
    )
    # Averaged tier by tier rather than summed: a project that needs three
    # T1 passes and one T2 is a different problem from the other way round.
    avg_reviews_to_pass_t3_projects = len(reviews_per_finalized_project)
    avg_reviews_to_pass_t3 = [
        {
            "label": name,
            "value": _avg(sum(counts[index] for counts in reviews_per_finalized_project), avg_reviews_to_pass_t3_projects)
            if avg_reviews_to_pass_t3_projects else None,
        }
        for index, (_key, name, _status) in enumerate(QUEUE_TIERS)
    ]

    # What share of each desk's reviews over the last TREND_DAYS were written
    # by whoever holds the baller role now (the role has no history of its own).
    # Read once for the whole page: the baller share, the quota chart, the
    # desk charts and the role counts all work from the same grants.
    holders = _permission_holders()
    reviewer_names = _reviewer_names()
    ballers = {uid for uid, codename in holders if codename == "baller"}
    # The headline covers TREND_DAYS; the "_week" figure covers the last 7.
    baller_share = {"days": TREND_DAYS}
    windows = (("", TREND_DAYS), ("_week", 7))
    for key, model in (("t1", T1), ("t2", T2)):
        counts = model.objects.filter(reviewed_at__lte=now).aggregate(**{
            f"{part}{suffix}": Count("id", filter=Q(reviewed_at__gt=now - timedelta(days=days), **extra))
            for suffix, days in windows
            for part, extra in (("all", {}), ("ballers", {"reviewer__in": ballers}))
        })
        for suffix, _days in windows:
            baller_share[key + suffix] = _pct(counts[f"ballers{suffix}"], counts[f"all{suffix}"])

    desk_reviews, colour_order = _desk_reviews(now, today, holders, reviewer_names)
    reviews_stats = {
        "baller_share": baller_share,
        "t1_total": t1_total,
        "t1_approved": t1_approved,
        "t1_denied": t1_denied,
        "t1_changes": t1_changes,
        "t1_approval_rate": _pct(t1_approved, t1_total),
        "t1_changes_rate": _pct(t1_changes, t1_total),
        "t1_denied_rate": _pct(t1_denied, t1_total),
        "t2_total": t2_total,
        "t2_breakdown": t2_breakdown,
        "t2_total_deductions_display": format_minutes(t2_total_deductions),
        "t3_total": t3_total,
        "t3_breakdown": t3_breakdown,
        "t3_payout_display": format_minutes(total_payout_minutes),
        "t3_airtable_display": format_minutes(t3_total_airtable_minutes),
        "total_layers_paid": total_layers_paid,
        # Formatted here: a snapshot stores the context as JSON, which would
        # turn a Decimal into a string anyway.
        "avg_payout_multiplier_display": (
            f"{sum(multipliers) / len(multipliers):.2f}x" if multipliers else None
        ),
        "t3_approved": len(multipliers),
        "top_t1": reviewer_leaderboard("t1_reviews"),
        "top_t2": reviewer_leaderboard("t2_reviews"),
        "top_t3": reviewer_leaderboard("t3_reviews"),
        "behind_on_quota": _behind_on_quota(now, holders),
        "desk_reviews": desk_reviews,
        "next_tier_approval": _next_tier_approval(now, reviewer_names, colour_order, approvals_since, review_weight, hide_few),
        "avg_reviews_to_pass_t3": avg_reviews_to_pass_t3,
        "avg_reviews_to_pass_t3_projects": avg_reviews_to_pass_t3_projects,
    }

    total_items = Item.objects.count()
    active_items = Item.objects.filter(deleted=False).count()
    deleted_items = Item.objects.filter(deleted=True).count()

    total_orders = Order.objects.count()
    order_counts = dict(
        Order.objects.values_list("status").annotate(n=Count("id")).values_list("status", "n")
    )
    order_status_labels = dict(Order.OrderStatus.choices)
    order_breakdown = add_bars([
        {"label": label, "value": order_counts.get(code, 0)}
        for code, label in order_status_labels.items()
    ])

    pending_orders = order_counts.get(Order.OrderStatus.PENDING, 0)
    # Reviewer shop orders are priced in review work, not pearls.
    pearl_orders = Order.objects.exclude(item__kind=Item.Kind.REVIEWER)
    pearl_totals = pearl_orders.aggregate(
        pending=Sum("cost", filter=Q(status=Order.OrderStatus.PENDING)),
        fulfilled=Sum("cost", filter=Q(status=Order.OrderStatus.FULFILLED)),
        refunded=Sum("cost", filter=Q(status=Order.OrderStatus.REFUNDED)),
    )
    pending_value = pearl_totals["pending"] or 0
    layers_spent = pearl_totals["fulfilled"] or 0
    refunded_layers = pearl_totals["refunded"] or 0

    top_items = add_bars([
        {"label": row["item__name"], "value": row["n"], "sub": f'{row["q"] or 0} qty'}
        for row in (
            Order.objects.exclude(status=Order.OrderStatus.DENIED)
            .values("item__name")
            .annotate(n=Count("id"), q=Sum("quantity"))
            .order_by("-n")[:10]
        )
    ])

    fulfillers = (
        User.objects.annotate(n=Count("orders_fulfilled"))
        .filter(n__gt=0)
        .select_related("hackclub_profile")
        .order_by("-n")[:10]
    )
    top_fulfillers = add_bars([{"label": display_name(u), "value": u.n} for u in fulfillers])

    shop_stats = {
        "total_items": total_items,
        "active_items": active_items,
        "deleted_items": deleted_items,
        "total_orders": total_orders,
        "order_breakdown": order_breakdown,
        "pending_orders": pending_orders,
        "pending_value": pending_value,
        "layers_spent": layers_spent,
        "refunded_layers": refunded_layers,
        "top_items": top_items,
        "top_fulfillers": top_fulfillers,
    }

    staff_users = User.objects.filter(is_staff=True).count()
    slack_linked = Profile.objects.exclude(slack_id="").count()
    # Balances below zero are life-preserver loans waiting on payouts. They are
    # counted on their own, so a pearl owed doesn't cancel out a pearl held.
    layers_in_circulation = Profile.objects.filter(layers__gt=0).aggregate(t=Sum("layers"))["t"] or 0
    avg_layers = Profile.objects.aggregate(a=Avg("layers"))["a"] or 0
    on_loan = Profile.objects.filter(layers__lt=0).aggregate(t=Sum("layers"), n=Count("id"))
    layers_owed = -(on_loan["t"] or 0)

    top_holders = add_bars([
        {"label": display_name(p.user), "value": p.layers}
        for p in Profile.objects.select_related("user", "user__hackclub_profile")
        .order_by("-layers")[:10]
    ])

    users_stats = {
        "total": total_users,
        "staff": staff_users,
        "slack_linked": slack_linked,
        "last_7": signups_last_7,
        "layers_in_circulation": layers_in_circulation,
        "avg_layers": round(avg_layers, 1),
        "layers_owed": layers_owed,
        "users_on_loan": on_loan["n"],
        "top_holders": top_holders,
        "roles": _role_counts(holders),
    }

    total_audit = AuditLog.objects.count()
    audit_last_24h = AuditLog.objects.filter(created_at__gte=last_24h).count()
    audit_actions = add_bars([
        {"label": row["action"], "value": row["n"]}
        for row in AuditLog.objects.values("action").annotate(n=Count("id")).order_by("-n")[:15]
    ])

    audit_stats = {
        "total": total_audit,
        "last_24h": audit_last_24h,
        "actions": audit_actions,
    }

    return {
        "activity": activity_stats,
        "funnel": funnel_stats,
        "streaks": build_streak_stats(now),
        "hours": hours_stats,
        "projects": projects_stats,
        "ships": ships_stats,
        "reviews": reviews_stats,
        "shop": shop_stats,
        "users": users_stats,
        "audit": audit_stats,
    }


# The dates in the context, which JSON flattens to ISO strings on the way into
# a snapshot and which have to come back as dates for the template's |date.
SNAPSHOT_DATE_KEYS = [
    ("hours", "week_start"),
    ("hours", "challenge_start"),
    ("hours", "challenge_end"),
    ("ships", "week_start"),
    ("ships", "month_start"),
    ("ships", "challenge_start"),
    ("ships", "challenge_end"),
]


def take_snapshot(now=None):
    """Write (or rewrite) the snapshot for the local day `now` falls on."""
    now = now or timezone.now()
    data = json.loads(json.dumps(build_metrics(now), cls=DjangoJSONEncoder))
    snapshot, _ = MetricsSnapshot.objects.update_or_create(
        day=timezone.localdate(now, weeks.zone()),
        defaults={"taken_at": now, "data": data},
    )
    return snapshot


def _snapshot_context(snapshot):
    context = snapshot.data
    for section, key in SNAPSHOT_DATE_KEYS:
        value = context.get(section, {}).get(key)
        if value:
            context[section][key] = parse_date(value)
    return context


@staff_member_required
@check_perms(["atlantis_site.metrics", "atlantis_site.organizer"])
@timezone.override(settings.CHALLENGE_TIMEZONE)
def metrics(request):
    """The live page, or with ?day=YYYY-MM-DD the snapshot taken at the end of
    that day. The timezone override is for the template: |date renders the
    generated time in Eastern, the zone the snapshot days are named in."""
    snapshot = None
    requested = request.GET.get("day")
    if requested:
        try:
            day = parse_date(requested)
        except ValueError:
            day = None
        if day is None:
            raise Http404("Not a date.")
        snapshot = get_object_or_404(MetricsSnapshot, day=day)
        context = _snapshot_context(snapshot)
        context["generated_at"] = snapshot.taken_at
    else:
        now = timezone.now()
        # The first day the approval-rate charts count from, whole, in the
        # program's timezone. Live only: a snapshot's figures are fixed.
        approvals_since = request.GET.get("approvals_since", "").strip()
        try:
            since_day = parse_date(approvals_since)
        except ValueError:
            since_day = None
        if since_day is None:
            approvals_since = ""
        # How much review counts weigh in the scatter fit, 0 to 1. Live only
        # too: a snapshot was fitted at the default.
        try:
            review_weight = min(1.0, max(0.0, float(request.GET.get("review_weight", ""))))
        except ValueError:
            review_weight = REVIEW_WEIGHT_DEFAULT
        hide_few = request.GET.get("hide_few") == "1"
        context = build_metrics(
            now,
            approvals_since=since_day and datetime.combine(since_day, time.min, tzinfo=weeks.zone()),
            review_weight=review_weight,
            # Off unless asked: leaves the badged reviewers off the σ leaderboards.
            hide_few=hide_few,
        )
        context["generated_at"] = now
        context["approvals_since"] = approvals_since
        context["review_weight"] = review_weight
        context["hide_few"] = hide_few

    context["snapshot"] = snapshot
    context["snapshot_days"] = list(MetricsSnapshot.objects.values_list("day", flat=True))
    return render(request, "root/metrics.html", context)
