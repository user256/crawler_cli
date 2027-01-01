from __future__ import annotations

from dataclasses import asdict
import json
import re
from pathlib import Path

import pytest

from crawler_cli.extract import extract_page_data
from crawler_cli.reports import EXTRACTION_ELIGIBILITY_SQL, CrawlReports, _stored_html_rows
from crawler_cli.technical_audit import (
    TECHNICAL_AUDIT_CHECK_CONTRACT,
    audit_sheet_tables,
    build_technical_audit,
)
from crawler_cli.technical_audit_questions import (
    answer_questions,
    load_question_registry,
    question_ticket_rows,
)
from crawler_cli.technical_audit_tickets import (
    TICKET_COLUMNS,
    build_ticket_register,
    load_ticket_language,
    ticketed_check_ids,
)


def _skill_contract_ids() -> list[str]:
    skill = Path(__file__).parents[1] / "skills" / "technical-seo-audit" / "SKILL.md"
    contract = skill.read_text().split("## Result model", maxsplit=1)[0]
    return re.findall(r"^\| `([^`]+)` \|", contract, flags=re.MULTILINE)


def test_runtime_contract_matches_the_skill_exactly():
    contract_ids = [item["id"] for item in TECHNICAL_AUDIT_CHECK_CONTRACT]
    language = load_ticket_language()
    language_checks = language["checks"]

    assert contract_ids == _skill_contract_ids()
    assert len(contract_ids) == 44
    assert len(contract_ids) == len(set(contract_ids))
    assert all(item["required_evidence"] and item["owner_ticket"] for item in TECHNICAL_AUDIT_CHECK_CONTRACT)
    assert list(language_checks) == contract_ids
    assert tuple(language["target_template"]["columns"]) == TICKET_COLUMNS
    for entry in language_checks.values():
        if entry.get("ticket") is False:
            continue
        assert all(entry.get(field) for field in ("label", "description", "suggested_solution", "acceptance_criteria"))


def test_audit_is_stable_and_never_calls_candidate_checks_healthy():
    reports = {
        "indexability": [
            {
                "url": "https://example.test/a",
                "html_meta_allows": True,
                "http_header_allows": False,
                "content_extracted": True,
                "directive_evidence": [
                    {"channel": "html_meta", "user_agent": "*", "raw_value": "index", "directives": ["index"]},
                    {"channel": "http_header", "user_agent": "*", "raw_value": "noindex", "directives": ["noindex"]},
                ],
            },
            {
                "url": "https://example.test/b",
                "html_meta_allows": True,
                "http_header_allows": True,
                "content_extracted": True,
                "directive_evidence": [],
            },
        ],
        "tracking-parameter-links": [
            {
                "source_url": "https://example.test/",
                "target_url": "https://example.test/a?utm_source=nav",
                "tracking_parameters": "utm_source",
            }
        ],
        "schema-compatibility": [
            {
                "url": "https://example.test/a",
                "is_valid": False,
                "diagnostic_code": "bad-json",
                "evidence": "{",
                "remediation": "Fix JSON.",
            }
        ],
        "near-duplicates": [],
    }
    context = {"completion_state": "complete", "parsed_html_count": 2, "hashed_count": 0}
    first = build_technical_audit(crawl_run_id="run-1", reports=reports, run_context=context)
    second = build_technical_audit(crawl_run_id="run-1", reports=reports, run_context=context)

    assert first == second
    statuses = {check["id"]: check["status"] for check in first["checks"]}
    assert statuses["indexability-segmentation"] == "finding"
    assert statuses["parameter-and-faceted-controls"] == "finding"
    assert statuses["near-duplicate-content"] == "unavailable"
    assert first["check_registry"]
    assert "canonical-target-validation" in {item["id"] for item in first["check_registry"]}
    assert [check["id"] for check in first["checks"]] == [item["id"] for item in TECHNICAL_AUDIT_CHECK_CONTRACT]
    assert all(
        check["status"] in {"pass", "finding", "partial", "unavailable", "not_applicable"} for check in first["checks"]
    )
    assert first["check_id_aliases"]["tracking-parameter-links"] == "parameter-and-faceted-controls"
    assert len(first["audit_log"]) == 3


