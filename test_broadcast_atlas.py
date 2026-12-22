import base64
import contextlib
import getpass
import hashlib
import http.server
import io
import json
import os
import stat
import tempfile
import threading
import unittest
import urllib.request
import warnings
import xml.etree.ElementTree as ET
from unittest.mock import patch

import broadcast_atlas as kit

VALID_KEY = "bar_" + ("A" * 43)
TEST_KEY = "bar_" + ("T" * 43)


class PlaylistTests(unittest.TestCase):
    def test_metadata_and_copy_command(self):
        source = (
            '#EXTM3U\n'
            '#EXTINF:-1 tvg-id="News.us" tvg-name="News" tvg-logo="https://example.com/a,b.png" '
            'tvg-chno="12" group-title="News",News, live\n'
            'https://example.com/live.m3u8?x=1&y=2\n'
        )
        channels, skipped = kit.parse_playlist(source)
        self.assertEqual(skipped, 0)
        self.assertEqual(channels[0].channel_id, "News.us")
        result = kit.render_playlist(channels)
        for attr in [
            'tvg-id="News.us"',
            'tvg-logo="https://example.com/a,b.png"',
            'tvg-chno="12"',
            'tvh-chnum="12"',
            'group-title="News"',
        ]:
            self.assertIn(attr, result)
        self.assertIn(",News, live\n", result)
        command = result.splitlines()[-1]
        self.assertTrue(command.startswith("pipe:///usr/bin/ffmpeg "))
        self.assertIn("-c copy -mpegts_service_id 1 -f mpegts pipe:1", command)
        self.assertNotIn("-map", command)
        self.assertIn("-sn -dn -c copy", command)
        self.assertIn("-protocol_whitelist http,https,tcp,tls", command)
        self.assertIn("-i https://example.com/live.m3u8?x=1&y=2 ", command)
        self.assertNotIn("pipe://", kit.render_playlist(channels, direct=True))

    def test_hostile_entries_skipped_whole(self):
        bad = [
            "https://example.com/a b",
            'https://example.com/"x',
            "https://example.com/'x",
            "https://example.com/\\x",
            "file:///etc/passwd",
            "pipe:///bin/false",
            "-i",
            "--help",
            "https://example.com/a\n-option",
            "https://example.com/a\r-option",
            "https://example.com/\x00x",
            "https://example.com/\t",
            "https://user:secret@example.com/a",
            "https://example.com:wrong/a",
            "https:///a",
            "https://example.com/\u2028x",
            "https://example.com/a#frag",
        ]
        for url in bad:
            with self.subTest(url=url):
                channels, skipped = kit.parse_playlist("#EXTM3U\n#EXTINF:-1,Unsafe\n" + url + "\n")
                self.assertEqual(channels, [])
                self.assertEqual(skipped, 1)
                self.assertFalse(kit.safe_url(url))

    def test_crlf_bom_and_executable_directives_discarded(self):
        raw = (
            '\ufeff#EXTM3U\r\n'
            '#EXTINF:-1 tvg-id="One.us",One\r\n'
            '#EXTVLCOPT:http-user-agent=unsafe\r\n'
            '#KODIPROP:inputstream=bad\r\n'
            'https://example.com/live\r\n'
        )
        channels, skipped = kit.parse_playlist(raw)
        self.assertEqual(skipped, 0)
        self.assertEqual(len(channels), 1)
        rendered = kit.render_playlist(channels)
        self.assertNotIn("EXTVLCOPT", rendered)
        self.assertNotIn("KODIPROP", rendered)

    def test_safe_urls_and_literal_percent_encoding(self):
        for url in ["http://example.com/a", "https://[::1]:9981/a", "https://example.com/a%20b"]:
            self.assertTrue(kit.safe_url(url))
        self.assertFalse(kit.safe_url("https://example.com/%xx"))

    def test_missing_duplicate_and_invalid_metadata(self):
        for entry in [
            "#EXTINF:-1,Missing\n",
            "#EXTINF:-1,Bad\nhttps://example.com/a\nhttps://example.com/b\n",
            '#EXTINF:-1 tvg-id="broken,Missing\nhttps://example.com/a\n',
        ]:
            channels, skipped = kit.parse_playlist(entry)
            self.assertEqual(channels, [])
            self.assertEqual(skipped, 1)


