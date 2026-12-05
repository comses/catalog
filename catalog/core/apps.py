from django.apps import AppConfig
from django.conf import settings


class CoreConfig(AppConfig):
    name = "catalog.core"

    def ready(self):
        if settings.ARCHIVE_ONLY:
            return
        from . import search_sync  # noqa: F401
