"""Disposable PostgreSQL test for session observations across a real resume."""

import json
import os
import uuid

import asyncpg
import pytest

from crawler_cli import CrawlConfig, CrawlEngine
from crawler_cli.models import FetchResponse
from crawler_cli.persistence import AsyncpgStore


class Backend:
    async def fetch(self, url):
        return FetchResponse(
            url=url,
            requested_url=url,
            status=200,
            headers={"Content-Type": "text/html"},
            body=b"<html></html>",
            text="<html></html>",
        )


@pytest.mark.asyncio
async def test_stop_resume_observations_survive_new_store(monkeypatch):
    dsn = os.environ.get("CRAWLER_SESSION_TEST_DSN")
    if not dsn:
        pytest.skip("requires disposable CRAWLER_SESSION_TEST_DSN")
    assert dsn.rsplit("/", 1)[-1].startswith("crawler_cli_test_")
    monkeypatch.setattr("crawler_cli.engine.AiohttpBackend", lambda *a, **k: Backend())
    run_id = "history-" + uuid.uuid4().hex
    seeds = [f"https://{run_id}.example/a", f"https://{run_id}.example/b"]
    config = CrawlConfig(
        max_concurrency=1, default_open_crawl_limit=1, discover_sitemaps=False, respect_robots_txt=False
    )
    first_store = AsyncpgStore(dsn)
    await first_store.initialize()
    first = CrawlEngine(config, store=first_store)
    first.backend = Backend()
    first_job = await first.crawl_open(seeds, max_urls=1, run_id=run_id)
    assert first_job.frontier_coverage["frontier_drained"] is False
    second_store = AsyncpgStore(dsn)
    second = CrawlEngine(config, store=second_store)
    second.backend = Backend()
    second_job = await second.crawl_open(seeds, max_urls=2, run_id=run_id, resume=True)
    assert second_job.frontier_coverage["prior_session_evidence"] == "unknown"
    conn = await asyncpg.connect(dsn)
    try:
        rows = await conn.fetch(
            "SELECT session_id, event, payload_json FROM crawl_session_observations WHERE run_id = $1", run_id
        )
        assert len(rows) == 4
        sessions = {}
        for row in rows:
            sessions.setdefault(row["session_id"], {})[row["event"]] = json.loads(row["payload_json"])
        assert len(sessions) == 2
        assert all(set(events) == {"started", "finished"} for events in sessions.values())
        assert {events["started"]["resumed"] for events in sessions.values()} == {False, True}
        assert all(
            events["finished"]["frontier_coverage"]["scope_coverage"] == "unknown" for events in sessions.values()
        )
        await conn.execute(
            "INSERT INTO crawl_session_observations VALUES ($1, $2, 'started', 0, '{}')", "crashed-" + run_id, run_id
        )
        with pytest.raises(asyncpg.UniqueViolationError):
            await conn.execute(
                "INSERT INTO crawl_session_observations VALUES ($1, $2, 'started', 0, '{}')",
                "crashed-" + run_id,
                run_id,
            )
        assert (
            await conn.fetchval(
                "SELECT count(*) FROM crawl_session_observations WHERE session_id = $1", "crashed-" + run_id
            )
            == 1
        )
        await conn.execute("DELETE FROM crawl_runs WHERE run_id = 'history-test'")
        assert await conn.fetchval("SELECT count(*) FROM crawl_session_observations WHERE run_id = 'history-test'") == 0
    finally:
        await conn.close()
