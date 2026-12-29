"""
Semantic Scholar Academic Graph API client.

Uses the free public API (https://api.semanticscholar.org/graph/v1/).
No API key required; keyless requests share one public pool.
Optional API key available from https://www.semanticscholar.org/product/api
gives its own quota: 1 request/second, counted across all endpoints. Every
request to S2 is paced to that in http_client (see s2_pacing).

Set the environment variable S2_API_KEY to use an API key.
"""

import logging
from typing import Any, Dict, List, Optional
from urllib.parse import quote
import requests

import http_client
import cache

logger = logging.getLogger(__name__)

S2_API_BASE = "https://api.semanticscholar.org/graph/v1"

# Set once S2 answers 403 to a keyed request. A revoked or expired key makes
# every endpoint return 403, while keyless requests still work at the shared
# public rate limit, so the rest of the process runs without the key.
_key_rejected = False


def _quote_paper_id(paper_id: str) -> str:
    """Encode an S2 paper identifier while preserving its namespace prefix."""
    return quote(paper_id, safe=":")


def _headers() -> Dict[str, str]:
    """Build request headers, including API key if available and not rejected."""
    h = {"Accept": "application/json"}
    key = http_client.get_env("S2_API_KEY")
    if key and not _key_rejected:
        h["x-api-key"] = key
    return h


def _key_was_rejected(resp, headers: Dict[str, str]) -> bool:
    """Record a 403 on a keyed request and report whether to retry keyless."""
    global _key_rejected
    if resp.status_code != 403 or "x-api-key" not in headers:
        return False
    _key_rejected = True
    logger.warning(
        "Semantic Scholar rejected S2_API_KEY (HTTP 403); continuing without "
        "a key at the public rate limit. Replace the key and restart the server."
    )
    return True


def _raise_for_status(resp) -> None:
    """Raise on HTTP errors, naming a rejected key as the cause of a 429."""
    if resp.status_code == 429 and _key_rejected:
        raise requests.HTTPError(
            "HTTP 429 from Semantic Scholar: S2_API_KEY was rejected (HTTP 403), "
            "and the keyless public pool is rate-limited. Replace S2_API_KEY "
            "and restart the server.",
            response=resp,
        )
    http_client.raise_for_status_sanitized(resp)


def _get(url: str, **kwargs):
    headers = _headers()
    resp = http_client.get(url, headers=headers, **kwargs)
    if _key_was_rejected(resp, headers):
        resp = http_client.get(url, headers=_headers(), **kwargs)
    _raise_for_status(resp)
    return resp


def _post(url: str, **kwargs):
    headers = _headers()
    resp = http_client.post(url, headers=headers, **kwargs)
    if _key_was_rejected(resp, headers):
        resp = http_client.post(url, headers=_headers(), **kwargs)
    _raise_for_status(resp)
    return resp


async def _async_get(url: str, **kwargs):
    headers = _headers()
    resp = await http_client.async_get(url, headers=headers, **kwargs)
    if _key_was_rejected(resp, headers):
        resp = await http_client.async_get(url, headers=_headers(), **kwargs)
    _raise_for_status(resp)
    return resp


def search_papers(
    query: str,
    num_results: int = 10,
    year: Optional[str] = None,
    fields_of_study: Optional[List[str]] = None,
    open_access_only: bool = False,
) -> List[Dict[str, Any]]:
    """
    Search for papers on Semantic Scholar.

    Parameters:
        query (str): Search query string.
        num_results (int): Number of results (max 100).
        year (str): Year filter, e.g. "2020-2025" or "2023-" or "-2020".
        fields_of_study (list): Filter by field, e.g. ["Medicine", "Computer Science"].
        open_access_only (bool): Only return open-access papers.

    Returns:
        List of paper dicts with title, authors, year, citation count, abstract,
        DOI, URL, venue, and open access info.
    """
    url = f"{S2_API_BASE}/paper/search"
    params = {
        "query": query,
        "limit": min(num_results, 100),
        "fields": "title,authors,year,citationCount,abstract,externalIds,venue,"
        "openAccessPdf,publicationTypes,journal,influentialCitationCount",
    }
    if year:
        params["year"] = year
    if fields_of_study:
        params["fieldsOfStudy"] = ",".join(fields_of_study)
    if open_access_only:
        params["openAccessPdf"] = ""

    key = cache.make_key(
        "s2_search", query, num_results, year, fields_of_study, open_access_only
    )
    cached = cache.get(key)
    if cached is not None:
        return cached

    resp = _get(url, params=params)
    data = resp.json()

    papers = [_format_paper(item) for item in data.get("data", [])]
    cache.put(key, papers, category="search", ttl=cache.SEARCH_TTL)
    return papers


