"""EPO Open Patent Services (OPS) client — international patent search.

Docs: https://developers.epo.org/OPS-v3-2
Requires a free consumer key/secret (EPO_OPS_KEY / EPO_OPS_SECRET) exchanged
for a short-lived OAuth2 access token.
"""
import base64
import time

import httpx

from .. import config
from ..query_expansion import expand_query, extract_keywords
from .base import SearchResult

TOKEN_URL = "https://ops.epo.org/3.2/auth/accesstoken"
SEARCH_URL = "https://ops.epo.org/3.2/rest-services/published-data/search/biblio"

# EPO access tokens are valid ~20 minutes; cache in memory (per process) so
# every search doesn't pay for an extra token-exchange round trip. This is
# just an OAuth token, not idea text, so caching it has no privacy impact.
_token_cache = {"token": None, "expires_at": 0.0}


async def _get_access_token(client: httpx.AsyncClient) -> str:
    now = time.monotonic()
    if _token_cache["token"] and now < _token_cache["expires_at"]:
        return _token_cache["token"]

    credentials = base64.b64encode(
        f"{config.EPO_OPS_KEY}:{config.EPO_OPS_SECRET}".encode()
    ).decode()
    resp = await client.post(
        TOKEN_URL,
        headers={
            "Authorization": f"Basic {credentials}",
            "Content-Type": "application/x-www-form-urlencoded",
        },
        data={"grant_type": "client_credentials"},
    )
    resp.raise_for_status()
    data = resp.json()
    token = data["access_token"]
    expires_in = int(data.get("expires_in", 1200))
    _token_cache["token"] = token
    _token_cache["expires_at"] = now + expires_in - 60  # refresh a bit early
    return token


def _text(node) -> str:
    """Extract text from a parsed-JSON EPO node that may be a dict, list, or str."""
    if node is None:
        return ""
    if isinstance(node, str):
        return node
    if isinstance(node, dict):
        return node.get("$", "")
    if isinstance(node, list):
        return " ".join(_text(item) for item in node)
    return ""


def _pick_english(nodes):
    """From a node (or list of per-language nodes), return the English one if
    present, else the first. CN/KR/EP documents often carry several languages."""
    if isinstance(nodes, dict):
        nodes = [nodes]
    if not isinstance(nodes, list) or not nodes:
        return None
    for node in nodes:
        if isinstance(node, dict) and node.get("@lang") == "en":
            return node
    return nodes[0]


async def search(query: str, limit: int = None, country: str = None,
                 label: str = "EPO") -> list[SearchResult]:
    """Search EPO's worldwide (DOCDB) database. `country` (e.g. "CN", "KR")
    restricts results to that office's publications, so they aren't crowded
    out of the top results by EP/US/WO documents."""
    if not config.EPO_OPS_KEY or not config.EPO_OPS_SECRET:
        return []

    limit = limit or config.RESULTS_PER_SOURCE
    # Exact-phrase match (precise) OR'd with an all-words-any-order match on
    # a synonym-expanded query (broader recall) — an idea worded differently
    # from a patent's title/abstract can still be found.
    expanded = expand_query(query)
    cql = f'ti="{query}" or ab="{query}" or ti all "{expanded}" or ab all "{expanded}"'
    queries = [cql]
    if country:
        queries = [f"({cql}) and pn={country}"]
        # Smaller offices (e.g. IN) have far fewer documents in EPO's database
        # and often only an English title, no abstract, so requiring every
        # word of the idea rarely matches. If the strict query finds nothing,
        # relax to the leading keywords (taken from the idea's title first).
        kws = extract_keywords(query)
        for n in (4, 2):
            terms = " ".join(kws[:n])
            relaxed = f'(ti all "{terms}" or ab all "{terms}") and pn={country}'
            if terms and relaxed not in queries:
                queries.append(relaxed)

    try:
        async with httpx.AsyncClient(timeout=20) as client:
            token = await _get_access_token(client)
            data = None
            for q in queries:
                resp = await client.get(
                    SEARCH_URL,
                    params={"q": q, "Range": f"1-{limit}"},
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Accept": "application/json",
                    },
                )
                # EPO OPS returns 404 (not an empty 200) when a search matches
                # zero results — try the next, looser query (if any).
                if resp.status_code == 404:
                    continue
                resp.raise_for_status()
                data = resp.json()
                break
            if data is None:
                return []
    except Exception as exc:  # noqa: BLE001 - soft error, don't crash the whole search
        return [SearchResult(
            source=label, kind="patent", external_id="", title="",
            snippet="", url="", error=f"{label} request failed: {exc}",
        )]

    results = []
    try:
        search_result = (
            data.get("ops:world-patent-data", {})
            .get("ops:biblio-search", {})
            .get("ops:search-result", {})
        )
        documents = search_result.get("exchange-documents", [])
        if isinstance(documents, dict):
            documents = [documents]

        for doc_wrapper in documents:
            doc = doc_wrapper.get("exchange-document", {})
            doc_id = doc.get("@doc-number", "") or ""
            country = doc.get("@country", "") or ""
            kind = doc.get("@kind", "") or ""
            biblio = doc.get("bibliographic-data", {})

            title = _text(_pick_english(biblio.get("invention-title")))

            abstract = ""
            abstract_node = _pick_english(doc.get("abstract"))
            if isinstance(abstract_node, dict):
                abstract = _text(abstract_node.get("p"))

            pub_number = f"{country}{doc_id}{kind}"
            results.append(SearchResult(
                source=label,
                kind="patent",
                external_id=pub_number,
                title=title,
                snippet=abstract,
                # Google Patents indexes EPO publications and opens straight to the
                # full document (description, claims, drawings) in one click, unlike
                # Espacenet's multi-step search/family page.
                url=f"https://patents.google.com/patent/{pub_number}"
                    if pub_number else "",
            ))
    except Exception as exc:  # noqa: BLE001 - EPO's response shape varies; degrade gracefully
        results.append(SearchResult(
            source=label, kind="patent", external_id="", title="",
            snippet="", url="", error=f"{label} response could not be parsed: {exc}",
        ))

    return results
