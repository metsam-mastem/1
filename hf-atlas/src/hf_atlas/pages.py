#!/usr/bin/env python3
"""Robots-aware, resumable same-origin HTML and sitemap crawler for Hugging Face."""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import logging
import re
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.robotparser
import urllib.request
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

LOG = logging.getLogger("hf_atlas.pages")
ROOT_URL = "https://huggingface.co/"
HOST = "huggingface.co"
USER_AGENT = "HF-ATLAS/0.2 (+https://github.com/metsam-mastem/1)"


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def normalize_url(raw: str, base: str = ROOT_URL) -> str | None:
    joined = urllib.parse.urljoin(base, raw.strip())
    parsed = urllib.parse.urlsplit(joined)
    if parsed.scheme not in {"http", "https"} or parsed.hostname not in {HOST, f"www.{HOST}"}:
        return None
    path = parsed.path or "/"
    if path.startswith(("/resolve/", "/api/", "/datasets/download/")):
        return None
    normalized = urllib.parse.urlunsplit(("https", HOST, path, "", ""))
    return normalized


class SameOriginRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if normalize_url(newurl) is None:
            raise urllib.error.HTTPError(newurl, code, "cross-origin redirect blocked", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class ExtractedPage(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title_parts: list[str] = []
        self.description = ""
        self.canonical: str | None = None
        self.headings: list[dict[str, str]] = []
        self.links: list[dict[str, str]] = []
        self.text_parts: list[str] = []
        self._title = False
        self._heading: str | None = None
        self._heading_parts: list[str] = []
        self._anchor: dict[str, str] | None = None
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag in {"script", "style", "noscript", "svg", "template"}:
            self._skip_depth += 1
            return
        if self._skip_depth:
            return
        if tag == "title":
            self._title = True
        if tag == "meta" and a.get("name", "").lower() in {"description", "og:description"}:
            self.description = a.get("content", "")[:2000]
        if tag == "link" and "canonical" in a.get("rel", "").lower().split():
            self.canonical = a.get("href") or None
        if tag in {"h1", "h2", "h3", "h4", "h5", "h6"}:
            self._heading = tag
            self._heading_parts = []
        if tag == "a" and a.get("href"):
            self._anchor = {"href": a["href"], "text": ""}

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style", "noscript", "svg", "template"}:
            self._skip_depth = max(0, self._skip_depth - 1)
            return
        if self._skip_depth:
            return
        if tag == "title":
            self._title = False
        if self._heading == tag:
            value = " ".join(" ".join(self._heading_parts).split())
            if value:
                self.headings.append({"level": tag, "text": value[:1000]})
            self._heading = None
            self._heading_parts = []
        if tag == "a" and self._anchor is not None:
            self._anchor["text"] = " ".join(self._anchor["text"].split())[:300]
            self.links.append(self._anchor)
            self._anchor = None

    def handle_data(self, data: str) -> None:
        if self._skip_depth:
            return
        clean = " ".join(data.split())
        if not clean:
            return
        if self._title:
            self.title_parts.append(clean)
        if self._heading:
            self._heading_parts.append(clean)
        if self._anchor is not None:
            self._anchor["text"] += " " + clean
        self.text_parts.append(clean)

    def result(self) -> dict[str, Any]:
        return {
            "title": " ".join(self.title_parts).strip()[:1000],
            "description": self.description,
            "canonical": self.canonical,
            "headings": self.headings,
            "links": self.links,
            "text": " ".join(self.text_parts)[:200_000],
        }


class PageCrawler:
    def __init__(self, database: Path, output: Path, max_pages: int = 5000,
                 max_runtime_seconds: int = 9000, delay_seconds: float = 1.0,
                 max_page_bytes: int = 5_000_000, user_agent: str = USER_AGENT):
        self.database = database
        self.database.parent.mkdir(parents=True, exist_ok=True)
        self.output = output
        self.output.mkdir(parents=True, exist_ok=True)
        self.max_pages = max_pages
        self.max_runtime_seconds = max_runtime_seconds
        self.delay_seconds = max(0.5, delay_seconds)
        self.max_page_bytes = max_page_bytes
        self.user_agent = user_agent
        self.started = time.monotonic()
        self.last_request = 0.0
        self.db = sqlite3.connect(database)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS page_queue (
          url TEXT PRIMARY KEY, depth INTEGER NOT NULL, discovered_from TEXT,
          status TEXT NOT NULL DEFAULT 'QUEUED', attempts INTEGER NOT NULL DEFAULT 0,
          last_error TEXT, updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS web_pages (
          url TEXT PRIMARY KEY, canonical_url TEXT, status_code INTEGER, content_type TEXT,
          content_length INTEGER, sha256 TEXT, title TEXT, description TEXT,
          headings_json TEXT, text_content TEXT, discovered_from TEXT,
          crawled_at TEXT NOT NULL, crawl_status TEXT NOT NULL, error TEXT
        );
        CREATE TABLE IF NOT EXISTS web_links (
          source_url TEXT NOT NULL, target_url TEXT NOT NULL, link_text TEXT,
          is_internal INTEGER NOT NULL, discovered_at TEXT NOT NULL,
          PRIMARY KEY(source_url,target_url)
        );
        CREATE TABLE IF NOT EXISTS sitemap_sources (
          url TEXT PRIMARY KEY, status TEXT NOT NULL, discovered_at TEXT NOT NULL, error TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_page_queue_status ON page_queue(status,depth);
        CREATE INDEX IF NOT EXISTS idx_web_pages_status ON web_pages(crawl_status);
        """)
        self.db.commit()
        self.robot_parser = urllib.robotparser.RobotFileParser()
        self.robots_loaded = False
        self.robots_error: str | None = None
        self.robots_text = ""
        self.stats = {"sitemaps": 0, "queued": 0, "crawled": 0, "blocked": 0,
                      "non_html": 0, "failed": 0, "links_found": 0}

    def expired(self) -> bool:
        return bool(self.max_runtime_seconds and time.monotonic() - self.started >= self.max_runtime_seconds)

    def fetch(self, url: str, limit: int) -> tuple[bytes, dict[str, str], int]:
        wait = self.delay_seconds - (time.monotonic() - self.last_request)
        if wait > 0:
            time.sleep(wait)
        request = urllib.request.Request(url, headers={"User-Agent": self.user_agent, "Accept": "text/html,application/xml,text/plain,*/*"})
        self.last_request = time.monotonic()
        opener = urllib.request.build_opener(SameOriginRedirectHandler())
        with opener.open(request, timeout=30) as response:
            payload = response.read(limit + 1)
            headers = {k.lower(): v for k, v in response.headers.items()}
            headers["x-hf-atlas-final-url"] = response.geturl()
            return payload, headers, getattr(response, "status", 200)

    def load_robots(self) -> None:
        robots_url = urllib.parse.urljoin(ROOT_URL, "/robots.txt")
        try:
            payload, _, _ = self.fetch(robots_url, 1_000_000)
            self.robots_text = payload.decode("utf-8", errors="replace")
            self.robot_parser.set_url(robots_url)
            self.robot_parser.parse(self.robots_text.splitlines())
            self.robots_loaded = True
            crawl_delay = self.robot_parser.crawl_delay(self.user_agent) or self.robot_parser.crawl_delay("*")
            if crawl_delay:
                self.delay_seconds = max(self.delay_seconds, float(crawl_delay))
        except Exception as exc:
            self.robots_error = str(exc)
            self.db.execute("INSERT OR REPLACE INTO sitemap_sources(url,status,discovered_at,error) VALUES(?,?,?,?)",
                            (robots_url, "FAILED", now(), str(exc)[:1000]))
            self.db.commit()

    def allowed(self, url: str) -> bool:
        return self.robots_loaded and self.robot_parser.can_fetch(self.user_agent, url)

    def enqueue(self, url: str, depth: int, source: str) -> bool:
        normalized = normalize_url(url)
        if not normalized:
            return False
        cursor = self.db.execute("INSERT OR IGNORE INTO page_queue(url,depth,discovered_from,status,updated_at) VALUES(?,?,?,'QUEUED',?)",
                                 (normalized, depth, source, now()))
        if cursor.rowcount:
            self.stats["queued"] += 1
            self.db.commit()
            return True
        return False

    def load_sitemap(self, sitemap_url: str, visited: set[str]) -> None:
        normalized = normalize_url(sitemap_url)
        if not normalized or normalized in visited or self.expired():
            return
        visited.add(normalized)
        try:
            payload, headers, _ = self.fetch(normalized, 25_000_000)
            if not normalize_url(headers.get("x-hf-atlas-final-url", normalized)):
                raise ValueError("sitemap redirected outside Hugging Face origin")
            if len(payload) > 25_000_000:
                raise ValueError("sitemap exceeds 25 MB safety limit")
            root = ET.fromstring(payload)
            tag = root.tag.rsplit("}", 1)[-1].lower()
            self.db.execute("INSERT OR REPLACE INTO sitemap_sources(url,status,discovered_at,error) VALUES(?,?,?,NULL)",
                            (normalized, "PASS", now()))
            self.db.commit()
            self.stats["sitemaps"] += 1
            if tag == "sitemapindex":
                for node in root:
                    loc = next((child.text for child in node if child.tag.rsplit("}", 1)[-1].lower() == "loc"), None)
                    if loc:
                        self.load_sitemap(loc, visited)
            elif tag == "urlset":
                for node in root:
                    loc = next((child.text for child in node if child.tag.rsplit("}", 1)[-1].lower() == "loc"), None)
                    if loc:
                        self.enqueue(loc, 0, f"sitemap:{normalized}")
        except Exception as exc:
            self.db.execute("INSERT OR REPLACE INTO sitemap_sources(url,status,discovered_at,error) VALUES(?,?,?,?)",
                            (normalized, "FAILED", now(), str(exc)[:1000]))
            self.db.commit()
            LOG.warning("sitemap fetch failed: %s (%s)", normalized, exc)

    def discover_sitemaps(self) -> None:
        self.load_robots()
        if not self.robots_loaded:
            raise RuntimeError(f"robots.txt could not be read; refusing page crawl: {self.robots_error}")
        sitemap_urls = []
        for line in self.robots_text.splitlines():
            if line.lower().startswith("sitemap:"):
                sitemap_urls.append(line.split(":", 1)[1].strip())
        if not sitemap_urls:
            sitemap_urls = [urllib.parse.urljoin(ROOT_URL, "/sitemap.xml")]
        visited: set[str] = set()
        for url in sitemap_urls:
            if self.expired():
                break
            self.load_sitemap(url, visited)

    def crawl_one(self, url: str, depth: int, source: str) -> None:
        if not self.allowed(url):
            self.db.execute("UPDATE page_queue SET status='BLOCKED',updated_at=? WHERE url=?", (now(), url))
            self.db.commit()
            self.stats["blocked"] += 1
            return
        try:
            payload, headers, status_code = self.fetch(url, self.max_page_bytes)
            if not normalize_url(headers.get("x-hf-atlas-final-url", url)):
                raise ValueError("page redirected outside Hugging Face origin")
            content_type = headers.get("content-type", "").lower()
            if len(payload) > self.max_page_bytes:
                raise ValueError(f"page exceeds configured byte limit ({self.max_page_bytes})")
            if "text/html" not in content_type:
                self.db.execute("UPDATE page_queue SET status='NON_HTML',updated_at=? WHERE url=?", (now(), url))
                self.db.execute("INSERT OR REPLACE INTO web_pages(url,status_code,content_type,content_length,sha256,discovered_from,crawled_at,crawl_status) VALUES(?,?,?,?,?,?,?,'NON_HTML')",
                                (url, status_code, content_type, len(payload), hashlib.sha256(payload).hexdigest(), source, now()))
                self.db.commit()
                self.stats["non_html"] += 1
                return
            parser = ExtractedPage()
            charset_match = re.search(r"charset=([A-Za-z0-9._-]+)", content_type)
            charset = charset_match.group(1) if charset_match else "utf-8"
            try:
                html_text = payload.decode(charset, errors="replace")
            except LookupError:
                html_text = payload.decode("utf-8", errors="replace")
            parser.feed(html_text)
            data = parser.result()
            canonical = normalize_url(data["canonical"], url) if data.get("canonical") else url
            digest = hashlib.sha256(payload).hexdigest()
            self.db.execute("""INSERT OR REPLACE INTO web_pages(url,canonical_url,status_code,content_type,content_length,sha256,title,description,headings_json,text_content,discovered_from,crawled_at,crawl_status,error)
              VALUES(?,?,?,?,?,?,?,?,?,?,?,?, 'CRAWLED',NULL)""",
              (url, canonical, status_code, content_type, len(payload), digest, data["title"], data["description"],
               json.dumps(data["headings"], ensure_ascii=False), data["text"], source, now()))
            for link in data["links"]:
                target = normalize_url(link["href"], url)
                raw_target = urllib.parse.urljoin(url, link["href"])
                is_internal = int(target is not None)
                stored_target = target or raw_target
                self.db.execute("INSERT OR IGNORE INTO web_links(source_url,target_url,link_text,is_internal,discovered_at) VALUES(?,?,?,?,?)",
                                (url, stored_target, link.get("text", ""), is_internal, now()))
                if target:
                    self.enqueue(target, depth + 1, url)
                    self.stats["links_found"] += 1
            self.db.execute("UPDATE page_queue SET status='CRAWLED',updated_at=?,last_error=NULL WHERE url=?", (now(), url))
            self.db.commit()
            self.stats["crawled"] += 1
        except urllib.error.HTTPError as exc:
            self.record_failure(url, source, exc)
        except Exception as exc:
            self.record_failure(url, source, exc)

    def record_failure(self, url: str, source: str, exc: BaseException) -> None:
        row = self.db.execute("SELECT attempts FROM page_queue WHERE url=?", (url,)).fetchone()
        attempts = (row[0] if row else 0) + 1
        status = "QUEUED" if attempts < 3 else "FAILED"
        self.db.execute("UPDATE page_queue SET status=?,attempts=?,last_error=?,updated_at=? WHERE url=?",
                        (status, attempts, str(exc)[:1000], now(), url))
        self.db.execute("INSERT OR REPLACE INTO web_pages(url,discovered_from,crawled_at,crawl_status,error) VALUES(?,?,?,'FAILED',?)",
                        (url, source, now(), str(exc)[:1000]))
        self.db.commit()
        self.stats["failed"] += 1

    def export(self) -> None:
        with (self.output / "web-pages.jsonl").open("w", encoding="utf-8") as handle:
            rows = self.db.execute("SELECT url,canonical_url,status_code,content_type,content_length,sha256,title,description,headings_json,text_content,discovered_from,crawled_at,crawl_status,error FROM web_pages ORDER BY url")
            for row in rows:
                record = dict(zip([x[0] for x in rows.description], row))
                if record.get("headings_json"):
                    record["headings"] = json.loads(record.pop("headings_json"))
                handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
        with (self.output / "web-links.jsonl").open("w", encoding="utf-8") as handle:
            rows = self.db.execute("SELECT source_url,target_url,link_text,is_internal,discovered_at FROM web_links ORDER BY source_url,target_url")
            for row in rows:
                handle.write(json.dumps(dict(zip([x[0] for x in rows.description], row)), ensure_ascii=False) + "\n")

    def run(self) -> dict[str, Any]:
        interrupted = False
        try:
            if not self.robots_loaded:
                self.discover_sitemaps()
            # Retry transient failures only while attempts remain.
            self.db.execute("UPDATE page_queue SET status='QUEUED',updated_at=? WHERE status='FAILED' AND attempts<3", (now(),))
            self.db.commit()
            processed = 0
            while not self.expired() and processed < self.max_pages:
                row = self.db.execute("SELECT url,depth,discovered_from FROM page_queue WHERE status='QUEUED' ORDER BY depth,updated_at LIMIT 1").fetchone()
                if not row:
                    break
                self.crawl_one(row[0], row[1], row[2] or "link")
                processed += 1
            remaining = self.db.execute("SELECT COUNT(*) FROM page_queue WHERE status='QUEUED'").fetchone()[0]
            interrupted = bool(remaining or self.expired())
            self.export()
            report = {"schema_version": "1.0.0", "generated_at": now(), "seed": ROOT_URL,
                      "policy": {"robots_respected": self.robots_loaded, "same_origin_only": True,
                                 "max_page_bytes": self.max_page_bytes, "request_delay_seconds": self.delay_seconds},
                      "run_stats": self.stats, "pages_processed_this_slice": processed,
                      "queued_remaining": remaining, "interrupted": interrupted,
                      "database": str(self.database)}
            (self.output / "page-crawl-run.json").write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            return report
        finally:
            self.db.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, default=Path("build/hf-atlas/hf_atlas.sqlite3"))
    parser.add_argument("--output", type=Path, default=Path("build/hf-atlas"))
    parser.add_argument("--max-pages-per-slice", type=int, default=5000)
    parser.add_argument("--max-runtime-seconds", type=int, default=9000)
    parser.add_argument("--delay-seconds", type=float, default=1.0)
    parser.add_argument("--max-page-bytes", type=int, default=5_000_000)
    args = parser.parse_args(argv)
    if args.max_pages_per_slice < 1 or args.max_runtime_seconds < 0 or args.delay_seconds < 0.5 or args.max_page_bytes < 1024:
        parser.error("invalid limits: pages/bytes must be positive, delay >= 0.5s, runtime non-negative")
    report = PageCrawler(args.database, args.output, args.max_pages_per_slice, args.max_runtime_seconds,
                         args.delay_seconds, args.max_page_bytes).run()
    print(json.dumps({"run_stats": report["run_stats"], "queued_remaining": report["queued_remaining"],
                      "interrupted": report["interrupted"]}, indent=2))
    return 0 if report["interrupted"] else (1 if report["run_stats"]["failed"] else 0)


if __name__ == "__main__":
    raise SystemExit(main())