def get_paper_details(paper_id: str) -> Dict[str, Any]:
    """
    Get detailed information about a specific paper.

    Parameters:
        paper_id (str): Semantic Scholar paper ID, DOI (prefixed with "DOI:"),
                        PMID (prefixed with "PMID:"), ArXiv ID, or URL.

    Returns:
        Dict with full paper details including abstract, references, citations.
    """
    url = f"{S2_API_BASE}/paper/{_quote_paper_id(paper_id)}"
    params = {
        "fields": "title,authors,year,citationCount,abstract,externalIds,venue,"
        "openAccessPdf,publicationTypes,journal,influentialCitationCount,"
        "references,citations,tldr"
    }
    key = cache.make_key("s2_paper", paper_id)
    cached = cache.get(key)
    if cached is not None:
        return cached

    resp = _get(url, params=params)
    data = resp.json()

    paper = _format_paper(data)

    # Add TLDR if available
    tldr = data.get("tldr")
    if tldr:
        paper["tldr"] = tldr.get("text", "")

    # Add references (first 20)
    refs = data.get("references", []) or []
    paper["references"] = [
        {"paperId": r.get("paperId", ""), "title": r.get("title", "")}
        for r in refs[:20]
    ]

    # Add citations (first 20)
    cites = data.get("citations", []) or []
    paper["citations"] = [
        {"paperId": c.get("paperId", ""), "title": c.get("title", "")}
        for c in cites[:20]
    ]

    cache.put(key, paper, category="paper", ttl=cache.PAPER_TTL)
    return paper


def get_paper_citations(paper_id: str, num_results: int = 20) -> List[Dict[str, Any]]:
    """
    Get papers that cite a given paper.

    Parameters:
        paper_id (str): Paper ID, DOI, PMID, etc.
        num_results (int): Number of citing papers to return.

    Returns:
        List of citing paper dicts.
    """
    key = _related_cache_key("citations", paper_id, num_results)
    cached = cache.get(key)
    if cached is not None:
        return cached

    url = f"{S2_API_BASE}/paper/{_quote_paper_id(paper_id)}/citations"
    params = {
        "limit": min(num_results, 100),
        "fields": "title,authors,year,citationCount,venue,externalIds",
    }
    resp = _get(url, params=params)
    data = resp.json()

    papers = [
        _format_paper(item.get("citingPaper", {})) for item in data.get("data", [])
    ]
    cache.put(key, papers, category="citations", ttl=cache.SEARCH_TTL)
    return papers


def get_paper_references(paper_id: str, num_results: int = 20) -> List[Dict[str, Any]]:
    """
    Get papers referenced by a given paper.

    Parameters:
        paper_id (str): Paper ID, DOI, PMID, etc.
        num_results (int): Number of referenced papers to return.

    Returns:
        List of referenced paper dicts.
    """
    key = _related_cache_key("references", paper_id, num_results)
    cached = cache.get(key)
    if cached is not None:
        return cached

    url = f"{S2_API_BASE}/paper/{_quote_paper_id(paper_id)}/references"
    params = {
        "limit": min(num_results, 100),
        "fields": "title,authors,year,citationCount,venue,externalIds",
    }
    resp = _get(url, params=params)
    data = resp.json()

    papers = [
        _format_paper(item.get("citedPaper", {})) for item in data.get("data", [])
    ]
    cache.put(key, papers, category="references", ttl=cache.SEARCH_TTL)
    return papers


