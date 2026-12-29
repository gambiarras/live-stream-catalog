import logging
import os
import re
import socket
import ssl
import unicodedata
from collections import deque
from dataclasses import asdict, dataclass, field, replace
from html.parser import HTMLParser
from urllib.parse import urldefrag, urlencode, urljoin, urlsplit

import requests

from live_stream_catalog.local_config import resource_json, source_settings
from live_stream_catalog.models import Channel
from live_stream_catalog.models.channel import normalize_tags
from live_stream_catalog.services.discovery import (
    configuration_fingerprint,
    current_discovery,
    observe_source,
)
from live_stream_catalog.services.expiry import (
    extract_expiry_from_stream_url,
    parse_iso_datetime,
    utc_now,
)
from live_stream_catalog.services.video_platform_policy import retry_after_seconds
from live_stream_catalog.sources.channel_contract import (
    as_bool,
    as_string_dict,
    declared_feed_id,
    display_name_with_variant,
    infer_protocol,
    is_explicit_adult,
    normalize_variant_label,
    optional_int,
)

logger = logging.getLogger(__name__)


DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/122.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}


BACKEND_URL_PATTERN = re.compile(source_settings("script_discovered").get("api_url_pattern", r"https://[a-zA-Z0-9.-]+\.backend\.example\.test"))
JWT_PATTERN = re.compile(r"eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")
SCRIPT_DISCOVERED_SOURCE_TYPE = "script_discovered"
CONFIG_RESOURCE_NAME = "script_discovered_catalogs.json"

# Row backends expose a table endpoint and an anonymous JWT. Document backends
# expose a public client key and a project identifier in the bundled client
# configuration and answer structured queries. Real hosts stay in private
# runtime settings; without a document API template the backend is disabled.
ROWS_BACKEND = "rows"
DOCUMENTS_BACKEND = "documents"
BACKENDS = {"auto", ROWS_BACKEND, DOCUMENTS_BACKEND}
DEFAULT_CLIENT_KEY_PATTERN = r"""apiKey\s*:\s*["'`]([A-Za-z0-9_-]{20,128})["'`]"""
DEFAULT_PROJECT_ID_PATTERN = r"""projectId\s*:\s*["'`]([a-z0-9][a-z0-9-]{2,62})["'`]"""
# Bundlers load the client configuration from chunks imported by the entry
# script, not from tags in the page. Follow same-site imports, bounded.
CHUNK_REFERENCE_PATTERN = re.compile(r"""["'`]((?:\.{1,2}/|/)?[\w@~.-]+(?:/[\w@~.-]+)*\.m?js)(?:\?[^"'`\s]*)?["'`]""")
MAX_SCRIPTS = 24
DOCUMENT_PAGE_SIZE = 300
DOCUMENT_MAX_PAGES = 20


@dataclass(slots=True, frozen=True)
class _DocumentSettings:
    api_url: str
    key_pattern: re.Pattern
    project_pattern: re.Pattern
    key_param: str


def _document_settings() -> _DocumentSettings | None:
    settings = source_settings("script_discovered")
    api_url = settings.get("document_api_url")
    if not isinstance(api_url, str) or "{project_id}" not in api_url:
        return None
    return _DocumentSettings(
        api_url=api_url.rstrip("/"),
        key_pattern=re.compile(settings.get("client_key_pattern") or DEFAULT_CLIENT_KEY_PATTERN),
        project_pattern=re.compile(settings.get("project_id_pattern") or DEFAULT_PROJECT_ID_PATTERN),
        key_param=str(settings.get("document_key_param") or "key"),
    )


class ScriptParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.scripts: list[str] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag.lower() != "script":
            return

        attrs_dict = dict(attrs)
        src = attrs_dict.get("src")
        if src:
            self.scripts.append(src)


@dataclass(slots=True, frozen=True)
class DiscoveredRestCatalog:
    site_url: str
    script_url: str
    api_base_url: str
    anon_key: str = field(repr=False)
    backend: str = ROWS_BACKEND

    def endpoint(self, table_name: str, select: str, filters: dict[str, str], order: str | None) -> str:
        query = {"select": select}
        query.update(filters)
        if order:
            query["order"] = order

        return f"{self.api_base_url}/rest/v1/{table_name}?{urlencode(query)}"


class DiscoveryError(RuntimeError):
    def __init__(
        self, message: str, *, status: int | None = None, script_failure: str | None = None
    ):
        super().__init__(message)
        self.status = status
        self.script_failure = script_failure


class EmptyInventory(DiscoveryError):
    """A successful query without rows: retained like any transient failure."""


class _ScriptRateLimit(requests.HTTPError):
    """Preserve HTTP status and Retry-After without logging a script URL."""


