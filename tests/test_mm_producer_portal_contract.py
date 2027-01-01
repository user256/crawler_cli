"""Optional cross-repository contract using the real CLI and an offline local site.

Set MM_PORTAL_WORKTREE to a Portal checkout containing the staged /3 translator.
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


def test_real_producer_artifact_is_partial_in_staged_portal_translator(tmp_path):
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
    assert proc.returncode == 1, f"incomplete evidence must return failure, got {proc.returncode}: {proc.stderr}"
    records = [json.loads(line) for line in artifact.read_text().splitlines() if line.strip()]
    rows = [row for row in records if row.get("__type") != "summary"]
    summaries = [row for row in records if row.get("__type") == "summary"]
    assert len(rows) == 1 and len(summaries) == 1
    assert summaries[0]["schema_version"] == "crawler-cli/crawl-artifact/3"
    assert rows[0]["static_link_inventory"]["state"] == "partial"
    assert rows[0]["static_link_inventory"]["reason"] == "ambiguous_empty_query"
    assert rows[0]["static_link_inventory"]["destinations"] == ["https://other.example/live"]
    php = r"""require getenv('MM_PORTAL_WORKTREE').'/modules/migration-manager/lib/CrawlArtifactAdapter.php';
    $v=json_decode(stream_get_contents(STDIN), true, 512, JSON_THROW_ON_ERROR);
    $fields=MigrationManager_CrawlArtifactAdapter::extractedFieldsFromResult($v,'crawler-cli/crawl-artifact/3');
    echo json_encode($fields['static_link_inventory'] ?? null, JSON_THROW_ON_ERROR);"""
    translated = subprocess.run(
        ["php", "-r", php], input=json.dumps(rows[0]), env=env, capture_output=True, text=True, check=True, timeout=20
    )
    assert json.loads(translated.stdout) == rows[0]["static_link_inventory"]
    # The released /2 adapter must reject the actual /3 summary, not silently
    # promote the additive inventory into a trusted worker result.
    php_reject = r"""require getenv('MM_PORTAL_WORKTREE').'/modules/migration-manager/lib/CrawlResultAdapter.php';
    try { MigrationManager_CrawlResultAdapter::buildEnvelope($argv[1],
        ['job_id'=>str_repeat('a',32),'attempt_id'=>str_repeat('b',32),'run_id'=>str_repeat('c',32)]); exit(1); }
    catch (MigrationManager_CrawlResultAdapterException $e) { exit(0); }"""
    rejected = subprocess.run(
        ["php", "-r", php_reject, str(artifact)], env=env, capture_output=True, text=True, timeout=20
    )
    assert rejected.returncode == 0, rejected.stderr

    # The separately staged candidate accepts the actual /3 file for offline
    # inspection only. It remains partial and cannot enter the current seal.
    php_candidate = r"""require getenv('MM_PORTAL_WORKTREE').'/modules/migration-manager/lib/CrawlResultAdapter.php';
    $r=MigrationManager_CrawlResultAdapter::buildExperimentalV3Envelope($argv[1],
        ['job_id'=>str_repeat('a',32),'attempt_id'=>str_repeat('b',32),'run_id'=>str_repeat('c',32)]);
    try { MigrationManager_RunResultEnvelope::normalize(str_repeat('c',32), $r); $error = null; }
    catch (InvalidArgumentException $e) { $error = $e->getMessage(); }
    echo json_encode(['envelope'=>$r,'normalization_error'=>$error,
        'experimental_release'=>MigrationManager_CrawlResultAdapter::EXPERIMENTAL_V3_RELEASE,
        'pinned_release'=>MigrationManager_RunResultEnvelope::CRAWLER_RELEASE], JSON_THROW_ON_ERROR);"""
    candidate = subprocess.run(
        ["php", "-r", php_candidate, str(artifact)], env=env, capture_output=True, text=True, timeout=20
    )
    assert candidate.returncode == 0, candidate.stderr
    staged = json.loads(candidate.stdout)
    # The standalone CLI does not enable Portal's guarded runtime budget, so
    # its request counter remains zero. This characterizes the unguarded CLI
    # only; a guarded worker probe is needed to check the release pin.
    assert summaries[0]["budget_requests_started"] == 0
    assert staged["normalization_error"] == "Actual request count cannot be less than emitted observations."
    envelope = staged["envelope"]
    assert envelope["crawler_schema_version"] == "crawler-cli/crawl-artifact/3"
    assert envelope["crawler_release"] == staged["experimental_release"]
    assert staged["experimental_release"] != staged["pinned_release"]
    assert envelope["terminal"]["actual_requests"] == 0
    assert envelope["terminal"]["actual_requests"] < len(envelope["observations"])
    assert envelope["crawler_release"].startswith("crawler-cli@unreleased-")
    assert len(envelope["observations"]) == 1
    assert envelope["terminal"]["status"] == "partial"
    assert envelope["observations"][0]["extracted_fields"]["static_link_inventory"] == rows[0]["static_link_inventory"]
