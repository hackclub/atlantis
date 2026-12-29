"""Settle every challenge week that has finished, and tell people who's out.

Nothing on the site waits for this: a page works out where someone stands from
their timelapses and savers whenever it is asked, so a week is judged correctly
whether or not this has run. What the command adds is the two things a lazy
read cannot do — write down what the week looked like at the moment it closed,
and send the one DM telling someone they have been dropped.

Safe to run late, twice, or every hour. A week is only settled once (the
WeekOutcome row is the claim) and a DM only goes out once (notified_at is the
marker), so the usual cron is:

    0 * * * *  python manage.py close_week

Hourly rather than weekly on purpose: the deadline is local midnight Eastern
and the host's clock is UTC, so an hourly run settles every week within the
hour of it ending without anything having to agree about zones.
"""

from django.core.management.base import BaseCommand
from django.utils import timezone

from ... import challenge, weeks
from ...models import Profile, WeekOutcome


class Command(BaseCommand):
    help = "Record the outcome of every finished challenge week and DM anyone dropped."

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Report what would be written and sent, and write nothing.",
        )
        parser.add_argument(
            "--no-notify",
            action="store_true",
            help="Settle the weeks but send no Slack DMs.",
        )
        parser.add_argument(
            "--week",
            type=int,
            default=None,
            help="Settle only this week (it still has to have finished).",
        )

    def handle(self, *args, **options):
        now = timezone.now()
        dry = options["dry_run"]
        notify = not options["no_notify"]

        closed = weeks.closed_weeks(now)
        if options["week"] is not None:
            if options["week"] not in closed:
                self.stdout.write(
                    self.style.WARNING(f"Week {options['week']} hasn't finished yet.")
                )
                return
            closed = [options["week"]]

        if not closed:
            self.stdout.write("No week has finished yet.")
            return

        # Only people who have a profile — the accounts that came through the
        # HCA login and are actually in the program.
        profiles = list(Profile.objects.select_related("user"))
        # Everyone's weeks and outcomes at once: one at a time it was a dozen
        # queries for every account on the site, every hour.
        states = challenge.standings_for([profile.user_id for profile in profiles], now)
        outcomes = self._outcomes(closed)
        settled = notified = 0

        # A short week is still live until its buffer closes at 2am, and the
        # first of a grace pair short until the second closes too, so there's
        # nothing to write down about it yet. Nor about a last week this person
        # was given extra days on, which closed for everyone else but is still
        # running for them.
        finished = {
            profile.user_id: [
                week for week in (states[profile.user_id].weeks[index - 1] for index in closed)
                if week.closed and not week.pending
            ]
            for profile in profiles
        }

        if not dry:
            unsettled = [
                (user_id, week) for user_id, over in finished.items() for week in over
                if (user_id, week.index) not in outcomes
            ]
            if unsettled:
                settled = len(unsettled)
                self._settle(unsettled)
                outcomes = self._outcomes(closed)

        for profile in profiles:
            user = profile.user
            state = states[user.id]
            untold = []

            for week in finished[user.id]:
                index = week.index
                row = outcomes.get((user.id, index))
                if row is None:
                    # Only on a dry run: anything else has just written it.
                    settled += 1
                    self.stdout.write(
                        f"  would settle {user.username} week {index}: "
                        f"{week.credited_minutes}m, {'met' if week.met else 'MISSED'}"
                    )
                    continue

                # The DM goes to whoever is out *now*, which is not the same as
                # whoever missed this week: someone who missed week 3 and bought
                # their way back in should not be told they are out, and the
                # marker means they are never told twice.
                if week.missed and row.notified_at is None and state.eliminated:
                    if not dry:
                        untold.append(index)
                    else:
                        notified += 1
                        self.stdout.write(f"  would DM {user.username} about week {index}")

            if untold:
                notified += self._notify(profile, untold, now)

        verb = "Would settle" if dry else "Settled"
        self.stdout.write(self.style.SUCCESS(
            f"{verb} {settled} week outcome(s) across weeks {closed}; "
            f"{'would send' if dry else 'sent'} {notified} DM(s)."
        ))

    def _outcomes(self, closed):
        """{(user id, week): WeekOutcome} for the weeks being settled."""
        return {
            (row.user_id, row.week_index): row
            for row in WeekOutcome.objects.filter(week_index__in=closed)
        }

    def _settle(self, unsettled):
        """Write down how each (user id, week) ended. A row that is already
        there is left as it was, which is the idempotency."""
        WeekOutcome.objects.bulk_create(
            [
                WeekOutcome(
                    user_id=user_id,
                    week_index=week.index,
                    real_minutes=week.tracked_minutes,
                    passed=week.met,
                )
                for user_id, week in unsettled
            ],
            batch_size=1000,
            ignore_conflicts=True,
        )

    def _notify(self, profile, indexes, now):
        """One DM per missed week, to someone who is still out because of it.

        Returns how many of these weeks were still due one. Everyone's weeks
        were read at the start of the run, and each DM before this one took a
        call to Slack, so this person's are read again: they may have bought
        their way back in since, or another run may have told them.
        """
        state = challenge.standing(profile.user, now)
        if not state.eliminated:
            return 0
        rows = {row.week_index: row for row in WeekOutcome.objects.filter(user=profile.user)}

        told = 0
        for index in indexes:
            week, row = state.weeks[index - 1], rows.get(index)
            if row is None or row.notified_at is not None or not week.missed:
                continue
            # The grace pair missed together, so it gets one DM, not one per week.
            pair = weeks.grace_pair(index) if week.grace else ()
            if not any(i in rows and rows[i].notified_at is not None for i in pair):
                self._send(profile, state, week)
            # Marked either way. A user with no Slack id has nowhere to be told,
            # and leaving it null would have every future run try again forever.
            row.notified_at = timezone.now()
            row.save(update_fields=["notified_at"])
            told += 1
        return told

    def _send(self, profile, state, week):
        # Imported here rather than at module scope so the Slack client isn't
        # built for a --dry-run that will never send anything.
        from ...views.helpers import send_slack_dm

        if not profile.slack_id:
            return
        hours = state.saver_hours_needed
        if week.grace:
            missed = f"{weeks.grace_minutes(week.index) // 60} hours across {week.grace_label}"
        else:
            missed = f"{weeks.WEEKLY_HOURS} hours for week {week.index}"
        send_slack_dm(
            f"You didn't hit {missed}, "
            "so you're out of Atlantis for now. "
            f"Buying {hours} missed-week streak saver{'s' if hours != 1 else ''} "
            "in the shop puts you back in: https://atlantis.hackclub.com/shop/ "
            "You can still make projects, journal and ship while you're out, "
            "so if you're short on pearls, your ships can earn them.",
            profile.slack_id,
        )
