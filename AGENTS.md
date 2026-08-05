# Repository Guidelines

## Project Structure & Module Organization

The application is a small Python 3.12+ service. `app.py` exposes the FastAPI UI and API, `scheduler.py` runs one-off or scheduled collection jobs, `db.py` owns the SQLite schema, and `config.py` contains source and scheduling constants. Source-specific integrations live in `collectors/`; keep parsing and HTTP behavior there. The browser UI is in `templates/index.html`. Deterministic parser tests and captured HTML samples live under `tests/` and `tests/fixtures/`. Deployment assets are in `Dockerfile`, `docker-compose.yml`, `Caddyfile`, and `deploy/systemd/`. Treat `data/` as runtime state, not source.

## Build, Test, and Development Commands

- `python3 -m venv .venv && .venv/bin/pip install -r requirements.txt -r requirements-dev.txt` creates a reproducible local environment.
- `.venv/bin/python db.py` initializes the SQLite database.
- `QDII_DOCS=1 .venv/bin/python app.py` starts the local service at `http://localhost:8000` with API docs enabled.
- `.venv/bin/python scheduler.py quota --limit 20` performs a bounded live collector check; avoid unnecessary full runs because sources are rate-limited.
- `.venv/bin/python -m unittest discover -s tests -v` runs the test suite.
- `docker compose up -d --build` builds and starts Caddy, the web service, and the scheduler.

## Coding Style & Naming Conventions

Use four-space indentation and follow the existing PEP 8-style layout. Name modules, functions, and variables with `snake_case`, classes with `PascalCase`, and constants with `UPPER_SNAKE_CASE`. Keep source identifiers consistent with existing values such as `eastmoney`, `guangfa`, and `yifangda`. Add short docstrings where collection rules or limit semantics are not obvious. No formatter or linter is configured; keep imports grouped and review diffs for incidental formatting changes.

## Testing Guidelines

Tests use the standard-library `unittest` framework. Name files `test_*.py`, classes `Test...`, and methods `test_<behavior>`. Parser changes should include boundary cases for open, limited, suspended, and missing data. Prefer committed fixtures or small contract-shaped dictionaries over live network calls. There is no enforced coverage target; focus coverage on parsing and amount/status semantics.

## Commit & Pull Request Guidelines

Recent history uses concise Chinese, outcome-focused subjects, sometimes with Conventional Commit prefixes such as `feat(deploy):`. Keep each commit scoped to one behavior. Pull requests should explain the user-visible effect, list verification commands, identify affected data sources, and note schema or deployment changes. Include screenshots for changes to `templates/index.html`; never commit `.env` files, credentials, logs, or generated SQLite databases.
