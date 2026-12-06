from django.core.management.base import BaseCommand

from market.services import ingest

from ._base import job_lock


class Command(BaseCommand):
    help = "Scrape today's NSE closing prices (one request, from the first source that works) and store them."

    def handle(self, *args, **opts):
        with job_lock(self):
            n = ingest.update_daily_prices()
        self.stdout.write(self.style.SUCCESS(f"Stored {n} daily closes"))