def _failure_kind(exc: BaseException) -> str:
    """Classify transport failures without inspecting exception text or addresses."""
    if isinstance(exc, requests.HTTPError):
        return "http"
    if isinstance(exc, requests.exceptions.ProxyError):
        return "proxy"
    if isinstance(exc, requests.TooManyRedirects):
        return "redirect"
    current = exc
    for _ in range(8):
        if isinstance(current, (requests.exceptions.SSLError, ssl.SSLError)):
            return "tls"
        if isinstance(current, (requests.Timeout, TimeoutError)):
            return "timeout"
        if isinstance(current, socket.gaierror):
            return "dns"
        if isinstance(current, ConnectionRefusedError):
            return "refused"
        if isinstance(current, ConnectionResetError):
            return "reset"
        # urllib3 wraps the transport in reason; requests may pass it as args[0].
        cause = getattr(current, "reason", None)
        if not isinstance(cause, BaseException):
            cause = current.__cause__ or current.__context__
        if cause is None and current.args and isinstance(current.args[0], BaseException):
            cause = current.args[0]
        if cause is None:
            break
        current = cause
    return "connection" if isinstance(exc, requests.ConnectionError) else "invalid"


def _denied(status: int | None) -> bool:
    return status is not None and 400 <= status < 500 and status not in (408, 429)


class MissingCatalogURL(ValueError):
    pass


@dataclass(slots=True, frozen=True)
class ScriptDiscoveredCatalogConfig:
    id: str
    site_url: str
    provider_id: str = "rest_catalog"
    source_type: str = SCRIPT_DISCOVERED_SOURCE_TYPE
    table_name: str = "channels"
    select: str = "*,categories(name)"
    filters: dict[str, str] | None = None
    order: str | None = "channel_number.asc"
    timeout: int = 30
    # Fields below were added later. While they keep their defaults they are
    # excluded from the private fingerprint, so an upgrade keeps the cooldown
    # and the retained channels of an unchanged configuration.
    backend: str = "auto"
    # Reuse a complete inventory without querying the provider for this long.
    # Document backends bill each returned document as a read.
    cache_ttl_seconds: int = 0
    category_collection: str | None = None

    @classmethod
    def from_dict(cls, data: dict) -> "ScriptDiscoveredCatalogConfig":
        site_url = data.get("site_url")
        site_url_env = data.get("site_url_env")
        if site_url_env:
            site_url = os.environ.get(str(site_url_env), site_url)
        if not site_url:
            raise MissingCatalogURL(f"Missing configured REST catalog URL for id={data.get('id')}")
        backend = str(data.get("backend", "auto"))
        if backend not in BACKENDS:
            raise ValueError(f"Unknown catalog backend for id={data.get('id')}")
        cache_ttl = int(data.get("cache_ttl_seconds", 0))
        if not 0 <= cache_ttl <= 86400:
            raise ValueError(f"Catalog cache TTL out of range for id={data.get('id')}")

        return cls(
            id=data["id"],
            site_url=str(site_url),
            provider_id=data.get("provider_id", data["id"]),
            source_type=data.get("source_type", SCRIPT_DISCOVERED_SOURCE_TYPE),
            table_name=data.get("table_name", "channels"),
            select=data.get("select", "*,categories(name)"),
            filters=data.get("filters", {"is_active": "eq.true"}),
            order=data.get("order", "channel_number.asc"),
            timeout=int(data.get("timeout", 30)),
            backend=backend,
            cache_ttl_seconds=cache_ttl,
            category_collection=data.get("category_collection"),
        )

    def fingerprint_payload(self) -> dict:
        payload = asdict(self)
        for name in _LATER_FIELDS:
            if payload[name] == _LATER_FIELDS[name]:
                del payload[name]
        return payload

    def identity(self) -> str:
        """Which provider the retained channels belong to, independent of query options."""
        return configuration_fingerprint({
            "id": self.id,
            "provider_id": self.provider_id,
            "source_type": self.source_type,
            "site_url": self.site_url,
        })


_LATER_FIELDS = {"backend": "auto", "cache_ttl_seconds": 0, "category_collection": None}


def _fetch_response(
    session: requests.Session, url: str, timeout: int
) -> requests.Response:
    response = session.get(url, headers=DEFAULT_HEADERS, timeout=timeout)
    response.raise_for_status()
    return response


def discover_script_urls(site_url: str, html: str) -> list[str]:
    parser = ScriptParser()
    parser.feed(html)
    # Browsers do not transmit URL fragments. Keep distinct query versions.
    return list(dict.fromkeys(urldefrag(urljoin(site_url, src)).url for src in parser.scripts))


def extract_rest_catalog_config(js_content: str) -> tuple[list[str], list[str]]:
    api_base_urls = sorted(set(BACKEND_URL_PATTERN.findall(js_content)))
    anon_keys = sorted(set(JWT_PATTERN.findall(js_content)))
    return api_base_urls, anon_keys


def extract_document_catalog_config(
    js_content: str, settings: _DocumentSettings
) -> tuple[list[str], list[str]]:
    project_ids = list(dict.fromkeys(settings.project_pattern.findall(js_content)))
    client_keys = list(dict.fromkeys(settings.key_pattern.findall(js_content)))
    return project_ids, client_keys


def _site(url: str) -> str:
    host = (urlsplit(url).hostname or "").casefold()
    return host.removeprefix("www.")


