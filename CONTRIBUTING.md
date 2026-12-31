# Contributing

This is a research prototype. Contributions that improve correctness,
clarity, tests, and documentation are welcome.

## Before you start

- Read `README.md`, `docs/ARCHITECTURE.md`, and `docs/DECISIONS.md`.
- Use only SYNTHETIC or public sample data. Never add real claimant, farmer,
  plot, or claim data, credentials, or private paths.
- Do not change scoring thresholds without documenting the reason, evidence,
  and effect on tests. The `0.3` crop-presence threshold is a PILOT DEFAULT.

## Development setup

```bash
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
cp .env.example backend/.env     # optional; offline mode needs no credentials
```

## Checks

Run before a pull request:

```bash
ruff check backend scripts
ruff format --check backend scripts
cd backend && python -m pytest -q
```

If you change formatting, run `ruff format backend scripts`. If you change
`backend/app`, run `python scripts/import_graph.py` from the repo root and
commit the updated graph.

## Data and docs

- Prefix synthetic files and identifiers with `SYNTHETIC_`.
- New diagnostics must run offline by default and print recorded results;
  network access must sit behind `--live`.
- Record diagnostics updates in `docs/diagnostics/stage0_results.json` and
  summarize them in the relevant document.
- Update `docs/LICENSES.md` when you add a data source or third-party asset.

## Code style

- Python: ruff lint and format settings live in `pyproject.toml`.
- Dashboard: plain JavaScript, local assets only; no external URLs.
- Keep comments short and useful. Do not commit commented-out code,
  unfinished internal notes, or backup files.
