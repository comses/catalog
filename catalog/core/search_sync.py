from collections import defaultdict

from citation.models import Publication
from citation.signals import publications_changed
from django.apps import apps
from django.db import transaction
from django.dispatch import receiver

from .models import PendingSearchUpdate
from .search_indexes import RELATED_DOCUMENTS, refresh_search_documents


@transaction.atomic
def process_search_updates(pending):
    # Lock through the ES write and acknowledgement. A concurrent enqueue for the
    # same object will insert fresh work after this transaction deletes its row.
    rows = list(pending.select_for_update().order_by("model_label", "object_id"))
    grouped = defaultdict(list)
    for row in rows:
        grouped[row.model_label].append(row.object_id)
    for label, ids in grouped.items():
        model = apps.get_model(label)
        if model is Publication:
            refresh_search_documents(publication_ids=ids)
        else:
            refresh_search_documents(sender=model, related_ids=ids)
    PendingSearchUpdate.objects.filter(pk__in=[row.pk for row in rows]).delete()


@receiver(publications_changed, dispatch_uid="catalog_refresh_search_documents")
def refresh_changed_publications(sender, publication_ids, related_ids=(), **kwargs):
    keys = {(Publication._meta.label, pk) for pk in publication_ids}
    if sender in RELATED_DOCUMENTS:
        keys.update((sender._meta.label, pk) for pk in related_ids)
    # The signal runs after commit. Persist the IDs before the first ES request
    # so a failed or interrupted refresh can be replayed from current DB state.
    rows = PendingSearchUpdate.objects.bulk_create(
        [PendingSearchUpdate(model_label=label, object_id=pk) for label, pk in sorted(keys)],
        update_conflicts=True,
        unique_fields=["model_label", "object_id"],
        update_fields=["queued_at"],
    )
    process_search_updates(PendingSearchUpdate.objects.filter(pk__in=[row.pk for row in rows]))
