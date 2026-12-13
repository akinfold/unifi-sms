from django.core.management.base import BaseCommand
from inbox.audit import event
from inbox.views import initialized


class Command(BaseCommand):
    help = "Show setup instructions before the first administrator is created."

    def handle(self, *args, **options):
        if not initialized():
            event("access", "setup.required", route="/setup/")