def _chunk_urls(script_url: str, js_content: str, page_url: str | None = None) -> list[str]:
    """Same-site modules referenced by a bundle, in order of appearance."""
    site = _site(script_url)
    found = []
    for reference in CHUNK_REFERENCE_PATTERN.findall(js_content):
        # Bare names (``"x.js"``) in bundles are usually labels, not imports.
        if "/" not in reference:
            continue
        # ``./x.js`` is relative to the importing module; preload lists such
        # as ``assets/x.js`` are relative to the document.
        relative_to_module = reference.startswith(("./", "../", "/"))
        base = script_url if relative_to_module or page_url is None else page_url
        url = urldefrag(urljoin(base, reference)).url
        if urlsplit(url).scheme in {"http", "https"} and _site(url) == site:
            found.append(url)
    return list(dict.fromkeys(found))


def discover_rest_catalog(
    site_url: str,
    session: requests.Session | None = None,
    timeout: int = 30,
    backend: str = "auto",
) -> DiscoveredRestCatalog:
    owns_session = session is None
    session = session or requests.Session()
    documents = _document_settings() if backend in {"auto", DOCUMENTS_BACKEND} else None
    rows = backend in {"auto", ROWS_BACKEND}

    try:
        page = _fetch_response(session, site_url, timeout)
        script_urls = discover_script_urls(page.url, page.text)
        page_redirects = len(page.history)
        if not script_urls:
            raise DiscoveryError(
                f"No script tags with src were found (page_redirects={page_redirects})"
            )

        # Inspect the site's own bundles before third-party tags (ads,
        # analytics): the configuration is first-party and every request costs.
        page_site = _site(page.url)
        own = deque(url for url in script_urls if _site(url) == page_site)
        external = deque(url for url in script_urls if _site(url) != page_site)
        seen = set(script_urls)
        fetched = html_responses = with_backend = with_key = with_documents = followed = 0
        failure_status = None
        script_failure = None
        inspected = 0
        while (own or external) and inspected < MAX_SCRIPTS:
            script_url = (own or external).popleft()
            inspected += 1
            try:
                script = _fetch_response(session, script_url, timeout)
            except requests.RequestException as exc:
                status = exc.response.status_code if exc.response is not None else None
                kind = _failure_kind(exc)
                script_failure = script_failure or kind
                # A missing versioned asset does not withdraw the catalog.
                # Access denials still prohibit retention, as do 404s on the
                # catalog page itself or its inventory endpoint.
                if _denied(status) and status != 404:
                    failure_status = status
                elif status == 429:
                    # Do not keep requesting scripts after a rate limit.
                    if not _denied(failure_status):
                        raise _ScriptRateLimit("Script rate limited", response=exc.response) from exc
                    break
                logger.warning(
                    "Failed to inspect script error_type=%s status=%s failure=script_%s",
                    type(exc).__name__,
                    status,
                    kind,
                )
                continue

            fetched += 1
            media_type = script.headers.get("Content-Type", "").partition(";")[0]
            is_html = media_type.strip().casefold() in {"text/html", "application/xhtml+xml"}
            html_responses += is_html
            text = script.text
            if rows:
                api_base_urls, anon_keys = extract_rest_catalog_config(text)
                with_backend += bool(api_base_urls)
                with_key += bool(anon_keys)
                if api_base_urls and anon_keys:
                    return DiscoveredRestCatalog(
                        site_url=site_url,
                        script_url=script_url,
                        api_base_url=api_base_urls[0],
                        anon_key=anon_keys[0],
                    )
            same_site = _site(script_url) == page_site and _site(script.url) == page_site
            if documents is not None and same_site and not is_html:
                project_ids, client_keys = extract_document_catalog_config(text, documents)
                with_documents += bool(project_ids or client_keys)
                if project_ids and client_keys:
                    return DiscoveredRestCatalog(
                        site_url=site_url,
                        script_url=script_url,
                        api_base_url=documents.api_url.format(project_id=project_ids[0]),
                        anon_key=client_keys[0],
                        backend=DOCUMENTS_BACKEND,
                    )
            if not is_html and same_site:
                for chunk in _chunk_urls(script_url, text, page.url):
                    if chunk not in seen:
                        seen.add(chunk)
                        own.append(chunk)
                        followed += 1

        raise DiscoveryError(
            "Could not find a REST catalog URL and anonymous API key "
            f"(page_redirects={page_redirects}, scripts={len(script_urls)}, "
            f"fetched={fetched}, html={html_responses}, "
            f"with_backend={with_backend}, with_key={with_key}, "
            f"with_documents={with_documents}, followed={followed}, "
            f"unvisited={len(own) + len(external)})",
            status=failure_status,
            script_failure=script_failure or "unmatched",
        )
    finally:
        if owns_session:
            session.close()


