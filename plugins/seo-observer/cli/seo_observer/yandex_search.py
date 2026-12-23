"""Live transport for Yandex Cloud Search API v2.

`serp.py` is intentionally provider-neutral: `SerpAdapter` builds a canonical
request descriptor and expects a canonical response from the transport
(`{"request_id", "results": [{"position", "url", "title", "snippet"}]}`).
This module is the bridge between the canonical format and the real Yandex API.

Verified against the live API on 2026-07-31:

* authorization is `Api-Key <key>`; the same key with `OAuth` yields HTTP 401
  "IAM token or API key has to be passed in request";
* `region` only works at the top level of the body (inside `query` it is
  ignored): 213/Moscow and 2/Saint Petersburg produce different tops;
* the response arrives as base64 in the `rawData` field, containing
  XML `<yandexsearch>`.
"""

from __future__ import annotations

import base64
import binascii
from typing import Any, Protocol
from xml.etree.ElementTree import Element, ParseError

# The response comes from an external API, so it is parsed via defusedxml:
# the default stdlib parser is vulnerable to entity expansion (billion laughs)
# and external DTD references.
from defusedxml.common import DefusedXmlException
from defusedxml.ElementTree import fromstring as _xml_fromstring

from seo_observer.serp import NEURO_BLOCK_FEATURE_MARKERS

DEFAULT_BASE_URL = "https://searchapi.api.cloud.yandex.net"
YANDEX_SEARCH_ENDPOINT = "/v2/web/search"
DEFAULT_TIMEOUT_SECONDS = 40

# Yandex distinguishes search types by market, not by interface language.
_SEARCH_TYPE_BY_LANGUAGE = {
    "ru": "SEARCH_TYPE_RU",
    "be": "SEARCH_TYPE_BE",
    "kk": "SEARCH_TYPE_KK",
    "uz": "SEARCH_TYPE_UZ",
    "tr": "SEARCH_TYPE_TR",
}
_DEFAULT_SEARCH_TYPE = "SEARCH_TYPE_COM"

# `generate_protocol_slots` substitutes this marker when the slice is not split
# by regions/devices. It must not be sent to the API literally.
_ALL_SENTINEL = "__all__"

_REQUIRED_AUTH_SCHEME = "Api-Key"


class JsonTransport(Protocol):
    """Transport contract adopted by the plugin (`_JsonHttpTransport` in cli.py):
    a relative endpoint; the transport itself holds the base URL."""

    def post_json(
        self, endpoint: str, *, json: dict[str, Any], headers: dict[str, str]
    ) -> dict[str, Any]:
        ...


def build_yandex_request(payload: dict[str, Any], *, folder_id: str | None = None) -> dict[str, Any]:
    """Canonical descriptor -> Yandex Search API v2 request body."""
    language = str(payload.get("language") or "").lower()
    depth = int(payload.get("depth") or 10)
    request: dict[str, Any] = {
        "query": {
            "searchType": _SEARCH_TYPE_BY_LANGUAGE.get(language, _DEFAULT_SEARCH_TYPE),
            "queryText": str(payload.get("query_text") or ""),
        },
        "responseFormat": "FORMAT_XML",
        "groupSpec": {"groupsOnPage": str(depth), "docsInGroup": "1"},
    }
    region = (payload.get("region") or {}).get("id")
    if region and str(region) != _ALL_SENTINEL:
        request["region"] = str(region)
    if folder_id:
        request["folderId"] = folder_id
    return request


