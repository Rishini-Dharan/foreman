# Contributing to Foreman

Thanks for your interest in contributing.

## Before you start
- Open an issue for bugs or feature proposals so the change can be discussed.
- For security issues, please follow `SECURITY.md` (do not open a public issue).

## Development setup
```bash
git clone https://github.com/Rishini-Dharan/foreman
cd foreman
python -m venv .venv
# Windows: .venv\Scripts\activate
# macOS/Linux: source .venv/bin/activate
pip install -e ".[dev,browser,postgres]"
playwright install chromium
```

## Checks
Run the same checks CI runs before opening a PR:

```bash
ruff check .
ruff format --check .
python -m pytest --tb=short
foreman eval
```

## Pull requests
- Keep changes small and focused.
- Add or update tests for behavior changes.
- Do not include secrets, tokens, or private data in code, tests, or screenshots.
- Update docs/README/CHANGELOG when user-facing behavior changes.

## Code style
- Python 3.11+.
- Follow existing project patterns; prefer simple stdlib-first solutions.
- Ruff and mypy config live in `pyproject.toml`.