def test_sheet_tables_only_include_detail_tabs_with_evidence():
    audit = build_technical_audit(
        crawl_run_id="run-1",
        reports={"tracking-parameter-links": [{"target_url": "https://e.test/?gclid=x"}]},
    )
    tables = audit_sheet_tables(audit)

    assert set(tables) == {"Overview", "Audit Log", "Tracking parameters"}
    assert tables["Audit Log"][0][0] == "Problem"
    assert tables["Tracking parameters"][0] == ["target_url"]
    # Ticket 428: Overview lists the run metadata and only the checks with affected rows.
    titles = {str(check["title"]): check for check in audit["checks"]}
    check_rows = [row for row in tables["Overview"][1:] if row[0] in titles]
    assert check_rows == [[titles_of_finding, "finding"] for titles_of_finding in _finding_titles(audit)]
    assert len(check_rows) == 1


def _finding_titles(audit):
    return [str(check["title"]) for check in audit["checks"] if check["evidence"]]


def test_sheet_tables_report_ticketed_checks_without_rows_but_no_other_non_issues():
    # Ticket 428: an unavailable check that raises a collection ticket is an
    # issue; unavailable and passing checks without a ticket are not published.
    audit = build_technical_audit(crawl_run_id="run-1", reports={})
    ticketed = ticketed_check_ids(audit, load_ticket_language())
    assert ticketed and len(ticketed) == len(build_ticket_register(audit, load_ticket_language()))
    tables = audit_sheet_tables(audit, ticketed)

    titles = {str(check["id"]): str(check["title"]) for check in audit["checks"]}
    listed = {row[0] for row in tables["Overview"][1:]}
    assert {titles[identifier] for identifier in ticketed} <= listed
    assert not {titles[identifier] for identifier in set(titles) - ticketed} & listed
    assert set(tables) == {"Overview", "Audit Log"}  # no affected rows, so no detail tabs
    # Without the ticketed IDs only checks with affected rows are listed: none here.
    assert {row[0] for row in audit_sheet_tables(audit)["Overview"][1:]}.isdisjoint(titles.values())


def test_missing_run_context_and_missing_source_are_not_reported_as_passes():
    audit = build_technical_audit(crawl_run_id="run-1", reports={"indexability": []})
    checks = {check["id"]: check for check in audit["checks"]}
    assert checks["indexability-segmentation"]["status"] == "partial"
    assert checks["near-duplicate-content"]["status"] == "unavailable"
    assert checks["indexability-segmentation"]["denominator"] is None
    assert checks["robots-controls"]["status"] == "unavailable"


def test_source_provenance_is_deterministic_and_distinguishes_missing_from_empty():
    reports = {"indexability": []}
    first = build_technical_audit(crawl_run_id="run-1", reports=reports)
    second = build_technical_audit(crawl_run_id="run-1", reports=reports)

    first_coverage = first["source_coverage"]
    second_coverage = second["source_coverage"]
    assert first_coverage == second_coverage
    assert first_coverage["indexability"]["available"] is True
    assert first_coverage["indexability"]["row_count"] == 0
    assert first_coverage["indexability"]["source_digest_sha256"]
    assert first_coverage["image-issues"]["available"] is False
    assert first_coverage["image-issues"]["source_digest_sha256"] is None
    assert first["parser"]
    assert first["structured_data_parser_mode"]


