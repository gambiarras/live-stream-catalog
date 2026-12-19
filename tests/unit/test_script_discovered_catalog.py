from tests import fixture_config  # noqa: F401

import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import requests

from live_stream_catalog.config import AppConfig
from live_stream_catalog.io.catalog_state_store import (
    CatalogSnapshot,
    private_state_path,
    save_private_state,
)
from live_stream_catalog.services.build import run_build
from live_stream_catalog.sources.script_discovered_catalog import (
    DiscoveryError,
    DiscoveredRestCatalog,
    ScriptDiscoveredCatalogConfig,
    discover_script_urls,
    extract_rest_catalog_config,
    load_config_resource,
    load_rest_catalog_channels,
    row_to_channel,
)


class FakeResponse(requests.Response):
    def __init__(self, url, text="", *, payload=None, status=200, content_type=""):
        super().__init__()
        self.url = url
        self.status_code = status
        self._content = text.encode()
        self.encoding = "utf-8"
        self.headers["Content-Type"] = content_type
        self.payload = payload

    def json(self):
        return self.payload


class FakeSession:
    def __init__(self):
        self.closed = False

    def get(self, url, headers=None, timeout=None):
        if url == "https://example.test/":
            return FakeResponse(url, '<script src="/assets/app.js"></script>')

        if url == "https://example.test/assets/app.js":
            return FakeResponse(
                url,
                'const url = "https://project-ref.backend.example.test";'
                'const key = "eyJhbGciOiJIUzI1NiJ9.eyJyb2xlIjoiYW5vbiJ9.signature_part";'
            )

        if url.startswith("https://project-ref.backend.example.test/rest/v1/channels?"):
            return FakeResponse(
                url,
                payload=[
                    {
                        "id": "row-id",
                        "name": "Sample Channel",
                        "epg_slug": "sample-channel",
                        "stream_url": "https://media.example.test/live.m3u8",
                        "logo_url": "https://media.example.test/logo.png",
                        "tvg_id": "SampleChannel.br",
                        "stream_status": "active",
                        "categories": {"name": "news"},
                    }
                ]
            )

        raise AssertionError(f"Unexpected URL: {url}")

    def close(self):
        self.closed = True