def _related_cache_key(relation: str, paper_id: str, num_results: int) -> str:
    """Canonical cache key shared by sync and async citation-edge clients."""
    function_name = (
        "get_paper_citations" if relation == "citations" else "get_paper_references"
    )
    return cache.make_key(function_name, paper_id, num_results)


def get_cached_related_papers(
    relation: str, paper_id: str, num_results: int
) -> Optional[List[Dict[str, Any]]]:
    """Return a cached citation edge without entering provider rate limits."""
    return cache.get(_related_cache_key(relation, paper_id, num_results))


async def _async_get_related_papers(
    paper_id: str,
    num_results: int,
    relation: str,
) -> List[Dict[str, Any]]:
    """Fetch a citation edge with native async I/O and the sync cache keys."""
    key = _related_cache_key(relation, paper_id, num_results)
    cached = get_cached_related_papers(relation, paper_id, num_results)
    if cached is not None:
        return cached

    url = f"{S2_API_BASE}/paper/{_quote_paper_id(paper_id)}/{relation}"
    params = {
        "limit": min(num_results, 100),
        "fields": "title,authors,year,citationCount,venue,externalIds",
    }
    resp = await _async_get(url, params=params)
    data = resp.json()
    edge_key = "citingPaper" if relation == "citations" else "citedPaper"
    papers = [_format_paper(item.get(edge_key, {})) for item in data.get("data", [])]
    cache.put(key, papers, category=relation, ttl=cache.SEARCH_TTL)
    return papers


async def async_get_paper_citations(
    paper_id: str, num_results: int = 20
) -> List[Dict[str, Any]]:
    """Native-async counterpart to :func:`get_paper_citations`."""
    return await _async_get_related_papers(paper_id, num_results, "citations")


async def async_get_paper_references(
    paper_id: str, num_results: int = 20
) -> List[Dict[str, Any]]:
    """Native-async counterpart to :func:`get_paper_references`."""
    return await _async_get_related_papers(paper_id, num_results, "references")


def get_author_details(author_id: str) -> Dict[str, Any]:
    """
    Get detailed author information from Semantic Scholar.

    Parameters:
        author_id (str): Semantic Scholar author ID.

    Returns:
        Dict with name, affiliations, h-index, citation count, paper count,
        and top papers.
    """
    url = f"{S2_API_BASE}/author/{quote(author_id, safe='')}"
    params = {
        "fields": "name,affiliations,homepage,paperCount,citationCount,hIndex",
    }
    resp = _get(url, params=params)
    data = resp.json()

    author = {
        "author_id": data.get("authorId", ""),
        "name": data.get("name", ""),
        "affiliations": data.get("affiliations", []),
        "homepage": data.get("homepage", ""),
        "paper_count": data.get("paperCount", 0),
        "citation_count": data.get("citationCount", 0),
        "h_index": data.get("hIndex", 0),
        "s2_url": f"https://www.semanticscholar.org/author/{data.get('authorId', '')}",
    }

    return author


def search_authors(query: str, num_results: int = 5) -> List[Dict[str, Any]]:
    """
    Search for authors on Semantic Scholar.

    Parameters:
        query (str): Author name to search.
        num_results (int): Number of results.

    Returns:
        List of author dicts with name, affiliations, paper count, citation count.
    """
    url = f"{S2_API_BASE}/author/search"
    params = {
        "query": query,
        "limit": min(num_results, 100),
        "fields": "name,affiliations,paperCount,citationCount,hIndex",
    }
    resp = _get(url, params=params)
    data = resp.json()

    authors = []
    for item in data.get("data", []):
        authors.append(
            {
                "author_id": item.get("authorId", ""),
                "name": item.get("name", ""),
                "affiliations": item.get("affiliations", []),
                "paper_count": item.get("paperCount", 0),
                "citation_count": item.get("citationCount", 0),
                "h_index": item.get("hIndex", 0),
                "s2_url": f"https://www.semanticscholar.org/author/{item.get('authorId', '')}",
            }
        )
    return authors