def test_locale_inventory_and_search_questions_produce_evidence_backed_tickets():
    audit = build_technical_audit(
        crawl_run_id="run-1",
        reports={
            "locale-content-alignment": [
                {
                    "url": "https://example.test/fr/game",
                    "html_lang": "fr",
                    "languages": "en, fr",
                    "peer_urls": "https://example.test/en/game",
                }
            ],
            "inventory-interactions": [
                {
                    "source_url": "https://example.test/games",
                    "action": "Load more",
                    "initial_document_url_count": 24,
                    "post_interaction_document_url_count": 48,
                    "requires_interaction": True,
                }
            ],
            "supplied-search-evidence": [
                {
                    "url": "https://example.test/fr/game",
                    "source": "url_inspection",
                    "export_date": "2026-09-28",
                    "is_issue": True,
                    "issue_reason": "Google-selected canonical differs from the declared canonical.",
                }
            ],
        },
        run_context={"completion_state": "complete", "locale_signature_count": 2},
    )
    statuses = {check["id"]: check["status"] for check in audit["checks"]}
    assert statuses["locale-html-lang"] == "finding"
    assert statuses["rendered-robots-links"] == "finding"
    assert statuses["supplied-search-evidence"] == "finding"

    tickets = build_ticket_register(audit, load_ticket_language())
    labels = {ticket["Label"] for ticket in tickets}
    assert "Locale pages reuse primary content across languages" in labels
    assert "Game or product inventory requires a user interaction" in labels
    search_ticket = next(
        ticket for ticket in tickets if ticket["Label"] == "Search Console reports issues the crawl cannot see"
    )
    assert "https://example.test/fr/game" in search_ticket["Notes / Documentation"]


def test_missing_material_inputs_create_specific_collection_tickets():
    audit = build_technical_audit(crawl_run_id="run-1", reports={})
    tickets = build_ticket_register(audit, load_ticket_language())
    labels = {ticket["Label"] for ticket in tickets}
    assert "Generate locale primary-content signatures" in labels
    assert "Capture inventory discovery before and after interaction" in labels
    assert "Grant Search Console access or supply exports" in labels


def test_passing_search_and_inventory_checks_publish_no_tested_evidence_tab():
    audit = build_technical_audit(
        crawl_run_id="run-1",
        reports={
            "inventory-interactions": [
                {
                    "source_url": "https://example.test/games",
                    "action": "Load more",
                    "initial_document_url_count": 24,
                    "post_interaction_document_url_count": 24,
                    "requires_interaction": False,
                }
            ],
            "supplied-search-evidence": [
                {
                    "url": "https://example.test/game",
                    "source": "search_console",
                    "export_date": "2026-09-28",
                    "is_issue": False,
                }
            ],
        },
        run_context={"completion_state": "complete"},
    )

    tables = audit_sheet_tables(audit, ticketed_check_ids(audit, load_ticket_language()))

    # Ticket 428: the workbook reports actual issues only. The tested population
    # of a passing check stays in the audit JSON but gets no tab or Overview row.
    assert "Rendered robots links" not in tables and "Supplied search evidence" not in tables
    checks = {check["id"]: check for check in audit["checks"]}
    assert checks["rendered-robots-links"]["verified_evidence"][0]["source_url"] == "https://example.test/games"
    assert checks["supplied-search-evidence"]["verified_evidence"][0]["url"] == "https://example.test/game"
    listed = {row[0] for row in tables["Overview"][1:]}
    assert checks["rendered-robots-links"]["title"] not in listed
    assert checks["supplied-search-evidence"]["title"] not in listed


def _indexability_audit(*evidence: object) -> dict[str, object]:
    """Audit saved rows whose booleans disagree, as a meta-only noindex page's do."""
    rows = [
        {
            "url": f"https://e.test/{index}",
            "content_extracted": True,
            "html_meta_allows": False,
            "http_header_allows": True,
            "directive_evidence": item,
        }
        for index, item in enumerate(evidence)
    ]
    return build_technical_audit(
        crawl_run_id="run-1",
        reports={"indexability": rows, "stored-html": []},
        run_context={"completion_state": "complete", "parsed_html_count": len(rows)},
    )


def _segmentation(audit):
    return next(check for check in audit["checks"] if check["id"] == "indexability-segmentation")


def _declared(html: str, header: str | None = None) -> str:
    """Evidence as stored: extracted from a response, then JSON text as asyncpg returns JSONB."""
    headers = {"X-Robots-Tag": header} if header else {}
    extracted = extract_page_data(html, "https://e.test/", headers)
    return json.dumps([asdict(item) for item in extracted.robots_directive_evidence])


