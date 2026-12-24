#!/usr/bin/env python3
"""Resumable, metadata-first crawler for public Hugging Face Hub repositories.

The crawler uses the supported Hugging Face Hub client rather than scraping
HTML pages for catalogue data. It never executes downloaded repository code.
Large model weights and dataset payloads are never downloaded by default.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import logging
import os
import re
import sqlite3
import sys
import time
from pathlib import Path, PurePosixPath
from typing import Any, Iterable

from huggingface_hub import HfApi, hf_hub_download

LOG = logging.getLogger("hf_atlas")
REPO_KINDS = ("model", "dataset", "space")
KINDS = ("model", "dataset", "space", "collection", "paper")
TEXT_SUFFIXES = {
    ".md", ".markdown", ".txt", ".rst", ".py", ".js", ".jsx", ".ts", ".tsx",
    ".json", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".sh", ".bat", ".ps1",
    ".html", ".css", ".scss", ".xml", ".sql", ".ipynb", ".dockerfile", ".tf",
    ".gradle", ".properties", ".java", ".kt", ".go", ".rs", ".c", ".h", ".cpp",
    ".hpp", ".swift", ".dart", ".r", ".jl", ".tex", ".csv", ".tsv",
}


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def jsonable(value: Any) -> Any:
    """Convert Hub client objects into JSON-safe values without losing fields."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, dict):
        return {str(k): jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [jsonable(v) for v in value]
    for method in ("model_dump", "to_dict", "dict"):
        fn = getattr(value, method, None)
        if callable(fn):
            try:
                return jsonable(fn())
            except TypeError:
                pass
    if hasattr(value, "__dict__"):
        return {str(k): jsonable(v) for k, v in vars(value).items() if not k.startswith("_")}
    return str(value)


def safe_repo_path(repo_id: str, relative_path: str) -> Path:
    """Build a safe output path; reject traversal and absolute paths."""
    rel = PurePosixPath(relative_path)
    if rel.is_absolute() or "\\" in relative_path or "\x00" in relative_path or any(part in ("..", "") or ":" in part for part in rel.parts):
        raise ValueError(f"Unsafe repository path: {relative_path!r}")
    owner_repo = re.sub(r"[^A-Za-z0-9_.-]+", "_", repo_id)
    return Path(owner_repo, *rel.parts)


class Store:
    """SQLite checkpoint and evidence store. Every resource/file write commits."""

    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS resources (
          kind TEXT NOT NULL, repo_id TEXT NOT NULL, revision TEXT, metadata_json TEXT NOT NULL,
          discovered_at TEXT NOT NULL, crawled_at TEXT, file_count INTEGER,
          status TEXT NOT NULL DEFAULT 'DISCOVERED', error TEXT,
          PRIMARY KEY(kind, repo_id)
        );
        CREATE TABLE IF NOT EXISTS repo_files (
          kind TEXT NOT NULL, repo_id TEXT NOT NULL, path TEXT NOT NULL, size_bytes INTEGER,
          blob_id TEXT, lfs_oid TEXT, lfs_size INTEGER, sha256 TEXT, local_path TEXT,
          scan_revision TEXT, content_status TEXT NOT NULL DEFAULT 'METADATA_ONLY', metadata_json TEXT,
          PRIMARY KEY(kind, repo_id, path)
        );
        CREATE TABLE IF NOT EXISTS crawl_state (
          key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS errors (
          id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT, repo_id TEXT, stage TEXT,
          error TEXT NOT NULL, created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_resources_status ON resources(status);
        CREATE INDEX IF NOT EXISTS idx_files_repo ON repo_files(kind, repo_id);
        """)
        columns = {row[1] for row in self.db.execute("PRAGMA table_info(repo_files)")}
        if "scan_revision" not in columns:
            self.db.execute("ALTER TABLE repo_files ADD COLUMN scan_revision TEXT")
        self.db.commit()

    def file_seen(self, kind: str, repo_id: str, path: str, revision: str) -> bool:
        row = self.db.execute("SELECT 1 FROM repo_files WHERE kind=? AND repo_id=? AND path=? AND scan_revision=?",
                              (kind, repo_id, path, revision)).fetchone()
        return row is not None

    def revision_for(self, kind: str, repo_id: str) -> str | None:
        row = self.db.execute("SELECT revision FROM resources WHERE kind=? AND repo_id=?", (kind, repo_id)).fetchone()
        return row[0] if row else None

    def status_for(self, kind: str, repo_id: str) -> str | None:
        row = self.db.execute("SELECT status FROM resources WHERE kind=? AND repo_id=?", (kind, repo_id)).fetchone()
        return row[0] if row else None

    def save_resource(self, kind: str, repo_id: str, metadata: Any, revision_override: str | None = None) -> None:
        data = jsonable(metadata)
        revision = revision_override
        if not revision and isinstance(data, dict):
            revision = data.get("sha") or data.get("lastModified") or data.get("last_modified")
        if not revision:
            revision = hashlib.sha256(json.dumps(data, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
        self.db.execute("""INSERT INTO resources(kind,repo_id,revision,metadata_json,discovered_at,status)
          VALUES(?,?,?,?,?, 'DISCOVERED') ON CONFLICT(kind,repo_id) DO UPDATE SET
          revision=excluded.revision, metadata_json=excluded.metadata_json,
          crawled_at=NULL, file_count=NULL, status='DISCOVERED', error=NULL""",
          (kind, repo_id, revision, json.dumps(data, ensure_ascii=False, sort_keys=True), utc_now()))
        self.db.commit()

    def save_files(self, kind: str, repo_id: str, revision: str, records: list[dict[str, Any]]) -> None:
        for item in records:
            self.db.execute("""INSERT INTO repo_files(kind,repo_id,path,size_bytes,blob_id,lfs_oid,lfs_size,metadata_json,scan_revision)
              VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(kind,repo_id,path) DO UPDATE SET
              size_bytes=excluded.size_bytes, blob_id=excluded.blob_id, lfs_oid=excluded.lfs_oid,
              lfs_size=excluded.lfs_size, metadata_json=excluded.metadata_json, scan_revision=excluded.scan_revision""",
              (kind, repo_id, item["path"], item.get("size"), item.get("blob_id"),
               item.get("lfs_oid"), item.get("lfs_size"), json.dumps(item.get("metadata", {}), ensure_ascii=False), revision))
        self.db.commit()

    def mark(self, kind: str, repo_id: str, status: str, file_count: int | None = None, error: str | None = None) -> None:
        self.db.execute("UPDATE resources SET status=?, crawled_at=?, file_count=?, error=? WHERE kind=? AND repo_id=?",
                        (status, utc_now(), file_count, error, kind, repo_id))
        self.db.commit()

    def error(self, kind: str | None, repo_id: str | None, stage: str, exc: BaseException) -> None:
        self.db.execute("INSERT INTO errors(kind,repo_id,stage,error,created_at) VALUES(?,?,?,?,?)",
                        (kind, repo_id, stage, str(exc)[:4000], utc_now()))
        self.db.commit()

    def state(self, key: str, value: str) -> None:
        self.db.execute("INSERT INTO crawl_state(key,value,updated_at) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at",
                        (key, value, utc_now()))
        self.db.commit()

    def export_jsonl(self, output: Path) -> None:
        exports = {
            "resources.jsonl": "SELECT kind,repo_id,revision,metadata_json,discovered_at,crawled_at,file_count,status,error FROM resources ORDER BY kind,repo_id",
            "repository-files.jsonl": "SELECT kind,repo_id,path,size_bytes,blob_id,lfs_oid,lfs_size,sha256,local_path,scan_revision,content_status,metadata_json FROM repo_files ORDER BY kind,repo_id,path",
            "errors.jsonl": "SELECT id,kind,repo_id,stage,error,created_at FROM errors ORDER BY id",
        }
        for filename, query in exports.items():
            with (output / filename).open("w", encoding="utf-8") as handle:
                cursor = self.db.execute(query)
                columns = [item[0] for item in cursor.description]
                for row in cursor:
                    record = dict(zip(columns, row))
                    for key in ("metadata_json",):
                        if record.get(key):
                            try:
                                record[key.removesuffix("_json")] = json.loads(record.pop(key))
                            except json.JSONDecodeError:
                                pass
                    handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")

    def summary(self) -> dict[str, Any]:
        resources = self.db.execute("SELECT kind,status,COUNT(*) FROM resources GROUP BY kind,status").fetchall()
        files = self.db.execute("SELECT COUNT(*),COALESCE(SUM(size_bytes),0) FROM repo_files").fetchone()
        errors = self.db.execute("SELECT COUNT(*) FROM errors").fetchone()[0]
        return {"resources_by_kind_status": [{"kind": r[0], "status": r[1], "count": r[2]} for r in resources],
                "repository_files": files[0], "repository_file_bytes": files[1], "errors": errors}

    def close(self) -> None:
        self.db.close()


class Crawler:
    def __init__(self, output: Path, token: str | None = None, deep: bool = True,
                 download_text: bool = False, max_text_bytes: int = 1_000_000,
                 max_files_per_repo: int = 5000, limit_per_kind: int = 0,
                 max_runtime_seconds: int = 0, refresh: bool = False):
        self.output = output
        self.output.mkdir(parents=True, exist_ok=True)
        self.raw_dir = self.output / "raw-text"
        self.store = Store(self.output / "hf_atlas.sqlite3")
        self.api = HfApi(token=token or None)
        self.deep = deep
        self.download_text = download_text
        self.max_text_bytes = max_text_bytes
        self.max_files_per_repo = max_files_per_repo
        self.limit_per_kind = limit_per_kind
        self.max_runtime_seconds = max_runtime_seconds
        self.refresh = refresh
        self.started = time.monotonic()
        self.stats = {"discovered": 0, "skipped": 0, "deep_crawled": 0, "failed": 0, "text_files_saved": 0}

    def expired(self) -> bool:
        return bool(self.max_runtime_seconds and time.monotonic() - self.started >= self.max_runtime_seconds)

    def iter_resources(self, kind: str) -> Iterable[Any]:
        # The Hub client transparently follows the Hub's cursor pagination.
        if kind in REPO_KINDS:
            method = {"model": self.api.list_models, "dataset": self.api.list_datasets, "space": self.api.list_spaces}[kind]
            kwargs: dict[str, Any] = {"full": True}
            if self.limit_per_kind:
                kwargs["limit"] = self.limit_per_kind
            return method(**kwargs)
        if kind == "collection":
            return self.api.list_collections(limit=self.limit_per_kind or None)
        if kind == "paper":
            return self.api.list_papers(limit=self.limit_per_kind or None)
        raise ValueError(f"Unsupported Hub resource kind: {kind}")

    @staticmethod
    def entity_id(kind: str, metadata: dict[str, Any]) -> str | None:
        if kind in REPO_KINDS:
            return metadata.get("id")
        if kind == "collection":
            return metadata.get("slug") or metadata.get("id")
        if kind == "paper":
            return str(metadata.get("id") or metadata.get("paper_id") or "") or None
        return metadata.get("id")

    @staticmethod
    def file_record(entry: Any) -> dict[str, Any] | None:
        data = jsonable(entry)
        if not isinstance(data, dict):
            return None
        path = data.get("path") or data.get("rfilename")
        if not path or data.get("type") in {"directory", "tree"}:
            return None
        lfs = data.get("lfs") or {}
        return {"path": str(path), "size": data.get("size"), "blob_id": data.get("blob_id") or data.get("oid"),
                "lfs_oid": lfs.get("sha256") if isinstance(lfs, dict) else None,
                "lfs_size": lfs.get("size") if isinstance(lfs, dict) else None, "metadata": data}

    def should_download(self, record: dict[str, Any]) -> bool:
        path = record["path"]
        suffix = Path(path).suffix.lower()
        name = Path(path).name.lower()
        if suffix not in TEXT_SUFFIXES and name not in {"dockerfile", "makefile", "license", "copying"}:
            return False
        size = record.get("size")
        return size is None or size <= self.max_text_bytes

    def download_text_file(self, kind: str, repo_id: str, record: dict[str, Any]) -> None:
        rel = safe_repo_path(repo_id, record["path"])
        target = self.raw_dir / kind / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            downloaded = hf_hub_download(repo_id=repo_id, filename=record["path"], repo_type=kind,
                                         local_dir=None, token=self.api.token)
            source = Path(downloaded)
            size = source.stat().st_size
            if size > self.max_text_bytes:
                raise ValueError(f"file grew beyond configured limit ({size} bytes)")
            payload = source.read_bytes()
            digest = hashlib.sha256(payload).hexdigest()
            local_digest = digest
            metadata = dict(record.get("metadata") or {})
            if target.exists() and not self.refresh:
                existing = hashlib.sha256(target.read_bytes()).hexdigest()
                local_digest = existing
                if existing == digest:
                    status = "UNCHANGED"
                else:
                    status = "CHANGED_NOT_OVERWRITTEN"
                    metadata["remote_sha256"] = digest
                    self.store.error(kind, repo_id, "text_download", RuntimeError(f"existing file differs; preserved: {record['path']}"))
            else:
                target.write_bytes(payload)
                status = "SAVED"
            self.store.db.execute("UPDATE repo_files SET sha256=?,local_path=?,content_status=?,metadata_json=? WHERE kind=? AND repo_id=? AND path=?",
                                  (local_digest, str(target.relative_to(self.output)), status,
                                   json.dumps(metadata, ensure_ascii=False), kind, repo_id, record["path"]))
            self.store.db.commit()
            if status == "SAVED":
                self.stats["text_files_saved"] += 1
        except Exception as exc:  # one unavailable file must not abort the catalogue crawl
            self.store.error(kind, repo_id, "text_download", exc)
            self.store.db.execute("UPDATE repo_files SET content_status='DOWNLOAD_FAILED' WHERE kind=? AND repo_id=? AND path=?",
                                  (kind, repo_id, record["path"]))
            self.store.db.commit()

    def crawl_repo(self, kind: str, repo_id: str, revision: str) -> bool:
        if not self.deep:
            self.store.mark(kind, repo_id, "METADATA_ONLY")
            return True
        try:
            entries = self.api.list_repo_tree(repo_id=repo_id, repo_type=kind, recursive=True, expand=True)
            records: list[dict[str, Any]] = []
            processed = 0
            incomplete = False
            total_files = 0
            for entry in entries:
                if self.expired() or processed >= self.max_files_per_repo:
                    incomplete = True
                    break
                record = self.file_record(entry)
                if not record:
                    continue
                total_files += 1
                if self.store.file_seen(kind, repo_id, record["path"], revision) and not self.refresh:
                    continue
                records.append(record)
                processed += 1
                if len(records) >= 250:
                    self.store.save_files(kind, repo_id, revision, records)
                    if self.download_text:
                        for saved in records:
                            if self.should_download(saved):
                                self.download_text_file(kind, repo_id, saved)
                    records = []
            if records:
                self.store.save_files(kind, repo_id, revision, records)
                if self.download_text:
                    for saved in records:
                        if self.should_download(saved):
                            self.download_text_file(kind, repo_id, saved)
            status = "PARTIAL" if incomplete else "CRAWLED"
            self.store.mark(kind, repo_id, status, total_files)
            self.stats["deep_crawled"] += 1
            return not incomplete
        except Exception as exc:
            self.stats["failed"] += 1
            self.store.mark(kind, repo_id, "FAILED", error=str(exc)[:1000])
            self.store.error(kind, repo_id, "repo_tree", exc)
            LOG.warning("tree crawl failed for %s/%s: %s", kind, repo_id, exc)
            return True  # record the failure and continue the global catalogue scan

    def run(self) -> dict[str, Any]:
        interrupted = False
        try:
            for kind in KINDS:
                if self.expired():
                    interrupted = True
                    break
                LOG.info("enumerating %s repositories", kind)
                count = 0
                try:
                    for info in self.iter_resources(kind):
                        if self.expired():
                            interrupted = True
                            break
                        metadata = jsonable(info)
                        repo_id = self.entity_id(kind, metadata) if isinstance(metadata, dict) else None
                        if not repo_id:
                            continue
                        count += 1
                        if self.limit_per_kind and count > self.limit_per_kind:
                            break
                        revision = metadata.get("sha") or metadata.get("lastModified") or metadata.get("last_modified")
                        if not revision:
                            revision = hashlib.sha256(json.dumps(metadata, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
                        revision = str(revision)
                        previous_revision = self.store.revision_for(kind, repo_id)
                        current_status = self.store.status_for(kind, repo_id)
                        if (previous_revision == revision and current_status in {"CRAWLED", "METADATA_ONLY"}
                                and not self.refresh):
                            self.stats["skipped"] += 1
                            continue
                        if kind == "collection":
                            try:
                                metadata = jsonable(self.api.get_collection(repo_id))
                            except Exception as exc:
                                self.store.error(kind, repo_id, "collection_expansion", exc)
                        self.store.save_resource(kind, repo_id, metadata, revision_override=revision)
                        self.stats["discovered"] += 1
                        if kind in REPO_KINDS:
                            completed = self.crawl_repo(kind, repo_id, revision)
                            if not completed:
                                interrupted = True
                                break
                        else:
                            self.store.mark(kind, repo_id, "METADATA_ONLY")
                        if count % 100 == 0:
                            self.store.state(f"enumeration:{kind}", str(count))
                    self.store.state(f"enumeration:{kind}", f"{'TIME_BUDGET' if interrupted else 'PASS'}:{count}")
                except Exception as exc:
                    self.stats["failed"] += 1
                    self.store.error(kind, None, "enumeration", exc)
                    LOG.exception("enumeration failed for %s", kind)
            self.store.export_jsonl(self.output)
            report = {"schema_version": "1.0.0", "generated_at": utc_now(), "source": "Hugging Face Hub API",
                      "scope": list(KINDS), "deep_repository_tree": self.deep, "text_source_download": self.download_text,
                      "interrupted_by_time_budget": interrupted, "run_stats": self.stats, "database_summary": self.store.summary()}
            (self.output / "latest-run.json").write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            return report
        finally:
            self.store.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("build/hf-atlas"))
    parser.add_argument("--token-env", default="HF_TOKEN", help="Environment variable containing an optional read token")
    parser.add_argument("--metadata-only", action="store_true", help="Do not enumerate files inside each repository")
    parser.add_argument("--download-text", action="store_true", help="Download allowlisted small text/source files; never weights by default")
    parser.add_argument("--max-text-bytes", type=int, default=1_000_000)
    parser.add_argument("--max-files-per-repo", type=int, default=5000)
    parser.add_argument("--limit-per-kind", type=int, default=0, help="0 means no item-count limit")
    parser.add_argument("--max-runtime-seconds", type=int, default=0, help="0 means no local time limit; CI should set a bounded value")
    parser.add_argument("--refresh", action="store_true", help="Refresh existing metadata; existing source files are preserved unless explicitly replaced")
    parser.add_argument("--verbose", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING,
                        format="%(asctime)s %(levelname)s %(message)s")
    token = os.environ.get(args.token_env) or None
    if args.max_text_bytes < 1 or args.max_files_per_repo < 1 or args.limit_per_kind < 0 or args.max_runtime_seconds < 0:
        print("invalid limits: sizes must be positive and count/time limits non-negative", file=sys.stderr)
        return 2
    crawler = Crawler(output=args.output, token=token, deep=not args.metadata_only,
                      download_text=args.download_text, max_text_bytes=args.max_text_bytes,
                      max_files_per_repo=args.max_files_per_repo, limit_per_kind=args.limit_per_kind,
                      max_runtime_seconds=args.max_runtime_seconds, refresh=args.refresh)
    report = crawler.run()
    print(json.dumps({"run_stats": report["run_stats"], "database_summary": report["database_summary"],
                      "interrupted_by_time_budget": report["interrupted_by_time_budget"]}, indent=2))
    if report["interrupted_by_time_budget"]:
        return 0  # let the workflow queue the next resumable slice
    return 1 if report["run_stats"]["failed"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
