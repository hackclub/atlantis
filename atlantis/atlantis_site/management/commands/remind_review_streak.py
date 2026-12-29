"""At 11pm their time, DM any reviewer whose daily streak is about to end.

A reviewer's streak (daily_streak.py) survives a day only if they make
DAILY_GOAL project reviews before their own midnight. Whoever has a run going
and is still short when their clock reaches REMIND_HOUR gets one DM saying how
many reviews are left.

Nobody without a run going is told anything. A nightly "you didn't review
today" to everyone with the permission would be nagging. The DM is there to
save something they already built.

Safe to run as often as you like. Outside a reviewer's 11pm hour it does
nothing for them, and a ReviewStreakReminder row (keyed on their local date)
means each person hears once a day however many times it runs in that hour.
The scheduler runs it every few minutes, so the DM goes out a little after
eleven in every zone, and one missed run is made up by the next.
"""

from datetime import timedelta

from django.core.management.base import BaseCommand
from django.db import IntegrityError, transaction
from django.utils import timezone

from ...daily_streak import (
    REMIND_HOUR, daily_streaks, ensure_zone, streak_keepers,
)
from ...models import T1, T2, T3, Profile, ReviewStreakReminder

# Reviewed this recently, or they can't have a run going. A run needs a full
# day on the reviewer's local yesterday or today, and yesterday began less
# than 48 hours ago in any zone. The margin is for luck.
LOOKBACK = timedelta(days=3)


class Command(BaseCommand):
    help = "At 11pm local time, DM reviewers short of today's reviews that their streak is about to end."

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Report who would be DMed, and send and write nothing.",
        )

    def handle(self, *args, **options):
        now = timezone.now()
        dry = options["dry_run"]

        since = now - LOOKBACK
        recent = set()
        for model in (T1, T2, T3):
            recent.update(
                model.objects.filter(reviewed_at__gte=since)
                .values_list("reviewer_id", flat=True)
                .distinct()
            )

        profiles = (
            Profile.objects.filter(user_id__in=recent, banned=False)
            .exclude(slack_id="")
            .select_related("user")
        )
        # Whose 11pm it is, by zone: a day is cut the same way for everyone in
        # one, so their streaks can be worked out together.
        due = {}
        for profile in profiles:
            zone = ensure_zone(profile, save=not dry)
            if now.astimezone(zone).hour == REMIND_HOUR:
                due.setdefault(zone, []).append(profile)

        everyone = [profile.user_id for group in due.values() for profile in group]
        keepers = streak_keepers(everyone) if everyone else set()
        reminded = set(
            ReviewStreakReminder.objects
            .filter(user__in=everyone, day__in={now.astimezone(zone).date() for zone in due})
            .values_list("user", "day")
        ) if everyone else set()

        at_risk = []
        for zone, group in due.items():
            day = now.astimezone(zone).date()
            group = [
                profile for profile in group
                if profile.user_id in keepers and (profile.user_id, day) not in reminded
            ]
            if not group:
                continue
            streaks = daily_streaks([profile.user_id for profile in group], zone, now)
            at_risk += [
                (profile, zone, streaks[profile.user_id]) for profile in group
                if streaks[profile.user_id].at_risk
            ]

        sent = 0
        for profile, zone, streak in at_risk:
            user = profile.user
            sent += 1
            if dry:
                self.stdout.write(
                    f"  would DM {user.username}: {streak.days}-day streak, "
                    f"{streak.left} left ({zone})"
                )
                continue
            self._remind(profile, streak)

        verb = "Would send" if dry else "Sent"
        self.stdout.write(self.style.SUCCESS(f"{verb} {sent} review streak reminder(s)."))

    def _remind(self, profile, streak):
        """Claim the reminder, then send it, so a crash can't send it twice."""
        # Imported here so a --dry-run never builds the Slack client.
        from ...views.helpers import send_slack_dm

        try:
            with transaction.atomic():
                ReviewStreakReminder.objects.create(user=profile.user, day=streak.date)
        except IntegrityError:
            # Another run got there first.
            return False

        days = f"{streak.days}-day"
        reviews = "review" if streak.left == 1 else "reviews"
        return send_slack_dm(
            f":fire: Your {days} review streak ends at midnight! You've done "
            f"{streak.today} of today's {streak.goal} reviews, so *{streak.left} more "
            f"{reviews}* will keep it going: https://atlantis.hackclub.com/root/",
            profile.slack_id,
        )
