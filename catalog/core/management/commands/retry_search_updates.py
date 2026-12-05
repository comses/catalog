from django.core.management.base import BaseCommand, CommandError
from elasticsearch.helpers import BulkIndexError

from catalog.core.models import PendingSearchUpdate
from catalog.core.search_sync import process_search_updates


class Command(BaseCommand):
    help = "Replay pending search updates from current database records."

    def handle(self, *args, **options):
        pending = PendingSearchUpdate.objects.order_by("pk")
        last_pk = 0
        failed = 0
        while batch := list(pending.filter(pk__gt=last_pk).values_list("pk", flat=True)[:100]):
            try:
                process_search_updates(pending.filter(pk__in=batch))
            except BulkIndexError:
                # Isolate per-document errors so one invalid record cannot block later withdrawals.
                for pk in batch:
                    try:
                        process_search_updates(pending.filter(pk=pk))
                    except BulkIndexError as error:
                        self.stderr.write(f"Pending search update {pk}: {error}")
                        failed += 1
            last_pk = batch[-1]
        if failed:
            raise CommandError(f"{failed} search updates still pending")
