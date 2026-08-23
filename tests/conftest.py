"""Shared pytest fixtures for the offline test suite.

No test in this suite is allowed to contact Telegram or Currencylayer, or to
touch the developer's real travel_bot.db. Dummy credentials are set here
before any project module is imported so that importing bot.py (which
constructs a TeleBot instance and raises if the token is missing) never
depends on a real .env file being present.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

# Set before any project import. python-dotenv's load_dotenv() (called by
# current_api.py and bot.py) does not override variables already present in
# os.environ, so these dummies win even if a real .env exists in the repo.
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123456:test-token")
os.environ.setdefault("CURRENCY_API_KEY", "test-currency-api-key")

import pytest  # noqa: E402

import database  # noqa: E402


@pytest.fixture()
def tmp_db(tmp_path, monkeypatch):
    """Point database.DB_PATH at a fresh temporary SQLite file for one test."""
    db_path = tmp_path / "test_travel_bot.db"
    monkeypatch.setattr(database, "DB_PATH", str(db_path))
    database.init_db()
    return str(db_path)