class GuideTests(unittest.TestCase):
    XML = (
        b'<tv>'
        b'<channel id="One.us"><display-name>One &amp; Only</display-name></channel>'
        b'<channel id="Two.us"/>'
        b'<programme channel="One.us" start="20261222000000 +0000"><title>News</title></programme>'
        b'<programme channel="Two.us"><title>Other</title></programme>'
        b'</tv>'
    )

    def test_only_playlist_ids_and_their_programmes(self):
        root = ET.fromstring(kit.filter_guide(self.XML, {"One.us"}))
        self.assertEqual([c.get("id") for c in root.findall("channel")], ["One.us"])
        self.assertEqual([p.get("channel") for p in root.findall("programme")], ["One.us"])
        self.assertEqual(root.findtext("channel/display-name"), "One & Only")

    def test_empty_selection(self):
        self.assertEqual(len(ET.fromstring(kit.filter_guide(self.XML, set()))), 0)

    def test_external_doctype_without_loading_the_dtd(self):
        for declaration in [
            b'<!DOCTYPE tv SYSTEM "xmltv.dtd">',
            b"<!DOCTYPE tv SYSTEM 'https://example.com/xmltv.dtd'>",
            b'<!DOCTYPE tv SYSTEM "file:///unreadable/xmltv.dtd">',
            b'<!DOCTYPE tv PUBLIC "-//XMLTV//DTD XMLTV//EN" "xmltv.dtd">',
        ]:
            with self.subTest(declaration=declaration), \
                    patch("builtins.open", side_effect=AssertionError("must not open a DTD")), \
                    patch("socket.socket", side_effect=AssertionError("must not fetch a DTD")):
                result = kit.filter_guide(declaration + self.XML, {"One.us"})
                root = ET.fromstring(result)
                self.assertEqual([c.get("id") for c in root.findall("channel")], ["One.us"])
                self.assertEqual(root.findtext("programme/title"), "News")
                self.assertNotIn("DOCTYPE", result)

    def test_bad_xml_entities_encoding_depth(self):
        for data in [
            b"<tv>",
            b"<html/>",
            b'<!DOCTYPE tv [<!ENTITY a "test">]><tv/>',
            b'<!DOCTYPE tv SYSTEM "xmltv.dtd" []><tv/>',
            b'<!DOCTYPE tv [<!ELEMENT tv ANY>]><tv/>',
            b'<!DOCTYPE tv SYSTEM "xmltv.dtd"><!ENTITY a "test"><tv/>',
            b'<!DOCTYPE tv SYSTEM "xmltv.dtd"><tv>&external;</tv>',
            b'<!DOCTYPE tv SYSTEM "one.dtd"><!DOCTYPE tv SYSTEM "two.dtd"><tv/>',
            b'<!DOCTYPE tv><tv/>',
            b'<!DOCTYPE other SYSTEM "xmltv.dtd"><tv/>',
            "<tv/>".encode("utf-16"),
            b"<tv>" + b"<x>" * 40 + b"</x>" * 40 + b"</tv>",
        ]:
            with self.subTest(data=data), self.assertRaises(kit.KitError):
                kit.filter_guide(data, set())

    def test_tv_grab_invocation_without_subcommand(self):
        for flag, expected in [
            ("--description", "Broadcast Atlas"),
            ("--version", kit.VERSION),
            ("--capabilities", "baseline"),
        ]:
            with patch.object(kit, "fetch", side_effect=AssertionError("must stay offline")):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    status = kit.main([flag], prog="/usr/local/bin/tv_grab_broadcastatlas")
                self.assertEqual(status, 0)
                self.assertIn(expected, out.getvalue())

        m3u = b'#EXTM3U\n#EXTINF:-1 tvg-id="One.us",One\nhttps://example.com/1.m3u8\n#EXTINF:-1,Bad\nfile:///x\n'
        with tempfile.TemporaryDirectory() as tmp:
            cfg = os.path.join(tmp, "settings.json")
            xml_file = os.path.join(tmp, "out.xml")
            with patch.object(kit, "fetch", side_effect=[m3u, self.XML]):
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    status = kit.main(
                        ["--config", cfg, "--quiet", "--days", "2", "--offset", "0", "--output", xml_file],
                        prog="/usr/local/bin/tv_grab_broadcastatlas",
                    )
                self.assertEqual(status, 0)
                self.assertEqual(err.getvalue(), "")
                root = ET.parse(xml_file).getroot()
                self.assertEqual([c.get("id") for c in root.findall("channel")], ["One.us"])


