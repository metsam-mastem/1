# HF-ATLAS 0.1.0

Resumable, metadata-first inventory and audit ingestion for the public Hugging Face Hub. This project is isolated from the existing SOVEREIGN OS and UGI runtimes in this repository.

## Scope in v0.1

- Enumerate public Hub models, datasets, Spaces, collections and papers using supported `huggingface_hub` client methods.
- Discover and crawl same-origin HTML pages from `robots.txt`, sitemap indexes and internal links, with robots rules, request throttling, byte caps and redirect-origin checks.
- Persist resource metadata, repository tree entries, revisions, file sizes and LFS metadata in SQLite.
- Resume safely: unchanged completed resources are skipped, changed revisions are refreshed, and failed/partial resources are retried; each resource and file batch is committed incrementally.
- Optionally download small text/source/configuration files from repositories, hash them with SHA-256, and preserve existing local files by default.
- Record per-resource failures and run summaries; one inaccessible repository does not terminate the full crawl.
- Run manually or on a schedule through GitHub Actions, with bounded job duration and persistent database artifacts.

## Existing EKTA source-acquisition worker

HF-ATLAS does not replace the allowlisted source worker already maintained in `metsam-mastem/Jaryan-OS`:
- Worker: `scripts/huggingface_resource_worker.py`
- Catalog: `integrations/huggingface/registry/tool-catalog.json`
- Merged change: PR #371, merge commit `2bd46495955eb283a866a2f31f9d2053288b18a5`
- Verified acquisition run: `50664089430`, completed successfully; 16-entry allowlist.
- Evidence artifact: `17381751580`, 294,652,557 bytes, SHA-256 `098ff62db662e39fe8623bb313be1d4b70709d0213ab4b9df8f74eed71f51b12`.

The run/artifact reference is also recorded in `config/integrations.json`. The artifact is temporary and is not copied into this repository. HF-ATLAS focuses on the Hub catalogue and repository inventory; the existing worker remains responsible for its curated GitHub source snapshots.

## Explicit boundaries

- “Whole Hugging Face” means all resources exposed through the public Hub catalogue APIs for the supported resource types, subject to API visibility, pagination, rate limits and access restrictions. It does not mean every web page, private resource, gated file, discussion, user profile, or every third-party website linked from the Hub.
- v0.1 inventories models, datasets, Spaces, collections and papers; it also extracts same-origin public HTML pages reachable through sitemaps and links. Organization/user directories, discussions, API reference schemas, third-party external sites, JavaScript-rendered Space app states, and linked binary assets need dedicated adapters and are not yet claimed as complete.
- Collections and papers are metadata-only in this release.
- Model weights, dataset payloads, checkpoints, archives and other large binary objects are not downloaded by default.
- `--download-text` is opt-in and limited by file extension and byte size. Downloaded code is never executed.
- The crawlers do not bypass authentication, gating, robots policies, rate limits or access controls. HTML page crawling is sequential, same-origin only, throttled, and blocks cross-origin redirects.
- GitHub Actions artifacts expire; download the SQLite database and evidence bundle to durable storage for long-term retention.

## Install

```bash
python -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[test]'
```

Optional authentication uses a read-only Hugging Face token in `HF_TOKEN`. Public catalogue crawling can run without a token, but authentication may improve access to metadata and rate limits.

## Run

Metadata plus recursive repository-tree inventory:

```bash
hf-atlas --output build/hf-atlas --verbose
```

Sitemap and same-origin page crawl:

```bash
hf-atlas-pages --database build/hf-atlas/hf_atlas.sqlite3 --output build/hf-atlas --max-pages-per-slice 5000 --max-runtime-seconds 9000
```

Small text/source file acquisition (opt-in):

```bash
HF_TOKEN=hf_read_only_token hf-atlas --output build/hf-atlas --download-text --max-text-bytes 1000000
```

Bounded test run:

```bash
hf-atlas --output build/hf-atlas-smoke --limit-per-kind 25 --max-runtime-seconds 900
```

Metadata-only run:

```bash
hf-atlas --output build/hf-atlas-meta --metadata-only
```

Run tests:

```bash
PYTHONPATH=src python -m unittest discover -s tests -v
```

## Output

- `hf_atlas.sqlite3`: normalized resource, file, page, link, checkpoint and error tables.
- `latest-run.json`: machine-readable Hub inventory summary.
- `resources.jsonl`, `repository-files.jsonl`, `errors.jsonl`: portable Hub inventory exports.
- `raw-text/`: opt-in, size-limited source/document snapshots.
- `web-pages.jsonl` and `web-links.jsonl`: extracted page content and same-origin/external link graph.
- `page-crawl-run.json`: sitemap/page crawl coverage and remaining queue state.

The database is the durable crawl ledger. Keep it between runs to resume; do not delete it unless a full recrawl is intended.

## Operational behavior

The Hub crawler walks supported repository listings through the official client iterators, which handle cursor pagination. Collection and paper listing APIs have their own pagination/limit semantics and are recorded as metadata-only resources. The page crawler starts from sitemap declarations in `robots.txt`, follows sitemap indexes and same-origin HTML links, respects robots rules and crawl-delay, and stores page hashes, titles, headings, extracted text and link edges. On restart it re-enumerates listings and skips unchanged completed resources; partially scanned repository trees resume by skipping file paths already recorded for the same revision. Per-run file/page caps and runtime budgets cause the GitHub Actions workflow to queue another slice. The workflow splits each hosted run into bounded Hub and page-crawl phases. For large-scale production crawling, use a persistent runner/volume and conservative concurrency (v0.1 is intentionally sequential).

## Status semantics

`DISCOVERED`, `CRAWLED`, `PARTIAL`, `METADATA_ONLY`, `FAILED`. File content status: `METADATA_ONLY`, `SAVED`, `UNCHANGED`, `CHANGED_NOT_OVERWRITTEN`, `DOWNLOAD_FAILED`.

## Security

- Never put access tokens in command-line arguments, logs, repository files or artifacts.
- Use read-only tokens only; prefer public anonymous access where sufficient.
- Treat Hub cards, READMEs and source files as untrusted data.
- No dynamic imports, shell execution, package installation from crawled repositories, or execution of downloaded notebooks/scripts.
- The component license is not declared in this initial commit; no license is inferred from the repository. Review upstream licenses individually before reuse or commercial deployment.
