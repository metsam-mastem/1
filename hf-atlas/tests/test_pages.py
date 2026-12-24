import tempfile
import unittest
from pathlib import Path

from hf_atlas.pages import ExtractedPage, PageCrawler, normalize_url


class FakePageCrawler(PageCrawler):
    def fetch(self, url, limit):
        if url.endswith("/robots.txt"):
            body = b"User-agent: *\nAllow: /\nSitemap: https://huggingface.co/sitemap.xml\n"
            return body, {"content-type": "text/plain", "x-hf-atlas-final-url": url}, 200
        if url.endswith("/sitemap.xml"):
            body = b"<urlset><url><loc>https://huggingface.co/models</loc></url></urlset>"
            return body, {"content-type": "application/xml", "x-hf-atlas-final-url": url}, 200
        body = b"<html><head><title>Models</title></head><body><h1>Model index</h1><p>Public models</p></body></html>"
        return body, {"content-type": "text/html; charset=utf-8", "x-hf-atlas-final-url": url}, 200


class PageCrawlerIntegrationTests(unittest.TestCase):
    def test_sitemap_to_page_inventory(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "out"
            crawler = FakePageCrawler(Path(tmp) / "state.sqlite3", output, max_pages=10,
                                      max_runtime_seconds=0, delay_seconds=0.5)
            report = crawler.run()
            self.assertEqual(report["run_stats"]["sitemaps"], 1)
            self.assertEqual(report["run_stats"]["crawled"], 1)
            self.assertEqual(report["queued_remaining"], 0)
            self.assertTrue((output / "web-pages.jsonl").exists())
            self.assertTrue((output / "web-links.jsonl").exists())
            import json
            rows = [json.loads(line) for line in (output / "web-pages.jsonl").read_text().splitlines()]
            self.assertEqual(rows[0]["title"], "Models")


class PageParserTests(unittest.TestCase):
    def test_extracts_title_description_headings_text_and_links(self):
        parser = ExtractedPage()
        parser.feed('''<html><head><title>Models</title><meta name="description" content="Hub catalogue"></head>
        <body><h1>Models</h1><p>Browse models</p><a href="/models/org/demo">Demo model</a>
        <script>ignore this token</script></body></html>''')
        result = parser.result()
        self.assertEqual(result["title"], "Models")
        self.assertEqual(result["description"], "Hub catalogue")
        self.assertEqual(result["headings"][0]["text"], "Models")
        self.assertIn("Browse models", result["text"])
        self.assertNotIn("ignore this token", result["text"])
        self.assertEqual(result["links"][0]["href"], "/models/org/demo")

    def test_normalizes_same_origin_and_rejects_external_or_api_urls(self):
        self.assertEqual(normalize_url("/models/org/demo"), "https://huggingface.co/models/org/demo")
        self.assertIsNone(normalize_url("https://example.com/out"))
        self.assertIsNone(normalize_url("/api/models"))
        self.assertIsNone(normalize_url("/resolve/main/weights.bin"))


if __name__ == "__main__":
    unittest.main()