class ScriptDiscoveredCatalogTest(unittest.TestCase):
    def test_loads_site_url_from_environment(self):
        with patch.dict(
            "os.environ",
            {"LIVE_REST_CATALOG_URL": "https://example.test/"},
        ):
            configs = load_config_resource()

        self.assertEqual(len(configs), 1)
        self.assertEqual(configs[0].site_url, "https://example.test/")
        self.assertEqual(configs[0].provider_id, "rest_catalog_1")

    def test_discovers_absolute_script_urls(self):
        html = """
        <html>
          <head>
            <script src="/assets/app.js"></script>
            <script src="https://cdn.example.test/vendor.js"></script>
          </head>
        </html>
        """

        self.assertEqual(
            discover_script_urls("https://example.test/", html),
            [
                "https://example.test/assets/app.js",
                "https://cdn.example.test/vendor.js",
            ],
        )

    def test_extracts_rest_catalog_configuration_from_js(self):
        key = "eyJhbGciOiJIUzI1NiJ9.eyJyb2xlIjoiYW5vbiJ9.signature_part"
        js_content = f"""
        const url = "https://project-ref.backend.example.test";
        const anon = "{key}";
        """

        api_base_urls, anon_keys = extract_rest_catalog_config(js_content)

        self.assertEqual(api_base_urls, ["https://project-ref.backend.example.test"])
        self.assertEqual(anon_keys, [key])

    def test_builds_rest_endpoint_with_encoded_query(self):
        catalog = DiscoveredRestCatalog(
            site_url="https://example.test/",
            script_url="https://example.test/assets/app.js",
            api_base_url="https://project-ref.backend.example.test",
            anon_key="token",
        )

        endpoint = catalog.endpoint(
            table_name="channels",
            select="*,categories(name)",
            filters={"is_active": "eq.true"},
            order="channel_number.asc",
        )

        self.assertEqual(
            endpoint,
            "https://project-ref.backend.example.test/rest/v1/channels"
            "?select=%2A%2Ccategories%28name%29"
            "&is_active=eq.true"
            "&order=channel_number.asc",
        )

    def test_maps_catalog_row_to_channel(self):
        channel = row_to_channel(
            {
                "id": "sample",
                "name": "Sample Channel",
                "stream_url": "https://media.example.test/live.m3u8",
                "logo_url": "https://media.example.test/logo.png",
                "xmltv_id": "SampleChannel.br",
                "categories": {"name": "news"},
            },
            source_type="script_discovered",
        )

        self.assertEqual(channel.id, "sample")
        self.assertEqual(channel.name, "Sample Channel")
        self.assertEqual(channel.source_url, "https://media.example.test/live.m3u8")
        self.assertEqual(channel.stream_url, "https://media.example.test/live.m3u8")
        self.assertEqual(channel.logo, "https://media.example.test/logo.png")
        self.assertEqual(channel.group, "news")
        self.assertEqual(channel.source_type, "script_discovered")
        self.assertEqual(channel.tvg_id, "SampleChannel.br")
        self.assertEqual(channel.status, "resolved")
        self.assertIsNone(channel.ttl_seconds)

    def test_loads_channels_from_script_discovered_rest_catalog(self):
        config = ScriptDiscoveredCatalogConfig(
            id="catalog_1",
            site_url="https://example.test/",
        )
        session = FakeSession()

        channels = load_rest_catalog_channels([config], session=session)

        self.assertEqual(len(channels), 1)
        self.assertFalse(session.closed)
        self.assertEqual(channels[0].id, "catalog_1.sample-channel")
        self.assertEqual(channels[0].name, "Sample Channel")
        self.assertEqual(channels[0].stream_url, "https://media.example.test/live.m3u8")
        self.assertEqual(channels[0].logo, "https://media.example.test/logo.png")
        self.assertEqual(channels[0].group, "news")
        self.assertEqual(channels[0].source_type, "script_discovered")
        self.assertEqual(channels[0].tvg_id, "SampleChannel.br")
        self.assertEqual(channels[0].status, "resolved")

    def test_build_isolates_failed_instance_and_retries_without_renewing_stale_data(self):
        adapter = "live_stream_catalog.sources.script_discovered_catalog"
        loader = "live_stream_catalog.sources.loader"
        configs = [
            ScriptDiscoveredCatalogConfig(id="aux", site_url="https://aux.example.test/"),
            ScriptDiscoveredCatalogConfig(
                id="other", site_url="https://example.test/", provider_id="other"
            ),
        ]
        old = row_to_channel(
            {"id": "old", "stream_url": "https://media.example.test/old.m3u8"},
            source_type="script_discovered", provider_id="rest_catalog", id_prefix="aux",
        )
        instance = "script_discovered:aux"
        observed = "2026-01-01T00:00:00+00:00"
        previous = CatalogSnapshot([
            old,
            replace(old, id="aux.foreign", provider_id="foreign"),
            replace(old, id="aux.wrong", _source_instance="script_discovered:other"),
            replace(old, id="aux.private", request_headers={"Cookie": "private"}),
            replace(old, id="aux.dynamic", requires_dynamic_resolution=True),
            replace(old, id="aux.removed", removed=True),
            replace(old, id="aux.expired", expires_at=observed),
            replace(old, id="aux.signed", stream_url="https://media.example.test/live?exp=1"),
        ], {instance: {"observed_at": observed}})
        with (
            tempfile.TemporaryDirectory() as directory,
            patch(loader + ".load_configured_addon_catalogs", return_value=[]),
            patch(loader + ".load_configured_json_catalogs", return_value=[]),
            patch(loader + ".load_configured_directory_catalog", return_value=[]),
            patch(loader + ".load_video_platform_live_discovery_channels", return_value=[]),
            patch(loader + ".get_resource_registry", return_value=[]),
            patch(adapter + ".load_config_resource", return_value=configs),
            patch(adapter + ".requests.Session", return_value=FakeSession()),
            patch(adapter + ".discover_rest_catalog") as discover,
        ):
            root = Path(directory)
            config = AppConfig(root / "channels.json", root / "meta.json", "INFO", 1, "best", 900)
            state = private_state_path(config.output_path)
            good = DiscoveredRestCatalog("", "", "https://project-ref.backend.example.test", "")
            denied = requests.HTTPError(response=FakeResponse("", status=403))
            for failure, keep in (
                (DiscoveryError("missing scripts"), True),
                (denied, False),
                (requests.Timeout(), True),
            ):
                save_private_state(state, previous)
                discover.side_effect = [failure, good]
                with self.subTest(reason=type(failure).__name__), self.assertLogs(level="ERROR"):
                    run_build(config)
                rows = json.loads(config.output_path.read_text())
                meta = json.loads(config.meta_output_path.read_text())
                expected = ["other.sample-channel"]
                if keep:
                    expected.insert(0, "aux.old")
                self.assertEqual([row["id"] for row in rows], expected)
                self.assertEqual(meta["total_channels"], len(expected))
                sources = meta["diagnostics"]["sources"]
                self.assertTrue(sources["script_discovered:other"]["complete"])
                self.assertFalse(sources[instance]["complete"])
                self.assertEqual(sources[instance]["channels"], int(keep))
                self.assertEqual(sources[instance]["reason"], "discovery_error")
                if keep:
                    self.assertEqual(sources[instance]["origin"], "retained")
                    self.assertEqual(sources[instance]["observed_at"], observed)

            discover.side_effect = [good, good]
            run_build(config)
            rows = json.loads(config.output_path.read_text())
            self.assertEqual(
                [row["id"] for row in rows], ["aux.sample-channel", "other.sample-channel"]
            )
            meta = json.loads(config.meta_output_path.read_text())
            self.assertTrue(meta["diagnostics"]["sources"][instance]["complete"])

    def test_optional_discovery_does_not_hide_config_or_programming_errors(self):
        adapter = "live_stream_catalog.sources.script_discovered_catalog"
        item = {"id": "aux", "site_url": "https://example.test/", "timeout": "bad"}
        with patch(adapter + ".resource_json", return_value=[item]), self.assertRaises(ValueError):
            load_config_resource()
        config = ScriptDiscoveredCatalogConfig(id="aux", site_url="https://example.test/")
        with patch(adapter + ".discover_rest_catalog", side_effect=TypeError), self.assertRaises(TypeError):
            load_rest_catalog_channels([config], session=FakeSession(), continue_on_error=True)

    def test_loads_catalog_after_page_redirect_with_relative_script(self):
        site_url = "https://example.test/"
        final_url = "https://example.test/portal/"
        original_script = site_url + "assets/app.js"
        final_script = final_url + "assets/app.js"
        page = FakeResponse(final_url, '<script src="assets/app.js"></script>')
        page.history = [FakeResponse(site_url, status=302)]
        config = ScriptDiscoveredCatalogConfig(id="catalog_1", site_url=site_url)
        session = FakeSession()
        default_get = session.get

        def get(url, **kwargs):
            if url == site_url:
                return page
            if url == original_script:
                return FakeResponse(url, status=404)
            if url == final_script:
                return default_get(original_script, **kwargs)
            return default_get(url, **kwargs)

        with patch.object(session, "get", side_effect=get) as mocked_get:
            channels = load_rest_catalog_channels(
                [config], session=session, continue_on_error=False
            )

        self.assertEqual([channel.id for channel in channels], ["catalog_1.sample-channel"])
        self.assertEqual(mocked_get.call_args_list[1].args[0], final_script)
        self.assertEqual(mocked_get.call_count, 3)

    def test_reports_script_failures_without_exposing_values_or_querying_rest(self):
        site_url = "https://example.test/"
        missing_url = site_url + "missing.js?query=private-fixture"
        config = ScriptDiscoveredCatalogConfig(id="catalog_1", site_url=site_url)
        session = requests.Session()
        page = FakeResponse(
            site_url,
            '<script src="missing.js?query=private-fixture"></script>'
            '<script src="fallback.js"></script>'
            '<script src="backend.js"></script>'
            '<script src="key.js"></script>',
        )
        responses = {
            site_url: page,
            missing_url: FakeResponse(missing_url, status=404),
            site_url + "fallback.js": FakeResponse(
                site_url + "fallback.js",
                "<html>Fallback body</html>",
                content_type="text/html; charset=utf-8",
            ),
            site_url + "backend.js": FakeResponse(
                site_url + "backend.js",
                'const url = "https://project-ref.backend.example.test";'
                'const key = "opaque-fictional-key";',
            ),
            site_url + "key.js": FakeResponse(
                site_url + "key.js",
                'const url = "https://unrecognized.example.test";'
                'const key = "eyJhbGciOiJIUzI1NiJ9.eyJyb2xlIjoiYW5vbiJ9.signature_part";',
            ),
        }

        def get(url, **kwargs):
            return responses[url]

        with session, patch.object(session, "get", side_effect=get) as mocked_get:
            with self.assertLogs(
                "live_stream_catalog.sources.script_discovered_catalog"
            ) as log, self.assertRaises(DiscoveryError) as error:
                load_rest_catalog_channels(
                    [config], session=session, continue_on_error=False
                )

        self.assertEqual(
            [call.args[0] for call in mocked_get.call_args_list],
            list(responses),
        )
        self.assertIn(
            "page_redirects=0, scripts=4, fetched=3, html=1, with_backend=1, with_key=1",
            str(error.exception),
        )
        diagnostic = "\n".join(log.output)
        self.assertIn("status=404", diagnostic)
        for value in ("https://", "private-fixture", "eyJ", "opaque-fictional-key"):
            self.assertNotIn(value, diagnostic)


if __name__ == "__main__":
    unittest.main()