class NetworkTests(unittest.TestCase):
    def test_redirect_cannot_expand_destinations(self):
        handler = kit.SameOriginRedirect()
        request = urllib.request.Request("https://example.com/list")
        for url in ["https://other.example/list", "http://example.com/list", "file:///a"]:
            with self.subTest(url=url), self.assertRaises(kit.KitError):
                handler.redirect_request(request, None, 302, "Found", {}, url)
        result = handler.redirect_request(request, None, 302, "Found", {}, "https://example.com/new")
        self.assertEqual(result.full_url, "https://example.com/new")

    def test_size_limit_and_generic_failure(self):
        with patch.object(kit.urllib.request, "build_opener") as opener:
            opener.return_value.open.return_value.__enter__.return_value.read.return_value = b"12345"
            with self.assertRaises(kit.KitError):
                kit.fetch("https://example.com/list", 4)
            opener.return_value.open.side_effect = OSError("password=secret upstream failure")
            with self.assertRaises(kit.KitError) as caught:
                kit.fetch("https://example.com/list", 4)
            self.assertNotIn("secret", str(caught.exception))

    def test_cli_never_echoes_rejected_credentials_or_password_flags(self):
        for argv in [
            ["playlist", "--playlist", "https://name:supersecret@example.com/list"],
            ["setup", "--password", "supersecret"],
            ["setup", "--tvheadend", "http://admin:supersecret@127.0.0.1:9981"],
        ]:
            with self.subTest(argv=argv):
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    status = kit.main(argv)
                self.assertEqual(status, 1)
                self.assertNotIn("supersecret", out.getvalue() + err.getvalue())

    def test_grabber_queries_are_offline(self):
        for flag, expected in [
            ("--description", "Broadcast Atlas"),
            ("--version", kit.VERSION),
            ("--capabilities", "baseline"),
        ]:
            with patch.object(kit, "fetch", side_effect=AssertionError("must stay offline")):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    self.assertEqual(kit.main(["guide", flag]), 0)
                self.assertIn(expected, out.getvalue())


