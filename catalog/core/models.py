from django.db import models


class PendingSearchUpdate(models.Model):
    model_label = models.CharField(max_length=100)
    object_id = models.BigIntegerField()
    queued_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=("model_label", "object_id"), name="core_pending_search_object"),
        ]