def fetch_rest_catalog_rows(
    catalog: DiscoveredRestCatalog,
    table_name: str = "channels",
    select: str = "*,categories(name)",
    filters: dict[str, str] | None = None,
    order: str | None = "channel_number.asc",
    session: requests.Session | None = None,
    timeout: int = 30,
) -> list[dict]:
    owns_session = session is None
    session = session or requests.Session()
    filters = filters or {"is_active": "eq.true"}

    try:
        endpoint = catalog.endpoint(table_name, select, filters, order)
        response = session.get(
            endpoint,
            headers={
                "apikey": catalog.anon_key,
                "Authorization": f"Bearer {catalog.anon_key}",
                "Accept": "application/json",
            },
            timeout=timeout,
        )
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, list):
            raise DiscoveryError("REST catalog response is not a JSON list")
        for row in payload:
            if not isinstance(row, dict):
                raise DiscoveryError("REST catalog contains an invalid row")
            stream = row.get("stream_url") or row.get("url")
            if stream is not None and not isinstance(stream, str):
                raise DiscoveryError("REST catalog contains an invalid transport")
        return payload

    finally:
        if owns_session:
            session.close()


_FILTER_OPERATORS = {"eq": "EQUAL", "neq": "NOT_EQUAL"}


def _document_value(text: str) -> dict:
    if text == "true":
        return {"booleanValue": True}
    if text == "false":
        return {"booleanValue": False}
    if text == "null":
        return {"nullValue": None}
    if re.fullmatch(r"-?\d{1,18}", text):
        return {"integerValue": text}
    return {"stringValue": text}


def document_filter(filters: dict[str, str]) -> dict | None:
    """Translate the configured row filters (``field: op.value``) to a structured query."""
    clauses = []
    for field_path, expression in sorted(filters.items()):
        operator, separator, value = str(expression).partition(".")
        if not separator or operator not in _FILTER_OPERATORS or not field_path:
            raise DiscoveryError("Unsupported document catalog filter")
        clauses.append({"fieldFilter": {
            "field": {"fieldPath": field_path},
            "op": _FILTER_OPERATORS[operator],
            "value": _document_value(value),
        }})
    if not clauses:
        return None
    if len(clauses) == 1:
        return clauses[0]
    return {"compositeFilter": {"op": "AND", "filters": clauses}}


def _decode_document_value(value):
    if not isinstance(value, dict) or len(value) != 1:
        raise DiscoveryError("Document catalog contains an invalid value")
    kind, content = next(iter(value.items()))
    if kind == "nullValue":
        return None
    if kind in {"stringValue", "timestampValue", "referenceValue", "bytesValue"}:
        if not isinstance(content, str):
            raise DiscoveryError("Document catalog contains an invalid string")
        return content
    if kind == "booleanValue":
        if not isinstance(content, bool):
            raise DiscoveryError("Document catalog contains an invalid boolean")
        return content
    if kind == "integerValue":
        return int(content)
    if kind == "doubleValue":
        return float(content)
    if kind == "arrayValue":
        values = content.get("values", []) if isinstance(content, dict) else None
        if not isinstance(values, list):
            raise DiscoveryError("Document catalog contains an invalid value")
        return [_decode_document_value(item) for item in values]
    if kind == "mapValue":
        fields = content.get("fields", {}) if isinstance(content, dict) else None
        if not isinstance(fields, dict):
            raise DiscoveryError("Document catalog contains an invalid value")
        return {key: _decode_document_value(item) for key, item in fields.items()}
    if kind == "geoPointValue" and isinstance(content, dict):
        return dict(content)
    raise DiscoveryError("Document catalog contains an unsupported value")


def decode_document(document: dict) -> tuple[str, dict]:
    if not isinstance(document, dict):
        raise DiscoveryError("Document catalog contains an invalid document")
    name = document.get("name")
    fields = document.get("fields", {})
    if not isinstance(name, str) or not name.rsplit("/", 1)[-1] or not isinstance(fields, dict):
        raise DiscoveryError("Document catalog contains an invalid document")
    try:
        row = {key: _decode_document_value(value) for key, value in fields.items()}
    except (TypeError, ValueError, AttributeError, OverflowError) as exc:
        raise DiscoveryError("Document catalog contains an invalid value") from exc
    return name, row


