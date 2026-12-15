"""Optional cross-repository contract using the real CLI and an offline local site.

Set MM_PORTAL_WORKTREE to a Portal checkout. The /10 artifact must remain rejected until supported.
This is not a worker seal, producer attestation, or readiness-signing test.
"""

import json
import os
import shutil
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest


class _Site(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/robots.txt":
            body = b"User-agent: *\nAllow: /\n"
            content_type = "text/plain"
        else:
            body = b'<html><body><a href="https://old.example/retired?">old</a><a href="https://other.example/live">safe</a></body></html>'
            content_type = "text/html; charset=utf-8"
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


def test_unreleased_v10_producer_is_rejected_by_current_worker(tmp_path):
    if not shutil.which("php"):
        pytest.skip("php is required for the cross-repository contract")
    portal = os.environ.get("MM_PORTAL_WORKTREE")
    if not portal:
        pytest.skip("MM_PORTAL_WORKTREE must name a Portal checkout with the staged translator")
    portal = str(Path(portal).resolve())
    adapter = Path(portal) / "modules/migration-manager/lib/CrawlArtifactAdapter.php"
    worker = Path(portal) / "modules/migration-manager/lib/CrawlResultAdapter.php"
    assert adapter.is_file() and worker.is_file()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Site)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    artifact = tmp_path / "artifact.jsonl"
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "NO_PROXY": "*",
        "no_proxy": "*",
        "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
        "MM_PORTAL_WORKTREE": portal,
    }
    try:
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "crawler_cli",
                "crawl",
                f"http://127.0.0.1:{server.server_port}/",
                "--max-pages",
                "1",
                "--skip-sitemaps",
                "--no-challenge-escalation",
                "--save-to",
                str(artifact),
            ],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()
    assert artifact.is_file(), proc.stderr
    assert proc.returncode == 0, proc.stderr
    records = [json.loads(line) for line in artifact.read_text().splitlines() if line.strip()]
    rows = [row for row in records if row.get("__type") != "summary"]
    summaries = [row for row in records if row.get("__type") == "summary"]
    assert len(rows) == 1 and len(summaries) == 1
    assert summaries[0]["schema_version"] == "crawler-cli/crawl-artifact/10"
    # Current destination policy blocks this loopback fixture; it must not
    # produce complete evidence. Extractor edge cases are covered separately.
    assert rows[0]["static_link_inventory"]["state"] == "unavailable"
    assert rows[0]["static_link_inventory"]["destinations"] == []
    # The released /2 adapter must reject the actual /10 summary, not silently
    # promote the additive inventory into a trusted worker result.
    php_reject = r"""require getenv('MM_PORTAL_WORKTREE').'/modules/migration-manager/lib/CrawlResultAdapter.php';
    try { MigrationManager_CrawlResultAdapter::buildEnvelope($argv[1],
        ['job_id'=>str_repeat('a',32),'attempt_id'=>str_repeat('b',32),'run_id'=>str_repeat('c',32)]); exit(1); }
    catch (MigrationManager_CrawlResultAdapterException $e) { exit(0); }"""
    rejected = subprocess.run(
        ["php", "-r", php_reject, str(artifact)], env=env, capture_output=True, text=True, timeout=20
    )
    assert rejected.returncode == 0, rejected.stderr
