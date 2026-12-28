"""Tests for medRxiv/bioRxiv keyword search routed through Europe PMC."""

from unittest.mock import MagicMock, patch

import medrxiv_client


def _record(doi, title="T", date="2026-03-07"):
    return {
        "doi": doi,
        "title": title,
        "authorString": "Lee A, Kim B.",
        "abstractText": "<h4>Background</h4>Body",
        "firstPublicationDate": date,
    }


def _search(records, server="medrxiv", num_results=10):
    resp = MagicMock(status_code=200)
    resp.json.return_value = {"resultList": {"result": records}}
    with patch("medrxiv_client.http_client.get", return_value=resp) as get:
        results = medrxiv_client.search_medrxiv.__wrapped__(
            "gastric metaplasia", num_results, server
        )
    return results, get


def test_keyword_search_uses_europepmc_not_pubs_endpoint():
    _, get = _search([])
    url = get.call_args.args[0]
    params = get.call_args.kwargs["params"]
    assert url == "https://www.ebi.ac.uk/europepmc/webservices/rest/search"
    assert "/pubs/" not in url
    assert params["query"] == (
        '(gastric metaplasia) AND SRC:PPR AND PUBLISHER:"medRxiv"'
    )
    assert params["resultType"] == "core"


def test_keyword_search_restricts_to_requested_server():
    _, get = _search([], server="biorxiv")
    assert get.call_args.kwargs["params"]["query"].endswith(
        'PUBLISHER:"bioRxiv"'
    )


def test_keyword_search_formats_records():
    results, _ = _search([_record("10.1101/2026.01.01.2", title="<i>Gastric</i> IM")])
    first = results[0]
    assert first["doi"] == "10.1101/2026.01.01.2"
    assert first["title"] == "Gastric IM"
    assert first["authors"] == "Lee A, Kim B."
    assert first["abstract"] == "BackgroundBody"
    assert first["date"] == "2026-03-07"
    assert first["year"] == 2026
    assert first["server"] == "medrxiv"
    assert first["url"] == "https://www.medrxiv.org/content/10.1101/2026.01.01.2"


def test_keyword_search_respects_num_results():
    records = [_record(f"10.1101/x.{i}") for i in range(5)]
    results, get = _search(records, num_results=2)
    assert len(results) == 2
    assert get.call_args.kwargs["params"]["pageSize"] == 2
