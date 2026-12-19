# Web Monitor + AI Summary Push

[![CI](https://github.com/shiyifei05325/web-monitor-ai/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/shiyifei05325/web-monitor-ai/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/Python-3.13-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Tests](https://img.shields.io/badge/tests-231%20passed-brightgreen)](#testing)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

English | [简体中文](README.md)

A ready-to-run **web page monitoring → content deduplication → AI Chinese summary → multi-channel push** project. It fetches configurable pages with CSS selectors, calls an OpenAI-compatible LLM only when the content actually changes, pushes the summary through Email / WeCom (企业微信) group robot / ServerChan / PushPlus, and ships with a Streamlit admin UI and an APScheduler-based daemon.

Apart from LLM token costs, there is no fixed infrastructure cost: SQLite, `smtplib` and free push channels are used throughout. Even without an LLM key or push credentials, the pipeline still fetches, deduplicates and stores records in a degraded mode instead of crashing.

> The full documentation — configuration, channel setup, troubleshooting, acceptance report and a 16-page Chinese project guide PDF — is in [README.md](README.md) (Chinese). This page is a concise English overview.

## Features

- **Multi-target monitoring**: `monitors.yaml` defines any number of targets, each with its own URL, title/body CSS selectors, interval, enabled flag, notification channels and custom request headers.
- **Real content-hash deduplication**: SHA-256 over normalized title + content, stored in SQLite with a `(url, content_hash)` unique constraint. Duplicate content never reaches the LLM or push channels, even under concurrent runs.
- **AI summaries**: works with OpenAI-compatible endpoints (DeepSeek, Zhipu, SiliconFlow, etc.) with exponential-backoff retries, fast failure on non-retryable errors (e.g. 401), and a graceful fallback to the first 200 characters of the body on failure.
- **Four push channels**: SMTP email (SSL/TLS), WeCom group robot, ServerChan Turbo, PushPlus. Each channel is isolated with its own error handling, and secrets (passwords, webhooks, SendKeys, tokens) are redacted from logs and results.
- **Scheduling**: APScheduler `BlockingScheduler` with one `IntervalTrigger` per enabled target; supports run-on-startup, `--skip-startup-run`, `--once`, and `--target`.
- **Streamlit UI**: configuration status, target table, capture history, manual trigger for one/all targets, and add / pause / resume / delete targets.
- **Observability & robust config**: structured logs for every stage, rotating UTF-8 log files, `.env` + YAML validation, atomic YAML writes.
- **Automated verification**: 231 offline, deterministic tests (local Mock HTTP servers, fake SMTP, temporary SQLite) — no real network, no real credentials.

## Architecture

```mermaid
flowchart LR
    Y[monitors.yaml] --> S[MonitorScheduler / --once / manual run]
    S --> F[fetcher<br/>retry / backoff / encoding]
    F --> P[parser<br/>CSS selectors / cleanup / fallback]
    P --> H[compute_content_hash<br/>SHA-256]
    H --> D{SQLite dedup<br/>url + content_hash}
    D -- exists --> X[skip: no summary, no store, no push]
    D -- new --> L[summarizer<br/>OpenAI-compatible API]
    L -- failed / unconfigured --> B[fallback summary<br/>first 200 chars]
    L --> DB[(records table)]
    B --> DB
    DB --> N[notifier<br/>per-channel routing]
    N --> E[SMTP email]
    N --> W[WeCom robot]
    N --> SC[ServerChan]
    N --> PP[PushPlus]
    DB --> UI[Streamlit UI]
```

1. **Parse first, then hash, then deduplicate** — unchanged pages never hit the LLM or push channels.
2. **Summary failures never block** — the fallback summary is still stored and pushed.
3. **Store before push** — a failed push never loses a record.
4. **Per-target / per-channel isolation** — one failure does not stop the scheduler or other channels.

## Quick Start

Requirements: Windows 10/11, Python 3.13, network access to target pages and your LLM / push provider.

```powershell
python -m pip install -r requirements.txt
Copy-Item .env.example .env
# Edit .env: fill in LLM_BASE_URL / LLM_API_KEY / LLM_MODEL and at least one push channel.
# Clear or remove placeholder values for channels you do not use.

python main.py --check          # config self-check without fetching
python main.py --once           # run one round for all enabled targets and exit
python main.py                  # long-running scheduler (Ctrl+C to exit)
streamlit run app.py            # Streamlit admin UI, default http://localhost:8501
```

`monitors.yaml` ships with three public example targets (Python Job Board, China News, SMZDM). See [README.md](README.md) for the full `.env` reference and step-by-step channel setup.

## Project Structure

```text
web-monitor-ai/
├── main.py                 # CLI entry: --once / --check / scheduler / --target
├── app.py                  # Streamlit admin UI
├── config.py               # Settings, MonitorTarget, .env / YAML I/O, logging
├── monitors.yaml           # Example monitor targets
├── requirements.txt        # Runtime & test dependencies
├── .env.example            # Environment variable template (Chinese comments)
├── core/
│   ├── fetcher.py          # HTTP fetching: retries, backoff, encoding, size limit
│   ├── parser.py           # Title/body extraction with BeautifulSoup + lxml
│   ├── storage.py          # SQLite storage, SHA-256, unique constraint, queries
│   ├── summarizer.py       # OpenAI-compatible call, retry, post-process, fallback
│   ├── notifier.py         # Email / WeCom / ServerChan / PushPlus
│   └── scheduler.py        # Pipeline orchestration & APScheduler wrapper
├── tests/                  # 231 offline tests + local mock services
├── docs/
│   ├── images/             # UI screenshots
│   ├── pdf-src/            # HTML/CSS/build script for the guide PDF
│   ├── verification.md     # Independent acceptance report (Chinese)
│   └── 网页监控与AI摘要推送-项目讲解.pdf   # 16-page project guide (Chinese)
├── .github/                # CI workflow, issue & PR templates
├── CHANGELOG.md
└── LICENSE                 # MIT
```

The repository does **not** include `.env`, real secrets, run logs or database files. On first run, `data/monitor.db` and `logs/monitor.log` are created automatically and are ignored by Git.

## Testing

```powershell
$env:PYTHONIOENCODING='utf-8'
$env:NO_PROXY='*'      # only needed if a system proxy intercepts localhost mock servers
python -m pytest -q    # 231 passed
```

CI runs the same suite on every push / pull request to `main` via [`.github/workflows/ci.yml`](.github/workflows/ci.yml) (Windows runner, Python 3.13).

Key test layers:

| Test file | Cases | Focus |
| --- | ---: | --- |
| `tests/test_config.py` | 28 | `.env` parsing, validation, YAML read/write |
| `tests/test_fetcher.py` | 40 | Retry/backoff, status codes, encoding, size limit |
| `tests/test_parser.py` | 18 | Selectors, fallbacks, cleanup, normalization |
| `tests/test_storage.py` | 11 | Hashing, dedup, concurrency, WAL |
| `tests/test_storage_fresh_init.py` | 3 | Concurrent first-time initialization on a fresh DB |
| `tests/test_summarizer.py` | 25 | Prompt, retries, fallback, post-processing |
| `tests/test_notifier.py` | 35 | Four channels, isolation, truncation, redaction |
| `tests/test_scheduler.py` | 18 | End-to-end pipeline, dedup, degradation, scheduling |
| `tests/test_main.py` | 8 | CLI flows, failure tolerance |
| `tests/test_app.py` | 23 | Streamlit UI via AppTest |
| `tests/test_e2e_acceptance.py` | 22 | Independent end-to-end acceptance |

## Notes & Boundaries

- Real LLM calls and real third-party push delivery are **not** executed in this repository because no credentials are included; they are verified equivalently with local mock servers and fake SMTP. Fill in `.env` to verify real delivery yourself.
- Pages that require login or rely on client-side JavaScript rendering are out of scope (static HTML only).
- Failed pushes are not automatically re-sent (records are stored before pushing); see "Known Limitations" in [README.md](README.md).
- Platform: developed and verified on Windows 10/11 with Python 3.13.

## License

MIT — see [LICENSE](LICENSE).