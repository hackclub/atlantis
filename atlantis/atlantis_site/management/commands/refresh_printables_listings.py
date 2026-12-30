"""Refresh the stored Printables file lists the organizers' upload figures
are read from.

Meant to be run on a timer (see scheduler.sh). Each run looks up the open
projects whose list is missing or older than --max-age-hours, missing ones
first then oldest, at most --limit of them, a few seconds apart, and stops at
the first rate limit, leaving the rest for the next run.

    python manage.py refresh_printables_listings
    python manage.py refresh_printables_listings --limit 20 --max-age-hours 12
"""

from datetime import timedelta

from django.core.management.base import BaseCommand

from ... import printables_check


class Command(BaseCommand):
    help = "Refresh the stored Printables file lists that are missing or stale."

    def add_arguments(self, parser):
        parser.add_argument("--limit", type=int, default=50, help="Look up at most this many models.")
        parser.add_argument(
            "--max-age-hours", type=float, default=24,
            help="Refresh lists older than this many hours.",
        )

    def handle(self, *args, **options):
        done = printables_check.refresh_stale_listings(
            options["limit"], timedelta(hours=options["max_age_hours"]), log=self.stdout.write,
        )
        self.stdout.write(f"Refreshed {done} Printables file list(s).")