def _run_document_query(
    catalog: DiscoveredRestCatalog,
    session: requests.Session,
    collection: str,
    where: dict | None,
    timeout: int,
    page_size: int,
    max_pages: int,
    key_param: str,
) -> list[tuple[str, dict]]:
    """Read a whole collection in name order; every returned document is billed."""
    documents: list[tuple[str, dict]] = []
    seen_names: set[str] = set()
    cursor = None
    for _ in range(max_pages):
        query: dict = {
            "from": [{"collectionId": collection}],
            "orderBy": [{"field": {"fieldPath": "__name__"}, "direction": "ASCENDING"}],
            "limit": page_size,
        }
        if where:
            query["where"] = where
        if cursor:
            query["startAt"] = {"values": [{"referenceValue": cursor}], "before": False}
        response = session.post(
            f"{catalog.api_base_url}:runQuery",
            params={key_param: catalog.anon_key},
            json={"structuredQuery": query},
            headers={
                "Accept": "application/json",
                "Referer": urljoin(catalog.site_url, "/"),
                "User-Agent": DEFAULT_HEADERS["User-Agent"],
            },
            timeout=timeout,
        )
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, list):
            raise DiscoveryError("Document catalog response is not a JSON list")
        page = []
        for item in payload:
            if not isinstance(item, dict):
                raise DiscoveryError("Document catalog contains an invalid result")
            if "error" in item:
                # Streamed query errors may follow partial results with HTTP 200.
                error = item["error"] if isinstance(item["error"], dict) else {}
                code = error.get("code")
                raise DiscoveryError(
                    "Document catalog query failed",
                    status=code if type(code) is int and 400 <= code < 600 else None,
                )
            if "document" in item:
                name, row = decode_document(item["document"])
                if name in seen_names:
                    raise DiscoveryError("Duplicate document in catalog query")
                seen_names.add(name)
                page.append((name, row))
            elif not isinstance(item.get("readTime"), str) and item.get("done") is not True:
                raise DiscoveryError("Document catalog contains an invalid result")
        documents.extend(page)
        if len(page) < page_size:
            return documents
        cursor = page[-1][0]
    raise DiscoveryError("Document catalog exceeds its page limit")


def _joined_collection(select: str) -> str | None:
    match = re.search(r"(?:^|,)\s*([A-Za-z_][\w-]*)\(\s*name\s*\)", select)
    return match.group(1) if match else None


def _sort_rows(rows: list[dict], order: str | None) -> list[dict]:
    if not order:
        return rows
    field_name, _, direction = order.partition(".")
    present = [row for row in rows if isinstance(row.get(field_name), (int, float, str))]
    missing = [row for row in rows if not isinstance(row.get(field_name), (int, float, str))]
    try:
        present.sort(key=lambda row: row[field_name], reverse=direction == "desc")
    except TypeError:
        present.sort(key=lambda row: str(row[field_name]), reverse=direction == "desc")
    return present + missing


def fetch_document_catalog_rows(
    catalog: DiscoveredRestCatalog,
    collection: str = "channels",
    select: str = "*,categories(name)",
    filters: dict[str, str] | None = None,
    order: str | None = "channel_number.asc",
    category_collection: str | None = None,
    session: requests.Session | None = None,
    timeout: int = 30,
    page_size: int = DOCUMENT_PAGE_SIZE,
    max_pages: int = DOCUMENT_MAX_PAGES,
) -> list[dict]:
    """Return rows shaped like the row backend: joined category and declared ``id``."""
    settings = _document_settings()
    if settings is None:
        raise DiscoveryError("Document catalog API is not configured")
    owns_session = session is None
    session = session or requests.Session()
    filters = {"is_active": "eq.true"} if filters is None else filters
    try:
        where = document_filter(filters)
        documents = _run_document_query(
            catalog, session, collection, where, timeout, page_size, max_pages, settings.key_param
        )
        rows = []
        for name, row in documents:
            row.setdefault("id", name.rsplit("/", 1)[-1])
            if any(row.get(key) is not None and not isinstance(row[key], str)
                   for key in ("stream_url", "url")):
                raise DiscoveryError("Document catalog contains an invalid transport")
            if isinstance(row.get("category_id"), (dict, list)):
                raise DiscoveryError("Document catalog contains an invalid category")
            rows.append(row)
        joined = category_collection or _joined_collection(select)
        if joined and rows:
            # Category failures fail the inventory: publishing every channel
            # under a generic group would be a silent regression.
            categories = {}
            for name, category in _run_document_query(
                catalog, session, joined, None, timeout, page_size, max_pages, settings.key_param
            ):
                label = category.get("name")
                if isinstance(label, str) and label:
                    categories[name.rsplit("/", 1)[-1]] = label
                    if isinstance(category.get("id"), str):
                        categories[category["id"]] = label
            if not categories and any(row.get("category_id") and not row.get("categories") for row in rows):
                raise DiscoveryError("Document catalog category inventory is empty")
            for row in rows:
                label = categories.get(row.get("category_id"))
                if label and "categories" not in row:
                    row["categories"] = {"name": label}
        return _sort_rows(rows, order)
    finally:
        if owns_session:
            session.close()


def _category_name(row: dict) -> str:
    categories = row.get("categories")
    if isinstance(categories, dict):
        return categories.get("name") or "web"
    if isinstance(categories, list) and categories:
        first = categories[0]
        if isinstance(first, dict):
            return first.get("name") or "web"
        return str(first)
    if isinstance(categories, str) and categories:
        return categories
    return "web"


def _row_status(row: dict, stream_url: str | None) -> str:
    if not stream_url:
        return "offline"

    status = str(row.get("stream_status") or "active").casefold()
    if status in {"inactive", "offline", "down", "error"}:
        return "offline"

    return "resolved"


def _row_id(row: dict) -> str:
    value = (
        row.get("epg_slug")
        or row.get("slug")
        or row.get("channel_number")
        or row.get("id")
        or row.get("name")
    )
    return str(value)