def get_author_papers(author_id: str, num_results: int = 20) -> List[Dict[str, Any]]:
    """
    Get papers by a specific author.

    Parameters:
        author_id (str): Semantic Scholar author ID.
        num_results (int): Number of papers to return.

    Returns:
        List of paper dicts.
    """
    url = f"{S2_API_BASE}/author/{quote(author_id, safe='')}/papers"
    params = {
        "limit": min(num_results, 100),
        "fields": "title,year,citationCount,venue,externalIds,influentialCitationCount",
    }
    resp = _get(url, params=params)
    data = resp.json()

    return [_format_paper(item) for item in data.get("data", [])]


def get_recommended_papers(
    paper_id: str, num_results: int = 10
) -> List[Dict[str, Any]]:
    """
    Get paper recommendations based on a single paper.

    Parameters:
        paper_id (str): Paper ID to base recommendations on.
        num_results (int): Number of recommendations.

    Returns:
        List of recommended paper dicts.
    """
    url = (
        "https://api.semanticscholar.org/recommendations/v1/papers/forpaper/"
        f"{_quote_paper_id(paper_id)}"
    )
    params = {
        "limit": min(num_results, 100),
        "fields": "title,authors,year,citationCount,venue,externalIds,abstract",
    }
    resp = _get(url, params=params)
    data = resp.json()

    return [_format_paper(item) for item in data.get("recommendedPapers", [])]


# --- Helper ---


def _format_paper(item: Dict) -> Dict[str, Any]:
    """Format a Semantic Scholar paper response into a clean dict."""
    ext_ids = item.get("externalIds", {}) or {}
    authors = item.get("authors", []) or []
    journal = item.get("journal", {}) or {}
    oa_pdf = item.get("openAccessPdf", {}) or {}

    return {
        "paper_id": item.get("paperId", ""),
        "title": item.get("title", ""),
        "authors": [a.get("name", "") for a in authors[:10]],
        "year": item.get("year"),
        "venue": item.get("venue", "") or journal.get("name", ""),
        "citation_count": item.get("citationCount", 0),
        "influential_citation_count": item.get("influentialCitationCount", 0),
        "abstract": item.get("abstract", ""),
        "doi": ext_ids.get("DOI", ""),
        "pmid": ext_ids.get("PubMed", ""),
        "arxiv_id": ext_ids.get("ArXiv", ""),
        "publication_types": item.get("publicationTypes", []),
        "open_access_url": oa_pdf.get("url", ""),
        "s2_url": f"https://www.semanticscholar.org/paper/{item.get('paperId', '')}",
    }


def batch_get_papers(
    paper_ids: List[str],
    fields: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """
    Get details for up to 500 papers in a single request.
    This is dramatically more efficient than individual lookups.

    Parameters:
        paper_ids: List of paper identifiers (S2 IDs, DOIs with "DOI:" prefix,
                   PMIDs with "PMID:" prefix, ArXiv IDs, or URLs). Max 500.
        fields: Comma-separated fields to return. Defaults to standard set.

    Returns:
        List of paper dicts (order matches input; None for IDs not found).
    """
    url = f"{S2_API_BASE}/paper/batch"
    if fields is None:
        fields = (
            "title,authors,year,citationCount,abstract,externalIds,venue,"
            "openAccessPdf,publicationTypes,journal,influentialCitationCount"
        )

    params = {"fields": fields}

    # Chunk into batches of 500
    results = []
    for i in range(0, len(paper_ids), 500):
        chunk = paper_ids[i : i + 500]
        resp = _post(url, params=params, json={"ids": chunk})
        batch = resp.json()

        for item in batch:
            if item is None:
                results.append(None)
            else:
                results.append(_format_paper(item))

    return results
