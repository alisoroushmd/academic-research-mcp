"""What an MCP client sees: flagged failures, parameter docs, honest hints."""

import asyncio
from unittest.mock import patch

import pytest
from mcp.server.mcpserver.exceptions import ToolError

import server
from tool_contract import failure_message

READ_ONLY = {
    "find_paper", "search_authors", "get_author", "get_author_works",
    "get_author_funding", "get_paper_network", "recommend_papers",
    "batch_get_papers", "preprints", "get_institution", "open_access",
    "validate_citations", "reviews", "get_review_papers", "export_review",
    "prisma_counts",
}


def test_every_tool_has_a_title_hints_and_described_parameters():
    tools = asyncio.run(server.mcp.list_tools())
    assert len(tools) == 25
    for tool in tools:
        assert tool.annotations.title
        assert "Args:" not in tool.description
        for name, schema in tool.input_schema["properties"].items():
            assert schema.get("description"), f"{tool.name}.{name}"
    assert {t.name for t in tools if t.annotations.read_only_hint} == READ_ONLY
    assert {t.name for t in tools if t.annotations.destructive_hint} == {
        "cache_manage", "delete_review",
    }


def test_client_gets_an_error_when_a_lookup_fails():
    with patch("orchestrator.find_paper", side_effect=RuntimeError("fixture failure")):
        with pytest.raises(ToolError, match="fixture failure"):
            asyncio.run(server.mcp.call_tool("find_paper", {"identifier": "10.1/x"}))


def test_failure_details_survive_and_per_item_results_are_not_failures():
    message = failure_message({"error": "No DOI", "error_type": "invalid_doi"})
    assert message.startswith("No DOI") and "invalid_doi" in message
    assert failure_message([{"error": "bad"}]) == "bad"
    assert failure_message([{"identifier": "x", "valid": False, "error": "miss"}]) is None
    assert failure_message({"citations": [], "failed_lookups": {}}) is None


def test_network_reports_which_half_failed():
    with (
        patch("semantic_scholar_client.get_paper_citations", side_effect=RuntimeError("down")),
        patch("semantic_scholar_client.get_paper_references", return_value=[{"title": "A"}]),
    ):
        result = asyncio.run(server.get_paper_network("DOI:10.1/x", direction="both"))
    assert result["failed_lookups"] == {"citations": "down"}
    assert result["reference_count"] == 1