def _row_tvg_id(row: dict) -> str | None:
    value = (
        row.get("tvg_id")
        or row.get("xmltv_id")
        or row.get("epg_id")
        or row.get("epg_slug")
    )
    return str(value) if value else None


def row_to_channel(
    row: dict,
    source_type: str,
    default_resolution: str = "best",
    id_prefix: str | None = None,
    provider_id: str | None = None,
) -> Channel:
    stream_url = row.get("stream_url") or row.get("url")
    base_id = _row_id(row)
    channel_id = f"{id_prefix}.{base_id}" if id_prefix else base_id
    logical_channel_id = str(
        row.get("logical_channel_id")
        or row.get("channel_id")
        or _row_tvg_id(row)
        or base_id
    )
    resolution = str(row.get("resolution") or row.get("quality") or default_resolution)
    codec = row.get("codec")
    variant_label = normalize_variant_label(
        row.get("variant_label"),
        row.get("quality"),
        row.get("name"),
        resolution=resolution,
        codec=str(codec) if codec else None,
    )
    removed = as_bool(row.get("removed"))
    drm = row.get("drm") if isinstance(row.get("drm"), dict) else None
    requires_dynamic_resolution = as_bool(row.get("requires_dynamic_resolution"))
    delivery_mode = str(row.get("delivery_mode") or "direct").casefold()
    safely_publishable = bool(
        stream_url
        and not removed
        and not requires_dynamic_resolution
        and drm is None
        and delivery_mode == "direct"
    )
    publishable_static = safely_publishable and as_bool(
        row.get("publishable_static"),
        default=True,
    )
    name = str(row.get("name") or base_id)

    return Channel(
        id=channel_id,
        name=display_name_with_variant(name, variant_label),
        source_url=str(row.get("source_url") or stream_url or ""),
        logo=str(row.get("logo_url") or row.get("logo") or ""),
        group=_category_name(row),
        source_type=source_type,
        provider_id=provider_id or source_type,
        logical_channel_id=logical_channel_id,
        variant_id=str(row.get("variant_id") or channel_id),
        variant_label=variant_label,
        tvg_id=_row_tvg_id(row),
        feed_id=declared_feed_id(provider_id or source_type, logical_channel_id, row.get("feed_id"), row.get("feed")),
        tags=normalize_tags([*normalize_tags(row.get("tags")), *normalize_tags(row.get("genres"))]),
        resolution=resolution,
        codec=str(codec) if codec else None,
        bitrate=optional_int(row.get("bitrate")),
        protocol=infer_protocol(stream_url, row.get("protocol")),
        request_headers=as_string_dict(row.get("request_headers") or row.get("headers")),
        secret_refs=as_string_dict(row.get("secret_refs")),
        stream_url=stream_url,
        status="removed" if removed else _row_status(row, stream_url),
        ttl_seconds=None,
        requires_dynamic_resolution=requires_dynamic_resolution,
        publishable_static=publishable_static,
        delivery_mode=delivery_mode,
        drm=drm,
        removed=removed,
        removed_at=row.get("removed_at"),
        removal_reason=row.get("removal_reason"),
    )


def load_config_resource() -> list[ScriptDiscoveredCatalogConfig]:
    configs: list[ScriptDiscoveredCatalogConfig] = []
    for item in resource_json(CONFIG_RESOURCE_NAME):
        try:
            configs.append(ScriptDiscoveredCatalogConfig.from_dict(item))
        except MissingCatalogURL as exc:
            logger.info("Configured REST catalog disabled: %s", exc)
    return configs


def _previous_static_channels(config: ScriptDiscoveredCatalogConfig) -> list[Channel]:
    """Keep only public static candidates for this still-configured instance."""
    context = current_discovery()
    if context is None:
        return []
    instance = "script_discovered:" + config.id
    return [
        channel for channel in context.previous_channels
        if channel.source_type == config.source_type
        and channel.provider_id == config.provider_id
        and channel.id.startswith(config.id + ".")
        and channel._source_instance in {None, config.source_type, instance}
        and channel.status == "resolved"
        and not channel.removed
        and channel.publishable_static
        and not channel.requires_dynamic_resolution
        and channel.delivery_mode == "direct"
        and channel.expires_at is None
        and channel.ttl_seconds is None
        and channel.to_dict().get("stream_url")
        and extract_expiry_from_stream_url(channel.stream_url)[0] is None
    ]


def _identity_name(name: str) -> str:
    base = name.split(" (", 1)[0]
    return "".join(
        char for char in unicodedata.normalize("NFKD", base.casefold()) if char.isalnum()
    )


def _identity_words(name: str) -> str:
    base = unicodedata.normalize("NFKD", name.split(" (", 1)[0].casefold())
    words = "".join(char if char.isalnum() else " " for char in base).split()
    return " ".join(sorted(words))


def _transport_key(url: str | None) -> str | None:
    return urldefrag(url).url.partition("?")[0] if url else None


