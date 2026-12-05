import configparser
from unittest import mock

from citation.models import Container, Publication
from django.core.management import call_command
from django.db import connection
from django.test import override_settings

from catalog.settings import prod

from .common import BaseTest


@override_settings(
    ROOT_URLCONF=prod.ROOT_URLCONF,
    MIDDLEWARE=prod.MIDDLEWARE,
    SESSION_ENGINE=prod.SESSION_ENGINE,
    CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "archive-tests"}},
)
class ArchiveTest(BaseTest):
    def test_private_routes_are_absent_and_public_routes_reject_writes(self):
        for path in (
            "/admin/",
            "/accounts/login/",
            "/accounts/password_reset/",
            "/cas/asu/login/",
            "/curator/",
            "/curator/export/",
            "/curator/contact-us/",
            "/publications/add/",
            "/merges/",
            "/merges/create/",
            "/autocomplete/",
            "/api/publications/",
            "/api/author/00000000-0000-0000-0000-000000000001/update/",
        ):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 404)
                self.assertEqual(self.client.post(path).status_code, 404)
        for path in ("/", "/publications/", "/publications/1/", "/visualization/"):
            with self.subTest(path=path):
                self.assertEqual(self.client.post(path).status_code, 405)

    def test_archive_pages_with_only_reader_grants(self):
        journal = Container.objects.create(name="Public journal")
        reviewed = Publication.objects.create(
            container=journal,
            title="Reviewed study",
            added_by=self.user,
            status=Publication.Status.REVIEWED,
            date_published_text="2001",
            contact_email="private@example.org",
        )
        private = Publication.objects.create(
            container=journal, title="Unreviewed study", added_by=self.user, status=Publication.Status.UNREVIEWED
        )
        config = configparser.ConfigParser()
        config.read_dict({"db": {"PASSWORD": "test-only-password"}})
        with mock.patch(
            "catalog.core.management.commands.configure_archive_reader.configparser.ConfigParser", return_value=config
        ):
            call_command("configure_archive_reader")
            call_command("configure_archive_reader")
        # Role creation, grants and SET LOCAL are scoped to this TestCase transaction.
        with connection.cursor() as cursor:
            cursor.execute("SET LOCAL ROLE catalog_archive_reader")
            cursor.execute(
                "SELECT has_table_privilege(current_user, 'citation_publication', 'UPDATE'), "
                "has_table_privilege(current_user, 'auth_user', 'SELECT')"
            )
            self.assertEqual(cursor.fetchone(), (False, False))
        self.assertEqual(self.client.head("/").status_code, 200)
        detail = self.client.get(f"/publications/{reviewed.pk}/")
        self.assertContains(detail, reviewed.title)
        self.assertNotContains(detail, reviewed.contact_email)
        self.assertEqual(self.client.get(f"/publications/{private.pk}/").status_code, 404)
        with (
            mock.patch("catalog.core.views.PublicationDocSearch") as search,
            mock.patch(
                "catalog.core.views.data_access.get_publication_pks_matching_search_criteria",
                return_value=[reviewed.pk],
            ),
        ):
            query = search.return_value.find.return_value.__getitem__.return_value.agg_by_count.return_value
            query.cache = {}
            query.execute.return_value.hits.total.value = 0
            self.assertEqual(self.client.get("/publications/").status_code, 200)
            self.assertContains(self.client.get("/visualization/"), "Found <b>1</b> matching publications")
