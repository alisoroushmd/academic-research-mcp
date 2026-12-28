"""
Server-level tests: search_papers pagination surface and tool annotations.
"""

import asyncio
import sys
import os
from unittest.mock import MagicMock, patch


sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# server.py transitively imports scholarly (Google Scholar); stub it when the
# test environment doesn't have it — nothing here exercises Google Scholar.
try:
    import scholarly  # noqa: F401
except ImportError:
    sys.modules["scholarly"] = MagicMock()

import server


_EMPTY_PAGE = {
    "total_count": 0,
    "query_translation": "",
    "papers": [],
    "offset": 0,
    "returned": 0,
    "has_more": False,
}


def test_search_papers_pubmed_returns_pagination_dict(tmp_db_dir):
    """PubMed results carry pagination metadata instead of a bare list."""
    fake_page = {
        "total_count": 500,
        "query_translation": "cancer[MeSH]",
        "papers": [{"title": "T", "doi": "10.1000/x", "authors": [], "year": 2024}],
        "offset": 200,
        "returned": 1,
        "has_more": True,
    }
    with patch("pubmed_client.search_pubmed", return_value=fake_page) as mock_search:
        result = asyncio.run(
            server.search_papers(
                query="cancer", source="pubmed", num_results=50, offset=200
            )
        )

    mock_search.assert_called_once_with("cancer", 50, 200)
    assert result["total_count"] == 500
    assert result["offset"] == 200
    assert result["returned"] == 1
    assert result["has_more"] is True
    assert isinstance(result["papers"], list)
    assert len(result["papers"]) == 1


def test_search_papers_pubmed_num_results_clamped_to_200(tmp_db_dir):
    """The old pubmed exemption (max 10000) is gone — every source caps at 200."""
    with patch("pubmed_client.search_pubmed", return_value=_EMPTY_PAGE) as mock_search:
        asyncio.run(
            server.search_papers(query="cancer", source="pubmed", num_results=10000)
        )

    assert mock_search.call_args[0][1] == 200


def test_search_papers_negative_offset_clamped_to_zero(tmp_db_dir):
    with patch("pubmed_client.search_pubmed", return_value=_EMPTY_PAGE) as mock_search:
        asyncio.run(server.search_papers(query="cancer", source="pubmed", offset=-5))

    assert mock_search.call_args[0][2] == 0


def test_delete_review_declares_destructive_hint():
    """delete_review is irreversible and must advertise destructiveHint."""
    tools = asyncio.run(server.mcp.list_tools())
    tool = next(t for t in tools if t.name == "delete_review")
    assert tool.annotations is not None
    assert tool.annotations.destructive_hint is True


def test_snowball_search_reports_actual_insert_count_after_race():
    candidates = [
        {"doi": "10.1000/one", "title": "One"},
        {"doi": "10.1000/two", "title": "Two"},
    ]
    harvest = {
        "seed_count": 1,
        "total_harvested": 2,
        "duplicates_within_snowball": 0,
        "candidates": candidates,
    }

    with (
        patch("orchestrator.async_harvest_citations", return_value=harvest),
        patch("review_manager.is_duplicate", return_value=False),
        patch("review_manager.log_search", return_value="search-id") as log_search,
        patch("review_manager.add_papers", return_value=1) as add_papers,
        patch("review_manager.update_search_new_count") as update_count,
    ):
        result = asyncio.run(
            server.snowball_search("review-id", ["seed-id"], direction="forward")
        )

    assert result["new_candidates_added"] == 1
    assert result["duplicates_against_review"] == 1
    assert log_search.call_args.kwargs["new_count"] == 0
    add_papers.assert_called_once_with("review-id", "search-id", candidates, "snowball")
    update_count.assert_called_once_with("search-id", 1)


def test_discovery_and_explicit_review_search_are_isolated(tmp_db_dir, monkeypatch):
    import review_manager
    from review_manager import create_review, get_review, set_active_review

    monkeypatch.setattr(review_manager, "_tables_initialized", False)
    active_id = create_review("Other review")["id"]
    target_id = create_review("Target review")["id"]
    set_active_review(active_id)
    paper = {"title": "Test fixture title", "pmid": "12345678", "abstract": "Fixture"}
    page = {**_EMPTY_PAGE, "papers": [paper], "returned": 1, "offset": 25}

    with (
        patch(
            "orchestrator.smart_search",
            side_effect=lambda *_: {"results": [paper], "total_raw": 1},
        ),
        patch("pubmed_client.search_pubmed", return_value=page),
    ):
        asyncio.run(server.smart_search("ordinary discovery"))
        asyncio.run(server.search_papers("ordinary discovery", source="pubmed"))
        assert get_review(active_id)["searches"] == []
        assert get_review(target_id)["searches"] == []

        asyncio.run(server.smart_search("supplementary", review_id=target_id))
        asyncio.run(
            server.search_papers("explicit", source="pubmed", offset=25, review_id=target_id)
        )

    assert get_review(active_id)["searches"] == []
    target = get_review(target_id)
    assert target["paper_counts"]["total"] == 1
    assert [row["result_count_new"] for row in target["searches"]] == [1, 0]
    assert target["searches"][1]["filters"]["offset"] == 25


def test_explicit_search_rolls_back_if_candidate_insertion_fails(tmp_db_dir, monkeypatch):
    import review_manager
    from review_manager import create_review, get_review

    monkeypatch.setattr(review_manager, "_tables_initialized", False)
    review_id = create_review("Synthetic review")["id"]
    page = {**_EMPTY_PAGE, "papers": [{"title": "Fixture paper"}]}

    with (
        patch("pubmed_client.search_pubmed", return_value=page),
        patch("review_manager._insert_papers", side_effect=ValueError("fixture failure")),
    ):
        result = asyncio.run(
            server.search_papers("failing", source="pubmed", review_id=review_id)
        )

    assert "fixture failure" in result[0]["error"]
    assert get_review(review_id)["searches"] == []


def test_citation_validation_distinguishes_match_miss_and_timeout(tmp_db_dir):
    from unittest.mock import Mock

    import requests

    not_found = requests.HTTPError(response=Mock(status_code=404))

    def openalex_lookup(key):
        if key == "doi:10.1000/resolved":
            raise requests.Timeout()
        if key == "doi:10.1000/unresolved":
            raise requests.Timeout()
        raise not_found

    def crossref_lookup(key):
        if key == "10.1000/resolved":
            return {"doi": key, "title": "Synthetic resolved title"}
        raise not_found

    with (
        patch("openalex_client.get_work", side_effect=openalex_lookup),
        patch("crossref_client.get_work_by_doi", side_effect=crossref_lookup),
        patch("semantic_scholar_client.get_paper_details", side_effect=not_found),
    ):
        results = asyncio.run(
            server.validate_citations(
                ["10.1000/resolved", "10.1000/missing", "10.1000/unresolved"]
            )
        )

    assert [row["status"] for row in results] == ["resolved", "not_found", "unresolved"]
    assert results[0]["source"] == "crossref"
    assert all("does not exist" not in row.get("error", "") for row in results)
