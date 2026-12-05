import configparser

from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction

# These are the relations read by publication details and the visualization dataframes.
# Keep account, audit, submission and correspondence tables out of the web role.
TABLES = (
    "citation_publication",
    "citation_container",
    "citation_author",
    "citation_publicationauthors",
    "citation_platform",
    "citation_publicationplatforms",
    "citation_sponsor",
    "citation_publicationsponsors",
    "citation_tag",
    "citation_publicationtags",
    "citation_modeldocumentation",
    "citation_publicationmodeldocumentations",
    "citation_codearchiveurl",
    "citation_codearchiveurlcategory",
)


class Command(BaseCommand):
    help = "Provision the PostgreSQL login used by the public archive."

    @transaction.atomic
    def handle(self, *args, **options):
        config = configparser.ConfigParser()
        config.read("/run/secrets/catalog_archive_config")
        password = config.get("db", "PASSWORD")
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT shobj_description(oid, 'pg_authid') FROM pg_roles WHERE rolname = 'catalog_archive_reader'"
            )
            existing = cursor.fetchone()
            if existing is None:
                cursor.execute("CREATE ROLE catalog_archive_reader LOGIN")
                cursor.execute("COMMENT ON ROLE catalog_archive_reader IS 'CoMSES Catalog archive web role'")
            elif existing[0] != "CoMSES Catalog archive web role":
                raise CommandError("catalog_archive_reader already exists and is not managed by Catalog")
            cursor.execute("ALTER ROLE catalog_archive_reader PASSWORD %s", [password])
            cursor.execute("ALTER ROLE catalog_archive_reader SET default_transaction_read_only = on")
            cursor.execute("GRANT USAGE ON SCHEMA public TO catalog_archive_reader")
            tables = ", ".join(f"public.{name}" for name in TABLES)
            cursor.execute(f"GRANT SELECT ON {tables} TO catalog_archive_reader")
