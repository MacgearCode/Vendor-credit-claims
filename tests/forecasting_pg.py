"""Shared fixture for the Forecasting tests: an empty `forecasting` schema in the LOCAL
Postgres (SELLTHROUGH_LOCAL_DB_URL in Sell Through/.env), a throwaway name per test,
dropped afterwards. Skipped when that database isn't there. Nothing here touches the
warehouse or the real forecasting schema."""
import os
import uuid
from pathlib import Path

import psycopg
import pytest


def _local_url():
    env = Path(__file__).resolve().parents[2] / "Sell Through" / ".env"
    if not env.exists():
        return None
    for line in env.read_text(encoding="utf-8").splitlines():
        if line.startswith("SELLTHROUGH_LOCAL_DB_URL="):
            url = line.split("=", 1)[1].strip().strip('"')
            try:
                psycopg.connect(url, connect_timeout=3).close()
                return url
            except psycopg.OperationalError:
                return None
    return None


URL = _local_url()
needs_pg = pytest.mark.skipif(URL is None, reason="local Postgres not available")


@pytest.fixture
def fc_schema(monkeypatch):
    if URL is None:
        pytest.skip("local Postgres not available")
    s = "forecasting_test_" + uuid.uuid4().hex[:8]
    monkeypatch.setenv("FORECAST_DB_URL", URL)
    monkeypatch.setenv("FORECAST_SCHEMA", s)
    yield s
    with psycopg.connect(URL, autocommit=True) as c:
        c.execute(f"DROP SCHEMA IF EXISTS {s} CASCADE")


@pytest.fixture
def conn(fc_schema):
    from app.forecasting import db
    c = db.connect()
    yield c
    c.close()