NOINDEX = '<meta name="robots" content="noindex">'


@pytest.mark.parametrize(
    "evidence",
    [
        _declared(NOINDEX),
        _declared("<html></html>", "noindex"),
        _declared("<html></html>"),
        _declared(NOINDEX, "noindex"),
        _declared('<meta name="bingbot" content="index">', "googlebot: noindex"),
    ],
    ids=["meta-only", "header-only", "absent", "matching", "different-agents"],
)
def test_one_sided_or_matching_directives_are_not_a_conflict(evidence):
    audit = _indexability_audit(evidence)
    assert (_segmentation(audit)["status"], _segmentation(audit)["evidence"]) == ("pass", [])
    assert audit["audit_log"] == []


@pytest.mark.parametrize("header", ["noindex", "none", "googlebot: noindex"])
def test_explicit_contradiction_keeps_both_declarations(header):
    audit = _indexability_audit(_declared('<meta name="robots" content="index">', header))
    check = _segmentation(audit)
    assert check["status"] == "finding"
    declarations = check["evidence"][0]["conflicts"][0]["declarations"]
    assert [item["channel"] for item in declarations] == ["html_meta", "http_header"]
    agent = "googlebot" if header.startswith("googlebot") else "*"
    assert [item["user_agent"] for item in declarations] == ["*", agent]
    explanation = audit["audit_log"][0]["Explanation"]
    assert "HTML meta (*): index" in explanation and f"X-Robots-Tag ({agent}): " in explanation


@pytest.mark.parametrize("evidence", [None, "not json", [{"channel": "html_meta"}]])
def test_booleans_without_usable_declarations_are_unknown(evidence):
    for audit in (_indexability_audit(evidence), _indexability_audit(_declared(NOINDEX), evidence)):
        assert (_segmentation(audit)["status"], _segmentation(audit)["evidence"]) == ("unavailable", [])
        assert audit["audit_log"] == []


@pytest.mark.parametrize("extracted", [None, "missing"])
def test_boolean_only_rows_without_an_extraction_flag_are_unavailable(extracted):
    row = {"url": "https://e.test/old", "html_meta_allows": False, "http_header_allows": True}
    if extracted is None:
        row |= {"content_extracted": None, "directive_evidence": None}
    audit = build_technical_audit(
        crawl_run_id="run-1",
        reports={"indexability": [row]},
        run_context={"completion_state": "complete", "parsed_html_count": 1},
    )
    assert _segmentation(audit)["status"] == "unavailable"


def test_agent_specific_contradiction_is_scoped_in_the_check_ticket_and_answer():
    evidence = _declared('<meta name="googlebot" content="index">', "googlebot: noindex")
    audit = _indexability_audit(evidence)
    audit["source_coverage"]["stored-html"]["available"] = True
    assert _segmentation(audit)["evidence"][0]["crawler_scope"] == "googlebot only"
    [action] = audit["audit_log"]
    assert action["Problem"] == "Conflicting indexability directives (googlebot only)"
    assert "for googlebot only" in action["Explanation"]

    language = load_ticket_language()
    [ticket] = [
        row for row in build_ticket_register(audit, language) if row["Label"] == "Conflicting indexability directives"
    ]
    assert "Crawlers affected (pages): googlebot only: 1." in ticket["Description"]

    registry = load_question_registry()
    question = next(item for item in registry["questions"] if item["id"] == "Q94")
    answers = answer_questions(audit, {**registry, "questions": [question]})
    assert "googlebot only: 1" in " ".join(answers[0]["notes"])
    [row] = question_ticket_rows(audit, registry, answers, language)
    assert "Crawlers affected (pages): googlebot only: 1." in row["Description"]


def _header_html_answer(audit):
    audit["source_coverage"]["stored-html"]["available"] = True
    registry = load_question_registry()
    question = next(item for item in registry["questions"] if item["id"] == "Q94")
    return answer_questions(audit, {**registry, "questions": [question]})[0]


