import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SELECTOR = Path(__file__).resolve().parents[1] / "checkout-archive-release.sh"
FLOOR_REF = "refs/catalog/archive-floor"


class ArchiveCheckoutTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.repo = Path(temporary.name)
        self.env = dict(os.environ, HOME=temporary.name)
        self.installed = self.repo / ".local/bin/catalog-checkout-archive"
        self.git("init", "-qb", "main")
        self.git("config", "user.name", "test")
        self.git("config", "user.email", "test@example.invalid")
        self.legacy = self.commit("legacy")
        archive = self.repo / "catalog/archive_urls.py"
        archive.parent.mkdir()
        archive.touch()
        self.git("add", "catalog")
        self.floor = self.commit("archive")
        self.main = self.commit("next release")
        self.git("remote", "add", "origin", str(self.repo))
        self.git("fetch", "-q", "origin")

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.repo, env=self.env, text=True).strip()

    def commit(self, message):
        self.git("commit", "--allow-empty", "-qm", message)
        return self.git("rev-parse", "HEAD")

    def invoke(self, *args, check=True):
        return subprocess.run(args, cwd=self.repo, env=self.env, capture_output=True, check=check)

    def test_install_retries_the_same_floor_and_refuses_conflicts(self):
        self.assertNotEqual(self.invoke(SELECTOR, "--install", self.legacy, check=False).returncode, 0)
        self.assertNotEqual(self.invoke("git", "show-ref", "--verify", FLOOR_REF, check=False).returncode, 0)
        self.assertFalse(self.installed.exists())
        self.installed.mkdir(parents=True)  # block the final rename after pinning succeeds
        self.assertNotEqual(self.invoke(SELECTOR, "--install", self.floor, check=False).returncode, 0)
        self.assertEqual(self.git("rev-parse", FLOOR_REF), self.floor)
        self.installed.rmdir()
        self.invoke(SELECTOR, "--install", self.floor)
        self.assertTrue(os.access(self.installed, os.X_OK))
        self.assertEqual(self.installed.read_bytes(), SELECTOR.read_bytes())
        installed_inode = self.installed.stat().st_ino
        self.assertNotEqual(self.invoke(SELECTOR, "--install", self.main, check=False).returncode, 0)
        self.assertEqual(self.git("rev-parse", FLOOR_REF), self.floor)
        self.assertEqual(self.installed.stat().st_ino, installed_inode)

    def test_host_selector_checks_fetched_history_before_checkout(self):
        self.invoke(SELECTOR, "--install", self.floor)
        self.git("checkout", "-qb", "topic")
        topic = self.commit("unmerged")
        self.git("checkout", "-q", "--detach", self.main)
        # A stale tracking ref includes the topic until the selector fetches main.
        self.git("update-ref", "refs/remotes/origin/main", topic)
        manifest = self.repo / "manifest.json"
        for revision in (topic, self.legacy):
            with self.subTest(revision=revision):
                manifest.write_text(json.dumps({"catalog_revision": revision}))
                denied = self.invoke(self.installed, manifest, check=False)
                self.assertNotEqual(denied.returncode, 0)
                self.assertEqual(self.git("rev-parse", "HEAD"), self.main)
        self.assertEqual(self.git("rev-parse", "origin/main"), self.main)
        for revision in (self.floor, self.main):
            manifest.write_text(json.dumps({"catalog_revision": revision}))
            self.invoke(self.installed, manifest)
            self.assertEqual(self.git("rev-parse", "HEAD"), revision)