def parse_yandex_response(raw: dict[str, Any]) -> dict[str, Any]:
    """Yandex Search API v2 response -> canonical format for `SerpAdapter`."""
    if not isinstance(raw, dict) or "rawData" not in raw:
        raise ValueError(
            "Yandex Search API responded without a rawData field; received keys: "
            f"{sorted(raw) if isinstance(raw, dict) else type(raw).__name__}"
        )
    try:
        xml_bytes = base64.b64decode(str(raw["rawData"]), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError(f"Yandex Search API returned unreadable base64 in rawData: {exc}") from exc
    try:
        root = _xml_fromstring(xml_bytes.decode("utf-8", "replace"))
    except DefusedXmlException as exc:
        raise ValueError(
            f"Yandex Search API returned XML with a forbidden construct (DTD/entities): {exc}"
        ) from exc
    except ParseError as exc:
        raise ValueError(f"Yandex Search API returned invalid XML: {exc}") from exc

    results: list[dict[str, Any]] = []
    for position, (doc, neuro_markers) in enumerate(_response_docs(root), start=1):
        row = {
            "position": position,
            "url": (doc.findtext("url") or "").strip(),
            "domain": (doc.findtext("domain") or "").strip(),
            "title": _flatten(doc.find("title")),
            "snippet": _flatten(doc.find("passages")),
        }
        # Neuro-marked docs are carried with their marker, not relabeled as
        # plain organic: the audit normalizer runs the shared neuro-block
        # detector on these labels (see `serp.neuro_block_state`).
        if neuro_markers:
            row["features"] = neuro_markers
        results.append(row)
    page = {
        "request_id": (root.findtext(".//reqid") or "").strip(),
        "total_found": _found_count(root),
        "results": results,
    }
    # The API's JSON-level neuro-block exposure is unconfirmed.
    # An explicit field is passed through when present and never synthesized
    # when absent, so an unexposed block stays "not measured", not "absent".
    if isinstance(raw.get("neuro_block"), dict):
        page["neuro_block"] = raw["neuro_block"]
    return page


def _response_docs(root: Element) -> list[tuple[Element, list[str]]]:
    """All response docs, each paired with the neuro markers of its group.

    A group counts as neuro-marked when any of its attribute values matches a
    neuro feature marker; docs of unmarked groups carry no feature labels at
    all (absent labels mean "not exposed", matching `serp.py` semantics)."""
    groups = list(root.iterfind(".//group"))
    if groups:
        return [
            (doc, _neuro_markers(group))
            for group in groups
            for doc in group.iterfind(".//doc")
        ]
    return [(doc, []) for doc in root.iterfind(".//doc")]


def _neuro_markers(group: Element) -> list[str]:
    values = {str(value).casefold().strip() for value in group.attrib.values()}
    return sorted(values & set(NEURO_BLOCK_FEATURE_MARKERS))


class YandexSearchTransport:
    """`SerpTransport` transport on top of Yandex Cloud Search API v2."""

    def __init__(
        self,
        transport: JsonTransport,
        *,
        folder_id: str | None = None,
    ) -> None:
        self._transport = transport
        self._folder_id = folder_id

    def post_json(
        self, endpoint: str, *, json: dict[str, Any], headers: dict[str, str]
    ) -> dict[str, Any]:
        self._require_api_key_scheme(headers)
        body = build_yandex_request(json, folder_id=self._folder_id)
        raw = self._transport.post_json(
            endpoint or YANDEX_SEARCH_ENDPOINT, json=body, headers=headers
        )
        return parse_yandex_response(raw)

    @staticmethod
    def _require_api_key_scheme(headers: dict[str, str]) -> None:
        authorization = str(headers.get("Authorization") or "")
        if not authorization.startswith(f"{_REQUIRED_AUTH_SCHEME} "):
            scheme = authorization.split(" ", 1)[0] or "<empty>"
            raise ValueError(
                "Yandex Search API v2 accepts only Api-Key (or an IAM token), "
                f"got scheme {scheme!r}. The OAuth scheme yields HTTP 401."
            )


def _flatten(element: Element | None) -> str:
    """Joins text accounting for the inline `<hlword>` markup inside title/passages."""
    if element is None:
        return ""
    return " ".join("".join(element.itertext()).split())


def _found_count(root: Element) -> int | None:
    for element in root.iterfind(".//found"):
        if element.get("priority") == "phrase":
            try:
                return int((element.text or "").strip())
            except ValueError:
                return None
    return None


class YandexSerpProviderAdapter:
    """Yandex adapter for the shared `SerpProviderAdapter` seam from `competitors.py`.

    The audit loop parses `rows` the same way for every engine, so the response
    shape matches DataForSEO: `rank_absolute`, `result_type`, `url`, `title`,
    `description`, `serp_features`, `quality`.

    Cost is always 0: Yandex Search API is billed via the Yandex Cloud
    subscription, not per request through the plugin's budget guard.
    """

    def __init__(
        self,
        transport: JsonTransport,
        *,
        token: str,
        folder_id: str | None = None,
        language_code: str = "ru",
    ) -> None:
        self._transport = YandexSearchTransport(transport, folder_id=folder_id)
        self._token = token
        self._language_code = language_code

    def fetch_organic_serp(
        self,
        keyword: str,
        location_code: int | str | None = None,
        location_name: str | None = None,
        language_code: str | None = None,
        device: str = "desktop",
        depth: int = 10,
    ) -> dict[str, Any]:
        payload = {
            "query_text": keyword,
            "region": {"id": location_code, "name": location_name or ""},
            "language": language_code or self._language_code,
            "depth": depth,
        }
        try:
            page = self._transport.post_json(
                YANDEX_SEARCH_ENDPOINT,
                json=payload,
                headers={"Authorization": f"{_REQUIRED_AUTH_SCHEME} {self._token}"},
            )
        except Exception as exc:  # noqa: BLE001 - transport/network/parsing — degrade to a status, not a traceback
            return {
                "rows": [],
                "quality": "unsupported",
                "cost_usd": 0.0,
                "request_ids": [],
                "errors": [
                    {
                        "code": "YANDEX_SERP_REQUEST_FAILED",
                        "message": f"{exc.__class__.__name__}: {exc}",
                        "details": {"keyword": keyword, "region": location_code},
                    }
                ],
            }
        request_id = page.get("request_id") or ""
        result = {
            "rows": [
                {
                    "rank_absolute": item["position"],
                    "result_type": "organic",
                    "url": item["url"],
                    "title": item["title"],
                    "description": item["snippet"],
                    # Feature labels from the parsed page are carried through
                    # instead of being overwritten, so neuro-block markers
                    # reach the audit normalizer; ordinary docs without labels
                    # keep the previous `organic` marker.
                    "serp_features": list(item.get("features") or ["organic"]),
                    "quality": "live",
                }
                for item in page.get("results") or []
            ],
            "quality": "live",
            "cost_usd": 0.0,
            "request_ids": [request_id] if request_id else [],
            "errors": [],
            "total_found": page.get("total_found"),
        }
        if isinstance(page.get("neuro_block"), dict):
            result["neuro_block"] = page["neuro_block"]
        return result