def test_header_versus_html_question_ignores_same_channel_contradictions():
    same_meta = _declared('<meta name="robots" content="index, noindex">')
    same_header = _declared("<html></html>", "index, noindex")
    audit = _indexability_audit(same_meta, same_header)
    assert _segmentation(audit)["row_count"] == 2
    assert _header_html_answer(audit)["affected_count"] == 0

    mixed = _declared('<meta name="robots" content="index, noindex">', "noindex")
    [row] = _header_html_answer(_indexability_audit(mixed))["rows"]
    assert [conflict["channels"] for conflict in row["conflicts"]] == [["html_meta", "http_header"]]


@pytest.mark.parametrize(
    ("agent", "engines", "google"),
    [("bingbot", "Bing", False), ("googlebot", "Google", True), ("robots", "search engines", True)],
)
def test_conflict_ticket_warns_only_about_the_affected_engines(agent, engines, google):
    audit = _indexability_audit(_declared(f'<meta name="{agent}" content="index, noindex">'))
    [ticket] = [
        row
        for row in build_ticket_register(audit, load_ticket_language())
        if row["Label"] == "Conflicting indexability directives"
    ]
    assert f"silently excluded by {engines}." in ticket["Description"]
    assert ("google" in json.dumps(ticket).lower()) is google


def test_bingbot_only_header_versus_html_ticket_does_not_mention_google():
    audit = _indexability_audit(_declared('<meta name="bingbot" content="index">', "bingbot: noindex"))
    audit["source_coverage"]["stored-html"]["available"] = True
    registry = load_question_registry()
    question = next(item for item in registry["questions"] if item["id"] == "Q94")
    selected = {**registry, "questions": [question]}
    rows = question_ticket_rows(audit, selected, answer_questions(audit, selected), load_ticket_language())
    assert len(rows) == 1
    assert "google" not in json.dumps(rows).lower()


def test_a_conflict_beside_unknown_pages_is_reported_as_partial_coverage():
    check = _segmentation(_indexability_audit(_declared('<meta name="robots" content="index">', "noindex"), None))
    assert (check["status"], check["coverage_state"], check["row_count"]) == ("finding", "partial", 1)


@pytest.mark.asyncio
async def test_indexability_report_decodes_saved_declarations():
    class Reports(CrawlReports):
        async def _run_id(self):
            return "run-1"

        async def _fetch(self, query, *args):
            if "information_schema" in query:
                return [{"column_name": "content_extracted"}, {"column_name": "indexability_evidence_json"}]
            assert "s.indexability_evidence_json AS directive_evidence" in query
            return [{"url": "https://e.test/", "directive_evidence": _declared(NOINDEX)}]

    rows = await Reports(None).indexability_reasons()
    assert rows[0]["directive_evidence"][0]["directives"] == ["noindex"]


def _parity_audit(*evidence: object, mismatched: tuple[int, ...] = (), stored: int | None = None) -> dict[str, object]:
    """Eligible pages with saved directives; HTML stored for the first *stored* of them (default all)."""
    stored = len(evidence) if stored is None else stored
    rows = [
        {
            "url": f"https://e.test/{index}",
            "content_extracted": True,
            "directive_evidence": item,
            "html_stored": index < stored,
        }
        for index, item in enumerate(evidence)
    ]
    mismatches = [{"url": f"https://e.test/{index}", "kind": "html-header-canonical-mismatch"} for index in mismatched]
    return build_technical_audit(
        crawl_run_id="run-1",
        reports={"indexability": rows, "stored-html": mismatches},
        run_context={"completion_state": "complete", "parsed_html_count": len(rows), "stored_html_count": stored},
    )


def _parity(audit):
    registry = load_question_registry()
    question = next(item for item in registry["questions"] if item["id"] == "Q94")
    # The whole registry is answered so the run gates (Q26, Q81) are real.
    answer = next(item for item in answer_questions(audit, registry) if item["id"] == "Q94")
    selected = {**registry, "questions": [question]}
    return answer, question_ticket_rows(audit, selected, [answer], load_ticket_language())


