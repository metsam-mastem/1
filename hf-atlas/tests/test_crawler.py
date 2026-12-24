import json
import tempfile
import unittest
from pathlib import Path

from hf_atlas.crawler import Store, Crawler, safe_repo_path


class StoreTests(unittest.TestCase):
    def test_resource_upsert_and_resume_detection(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "state.sqlite3")
            self.assertIsNone(store.revision_for("model", "org/demo"))
            store.save_resource("model", "org/demo", {"id": "org/demo", "sha": "abc"})
            self.assertEqual(store.revision_for("model", "org/demo"), "abc")
            store.mark("model", "org/demo", "CRAWLED", 2)
            row = store.db.execute("SELECT revision,status,file_count FROM resources").fetchone()
            self.assertEqual(row, ("abc", "CRAWLED", 2))
            store.close()

    def test_revision_change_is_detected(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "state.sqlite3")
            store.save_resource("model", "org/demo", {"id": "org/demo", "sha": "v1"})
            self.assertEqual(store.revision_for("model", "org/demo"), "v1")
            store.save_resource("model", "org/demo", {"id": "org/demo", "sha": "v2"})
            self.assertEqual(store.revision_for("model", "org/demo"), "v2")
            store.close()

    def test_file_metadata_upsert(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "state.sqlite3")
            store.save_files("space", "org/demo", "rev1", [{"path": "app.py", "size": 12, "blob_id": "b1", "metadata": {}}])
            row = store.db.execute("SELECT path,size_bytes,blob_id,scan_revision FROM repo_files").fetchone()
            self.assertEqual(row, ("app.py", 12, "b1", "rev1"))
            self.assertTrue(store.file_seen("space", "org/demo", "app.py", "rev1"))
            self.assertFalse(store.file_seen("space", "org/demo", "app.py", "rev2"))
            store.close()


class PathSafetyTests(unittest.TestCase):
    def test_rejects_parent_traversal(self):
        with self.assertRaises(ValueError):
            safe_repo_path("org/demo", "../../outside.txt")

    def test_rejects_absolute_path(self):
        with self.assertRaises(ValueError):
            safe_repo_path("org/demo", "/etc/passwd")

    def test_accepts_nested_repository_path(self):
        result = safe_repo_path("org/demo", "src/main.py")
        self.assertEqual(result, Path("org_demo", "src", "main.py"))

    def test_rejects_windows_separator_and_drive_paths(self):
        with self.assertRaises(ValueError):
            safe_repo_path("org/demo", "..\\outside.txt")
        with self.assertRaises(ValueError):
            safe_repo_path("org/demo", "C:/outside.txt")


class FakeHubApi:
    token = None

    def list_models(self, **kwargs):
        return iter([{"id": "org/model", "sha": "rev1"}])

    def list_datasets(self, **kwargs):
        return iter([])

    def list_spaces(self, **kwargs):
        return iter([])

    def list_collections(self, **kwargs):
        return iter([{"slug": "org/list", "lastModified": "2026-01-01"}])

    def get_collection(self, slug):
        return {"slug": slug, "items": [{"type": "models", "id": "org/model"}]}

    def list_papers(self, **kwargs):
        return iter([{"id": "2401.00001", "title": "Example paper"}])

    def list_repo_tree(self, **kwargs):
        return iter([{"path": "README.md", "size": 12, "blob_id": "blob-1", "type": "file"}])


class CrawlerIntegrationTests(unittest.TestCase):
    def test_run_exports_inventory_and_resumes_completed_resources(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "crawl"
            first = Crawler(output=output, max_runtime_seconds=0)
            first.api = FakeHubApi()
            report = first.run()
            self.assertEqual(report["run_stats"]["discovered"], 3)
            self.assertEqual(report["database_summary"]["repository_files"], 1)
            self.assertTrue((output / "resources.jsonl").exists())
            self.assertTrue((output / "repository-files.jsonl").exists())
            self.assertTrue((output / "errors.jsonl").exists())
            latest = json.loads((output / "latest-run.json").read_text(encoding="utf-8"))
            self.assertEqual(latest["scope"], ["model", "dataset", "space", "collection", "paper"])

            second = Crawler(output=output, max_runtime_seconds=0)
            second.api = FakeHubApi()
            resumed = second.run()
            self.assertEqual(resumed["run_stats"]["skipped"], 3)
            self.assertEqual(resumed["run_stats"]["discovered"], 0)


class CrawlerPolicyTests(unittest.TestCase):
    def test_collection_and_paper_identifiers_are_supported(self):
        self.assertEqual(Crawler.entity_id("collection", {"slug": "owner/list"}), "owner/list")
        self.assertEqual(Crawler.entity_id("paper", {"id": "2401.00001"}), "2401.00001")

    def test_file_record_ignores_directories(self):
        self.assertIsNone(Crawler.file_record({"path": "src", "type": "directory"}))
        self.assertEqual(Crawler.file_record({"path": "src/main.py", "size": 8})["path"], "src/main.py")

    def test_only_small_text_like_files_are_selected(self):
        crawler = Crawler.__new__(Crawler)
        crawler.max_text_bytes = 1024
        self.assertTrue(crawler.should_download({"path": "README.md", "size": 100}))
        self.assertFalse(crawler.should_download({"path": "weights/model.safetensors", "size": 100}))
        self.assertFalse(crawler.should_download({"path": "large.py", "size": 2048}))


if __name__ == "__main__":
    unittest.main()
