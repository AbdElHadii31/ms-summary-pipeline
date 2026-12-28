"""Tests for the strictly READ-ONLY MSQUIZ FastMCP server."""

from __future__ import annotations

import asyncio
import inspect
import re
import sqlite3
from pathlib import Path

import pytest
from fastmcp import Client

import mcp_server.msquiz_mcp as msquiz_mcp
from mcp_server.msquiz_mcp import (
    DEFAULT_DB_PATH,
    create_mcp_server,
    open_readonly_connection,
    query_course_mcqs,
    query_course_source_text,
    query_list_courses,
    query_qcm_traps,
)

REAL_DB_AVAILABLE = DEFAULT_DB_PATH.is_file()


def test_readonly_connection_blocks_all_writes(tmp_path: Path) -> None:
    db_file = tmp_path / "sample.sqlite3"
    writer = sqlite3.connect(db_file)
    writer.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT)")
    writer.execute("INSERT INTO items (name) VALUES ('baseline')")
    writer.commit()
    writer.close()

    with open_readonly_connection(db_file) as conn:
        assert conn.execute("SELECT name FROM items").fetchone()["name"] == "baseline"

        with pytest.raises(sqlite3.OperationalError):
            conn.execute("INSERT INTO items (name) VALUES ('mutated')")

        with pytest.raises(sqlite3.OperationalError):
            conn.execute("UPDATE items SET name = 'hacked' WHERE id = 1")

        with pytest.raises(sqlite3.OperationalError):
            conn.execute("CREATE TABLE should_fail (x INT)")


def test_msquiz_mcp_contains_zero_write_sql_statements() -> None:
    source = inspect.getsource(msquiz_mcp)
    write_sql_pattern = re.compile(
        r"\b(INSERT\s+INTO|UPDATE\s+Bot_|DELETE\s+FROM|DROP\s+TABLE|ALTER\s+TABLE|CREATE\s+TABLE)\b",
        re.IGNORECASE,
    )
    assert write_sql_pattern.search(source) is None


def test_http_bearer_token_attaches_auth_verifier() -> None:
    server_no_auth = create_mcp_server(db_path=DEFAULT_DB_PATH, bearer_token=None)
    assert server_no_auth.auth is None

    server_with_auth = create_mcp_server(db_path=DEFAULT_DB_PATH, bearer_token="secret-test-token")
    assert server_with_auth.auth is not None


@pytest.mark.skipif(not REAL_DB_AVAILABLE, reason="Local ../MSQUIZ/MSQUIZ/db.sqlite3 not present")
def test_real_db_connection_is_strictly_readonly() -> None:
    with open_readonly_connection(DEFAULT_DB_PATH) as conn:
        query_only = conn.execute("PRAGMA query_only;").fetchone()[0]
        assert query_only == 1

        with pytest.raises(sqlite3.OperationalError):
            conn.execute("CREATE TABLE _must_not_exist (id INT)")


@pytest.mark.skipif(not REAL_DB_AVAILABLE, reason="Local ../MSQUIZ/MSQUIZ/db.sqlite3 not present")
def test_real_db_list_courses_and_filters() -> None:
    all_courses = query_list_courses(db_path=DEFAULT_DB_PATH)
    assert all_courses["total"] > 100
    assert len(all_courses["courses"]) == all_courses["total"]

    filtered = query_list_courses(
        db_path=DEFAULT_DB_PATH,
        year_slug="3eme-annee",
        module_query="Gastro",
    )
    assert filtered["total"] > 0
    assert all(c["year_slug"] == "3eme-annee" for c in filtered["courses"])
    assert all("gastro" in c["module_name"].lower() for c in filtered["courses"])
    assert any(c["course_id"] == 692 for c in filtered["courses"])


@pytest.mark.skipif(not REAL_DB_AVAILABLE, reason="Local ../MSQUIZ/MSQUIZ/db.sqlite3 not present")
def test_real_db_get_course_mcqs() -> None:
    result = query_course_mcqs(course_id=692, limit=10, db_path=DEFAULT_DB_PATH)
    assert result["course_id"] == 692
    assert result["total_questions"] >= 10
    assert result["returned_count"] == 10

    first = result["questions"][0]
    assert first["question_id"] > 0
    assert first["stem"]
    assert len(first["options"]) >= 2
    assert "official_key" in first
    assert "ai_key" in first
    assert "justification" in first


@pytest.mark.skipif(not REAL_DB_AVAILABLE, reason="Local ../MSQUIZ/MSQUIZ/db.sqlite3 not present")
def test_real_db_get_qcm_traps() -> None:
    traps = query_qcm_traps(course_id=692, db_path=DEFAULT_DB_PATH)
    assert traps["course_id"] == 692
    assert traps["total_questions"] > 0
    assert len(traps["high_frequency_concepts"]) > 0
    assert len(traps["flagged_or_tricky_questions"]) > 0
    assert len(traps["justifications"]) > 0

    # Verify elision stripping worked cleanly (no noisy "d'une" / "n'est" tokens)
    concepts = {c["concept"] for c in traps["high_frequency_concepts"]}
    assert "n'est" not in concepts
    assert "d'une" not in concepts


@pytest.mark.skipif(not REAL_DB_AVAILABLE, reason="Local ../MSQUIZ/MSQUIZ/db.sqlite3 not present")
def test_real_db_get_course_source_text() -> None:
    source = query_course_source_text(course_id=692, db_path=DEFAULT_DB_PATH)
    assert source["course_id"] == 692
    assert source["has_extracted_text"] is True
    assert source["document_count"] >= 1
    assert len(source["combined_text"]) > 1000
    assert "[PDF SOURCE:" in source["combined_text"]


@pytest.mark.skipif(not REAL_DB_AVAILABLE, reason="Local ../MSQUIZ/MSQUIZ/db.sqlite3 not present")
def test_fastmcp_client_lists_and_invokes_all_four_tools() -> None:
    async def _run() -> None:
        server = create_mcp_server(db_path=DEFAULT_DB_PATH)
        async with Client(server) as client:
            tools = await client.list_tools()
            tool_names = {t.name for t in tools}
            assert tool_names == {
                "list_courses",
                "get_course_mcqs",
                "get_qcm_traps",
                "get_course_source_text",
            }

            res = await client.call_tool(
                "list_courses",
                {"year_slug": "3eme-annee", "module_query": "Gastro"},
            )
            assert res.data["total"] > 0

            src = await client.call_tool("get_course_source_text", {"course_id": 692})
            assert src.data["has_extracted_text"] is True

    asyncio.run(_run())