def _coverage(readable: int, checked: int, eligible: int) -> str:
    return (
        f"robots header/HTML parity: readable on {readable} of {eligible} eligible pages; "
        f"canonical header/HTML parity: checked on {checked} of {eligible} eligible pages."
    )


CONFLICT = _declared('<meta name="robots" content="index">', "noindex")
CLEAN = _declared("<html></html>")


@pytest.mark.parametrize(
    ("audit_args", "coverage", "outcome", "gap"),
    [
        (((CLEAN,) * 3, {}), (3, 3, 3), ("No", "Healthy", 0), None),
        (((CONFLICT, CLEAN, None, None), {}), (2, 4, 4), ("Yes", "Needs validation", 1), "robots"),
        (((CLEAN,) * 100, {"stored": 10}), (100, 10, 100), ("No (partial)", "Needs validation", 0), "canonical"),
        (((None,) * 3, {}), (0, 3, 3), ("No (partial)", "Needs validation", 0), "robots"),
        (((None,) * 3, {"mismatched": (0,)}), (0, 3, 3), ("Yes", "Needs validation", 1), "robots"),
    ],
    ids=["all-clean", "conflict-beside-unreadable", "html-for-10-of-100", "zero-readable", "zero-readable-mismatch"],
)
def test_header_html_parity_states_each_coverage_separately(audit_args, coverage, outcome, gap):
    evidence, options = audit_args
    answer, tickets = _parity(_parity_audit(*evidence, **options))

    assert (answer["answer"], answer["status"], answer["affected_count"]) == outcome
    assert answer["coverage"] == _coverage(*coverage)
    assert answer["denominator"] is None
    notes = " ".join(answer["notes"])
    assert (f"Partial coverage: {gap} header/HTML parity." in notes) is bool(gap)
    assert ("Partial coverage" in notes) is bool(gap)
    assert len(tickets) == (1 if outcome[0] == "Yes" else 0)
    for ticket in tickets:
        assert _coverage(*coverage) in ticket["Description"]
        assert "tested" not in ticket["Description"] and "%" not in ticket["Description"]


def test_header_html_parity_with_nothing_checked_is_pending():
    answer, tickets = _parity(_parity_audit(None, None, stored=0))
    assert (answer["status"], tickets) == ("Pending", [])
    assert _coverage(0, 0, 2) in answer["notes"]


def test_a_page_with_both_kinds_of_evidence_is_counted_once():
    answer, [ticket] = _parity(_parity_audit(CONFLICT, mismatched=(0,)))
    [row] = answer["rows"]
    assert row["kind"] == "html-header-canonical-mismatch" and row["conflicts"]
    assert answer["affected_count"] == 1
    assert "Yes: 1 page in run run-1." in ticket["Description"]


def test_conflict_register_ticket_uses_the_same_coverage_wording():
    audit = _parity_audit(CONFLICT, CLEAN, None, None)
    [register] = [
        row
        for row in build_ticket_register(audit, load_ticket_language())
        if row["Label"] == "Conflicting indexability directives"
    ]
    assert "robots header/HTML parity: readable on 2 of 4 eligible pages." in register["Description"]


def test_segmentation_counts_come_from_the_content_type_population():
    """An extensionless HTML page the URL-kind count misses is tested; a redirect hop is not eligible."""
    rows = [
        {"url": "https://e.test/a", "content_extracted": True, "directive_evidence": CLEAN},
        {"url": "https://e.test/b", "content_extracted": True, "directive_evidence": CLEAN},
        {"url": "https://e.test/unparsed", "content_extracted": False, "directive_evidence": None},
        {"url": "https://e.test/old", "content_extracted": True, "directive_evidence": CONFLICT},
    ]
    rows = [{**row, "needs_extraction": not row["url"].endswith("/old")} for row in rows]
    audit = build_technical_audit(
        crawl_run_id="run-1",
        reports={"indexability": rows, "stored-html": []},
        run_context={"completion_state": "complete", "parsed_html_count": 1},
    )
    check = _segmentation(audit)
    assert (check["eligible_count"], check["tested_count"], check["excluded_count"]) == (3, 2, 1)
    assert (check["denominator"], check["row_count"], check["coverage_state"]) == (2, 0, "partial")


