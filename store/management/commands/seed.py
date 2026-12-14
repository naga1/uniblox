from django.core.management.base import BaseCommand

from store.db import get_db
from store.seed import PRODUCTS, seed


class Command(BaseCommand):
    help = "Create indexes and seed products (idempotent). --reset wipes all store data first."

    def add_arguments(self, parser):
        parser.add_argument("--reset", action="store_true")

    def handle(self, *args, reset=False, **options):
        seed(get_db(), reset=reset)
        self.stdout.write(self.style.SUCCESS(f"Seeded {len(PRODUCTS)} products (reset={reset})."))