def preserve_identities(found: list[Channel], previous: list[Channel]) -> int:
    """Keep the published identity of channels whose provider keys changed.

    Providers may rewrite slugs during a backend migration while the channel
    and transport stay the same. Downstream rules, guides and proofs are keyed
    by identity, so a fresh row inherits a previous identity when exactly one
    unclaimed previous channel shares its transport, else its name, else the
    same words in another order.
    """
    fresh_ids = {channel.id for channel in found}
    unclaimed = {channel.id: channel for channel in previous if channel.id not in fresh_ids}
    previous_ids = {channel.id for channel in previous}
    pending = [channel for channel in found if channel.id not in previous_ids]
    adopted = 0
    keys = (
        lambda c: _transport_key(c.stream_url),
        lambda c: _identity_name(c.name),
        lambda c: _identity_words(c.name),
    )
    for key in keys:
        index: dict[str, list[Channel]] = {}
        for channel in unclaimed.values():
            value = key(channel)
            if value:
                index.setdefault(value, []).append(channel)
        wanted: dict[str, list[Channel]] = {}
        for channel in pending:
            value = key(channel)
            if value:
                wanted.setdefault(value, []).append(channel)
        remaining = []
        for channel in pending:
            value = key(channel)
            candidates = index.get(value or "", [])
            if len(candidates) != 1 or len(wanted.get(value or "", [])) != 1:
                remaining.append(channel)
                continue
            old = candidates[0]
            if old.id not in unclaimed:
                remaining.append(channel)
                continue
            del unclaimed[old.id]
            channel.id = old.id
            channel.variant_id = old.variant_id or old.id
            channel.logical_channel_id = old.logical_channel_id
            channel.tvg_id = old.tvg_id or channel.tvg_id
            adopted += 1
        pending = remaining
    return adopted


# One ordinary failure still permits the next scheduled refresh. Consecutive
# failures back off per instance, never postponing a probe by more than 4 hours.
_RETRY_SECONDS = (0, 3600, 7200, 14400)


@dataclass(slots=True)
class _RetryState:
    fingerprint: str
    failures: int = 0
    failed_at: str | None = None
    delay: int = 0
    last_failure: str | None = None

    def restore(self, previous: dict) -> bool:
        """Return True only while an existing, bounded cooldown is active."""
        failed = parse_iso_datetime(previous.get("failed_at"))
        failures, delay = previous.get("failures"), previous.get("delay")
        if (
            failed is None
            or failed.tzinfo is None
            or type(failures) is not int
            or not 1 <= failures <= len(_RETRY_SECONDS)
            or type(delay) is not int
            or not 0 <= delay <= _RETRY_SECONDS[-1]
        ):
            return False
        elapsed = (utc_now() - failed).total_seconds()
        if not 0 <= elapsed <= 86400:
            return False
        self.failures = failures
        self.failed_at = failed.isoformat()
        self.delay = delay
        failure = previous.get("last_failure")
        if isinstance(failure, str) and re.fullmatch(
            r"(page|script|inventory)_(http|proxy|redirect|tls|timeout|dns|refused|reset|connection|invalid|unmatched|empty)",
            failure,
        ):
            self.last_failure = failure
        return elapsed < delay

    def block(self, exc: Exception, status: int | None) -> None:
        now = utc_now()
        self.failures = min(len(_RETRY_SECONDS), self.failures + 1)
        self.failed_at = now.isoformat()
        self.delay = min(
            _RETRY_SECONDS[-1],
            max(
                _RETRY_SECONDS[self.failures - 1],
                3600 if status == 429 else 0,
                retry_after_seconds(exc, now),
            ),
        )


