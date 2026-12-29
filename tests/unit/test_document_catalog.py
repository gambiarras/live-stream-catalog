from tests import fixture_config  # noqa: F401

import tempfile
import unittest
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from live_stream_catalog.config import AppConfig
from live_stream_catalog.io.catalog_state_store import load_private_state, private_state_path
from live_stream_catalog.services.catalog_pipeline import finish_catalog_run, prepare_catalog_run
from live_stream_catalog.services.discovery import configuration_fingerprint, discovery_scope
from live_stream_catalog.sources import script_discovered_catalog as adapter
from tests.unit.test_script_discovered_catalog import FakeResponse

SITE = "https://www.catalog.example.test/"
API = "https://documents.example.test/v1/projects/demo-catalog/databases/(default)/documents"
CLIENT_KEY = "fictional-client-key-0000000000000000"
ENTRY = SITE + "assets/index-entry.js"
CHUNK = SITE + "assets/App-chunk.js"
THIRD_PARTY = "https://ads.example.test/tag.js"


def document(collection, doc_id, /, **fields):
    def value(item):
        if item is None:
            return {"nullValue": None}
        if isinstance(item, bool):
            return {"booleanValue": item}
        if isinstance(item, int):
            return {"integerValue": str(item)}
        if isinstance(item, list):
            return {"arrayValue": {"values": [value(x) for x in item]}}
        return {"stringValue": item}

    return {"document": {
        "name": f"projects/demo-catalog/databases/(default)/documents/{collection}/{doc_id}",
        "fields": {key: value(item) for key, item in fields.items()},
    }}


CHANNELS = [
    document("channels", "c3", name="Third", slug="third", channel_number=30, is_active=True,
             stream_url="https://media.example.test/third.m3u8", category_id="cat-news",
             backup_stream_urls=[]),
    document("channels", "c1", name="First", slug="first", epg_slug="first", channel_number=10,
             is_active=True, stream_url="https://media.example.test/first.m3u8",
             category_id="cat-kids", stream_status="active"),
    document("channels", "c2", name="Second Channel", slug=None, channel_number=20, is_active=True,
             stream_url="https://media.example.test/second.m3u8", category_id="missing"),
]
CATEGORIES = [
    document("categories", "cat-news", id="cat-news", name="News"),
    document("categories", "other-doc", id="cat-kids", name="Kids"),
]


class DocumentSite:
    """Bundled single-page site whose configuration lives in an imported chunk."""

    def __init__(self, *, channels=None, query_status=200, query_payload=None):
        self.channels = CHANNELS if channels is None else channels
        self.query_status = query_status
        self.query_payload = query_payload
        self.gets = []
        self.posts = []

    def get(self, url, headers=None, timeout=None):
        self.gets.append(url)
        if url == SITE:
            return FakeResponse(
                url,
                f'<script src="{THIRD_PARTY}"></script>'
                '<script type="module" src="/assets/index-entry.js"></script>',
            )
        if url == THIRD_PARTY:
            return FakeResponse(url, "var tag=1;")
        if url == ENTRY:
            return FakeResponse(
                url,
                'const deps=["assets/App-chunk.js"];'
                'const m=()=>import("./App-chunk.js");const label="x.js";',
            )
        if url == CHUNK:
            return FakeResponse(
                url,
                f'var c={{apiKey:`{CLIENT_KEY}`,authDomain:`demo.example.test`,'
                'projectId:`demo-catalog`,appId:`1:2:web:3`};',
            )
        raise AssertionError("unexpected GET")

    def post(self, url, params=None, json=None, headers=None, timeout=None):
        self.posts.append((url, params, json))
        assert url == API + ":runQuery"
        assert params == {"key": CLIENT_KEY}
        query = json["structuredQuery"]
        collection = query["from"][0]["collectionId"]
        if collection == "channels" and self.query_status != 200:
            return FakeResponse(url, status=self.query_status, payload=[])
        if collection == "channels" and self.query_payload is not None:
            return FakeResponse(url, payload=self.query_payload)
        items = sorted(
            self.channels if collection == "channels" else CATEGORIES,
            key=lambda item: item["document"]["name"],
        )
        cursor = query.get("startAt", {}).get("values", [{}])[0].get("referenceValue")
        if cursor:
            items = [item for item in items if item["document"]["name"] > cursor]
        page = items[: query["limit"]]
        return FakeResponse(url, payload=page or [{"readTime": "2026-01-01T00:00:00Z"}])

    def close(self):
        pass


class DocumentCatalogTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = AppConfig(root / "channels.json", root / "meta.json", "INFO", 1, "best", 900)
        self.now = datetime(2026, 1, 1, tzinfo=UTC)
        self.enterContext(patch.object(adapter, "utc_now", side_effect=lambda: self.now))
        self.enterContext(patch("live_stream_catalog.services.discovery.utc_now", side_effect=lambda: self.now))
        self.source = adapter.ScriptDiscoveredCatalogConfig("docs", SITE, provider_id="docs")
        self.instance = "script_discovered:docs"
        self.state = private_state_path(self.config.output_path)

    def collect(self, site):
        run = prepare_catalog_run(self.config)
        with discovery_scope(run.discovery):
            channels = adapter.load_rest_catalog_channels([self.source], session=site)
            meta = finish_catalog_run(run, channels, resolver=lambda items, **_: items)
        return channels, meta.diagnostics["sources"].get(self.instance)

    def test_follows_bundle_chunk_and_reads_paginated_documents_with_categories(self):
        site = DocumentSite()
        with self.assertNoLogs("live_stream_catalog.sources.script_discovered_catalog", level="WARNING"):
            channels, result = self.collect(site)
        # First-party bundles come first; the third-party tag is never needed.
        self.assertEqual(site.gets, [SITE, ENTRY, CHUNK])
        self.assertTrue(result["complete"])
        by_id = {c.id: c for c in channels}
        self.assertEqual(sorted(by_id), ["docs.20", "docs.first", "docs.third"])
        self.assertEqual(
            [by_id[i].group for i in ("docs.first", "docs.20", "docs.third")], ["Kids", "web", "News"]
        )
        self.assertEqual({c.provider_id for c in channels}, {"docs"})
        filters = site.posts[0][2]["structuredQuery"]["where"]["fieldFilter"]
        self.assertEqual(filters["value"], {"booleanValue": True})

    def test_paginates_by_document_name(self):
        site = DocumentSite()
        catalog = adapter.DiscoveredRestCatalog(SITE, CHUNK, API, CLIENT_KEY, adapter.DOCUMENTS_BACKEND)
        rows = adapter.fetch_document_catalog_rows(catalog, session=site, page_size=2)
        self.assertEqual([row["channel_number"] for row in rows], [10, 20, 30])
        channel_queries = [p for p in site.posts if p[2]["structuredQuery"]["from"][0]["collectionId"] == "channels"]
        self.assertEqual(len(channel_queries), 2)
        self.assertIn("startAt", channel_queries[1][2]["structuredQuery"])
        self.assertNotIn(CLIENT_KEY, repr(catalog))
        with self.assertRaises(adapter.DiscoveryError):
            adapter.fetch_document_catalog_rows(catalog, session=DocumentSite(), page_size=1, max_pages=2)

    def test_quota_exhaustion_keeps_published_channels_and_backs_off(self):
        first, _ = self.collect(DocumentSite())
        self.now += timedelta(minutes=30)
        with self.assertLogs(level="ERROR") as log:
            channels, result = self.collect(DocumentSite(query_status=429))
        self.assertEqual(result["origin"], "retained")
        self.assertEqual(sorted(c.id for c in channels), sorted(c.id for c in first))
        schedule = load_private_state(self.state).schedule[self.instance]
        self.assertEqual(schedule["last_failure"], "inventory_http")
        self.assertGreaterEqual(schedule["delay"], 3600)
        for secret in (CLIENT_KEY, "https://", "demo-catalog"):
            self.assertNotIn(secret, " ".join(log.output))
        # During the cooldown the provider is not queried at all.
        self.now += timedelta(minutes=30)
        site = DocumentSite()
        channels, result = self.collect(site)
        self.assertEqual(result["origin"], "deferred")
        self.assertEqual((site.gets, site.posts), ([], []))
        self.assertEqual(len(channels), len(first))

    def test_streamed_error_empty_result_and_bad_values_keep_channels(self):
        first, _ = self.collect(DocumentSite())
        failures = (
            [CHANNELS[0], {"error": {"code": 503, "status": "UNAVAILABLE"}}],
            [CHANNELS[0], {"document": None}],
            [CHANNELS[0], {"unexpected": True}],
            [CHANNELS[0], CHANNELS[0]],
            [document("channels", "bad", category_id=["bad"])],
            [document("channels", "bad", stream_url=[])],
            [{"readTime": "2026-01-01T00:00:00Z"}],
            [{"document": {"name": "x/c9", "fields": {"name": {"unknownValue": 1}}}}],
            {"error": "not a list"},
        )
        for payload in failures:
            self.now += timedelta(hours=5)
            with self.subTest(payload=str(payload)[:40]), self.assertLogs(level="ERROR"):
                channels, result = self.collect(DocumentSite(query_payload=payload))
                self.assertEqual(result["origin"], "retained")
                self.assertEqual(len(channels), len(first))

    def test_empty_category_inventory_does_not_erase_groups(self):
        first, _ = self.collect(DocumentSite())
        with patch(__name__ + ".CATEGORIES", []), self.assertLogs(level="ERROR"):
            retained, result = self.collect(DocumentSite())
        self.assertEqual(result["origin"], "retained")
        self.assertEqual({c.id: c.group for c in retained}, {c.id: c.group for c in first})

    def test_successful_provider_change_cannot_inherit_ids(self):
        self.collect(DocumentSite())
        self.source = replace(self.source, site_url="https://other.example.test/")
        moved = [document("channels", "new", name="First", slug="other",
                          stream_url="https://media.example.test/first.m3u8")]
        with patch.object(adapter, "discover_rest_catalog", return_value=adapter.DiscoveredRestCatalog(
            self.source.site_url, CHUNK, API, CLIENT_KEY, adapter.DOCUMENTS_BACKEND,
        )):
            channels, result = self.collect(DocumentSite(channels=moved))
        self.assertTrue(result["complete"])
        self.assertEqual([channel.id for channel in channels], ["docs.other"])

    def test_disabling_documents_invalidates_cached_inventory(self):
        self.source = replace(self.source, cache_ttl_seconds=3600)
        self.collect(DocumentSite())
        with patch.object(adapter, "source_settings", return_value={}), self.assertLogs(level="ERROR"):
            _, result = self.collect(DocumentSite())
        self.assertFalse(result["complete"])
        self.assertEqual(result["origin"], "retained")

    def test_external_script_cannot_select_document_project(self):
        class ExternalSite(DocumentSite):
            def get(self, url, **kwargs):
                if url == SITE:
                    return FakeResponse(url, f'<script src="{THIRD_PARTY}"></script>')
                return super().get(CHUNK, **kwargs)

        with self.assertRaises(adapter.DiscoveryError):
            adapter.discover_rest_catalog(SITE, session=ExternalSite(), backend="documents")

    def test_explicit_denial_still_withdraws_retained_channels(self):
        self.collect(DocumentSite())
        self.now += timedelta(minutes=30)
        run = prepare_catalog_run(self.config)
        with discovery_scope(run.discovery), self.assertLogs(level="ERROR") as log:
            channels = adapter.load_rest_catalog_channels(
                [self.source], session=DocumentSite(query_status=403)
            )
        self.assertEqual(channels, [])
        self.assertIn("status=403", " ".join(log.output))
        self.assertFalse(run.discovery.observations[self.instance]["complete"])
        # With no other candidate the pipeline refuses to replace the publication.
        with self.assertRaises(RuntimeError):
            finish_catalog_run(run, channels, resolver=lambda items, **_: items)

    def test_inventory_cache_avoids_billed_reads_within_ttl(self):
        self.source = replace(self.source, cache_ttl_seconds=3600)
        first, _ = self.collect(DocumentSite())
        self.now += timedelta(minutes=50)
        site = DocumentSite()
        channels, result = self.collect(site)
        self.assertEqual(result["origin"], "cache")
        self.assertEqual((site.gets, site.posts), ([], []))
        self.assertEqual(sorted(c.id for c in channels), sorted(c.id for c in first))
        self.now += timedelta(minutes=11)
        site = DocumentSite()
        self.collect(site)
        self.assertTrue(site.posts)

    def test_document_backend_is_disabled_without_private_api_template(self):
        with patch.object(adapter, "source_settings", return_value={}), \
                self.assertRaises(adapter.DiscoveryError) as error:
            adapter.discover_rest_catalog(SITE, session=DocumentSite())
        self.assertIn("with_documents=0", str(error.exception))
        self.assertEqual(error.exception.script_failure, "unmatched")

    def test_rows_backend_can_be_forced_and_chunks_are_bounded(self):
        site = DocumentSite()
        with self.assertRaises(adapter.DiscoveryError):
            adapter.discover_rest_catalog(SITE, session=site, backend=adapter.ROWS_BACKEND)
        self.assertIn(CHUNK, site.gets)

        class Looping(DocumentSite):
            def get(self, url, headers=None, timeout=None):
                self.gets.append(url)
                if url == SITE:
                    return FakeResponse(url, '<script src="/assets/n0.js"></script>')
                number = int(url.rsplit("/n", 1)[1].split(".")[0])
                return FakeResponse(url, f'import("./n{number + 1}.js");import("./n{number + 2}.js")')

        site = Looping()
        with self.assertRaises(adapter.DiscoveryError) as error:
            adapter.discover_rest_catalog(SITE, session=site)
        self.assertEqual(len(site.gets), 1 + adapter.MAX_SCRIPTS)
        self.assertIn("unvisited=", str(error.exception))

    def test_default_configuration_keeps_the_previous_fingerprint(self):
        legacy = {k: v for k, v in asdict(self.source).items() if k not in adapter._LATER_FIELDS}
        self.assertEqual(
            configuration_fingerprint(self.source.fingerprint_payload()),
            configuration_fingerprint(legacy),
        )
        changed = replace(self.source, cache_ttl_seconds=60)
        self.assertNotEqual(changed.fingerprint_payload(), legacy)
        self.assertEqual(changed.identity(), self.source.identity())
        with self.assertRaises(ValueError):
            adapter.ScriptDiscoveredCatalogConfig.from_dict({"id": "x", "site_url": SITE, "backend": "other"})
        with self.assertRaises(ValueError):
            adapter.ScriptDiscoveredCatalogConfig.from_dict({"id": "x", "site_url": SITE, "cache_ttl_seconds": -1})

    def test_rewritten_provider_slugs_keep_published_identities(self):
        first, _ = self.collect(DocumentSite())
        before = {c.name: (c.id, c.logical_channel_id, c.tvg_id) for c in first}
        migrated = [
            document("channels", "c3", name="Third", slug="", channel_number=31, is_active=True,
                     stream_url="https://media.example.test/third.m3u8?token=new"),
            document("channels", "c1", name="First (HD)", epg_slug="first-renamed", channel_number=10,
                     is_active=True, stream_url="https://media.example.test/moved.m3u8"),
            document("channels", "c2", name="Channel Second", channel_number=21, is_active=True,
                     stream_url="https://media.example.test/second-moved.m3u8"),
        ]
        self.now += timedelta(minutes=30)
        with self.assertLogs("live_stream_catalog.sources.script_discovered_catalog", level="INFO"):
            channels, result = self.collect(DocumentSite(channels=migrated))
        self.assertTrue(result["complete"])
        # By transport, by name, and by the same words in another order.
        after = {c.name.split(" (")[0]: (c.id, c.logical_channel_id, c.tvg_id) for c in channels}
        self.assertEqual(after["Third"], before["Third"])
        self.assertEqual(after["First"], before["First"])
        self.assertEqual(after["Channel Second"], before["Second Channel"])

    def test_identity_is_never_guessed_when_ambiguous(self):
        def channel(cid, name, url):
            return adapter.row_to_channel(
                {"slug": cid, "name": name, "stream_url": url},
                source_type="script_discovered", id_prefix="docs", provider_id="docs",
            )
        previous = [channel("a", "Same", "https://media.example.test/a.m3u8"),
                    channel("b", "Same", "https://media.example.test/b.m3u8")]
        found = [channel("9", "Same", "https://media.example.test/new.m3u8")]
        self.assertEqual(adapter.preserve_identities(found, previous), 0)
        self.assertEqual(found[0].id, "docs.9")
        # A previous identity still produced by the provider is never reassigned.
        found = [channel("a", "Other", "https://media.example.test/x.m3u8"),
                 channel("7", "Same", "https://media.example.test/a.m3u8")]
        self.assertEqual(adapter.preserve_identities(found, previous[:1]), 0)
        self.assertEqual([c.id for c in found], ["docs.a", "docs.7"])

    def test_filter_translation(self):
        self.assertEqual(
            adapter.document_filter({"is_active": "eq.true", "kind": "neq.radio", "n": "eq.5"}),
            {"compositeFilter": {"op": "AND", "filters": [
                {"fieldFilter": {"field": {"fieldPath": "is_active"}, "op": "EQUAL", "value": {"booleanValue": True}}},
                {"fieldFilter": {"field": {"fieldPath": "kind"}, "op": "NOT_EQUAL", "value": {"stringValue": "radio"}}},
                {"fieldFilter": {"field": {"fieldPath": "n"}, "op": "EQUAL", "value": {"integerValue": "5"}}},
            ]}},
        )
        self.assertIsNone(adapter.document_filter({}))
        with self.assertRaises(adapter.DiscoveryError):
            adapter.document_filter({"n": "gt.5"})


if __name__ == "__main__":
    unittest.main()
