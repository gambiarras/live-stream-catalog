import logging
import os
import re
import socket
import ssl
from dataclasses import asdict, dataclass
from html.parser import HTMLParser
from urllib.parse import urldefrag, urlencode, urljoin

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
    anon_key: str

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

    @classmethod
    def from_dict(cls, data: dict) -> "ScriptDiscoveredCatalogConfig":
        site_url = data.get("site_url")
        site_url_env = data.get("site_url_env")
        if site_url_env:
            site_url = os.environ.get(str(site_url_env), site_url)
        if not site_url:
            raise MissingCatalogURL(f"Missing configured REST catalog URL for id={data.get('id')}")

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
        )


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


def discover_rest_catalog(
    site_url: str,
    session: requests.Session | None = None,
    timeout: int = 30,
) -> DiscoveredRestCatalog:
    owns_session = session is None
    session = session or requests.Session()

    try:
        page = _fetch_response(session, site_url, timeout)
        script_urls = discover_script_urls(page.url, page.text)
        page_redirects = len(page.history)
        if not script_urls:
            raise DiscoveryError(
                f"No script tags with src were found (page_redirects={page_redirects})"
            )

        fetched = html_responses = with_backend = with_key = 0
        failure_status = None
        script_failure = None
        for script_url in script_urls:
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
            html_responses += media_type.strip().casefold() in {
                "text/html",
                "application/xhtml+xml",
            }
            api_base_urls, anon_keys = extract_rest_catalog_config(script.text)
            with_backend += bool(api_base_urls)
            with_key += bool(anon_keys)
            if api_base_urls and anon_keys:
                return DiscoveredRestCatalog(
                    site_url=site_url,
                    script_url=script_url,
                    api_base_url=api_base_urls[0],
                    anon_key=anon_keys[0],
                )

        raise DiscoveryError(
            "Could not find a REST catalog URL and anonymous API key "
            f"(page_redirects={page_redirects}, scripts={len(script_urls)}, "
            f"fetched={fetched}, html={html_responses}, "
            f"with_backend={with_backend}, with_key={with_key})",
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
            r"(page|script|inventory)_(http|proxy|redirect|tls|timeout|dns|refused|reset|connection|invalid|unmatched)",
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
            retry = _RetryState(configuration_fingerprint({
                **asdict(config), "default_resolution": default_resolution,
            }))
            can_retain = continue_on_error and context is not None
            if context:
                previous = context.previous_schedule.get(instance)
                # Legacy snapshots still use the strict static eligibility checks.
                if previous is not None:
                    can_retain = (
                        can_retain and isinstance(previous, dict)
                        and previous.get("fingerprint") == retry.fingerprint
                    )
                    if can_retain and retry.restore(previous):
                        retained = _previous_static_channels(config)
                        context.schedule[instance] = asdict(retry)
                        observe_source(
                            instance, config.source_type, retained,
                            origin="deferred", complete=False, reason="discovery_cooldown",
                        )
                        channels.extend(retained)
                        continue
                context.schedule[instance] = {"fingerprint": retry.fingerprint}
            stage = "page"
            try:
                catalog = discover_rest_catalog(
                    config.site_url,
                    session=session,
                    timeout=config.timeout,
                )
                stage = "inventory"
                rows = fetch_rest_catalog_rows(
                    catalog,
                    table_name=config.table_name,
                    select=config.select,
                    filters=config.filters,
                    order=config.order,
                    session=session,
                    timeout=config.timeout,
                )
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
                if context and continue_on_error and not _denied(status):
                    retry.last_failure = failure
                    retry.block(exc, status)
                    context.schedule[instance] = asdict(retry)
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
            observe_source(instance, config.source_type, found,
                           reason="discovered" if found else "empty")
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