def load_rest_catalog_channels(
    configs: list[ScriptDiscoveredCatalogConfig],
    default_resolution: str = "best",
    session: requests.Session | None = None,
    continue_on_error: bool = True,
) -> list[Channel]:
    owns_session = session is None
    session = session or requests.Session()
    channels: list[Channel] = []

    try:
        context = current_discovery()
        for config in configs:
            instance = "script_discovered:" + config.id
            fingerprint = configuration_fingerprint({
                **config.fingerprint_payload(), "default_resolution": default_resolution,
            })
            # The same configuration before any later option was set: lets an
            # upgrade that also enables new options keep retained channels.
            base_fingerprint = configuration_fingerprint({
                **replace(config, **_LATER_FIELDS).fingerprint_payload(),
                "default_resolution": default_resolution,
            })
            identity = config.identity()
            retry = _RetryState(fingerprint)
            can_retain = continue_on_error and context is not None
            same_provider = True
            if context:
                previous = context.previous_schedule.get(instance)
                if previous is not None:
                    same_config = (
                        isinstance(previous, dict)
                        and previous.get("fingerprint") == fingerprint
                    )
                    # Query options may change (filters, cache, backend) without
                    # withdrawing the channels already published for the same
                    # provider page. A different page never inherits them.
                    same_provider = isinstance(previous, dict) and (
                        same_config
                        or previous.get("identity") == identity
                        or previous.get("fingerprint") == base_fingerprint
                    )
                    can_retain = can_retain and same_provider
                    if can_retain and same_config and retry.restore(previous):
                        retained = _previous_static_channels(config)
                        context.schedule[instance] = {**asdict(retry), "identity": identity}
                        observe_source(
                            instance, config.source_type, retained,
                            origin="deferred", complete=False, reason="discovery_cooldown",
                        )
                        channels.extend(retained)
                        continue
                context.schedule[instance] = {"fingerprint": fingerprint, "identity": identity}
                if config.cache_ttl_seconds:
                    # The private API template can change independently of the
                    # resource. Invalidate cached results, not legacy identities.
                    settings = _document_settings() if config.backend != ROWS_BACKEND else None
                    cache_fingerprint = configuration_fingerprint({
                        "source": fingerprint, "document_api": settings.api_url if settings else None,
                    })
                    cached = context.cache.read(
                        instance, cache_fingerprint, max_age_seconds=config.cache_ttl_seconds
                    )
                    if cached is not None and cached.channels:
                        observe_source(
                            instance, config.source_type, cached.channels,
                            origin="cache", reason="within_ttl", observed_at=cached.observed_at,
                        )
                        channels.extend(cached.channels)
                        continue
            stage = "page"
            try:
                catalog = discover_rest_catalog(
                    config.site_url,
                    session=session,
                    timeout=config.timeout,
                    backend=config.backend,
                )
                stage = "inventory"
                if catalog.backend == DOCUMENTS_BACKEND:
                    rows = fetch_document_catalog_rows(
                        catalog,
                        collection=config.table_name,
                        select=config.select,
                        filters=config.filters,
                        order=config.order,
                        category_collection=config.category_collection,
                        session=session,
                        timeout=config.timeout,
                    )
                else:
                    rows = fetch_rest_catalog_rows(
                        catalog,
                        table_name=config.table_name,
                        select=config.select,
                        filters=config.filters,
                        order=config.order,
                        session=session,
                        timeout=config.timeout,
                    )
                if not rows:
                    # Providers replace a failed query with an embedded demo
                    # list; an empty answer is not evidence of withdrawal.
                    raise EmptyInventory("Catalog inventory is empty")
            except (
                DiscoveryError,
                requests.ConnectionError,
                requests.Timeout,
                requests.HTTPError,
                requests.TooManyRedirects,
                requests.exceptions.JSONDecodeError,
                requests.exceptions.ChunkedEncodingError,
                requests.exceptions.ContentDecodingError,
            ) as exc:
                status = (
                    exc.response.status_code
                    if isinstance(exc, requests.HTTPError) and exc.response is not None
                    else None
                )
                if isinstance(exc, _ScriptRateLimit):
                    stage = "script"
                failure = f"{stage}_{_failure_kind(exc)}"
                if isinstance(exc, DiscoveryError):
                    status = exc.status
                    if exc.script_failure is not None:
                        failure = f"script_{exc.script_failure}"
                    elif isinstance(exc, EmptyInventory):
                        failure = "inventory_empty"
                if context and continue_on_error and not _denied(status):
                    retry.last_failure = failure
                    retry.block(exc, status)
                    context.schedule[instance] = {**asdict(retry), "identity": identity}
                retained = (
                    _previous_static_channels(config) if can_retain and not _denied(status) else []
                )
                observe_source(
                    instance, config.source_type, retained,
                    origin="retained" if retained else "fresh", complete=False,
                    reason="discovery_error",
                )
                logger.error(
                    "Failed to load script-discovered catalog id=%s error=%s status=%s retained=%s failure=%s",
                    config.id,
                    exc if isinstance(exc, DiscoveryError) else type(exc).__name__,
                    status,
                    len(retained),
                    failure,
                )
                if not continue_on_error:
                    raise
                channels.extend(retained)
                continue

            found = list(
                row_to_channel(
                    row,
                    source_type=config.source_type,
                    default_resolution=default_resolution,
                    id_prefix=config.id,
                    provider_id=config.provider_id,
                )
                for row in rows
                if not is_explicit_adult(row)
            )
            if context and same_provider:
                previous_instance = [
                    channel for channel in context.previous_channels
                    if channel.provider_id == config.provider_id
                    and channel.source_type == config.source_type
                    and channel._source_instance in {None, config.source_type, instance}
                    and channel.id.startswith(config.id + ".")
                ]
                adopted = preserve_identities(found, previous_instance)
                if adopted:
                    logger.info(
                        "Kept previous identities for script-discovered catalog id=%s channels=%s",
                        config.id, adopted,
                    )
            observed_at = utc_now().isoformat()
            if context and config.cache_ttl_seconds and found:
                context.cache.write(instance, cache_fingerprint, found, observed_at)
            observe_source(instance, config.source_type, found,
                           reason="discovered" if found else "empty",
                           observed_at=observed_at)
            channels.extend(found)

    finally:
        if owns_session:
            session.close()

    return channels


def load_configured_rest_catalogs(
    default_resolution: str = "best",
    continue_on_error: bool = True,
) -> list[Channel]:
    return load_rest_catalog_channels(
        load_config_resource(),
        default_resolution=default_resolution,
        continue_on_error=continue_on_error,
    )
