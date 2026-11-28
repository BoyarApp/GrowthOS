#!/usr/bin/env sh
set -eu
case "${1:-}" in
  '') uv sync --frozen --extra dev ;;
  --all) uv sync --frozen --extra dev --extra verification ;;
  *) printf '%s\n' 'Usage: scripts/verify.sh [--all]'; exit 2 ;;
esac
uv run ruff check growthos tests integrations scripts migrations
uv run ruff format --check growthos tests integrations scripts migrations
uv run python -m pytest -q
if [ "${1:-}" = '--all' ]; then
  .venv/bin/python scripts/verify_postgres.py -q
  .venv/bin/python scripts/verify_celery.py
  .venv/bin/python scripts/verify_celery.py --postgres
fi
