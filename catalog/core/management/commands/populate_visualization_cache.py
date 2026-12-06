import pickle

from django.core.cache import cache
from django.core.management.base import BaseCommand
from pandas import DataFrame

from catalog.core.visualization.data_access import visualization_cache


class Command(BaseCommand):
    help = """Build pandas dataframe cache of primary data"""

    def add_arguments(self, parser):
        mode = parser.add_mutually_exclusive_group()
        mode.add_argument(
            "--clear",
            action="store_true",
            help="Clear application caches before rebuilding visualization data.",
        )
        mode.add_argument("--check", action="store_true", help="Check whether existing visualization data can be read.")
        mode.add_argument("--invalidate", action="store_true", help="Expire only the visualization data.")

    def handle(self, *args, **options):
        keys = set(visualization_cache.CREATE_RELATED_DF)
        if options["check"]:
            try:
                compatible = all(isinstance(value, DataFrame) for value in cache.get_many(keys).values())
            except (AttributeError, EOFError, ImportError, pickle.UnpicklingError, TypeError, ValueError):
                compatible = False
            self.stdout.write("compatible" if compatible else "incompatible")
            return
        if options["invalidate"]:
            cache.delete_many(keys)
            return
        if options["clear"]:
            cache.clear()
        visualization_cache.get_or_create_many()