def test_header_html_parity_takes_findings_from_the_eligible_population():
    """/old redirects to /new: the stored HTML of both is the one document."""
    page = {"content_extracted": True, "directive_evidence": CLEAN, "html_stored": True}
    audit = build_technical_audit(
        crawl_run_id="run-1",
        reports={
            "indexability": [
                {**page, "url": "https://e.test/old", "needs_extraction": False},
                {**page, "url": "https://e.test/new", "needs_extraction": True},
            ],
            "stored-html": [
                {"url": f"https://e.test/{path}", "kind": "html-header-canonical-mismatch"} for path in ("old", "new")
            ],
        },
        run_context={"completion_state": "complete", "parsed_html_count": 1, "stored_html_count": 2},
    )
    answer, _tickets = _parity(audit)

    assert [row["url"] for row in answer["rows"]] == ["https://e.test/new"]
    assert answer["coverage"] == _coverage(1, 1, 1)


def test_a_document_without_an_answer_keeps_parity_partial():
    """99 clean pages and one timeout is not a complete, Healthy run."""
    page = {"content_extracted": True, "directive_evidence": CLEAN, "html_stored": True, "testable": True}
    rows = [{**page, "url": f"https://e.test/{index}"} for index in range(99)]
    rows.append(
        {
            "url": "https://e.test/timeout",
            "content_extracted": False,
            "directive_evidence": None,
            "html_stored": False,
            "needs_extraction": True,
            "testable": False,
        }
    )
    # A labelled 503 page was parsed, but it is not the document.
    rows.append({**page, "url": "https://e.test/unavailable", "testable": False})
    audit = build_technical_audit(
        crawl_run_id="run-1",
        reports={
            "indexability": rows,
            "stored-html": [{"url": "https://e.test/unavailable", "kind": "html-header-canonical-mismatch"}],
        },
        run_context={"completion_state": "complete", "parsed_html_count": 100, "stored_html_count": 100},
    )
    answer, _tickets = _parity(audit)

    assert (answer["answer"], answer["status"], answer["affected_count"]) == ("No (partial)", "Needs validation", 0)
    assert answer["coverage"] == _coverage(99, 99, 101)
    assert _segmentation(audit)["coverage_state"] == "partial"


@pytest.mark.parametrize(
    ("html_href", "header", "base", "mismatched"),
    [
        # Resolved against the source /old/a, this would look like a mismatch.
        ("page", "https://e.test/new/page", "", False),
        # Resolved against the source, this real mismatch would be hidden.
        ("page", "https://e.test/old/page", "", True),
        # A relative Link header is relative to the response too.
        ("https://e.test/new/page", "page", "", False),
        ("page", "https://e.test/base/page", '<base href="/base/">', False),
        ("page", "https://e.test/new/page", '<base href="/base/">', True),
    ],
    ids=["false-mismatch", "hidden-mismatch", "relative-header", "base-href", "base-href-mismatch"],
)
def test_canonicals_resolve_against_the_url_that_answered(html_href, header, base, mismatched):
    html = f'<html lang="en"><head>{base}<link rel="canonical" href="{html_href}"></head></html>'
    state = {
        "final_url": "https://e.test/new/b",
        "headers_json": json.dumps({"link": f'<{header}>; rel="canonical"'}),
    }
    rows = _stored_html_rows("https://e.test/old/a", html, state)
    assert ("html-header-canonical-mismatch" in {row["kind"] for row in rows}) is mismatched


def test_eligibility_subqueries_are_not_pulled_up():
    """Each LATERAL subquery ends in OFFSET 0, or PostgreSQL re-parses headers per use."""
    names = re.findall(r"OFFSET 0\s*\)\s*(\w+)", EXTRACTION_ELIGIBILITY_SQL)
    assert names == ["served", "outcome", "response"]
    assert EXTRACTION_ELIGIBILITY_SQL.count("CROSS JOIN LATERAL") == len(names)
