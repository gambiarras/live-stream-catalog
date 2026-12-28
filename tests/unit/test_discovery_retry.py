from tests import fixture_config  # noqa: F401

import json
import tempfile
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import requests

from live_stream_catalog.config import AppConfig
from live_stream_catalog.io.catalog_state_store import load_private_state, private_state_path
from live_stream_catalog.services.catalog_pipeline import finish_catalog_run, prepare_catalog_run
from live_stream_catalog.services.discovery import discovery_scope
from live_stream_catalog.sources import script_discovered_catalog as adapter
from tests.unit.test_script_discovered_catalog import FakeResponse, FakeSession


class DiscoveryRetryTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = AppConfig(root / "channels.json", root / "meta.json", "INFO", 1, "best", 900)
        self.now = datetime(2026, 1, 1, tzinfo=UTC)
        self.enterContext(patch.object(adapter, "utc_now", side_effect=lambda: self.now))
        self.enterContext(patch("live_stream_catalog.services.discovery.utc_now", side_effect=lambda: self.now))
        self.instance = "script_discovered:aux"
        self.source = adapter.ScriptDiscoveredCatalogConfig("aux", "https://aux.example.test/")
        self.other = adapter.ScriptDiscoveredCatalogConfig("other", "https://example.test/")
        self.state = private_state_path(self.config.output_path)

    def collect(self, failure=None, *, include=True, strict=False, script_status=None, rows=None):
        session = FakeSession()
        fetch = session.get
        self.calls = []

        def get(url, **kwargs):
            self.calls.append(url)
            if url == self.source.site_url:
                if failure:
                    raise failure
                if script_status:
                    return FakeResponse(
                        url, '<script src="/app.js"></script><script src="/app.js#copy"></script>'
                    )
                return FakeResponse(url, '<script src="https://example.test/assets/app.js"></script>')
            if url == "https://aux.example.test/app.js":
                return FakeResponse(url, status=script_status)
            if rows is not None and "/rest/v1/auxiliary?" in url:
                return FakeResponse(url, payload=rows)
            return fetch(url, **kwargs)

        run = prepare_catalog_run(self.config)
        with discovery_scope(run.discovery), patch.object(session, "get", side_effect=get):
            channels = adapter.load_rest_catalog_channels(
                [self.source, self.other] if include else [self.other],
                session=session,
                continue_on_error=not strict,
            )
            meta = finish_catalog_run(run, channels)
        self.assertTrue(meta.diagnostics["sources"]["script_discovered:other"]["complete"])
        self.assertNotIn("fingerprint", self.config.meta_output_path.read_text())
        self.assertNotIn("example.test", self.config.meta_output_path.read_text())
        return meta.diagnostics["sources"].get(self.instance)

    def test_repeated_failures_pause_only_one_instance_then_probe_and_reset(self):
        first = self.collect()
        for failure in (adapter.DiscoveryError("missing"), requests.Timeout()):
            self.now += timedelta(minutes=30)
            with self.assertLogs(level="ERROR"):
                retained = self.collect(failure)
            self.assertEqual(retained["origin"], "retained")
            self.assertEqual(retained["observed_at"], first["observed_at"])
        schedule = load_private_state(self.state).schedule
        self.now += timedelta(minutes=30)
        deferred = self.collect()
        self.assertNotIn(self.source.site_url, self.calls)
        self.assertFalse(deferred["complete"])
        self.assertEqual(deferred["origin"], "deferred")
        self.assertEqual(deferred["reason"], "discovery_cooldown")
        self.assertEqual(deferred["channels"], 1)
        self.assertEqual(deferred["observed_at"], first["observed_at"])
        self.assertEqual(load_private_state(self.state).schedule, schedule)
        self.now += timedelta(minutes=30)
        self.assertTrue(self.collect()["complete"])
        self.assertIn(self.source.site_url, self.calls)
        with self.assertLogs(level="ERROR"):
            self.collect(requests.Timeout())
        self.assertTrue(self.collect()["complete"])

    def test_rate_limit_honors_bounded_retry_after_without_changing_strict_mode(self):
        response = FakeResponse("", status=429)
        response.headers["Retry-After"] = "999999"
        with self.assertLogs(level="ERROR"):
            self.collect(requests.HTTPError(response=response))
        self.now += timedelta(hours=4, seconds=-1)
        self.assertEqual(self.collect()["origin"], "deferred")
        with self.assertLogs(level="ERROR"), self.assertRaises(requests.Timeout):
            self.collect(requests.Timeout(), strict=True)
        self.now += timedelta(seconds=1)
        self.assertTrue(self.collect()["complete"])

    def test_changed_configuration_never_inherits_old_channels_or_cooldown(self):
        self.collect()
        with self.assertLogs(level="ERROR"):
            self.collect(requests.HTTPError(response=FakeResponse("", status=429)))
            self.source = replace(self.source, filters={"active": "eq.true"})
            result = self.collect(requests.Timeout())
        self.assertIn(self.source.site_url, self.calls)
        self.assertEqual(result["channels"], 0)
        self.assertIsNone(result["observed_at"])
        self.collect(include=False)
        self.assertNotIn(self.instance, load_private_state(self.state).schedule)

    def test_bad_or_future_retry_record_does_not_block_recovery(self):
        self.collect()
        for failure_time in ("bad", self.now.isoformat(), (self.now + timedelta(hours=1)).isoformat()):
            payload = json.loads(self.state.read_text())
            payload["schedule"][self.instance].update(
                failures=2, delay=999999 if failure_time == self.now.isoformat() else 3600,
                failed_at=failure_time,
            )
            self.state.write_text(json.dumps(payload))
            self.assertTrue(self.collect()["complete"])

    def test_script_denial_never_reuses_or_delays_and_duplicate_tags_are_fetched_once(self):
        self.collect()
        with self.assertLogs(level="ERROR") as log:
            result = self.collect(script_status=403)
        self.assertIn("status=403", " ".join(log.output))
        self.assertEqual(self.calls.count("https://aux.example.test/app.js"), 1)
        self.assertEqual(result["channels"], 0)
        self.assertFalse(result["complete"])
        self.assertNotIn("failures", load_private_state(self.state).schedule[self.instance])
        self.assertTrue(self.collect()["complete"])

    def test_missing_asset_is_not_a_withdrawn_catalog(self):
        first = self.collect()
        with self.assertLogs(level="ERROR"):
            result = self.collect(script_status=404)
        self.assertEqual(result["origin"], "retained")
        self.assertEqual(result["channels"], first["channels"])
        self.assertFalse(result["complete"])
        response = requests.Response()
        response.status_code = 404
        with self.assertLogs(level="ERROR"):
            result = self.collect(requests.HTTPError(response=response))
        self.assertEqual(result["channels"], 0)

    def test_invalid_rows_are_isolated_but_empty_inventory_is_authoritative(self):
        self.source = replace(self.source, table_name="auxiliary")
        valid = {"id": "channel", "stream_url": "https://media.example.test/live.m3u8"}
        for invalid in (None, {"stream_url": ["invalid"]}):
            first = self.collect(rows=[valid])
            with self.assertLogs(level="ERROR"):
                result = self.collect(rows=[valid, invalid])
            self.assertEqual(result["origin"], "retained")
            self.assertEqual(result["observed_at"], first["observed_at"])
            self.assertFalse(result["complete"])
            empty = self.collect(rows=[])
            self.assertTrue(empty["complete"])
            self.assertEqual(empty["channels"], 0)