class SetupAndSecurityTests(unittest.TestCase):
    def test_setup_writes_owner_only_settings_and_never_prints_password(self):
        secret = "MyHiddenTvhPass!99"
        with tempfile.TemporaryDirectory() as tmp:
            cfg = os.path.join(tmp, "priv", "settings.json")
            out, err = io.StringIO(), io.StringIO()
            with patch.object(kit, "read_hidden_password", return_value=secret) as prompt:
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    status = kit.main([
                        "setup",
                        "--config", cfg,
                        "--playlist", "https://broadcastatlas.com/data/playlists/CA.m3u",
                        "--tvheadend", "http://127.0.0.1:9981",
                        "--username", "ratings_local",
                        "--reporting", "on",
                        "--test-mode", "on",
                    ])
            self.assertEqual(status, 0)
            prompt.assert_called_once()
            combined = out.getvalue() + err.getvalue()
            self.assertNotIn(secret, combined)
            self.assertIn("pipe://", combined)
            self.assertIn("tv_grab_broadcastatlas", combined)

            st = os.stat(cfg)
            self.assertEqual(stat.S_IMODE(st.st_mode), 0o600)
            dir_st = os.stat(os.path.dirname(cfg))
            self.assertEqual(stat.S_IMODE(dir_st.st_mode), 0o700)

            saved = kit.read_owner_only_json(cfg)
            self.assertEqual(saved["playlist"], "https://broadcastatlas.com/data/playlists/CA.m3u")
            self.assertEqual(saved["tvheadend_username"], "ratings_local")
            self.assertEqual(saved["tvheadend_password"], secret)
            self.assertTrue(saved["reporting_enabled"])
            self.assertTrue(saved["test_mode"])

            # Permissive file permissions must be rejected before reading credentials.
            os.chmod(cfg, 0o644)
            with self.assertRaises(kit.KitError):
                kit.read_owner_only_json(cfg)
            os.chmod(cfg, 0o600)

            # Turning reporting off removes saved report keys and unsent state.
            state_file = kit.state_path_for(cfg)
            kit.write_owner_only_json(state_file, {"key": TEST_KEY, "test_mode": True})
            self.assertTrue(os.path.exists(state_file))
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(kit.main(["setup", "--config", cfg, "--reporting", "off"]), 0)
            self.assertFalse(os.path.exists(state_file))
            self.assertFalse(kit.read_owner_only_json(cfg)["reporting_enabled"])

    def test_setup_defaults_reporting_to_off_and_rejects_paths_with_spaces(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = os.path.join(tmp, "settings.json")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(kit.main(["setup", "--config", cfg]), 0)
            saved = kit.read_owner_only_json(cfg)
            self.assertEqual(saved["playlist"], "https://broadcastatlas.com/api/export.m3u?country=US&type=television")
            self.assertIn("Re-fetch period (mins) to 1440", out.getvalue())
            self.assertFalse(saved["reporting_enabled"])
            self.assertFalse(saved["test_mode"])

            bad_cfg = os.path.join(tmp, "folder with spaces", "settings.json")
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertEqual(kit.main(["setup", "--config", bad_cfg]), 1)
            self.assertIn("without spaces", err.getvalue())

    def test_hidden_password_refuses_echo_fallback(self):
        def echoed_getpass(_prompt):
            warnings.warn("Can not control echo on the terminal.", getpass.GetPassWarning)
            return "leaked"

        with patch.object(kit.getpass, "getpass", side_effect=echoed_getpass):
            with self.assertRaises(kit.KitError):
                kit.read_hidden_password()


class ChannelMappingAndCountingTests(unittest.TestCase):
    def test_normalize_channel_id_accepts_iptv_org_slugs_and_uuids(self):
        self.assertEqual(kit.normalize_channel_id("DW.de@English"), "DW.de@English")
        self.assertEqual(kit.normalize_channel_id("BBCNews.uk"), "BBCNews.uk")
        self.assertEqual(kit.normalize_channel_id("dw-english-stream"), "dw-english-stream")
        for channel_id in ["3f2a1b4c-5d6e-4f8a-9b0c-1d2e3f4a5b6c", "A37F2394-9B47-4C67-962F-96CAFC7BA24B"]:
            self.assertEqual(kit.normalize_channel_id(" " + channel_id + " "), channel_id)
        for invalid in [
            "",
            "m3u_98ab12",
            "101",
            "stream.m3u8",
            "https://example.com/live",
        ]:
            self.assertIsNone(kit.normalize_channel_id(invalid))

    def test_directory_maps_uuid_radio_and_skips_repeated_or_missing_ids(self):
        muxes = [
            {"uuid": "m1", "iptv_epgid": "DW.de@English"},
            {"uuid": "m2", "iptv_epgid": "KTVU.us"},
            {"uuid": "m3", "iptv_epgid": "WNYW.us"},
            {"uuid": "m4", "iptv_epgid": "3f2a1b4c-5d6e-4f8a-9b0c-1d2e3f4a5b6c"},
            {"uuid": "m5"},  # OTA DVB mux without iptv_epgid
        ]
        services = [
            {"uuid": "s1", "multiplex_uuid": "m1"},
            {"uuid": "s2", "multiplex_uuid": "m2"},
            {"uuid": "s3", "multiplex_uuid": "m3"},
            {"uuid": "s4", "multiplex_uuid": "m4"},
            {"uuid": "s5", "multiplex_uuid": "m5"},
        ]
        channels = [
            {"uuid": "c1", "name": "DW English", "enabled": True, "services": ["s1"]},
            {"uuid": "c2", "name": "FOX", "enabled": True, "services": ["s2"]},
            {"uuid": "c3", "name": "FOX", "enabled": True, "services": ["s3"]},
            {"uuid": "c4", "name": "UUID Radio", "enabled": True, "services": ["s4"]},
            {"uuid": "c5", "name": "PBS", "enabled": True, "services": ["s5"]},
        ]
        directory = kit.build_channel_directory(muxes, services, channels)
        self.assertEqual(directory.matched, {
            "DW English": "DW.de@English",
            "UUID Radio": "3f2a1b4c-5d6e-4f8a-9b0c-1d2e3f4a5b6c",
        })
        self.assertIn("FOX", directory.ambiguous)
        self.assertNotIn("UUID Radio", directory.unmatched)
        self.assertIn("PBS", directory.unmatched)

    def test_minute_counting_start_stop_stall_recording_duplicate_hour_change_and_restart(self):
        directory = kit.ChannelDirectory(
            matched={"DW English": "DW.de@English", "BBC News": "BBCNews.uk"},
            ambiguous={"FOX"},
            unmatched={"Local UUID"},
        )
        acc = kit.ViewingAccumulator()

        # Start at 09:58:30 UTC (mono=0). Note translated state ("En cours") and non-viewers:
        # DVR recording, OTA epggrab, mux scan, and repeated name "FOX".
        t0 = 1797933510  # 2026-12-22T09:58:30Z
        assert kit.iso_utc(t0) == "2026-12-22T09:58:30Z"

        def viewer(sub_id, start, channel, total_out, state="En cours", title="Custom Player"):
            return {
                "id": sub_id,
                "start": start,
                "state": state,
                "hostname": "192.168.1.25",
                "client": "Kodi",
                "title": title,
                "channel": channel,
                "total_out": total_out,
            }

        dvr_sub = {
            "id": 50,
            "start": t0,
            "state": "Running",
            "title": "DVR: Morning News",
            "channel": "BBC News",
            "total_out": 100_000,
        }
        epg_sub = {
            "id": 51,
            "start": t0,
            "state": "Running",
            "title": "epggrab",
            "service": "Raw PID Subscription",
            "total_out": 50_000,
        }
        scan_sub = {
            "id": 52,
            "start": t0,
            "state": "Testing",
            "title": "scan",
            "service": "mux",
            "total_out": 10_000,
        }

        # Poll 0 (09:58:30Z): baseline established, 0 minutes credited.
        acc.observe(
            [viewer(1, t0, "DW English", 1000), viewer(2, t0, "FOX", 1000), dvr_sub, epg_sub, scan_sub],
            directory,
            mono_now=0.0,
            utc_now=float(t0),
        )
        self.assertEqual(acc.unmatched_minutes, 0)

        # Poll 1 (09:59:30Z, +60s): DW English and FOX grow; DVR also grows (must NOT count!).
        dvr_sub_2 = dict(dvr_sub, total_out=900_000)
        acc.observe(
            [viewer(1, t0, "DW English", 500_000), viewer(2, t0, "FOX", 400_000), dvr_sub_2],
            directory,
            mono_now=60.0,
            utc_now=float(t0 + 60),
        )
        self.assertEqual(acc.unmatched_minutes, 1)  # FOX counted locally as unmatched only

        # Poll 2 (10:00:30Z, +60s across 10:00:00Z hour boundary!):
        # 30s goes to 09:00..10:00 (making 90s = 1 whole minute), 30s goes to 10:00..11:00.
        acc.observe(
            [viewer(1, t0, "DW English", 900_000), viewer(2, t0, "FOX", 800_000)],
            directory,
            mono_now=120.0,
            utc_now=float(t0 + 120),
        )
        finished_09 = acc.harvest_finished_hours(float(t0 + 120))
        self.assertEqual(finished_09, [{
            "start": "2026-12-22T09:00:00Z",
            "end": "2026-12-22T10:00:00Z",
            "entries": [{"channel": "DW.de@English", "minutes": 1}],
        }])
        self.assertEqual(acc.unmatched_minutes, 2)

        # Poll 3 (10:01:30Z, +60s): STALLED data (total_out stays 900_000 despite state="Running").
        acc.observe(
            [viewer(1, t0, "DW English", 900_000, state="Running")],
            directory,
            mono_now=180.0,
            utc_now=float(t0 + 180),
        )

        # Poll 4 (10:02:30Z, +60s): data resumes (+60s -> total in 10:00 hour is now 30s + 60s = 90s).
        acc.observe(
            [viewer(1, t0, "DW English", 1_400_000)],
            directory,
            mono_now=240.0,
            utc_now=float(t0 + 240),
        )

        # Poll 5 (10:03:30Z, +60s): TVheadend RESTART! Subscription ID resets to 1 with a new start
        # timestamp and small total_out=2000. Must treat as new baseline (0s credited on this poll).
        new_start = t0 + 290
        acc.observe(
            [viewer(1, new_start, "DW English", 2_000)],
            directory,
            mono_now=300.0,
            utc_now=float(t0 + 300),
        )

        # Poll 6 (10:04:30Z, +60s): post-restart stream grows (+60s -> total in 10:00 hour = 150s = 2 min).
        acc.observe(
            [viewer(1, new_start, "DW English", 300_000)],
            directory,
            mono_now=360.0,
            utc_now=float(t0 + 360),
        )

        # Poll 7 (10:05:30Z, +60s): viewer STOPPED (empty list -> 0s credited).
        acc.observe([], directory, mono_now=420.0, utc_now=float(t0 + 420))

        # At 11:00:00Z, harvest 10:00..11:00 hour: exactly 2 whole minutes on DW.de@English, 0 on BBCNews.uk.
        finished_10 = acc.harvest_finished_hours(float(1797937200 + 3600))
        self.assertEqual(finished_10, [{
            "start": "2026-12-22T10:00:00Z",
            "end": "2026-12-22T11:00:00Z",
            "entries": [{"channel": "DW.de@English", "minutes": 2}],
        }])


class ReportStateAndProtocolTests(unittest.TestCase):
    def test_test_mode_key_retry_after_48h_window_and_refusals(self):
        t_10 = 1797937200  # 2026-12-22T10:00:00Z
        hour_09 = {
            "start": "2026-12-22T09:00:00Z",
            "end": "2026-12-22T10:00:00Z",
            "entries": [{"channel": "DW.de@English", "minutes": 15}],
        }
        expired_hour = {
            "start": "2026-12-20T08:00:00Z",  # > 48 hours before t_10
            "end": "2026-12-20T09:00:00Z",
            "entries": [{"channel": "DW.de@English", "minutes": 30}],
        }

        calls = []

        class FakeReporterClient:
            key_url = kit.REPORT_KEY_URL
            report_url = kit.REPORT_URL
            key_origin = kit.origin(kit.REPORT_KEY_URL)
            report_origin = kit.origin(kit.REPORT_URL)

            def __init__(self, responses):
                self.responses = list(responses)

            def post_json(self, url, _origin, payload):
                calls.append((url, json.loads(json.dumps(payload))))
                return self.responses.pop(0)

        with tempfile.TemporaryDirectory() as tmp:
            state_path = os.path.join(tmp, "settings.json.state")
            mgr = kit.ReportStateManager(state_path, test_mode=True)
            mgr.enqueue_hours([expired_hour, hour_09], t_10)
            # Expired hour (>48h old) must be pruned immediately.
            self.assertEqual(len(mgr.unsent_hours), 1)
            self.assertEqual(mgr.unsent_hours[0]["start"], "2026-12-22T09:00:00Z")

            # 1) Acquire test key (?test=1), then hit 503 Retry-After: 7200 on report POST.
            client = FakeReporterClient([
                (200, {"key": TEST_KEY, "test": True}, {}),
                (503, {"error": {"code": "saving_paused"}}, {"retry-after": "7200"}),
            ])
            self.assertEqual(mgr.send_if_due(client, t_10), "retry_later")
            self.assertEqual(calls[0][0], kit.REPORT_KEY_URL + "?test=1")
            first_report_payload = calls[1][1]
            self.assertEqual(first_report_payload["key"], TEST_KEY)

            # Still inside Retry-After (7200s): 1 hour later must wait and send nothing.
            self.assertEqual(mgr.send_if_due(client, t_10 + 3600), "waiting")
            self.assertEqual(len(calls), 2)

            # 2 hours later (Retry-After elapsed): resends the EXACT unanswered report byte-for-byte.
            client2 = FakeReporterClient([
                (200, {"key": TEST_KEY, "report_id": "id-1", "test": True}, {}),
            ])
            self.assertEqual(mgr.send_if_due(client2, t_10 + 7200), "sent")
            self.assertEqual(calls[2][1], first_report_payload)
            self.assertIsNone(mgr.unanswered)

            # 2) 401 forgets key; 403 blocks permanently and drops queued hours.
            mgr.enqueue_hours([{
                "start": "2026-12-22T12:00:00Z",
                "end": "2026-12-22T13:00:00Z",
                "entries": [{"channel": "DW.de@English", "minutes": 5}],
            }], t_10 + 10800)
            client_401 = FakeReporterClient([(401, {"error": {"code": "invalid_key"}}, {})])
            self.assertEqual(mgr.send_if_due(client_401, t_10 + 10800), "unauthorized")
            self.assertIsNone(mgr.key)

            client_403 = FakeReporterClient([
                (200, {"key": TEST_KEY, "test": True}, {}),
                (403, {"error": {"code": "blocked_key"}}, {}),
            ])
            self.assertEqual(mgr.send_if_due(client_403, t_10 + 14400), "blocked")
            self.assertTrue(mgr.blocked)
            self.assertIsNone(mgr.unanswered)
            self.assertEqual(mgr.unsent_hours, [])


class LocalHttpDigestIntegrationTests(unittest.TestCase):
    """Verify Digest sign-in, pagination, 'check' and 'report' against a real loopback HTTP server."""

    def test_digest_auth_pagination_check_and_report(self):
        username = "tvh_ratings"
        secret = "DigestOnlySecret!42"
        realm = "tvheadend"
        nonce = "dcd98b7102dd2f0e8b11d0f600bfb0c093"
        requests_seen = []

        class TvhHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def _check_digest(self):
                header = self.headers.get("Authorization", "")
                if not header.startswith("Digest "):
                    return False
                ha1 = hashlib.md5(f"{username}:{realm}:{secret}".encode()).hexdigest()
                ha2 = hashlib.md5(f"GET:{self.path}".encode()).hexdigest()
                # Check username and response token.
                if f'username="{username}"' not in header or f'nonce="{nonce}"' not in header:
                    return False
                if "qop=" in header:
                    nc_m = kit.re.search(r"nc=([0-9a-fA-F]+)", header)
                    cnonce_m = kit.re.search(r'cnonce="([^"]+)"', header)
                    if not (nc_m and cnonce_m):
                        return False
                    expected = hashlib.md5(
                        f"{ha1}:{nonce}:{nc_m.group(1)}:{cnonce_m.group(1)}:auth:{ha2}".encode()
                    ).hexdigest()
                else:
                    expected = hashlib.md5(f"{ha1}:{nonce}:{ha2}".encode()).hexdigest()
                return f'response="{expected}"' in header

            def do_GET(self):
                requests_seen.append(self.path)
                if not self._check_digest():
                    self.send_response(401)
                    self.send_header(
                        "WWW-Authenticate",
                        f'Digest realm="{realm}", qop="auth", nonce="{nonce}", opaque="5ccc069c403ebaf9f0171e9517f40e41"',
                    )
                    self.end_headers()
                    return

                if self.path.startswith("/api/mpegts/mux/grid"):
                    body = {"total": 1, "entries": [{"uuid": "m1", "iptv_epgid": "DW.de@English"}]}
                elif self.path.startswith("/api/mpegts/service/grid"):
                    body = {"total": 1, "entries": [{"uuid": "s1", "multiplex_uuid": "m1"}]}
                elif self.path.startswith("/api/channel/grid"):
                    if "start=0&" in self.path:
                        body = {"total": 2, "entries": [{"uuid": "c1", "name": "DW English", "services": ["s1"]}]}
                    else:
                        body = {"total": 2, "entries": [{"uuid": "c2", "name": "No ID", "services": []}]}
                elif self.path == "/api/status/subscriptions":
                    body = {
                        "totalCount": 2,
                        "entries": [
                            {
                                "id": 7,
                                "start": 1000,
                                "state": "Läuft",
                                "hostname": "127.0.0.1",
                                "title": "HTTP",
                                "channel": "DW English",
                                "total_out": 204800,
                            },
                            {
                                "id": 8,
                                "start": 1000,
                                "state": "Läuft",
                                "title": "DVR: Evening Film",
                                "channel": "DW English",
                                "total_out": 999999,
                            },
                        ],
                    }
                else:
                    self.send_response(404)
                    self.end_headers()
                    return

                encoded = json.dumps(body).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), TvhHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            tvh_url = f"http://127.0.0.1:{server.server_address[1]}"
            with tempfile.TemporaryDirectory() as tmp:
                cfg = os.path.join(tmp, "settings.json")
                with patch.object(kit, "read_hidden_password", return_value=secret), contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(
                        kit.main([
                            "setup",
                            "--config", cfg,
                            "--tvheadend", tvh_url,
                            "--username", username,
                            "--reporting", "off",
                        ]),
                        0,
                    )

                out, err = io.StringIO(), io.StringIO()
                with patch.object(kit.BroadcastAtlasReporterClient, "post_json", side_effect=AssertionError("check must send nothing")):
                    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                        self.assertEqual(kit.main(["check", "--config", cfg]), 0)
                check_text = out.getvalue() + err.getvalue()
                self.assertIn("TVheadend sign-in: OK", check_text)
                self.assertIn("1 matched viewer(s)", check_text)
                self.assertIn("1 non-viewer ignored", check_text)
                self.assertIn("DW.de@English", check_text)
                self.assertIn("Nothing was sent.", check_text)
                self.assertIn("Playlist UUIDs are sent as they are", check_text)
                self.assertIn("server drops unknown or non-public channels", check_text)
                self.assertNotIn(secret, check_text)
                self.assertNotIn(username, check_text)

                # Verify 'report' refuses to run while reporting is off in settings.
                err_off = io.StringIO()
                with contextlib.redirect_stderr(err_off):
                    self.assertEqual(kit.main(["report", "--config", cfg]), 1)
                self.assertIn("off in settings", err_off.getvalue())
                self.assertNotIn(secret, err_off.getvalue())

                # Turn reporting on in test mode and run the full report loop across an hour boundary.
                with patch.object(kit, "read_hidden_password", return_value=secret), contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(
                        kit.main([
                            "setup",
                            "--config", cfg,
                            "--tvheadend", tvh_url,
                            "--username", username,
                            "--reporting", "on",
                            "--test-mode", "on",
                        ]),
                        0,
                    )

                posted = []
                # Poll 0 at 09:58:00Z, Poll 1 at 09:59:00Z, Poll 2 at 10:00:00Z -> 2 whole minutes in 09:00..10:00Z!
                base_t = 1797933480  # 2026-12-22T09:58:00Z
                poll_index = [0]

                def dynamic_subs():
                    idx = poll_index[0]
                    return [{
                        "id": 7,
                        "start": 1000,
                        "state": "Läuft",
                        "hostname": "127.0.0.1",
                        "title": "HTTP",
                        "channel": "DW English",
                        "total_out": 100_000 * (idx + 1),
                    }]

                def fake_mono():
                    return float(poll_index[0] * 60)

                def fake_time():
                    return float(base_t + poll_index[0] * 60)

                sleep_ticks = [0]

                def fake_sleep(_sec):
                    sleep_ticks[0] += 1
                    if sleep_ticks[0] % kit.POLL_SECONDS == 0:
                        poll_index[0] += 1

                def fake_post(self_client, url, _expected, payload):
                    posted.append((url, json.loads(json.dumps(payload))))
                    if url.endswith("?test=1"):
                        return 200, {"key": TEST_KEY, "test": True}, {}
                    return 200, {"key": TEST_KEY, "report_id": "r1", "test": True}, {}

                args = kit.build_parser().parse_args(["report", "--config", cfg])
                with patch.object(kit.TvheadendClient, "subscriptions", side_effect=dynamic_subs):
                    with patch.object(kit.BroadcastAtlasReporterClient, "post_json", fake_post):
                        self.assertEqual(
                            kit.run_report(args, max_polls=3, sleep_fn=fake_sleep, mono_fn=fake_mono, time_fn=fake_time),
                            0,
                        )

                self.assertEqual(len(posted), 2)
                self.assertEqual(posted[0][0], kit.REPORT_KEY_URL + "?test=1")
                self.assertEqual(posted[1][0], kit.REPORT_URL)
                self.assertEqual(posted[1][1], {
                    "app": {"name": kit.APP_NAME, "version": kit.VERSION},
                    "period": {"start": "2026-12-22T09:00:00Z", "end": "2026-12-22T10:00:00Z"},
                    "entries": [{"channel": "DW.de@English", "minutes": 2}],
                    "key": TEST_KEY,
                })

                # Single-instance lock refuses a second concurrent reporter on the same settings file.
                with kit.single_instance_lock(kit.lock_path_for(cfg)):
                    with self.assertRaises(kit.KitError) as locked:
                        with kit.single_instance_lock(kit.lock_path_for(cfg)):
                            pass
                    self.assertIn("already running", str(locked.exception))
        finally:
            server.shutdown()
            server.server_close()

    def test_basic_auth_fallback_and_auth_failure_hides_credentials(self):
        expected_auth = "Basic " + base64.b64encode(b"localuser:BasicPass#77").decode("ascii")

        class BasicTvhHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_GET(self):
                if self.headers.get("Authorization") != expected_auth:
                    self.send_response(401)
                    self.send_header("WWW-Authenticate", 'Basic realm="tvheadend"')
                    self.end_headers()
                    self.wfile.write(b"BasicPass#77 wrong")
                    return
                body = json.dumps({"entries": []}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), BasicTvhHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_address[1]}"
            ok_client = kit.TvheadendClient(url, "localuser", "BasicPass#77")
            self.assertEqual(ok_client.subscriptions(), [])

            bad_client = kit.TvheadendClient(url, "localuser", "WrongSecret#88")
            with self.assertRaises(kit.KitError) as err:
                bad_client.subscriptions()
            self.assertNotIn("WrongSecret#88", str(err.exception))
            self.assertNotIn("BasicPass#77", str(err.exception))
        finally:
            server.shutdown()
            server.server_close()

    def test_simultaneous_viewers_and_top_100_caps(self):
        # Two simultaneous viewers on the same channel for a full hour must cap at 60 minutes (never 120),
        # and >100 channels watched in one hour must trim to top 100 sorted by (-minutes, channel).
        matched = {f"Ch {i:03d}": f"Chan{i:03d}.us" for i in range(110)}
        directory = kit.ChannelDirectory(matched=matched, ambiguous=set(), unmatched=set())
        acc = kit.ViewingAccumulator()
        t_start = 1797937200  # 2026-12-22T10:00:00Z

        for step in range(61):
            subs = [
                # Two separate clients watching Ch 000 simultaneously
                {"id": 1, "start": t_start, "hostname": "10.0.0.1", "channel": "Ch 000", "total_out": (step + 1) * 1000},
                {"id": 2, "start": t_start, "hostname": "10.0.0.2", "channel": "Ch 000", "total_out": (step + 1) * 1000},
            ]
            # 109 other channels active for 2 minutes (steps 0..2)
            if step <= 2:
                for i in range(1, 110):
                    subs.append({
                        "id": 100 + i,
                        "start": t_start,
                        "hostname": "10.0.0.3",
                        "channel": f"Ch {i:03d}",
                        "total_out": (step + 1) * 500,
                    })
            acc.observe(subs, directory, mono_now=float(step * 60), utc_now=float(t_start + step * 60))

        ready = acc.harvest_finished_hours(float(t_start + 3600))
        self.assertEqual(len(ready), 1)
        entries = ready[0]["entries"]
        self.assertEqual(len(entries), 100)
        self.assertEqual(entries[0], {"channel": "Chan000.us", "minutes": 60})
        self.assertEqual(entries[1], {"channel": "Chan001.us", "minutes": 2})


if __name__ == "__main__":
    unittest.main()
