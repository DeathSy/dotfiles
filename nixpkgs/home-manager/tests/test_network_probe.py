#!/usr/bin/python3 -I
"""Offline tests for network-probe.py's provider lookup and rendering.

Run: /usr/bin/python3 -I -B nixpkgs/home-manager/tests/test_network_probe.py
"""

import contextlib
import importlib.util
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parent.parent / "network-probe.py"
_spec = importlib.util.spec_from_file_location("network_probe", SCRIPT)
mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mod)

TRACE_BODY = "ip=1.2.3.4\nloc=BKK\nts=1700000000.000\n"
ORIGIN_BODY = '"131445 | 1.2.3.0/24 | TH | apnic | 2011-06-29"\n'
ASNAME_BODY = '"131445 | TH | apnic | 2011-06-29 | AIS3G-2100-AS-AP - Advance Wireless Network, TH"\n'
GATEWAY = "192.168.1.1"


def cp(stdout="", stderr="", rc=0):
    return subprocess.CompletedProcess(args=[], returncode=rc, stdout=stdout, stderr=stderr)


def make_run(trace_body=TRACE_BODY, trace_rc=0, origin_body=ORIGIN_BODY, origin_rc=0,
             asname_body=ASNAME_BODY, asname_rc=0):
    """A subprocess.run fake for the provider lookup, recording every command."""
    calls = []

    def run(cmd, **kwargs):
        calls.append(list(cmd))
        if cmd[0] == mod.CURL and any("cdn-cgi/trace" in part for part in cmd):
            if trace_rc != 0:
                return cp(stderr="curl: boom", rc=trace_rc)
            return cp(stdout=trace_body)
        if cmd[0] == mod.DIG:
            host = cmd[-1]
            if host.endswith(".origin.asn.cymru.com"):
                return cp(stdout=origin_body if origin_rc == 0 else "", rc=origin_rc)
            return cp(stdout=asname_body if asname_rc == 0 else "", rc=asname_rc)
        return cp(rc=1)

    return run, calls


def cymru_calls(calls):
    """The dig commands of a recorded run that target Team Cymru."""
    return [cmd for cmd in calls if cmd[0] == mod.DIG and "cymru.com" in cmd[-1]]


class TestTrace(unittest.TestCase):
    def test_good(self):
        run, _ = make_run()
        with mock.patch.object(mod.subprocess, "run", run):
            ip, err = mod.get_public_ip("en0")
        self.assertEqual(ip, "1.2.3.4")
        self.assertIsNone(err)

    def test_missing_ip_line(self):
        run, _ = make_run(trace_body="loc=BKK\nts=1\n")
        with mock.patch.object(mod.subprocess, "run", run):
            ip, err = mod.get_public_ip("en0")
        self.assertIsNone(ip)
        self.assertIsNotNone(err)

    def test_ipv6_rejected(self):
        run, _ = make_run(trace_body="ip=2001:db8::1\n")
        with mock.patch.object(mod.subprocess, "run", run):
            ip, err = mod.get_public_ip("en0")
        self.assertIsNone(ip)
        self.assertIn("IPv4", err)

    def test_curl_failure(self):
        run, _ = make_run(trace_rc=28)
        with mock.patch.object(mod.subprocess, "run", run):
            ip, err = mod.get_public_ip("en0")
        self.assertIsNone(ip)
        self.assertIn("28", err)


class TestCymru(unittest.TestCase):
    def test_good(self):
        run, calls = make_run()
        with mock.patch.object(mod.subprocess, "run", run):
            asn, as_name, err = mod.lookup_asn("1.2.3.4")
        self.assertEqual(asn, 131445)
        self.assertEqual(as_name, "AIS3G-2100-AS-AP - Advance Wireless Network")
        self.assertIsNone(err)
        hosts = [cmd[-1] for cmd in calls]
        self.assertIn("4.3.2.1.origin.asn.cymru.com", hosts)
        self.assertIn("AS131445.asn.cymru.com", hosts)

    def test_multi_asn_field_uses_first(self):
        run, _ = make_run(origin_body='"131445 99999 | 1.2.3.0/24 | TH | apnic | 2011-06-29"\n')
        with mock.patch.object(mod.subprocess, "run", run):
            asn, _, err = mod.lookup_asn("1.2.3.4")
        self.assertEqual(asn, 131445)
        self.assertIsNone(err)

    def test_non_numeric_asn_is_error(self):
        run, _ = make_run(origin_body='"AS131445 | 1.2.3.0/24 | TH | apnic | 2011-06-29"\n')
        with mock.patch.object(mod.subprocess, "run", run):
            asn, _, err = mod.lookup_asn("1.2.3.4")
        self.assertIsNone(asn)
        self.assertIsNotNone(err)

    def test_second_query_failure_keeps_asn(self):
        run, _ = make_run(asname_rc=9)
        with mock.patch.object(mod.subprocess, "run", run):
            asn, as_name, err = mod.lookup_asn("1.2.3.4")
        self.assertEqual(asn, 131445)
        self.assertEqual(as_name, "")
        self.assertIsNone(err)

    def test_gateway_is_used_for_both_queries(self):
        run, calls = make_run()
        with mock.patch.object(mod.subprocess, "run", run):
            asn, _, err = mod.lookup_asn("1.2.3.4", GATEWAY)
        self.assertEqual(asn, 131445)
        self.assertIsNone(err)
        queries = cymru_calls(calls)
        self.assertEqual(len(queries), 2)
        for cmd in queries:
            self.assertIn(f"@{GATEWAY}", cmd)

    def test_no_gateway_keeps_system_resolver(self):
        run, calls = make_run()
        with mock.patch.object(mod.subprocess, "run", run):
            asn, _, err = mod.lookup_asn("1.2.3.4")
        self.assertEqual(asn, 131445)
        self.assertIsNone(err)
        for cmd in cymru_calls(calls):
            self.assertFalse(any(part.startswith("@") for part in cmd))

    def test_dig_comment_lines_are_skipped(self):
        run, _ = make_run(origin_body=";; Truncated, retrying\n\"99999 | 1.2.3.0/24 | TH | apnic | 2011-06-29\"\n",
                          asname_body=";; warning line\n\"99999 | TH | apnic | 2011-06-29 | Some Net, TH\"\n")
        with mock.patch.object(mod.subprocess, "run", run):
            asn, as_name, err = mod.lookup_asn("1.2.3.4")
        self.assertEqual(asn, 99999)
        self.assertEqual(as_name, "Some Net")
        self.assertIsNone(err)

    def test_two_origin_lines_longest_prefix_wins_first_order(self):
        run, _ = make_run(origin_body='"45430 | 203.0.112.0/20 | TH | apnic | 2010-11-25"\n'
                                      '"131445 | 203.0.113.0/24 | TH | apnic | 2010-11-25"\n')
        with mock.patch.object(mod.subprocess, "run", run):
            asn, _, err = mod.lookup_asn("203.0.113.5")
        self.assertEqual(asn, 131445)
        self.assertIsNone(err)

    def test_two_origin_lines_longest_prefix_wins_second_order(self):
        run, _ = make_run(origin_body='"131445 | 203.0.113.0/24 | TH | apnic | 2010-11-25"\n'
                                      '"45430 | 203.0.112.0/20 | TH | apnic | 2010-11-25"\n')
        with mock.patch.object(mod.subprocess, "run", run):
            asn, _, err = mod.lookup_asn("203.0.113.5")
        self.assertEqual(asn, 131445)
        self.assertIsNone(err)

    def test_equal_prefix_lengths_first_line_wins(self):
        run, _ = make_run(origin_body='"45430 | 203.0.112.0/20 | TH | apnic | 2010-11-25"\n'
                                      '"131445 | 203.0.113.0/20 | TH | apnic | 2010-11-25"\n')
        with mock.patch.object(mod.subprocess, "run", run):
            asn, _, err = mod.lookup_asn("203.0.113.5")
        self.assertEqual(asn, 45430)
        self.assertIsNone(err)

    def test_unparsable_prefix_falls_back_to_first_line(self):
        run, _ = make_run(origin_body='"45430 | not-a-prefix | TH | apnic | 2010-11-25"\n'
                                      '"131445 | also-bad | TH | apnic | 2010-11-25"\n')
        with mock.patch.object(mod.subprocess, "run", run):
            asn, _, err = mod.lookup_asn("203.0.113.5")
        self.assertEqual(asn, 45430)
        self.assertIsNone(err)

    def test_cymru_digs_use_tries_2(self):
        run, calls = make_run()
        with mock.patch.object(mod.subprocess, "run", run):
            asn, _, err = mod.lookup_asn("1.2.3.4")
        self.assertEqual(asn, 131445)
        self.assertIsNone(err)
        queries = cymru_calls(calls)
        self.assertEqual(len(queries), 2)
        for cmd in queries:
            self.assertIn("+tries=2", cmd)
            self.assertIn("+time=2", cmd)

    def test_only_comment_lines_is_no_answer(self):
        run, _ = make_run(origin_body=";; connection timed out; no servers could be reached\n")
        with mock.patch.object(mod.subprocess, "run", run):
            asn, _, err = mod.lookup_asn("1.2.3.4")
        self.assertIsNone(asn)
        self.assertIsNotNone(err)


class TestCache(unittest.TestCase):
    def test_same_ip_no_dig_new_ip_redig(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_path = str(Path(tmp) / "state" / "provider.json")
            run, calls = make_run()
            with mock.patch.object(mod.subprocess, "run", run):
                info, ok, err = mod.resolve_provider("en0", GATEWAY, state_path)
            self.assertTrue(ok)
            self.assertIsNone(err)
            self.assertEqual(info["provider"], "AIS")
            dig_count = sum(1 for c in calls if c[0] == mod.DIG)
            self.assertEqual(dig_count, 2)
            saved = json.loads(Path(state_path).read_text())
            self.assertEqual(saved["asn"], 131445)
            self.assertEqual(saved["provider"], "AIS")

            calls.clear()
            with mock.patch.object(mod.subprocess, "run", run):
                info, ok, err = mod.resolve_provider("en0", GATEWAY, state_path)
            self.assertTrue(ok)
            self.assertEqual(info["provider"], "AIS")
            self.assertEqual([c for c in calls if c[0] == mod.DIG], [])

            run2, calls2 = make_run(trace_body="ip=5.6.7.8\n", asname_body=ASNAME_BODY)
            with mock.patch.object(mod.subprocess, "run", run2):
                info, ok, err = mod.resolve_provider("en0", GATEWAY, state_path)
            self.assertTrue(ok)
            self.assertEqual(info["provider"], "AIS")
            self.assertEqual(sum(1 for c in calls2 if c[0] == mod.DIG), 2)
            saved = json.loads(Path(state_path).read_text())
            self.assertEqual(saved["ip"], "5.6.7.8")

    def test_outage_keeps_cached_provider(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_path = str(Path(tmp) / "provider.json")
            mod.write_state(state_path, {"ip": "1.2.3.4", "asn": 131445,
                                         "as_name": "AIS3G-2100-AS-AP - Advance Wireless Network",
                                         "provider": "AIS"})
            run, _ = make_run(trace_rc=28)
            with mock.patch.object(mod.subprocess, "run", run):
                info, ok, err = mod.resolve_provider("en0", GATEWAY, state_path)
            self.assertFalse(ok)
            self.assertIsNotNone(err)
            self.assertEqual(info["provider"], "AIS")
            text = mod.render({name: (False, None) for name in mod.PROBES},
                              1700000000, provider=info, provider_ok=ok)
            self.assertIn('network_wan_provider_info{asn="131445",provider="AIS"', text)
            self.assertIn("network_wan_provider_lookup_success 0\n", text)

    def test_write_state_failure_still_returns_info(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_path = str(Path(tmp) / "provider.json")
            run, _ = make_run()
            stderr = io.StringIO()
            with mock.patch.object(mod.subprocess, "run", run), \
                    mock.patch.object(mod, "write_state", side_effect=OSError("disk full")), \
                    contextlib.redirect_stderr(stderr):
                info, ok, err = mod.resolve_provider("en0", GATEWAY, state_path)
            self.assertTrue(ok)
            self.assertIsNone(err)
            self.assertEqual(info, {"ip": "1.2.3.4", "asn": 131445,
                                    "as_name": "AIS3G-2100-AS-AP - Advance Wireless Network",
                                    "provider": "AIS"})
            self.assertIn("disk full", stderr.getvalue())

    def test_cache_hit_recomputes_stale_provider_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_path = str(Path(tmp) / "provider.json")
            mod.write_state(state_path, {"ip": "1.2.3.4", "asn": 45430,
                                         "as_name": "TOT-public", "provider": "Stale Old Name"})
            run, calls = make_run()
            with mock.patch.object(mod.subprocess, "run", run):
                info, ok, err = mod.resolve_provider("en0", GATEWAY, state_path)
            self.assertTrue(ok)
            self.assertIsNone(err)
            self.assertEqual(info["provider"], "AIS")
            self.assertEqual([c for c in calls if c[0] == mod.DIG], [])

    def test_cache_hit_empty_as_name_retries_only_as_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_path = str(Path(tmp) / "provider.json")
            mod.write_state(state_path, {"ip": "1.2.3.4", "asn": 131445,
                                         "as_name": "", "provider": "AS131445"})
            run, calls = make_run()
            with mock.patch.object(mod.subprocess, "run", run):
                info, ok, err = mod.resolve_provider("en0", GATEWAY, state_path)
            self.assertTrue(ok)
            self.assertIsNone(err)
            digs = [c for c in calls if c[0] == mod.DIG]
            self.assertEqual(len(digs), 1)
            self.assertEqual(digs[0][-1], "AS131445.asn.cymru.com")
            self.assertEqual(info["as_name"], "AIS3G-2100-AS-AP - Advance Wireless Network")
            self.assertEqual(info["provider"], "AIS")
            saved = json.loads(Path(state_path).read_text())
            self.assertEqual(saved["as_name"], "AIS3G-2100-AS-AP - Advance Wireless Network")
            self.assertEqual(saved["provider"], "AIS")

    def test_cache_hit_empty_as_name_still_succeeds_when_name_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_path = str(Path(tmp) / "provider.json")
            mod.write_state(state_path, {"ip": "1.2.3.4", "asn": 131445,
                                         "as_name": "", "provider": "AS131445"})
            run, calls = make_run(asname_rc=9)
            with mock.patch.object(mod.subprocess, "run", run):
                info, ok, err = mod.resolve_provider("en0", GATEWAY, state_path)
            self.assertTrue(ok)
            self.assertIsNone(err)
            self.assertEqual(info["provider"], "AIS")
            digs = [c for c in calls if c[0] == mod.DIG]
            self.assertEqual([c[-1] for c in digs], ["AS131445.asn.cymru.com"])

    def test_cache_hit_non_empty_as_name_no_dig(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_path = str(Path(tmp) / "provider.json")
            mod.write_state(state_path, {"ip": "1.2.3.4", "asn": 131445,
                                         "as_name": "AIS3G-2100-AS-AP - Advance Wireless Network",
                                         "provider": "AIS"})
            run, calls = make_run()
            with mock.patch.object(mod.subprocess, "run", run):
                info, ok, err = mod.resolve_provider("en0", GATEWAY, state_path)
            self.assertTrue(ok)
            self.assertEqual(info["provider"], "AIS")
            self.assertEqual([c for c in calls if c[0] == mod.DIG], [])

    def test_broken_state_file_is_ignored(self):
        for broken in ({"foo": 1},
                       {"ip": "1.2.3.4", "asn": "131445", "as_name": "x"},
                       {"ip": "1.2.3.4", "asn": True, "as_name": "x"},
                       {"ip": "1.2.3.4", "asn": 131445, "as_name": 42},
                       {"ip": 1, "asn": 131445, "as_name": "x"}):
            with tempfile.TemporaryDirectory() as tmp:
                state_path = str(Path(tmp) / "provider.json")
                mod.write_state(state_path, broken)
                self.assertEqual(mod.read_state(state_path), {})
                run, calls = make_run()
                with mock.patch.object(mod.subprocess, "run", run):
                    info, ok, err = mod.resolve_provider("en0", GATEWAY, state_path)
                self.assertTrue(ok)
                self.assertIsNone(err)
                self.assertEqual(info["provider"], "AIS")
                self.assertEqual(sum(1 for c in calls if c[0] == mod.DIG), 2)

    def test_read_state_expanduser(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ, {"HOME": tmp}):
            state_path = "~/provider.json"
            mod.write_state(state_path, {"ip": "1.2.3.4", "asn": 131445,
                                         "as_name": "AIS3G-2100-AS-AP - Advance Wireless Network",
                                         "provider": "AIS"})
            self.assertEqual(mod.read_state(state_path)["asn"], 131445)


class TestUnknownAsn(unittest.TestCase):
    def test_falls_back_to_as_name_then_as_number(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_path = str(Path(tmp) / "provider.json")
            run, _ = make_run(origin_body='"99999 | 1.2.3.0/24 | TH | apnic | 2011-06-29"\n',
                              asname_body='"99999 | TH | apnic | 2011-06-29 | Some Unknown Net, TH"\n')
            with mock.patch.object(mod.subprocess, "run", run):
                info, ok, _ = mod.resolve_provider("en0", GATEWAY, state_path)
            self.assertTrue(ok)
            self.assertEqual(info["provider"], "Some Unknown Net")

            run2, _ = make_run(origin_body='"99999 | 1.2.3.0/24 | TH | apnic | 2011-06-29"\n',
                               asname_rc=9)
            with mock.patch.object(mod.subprocess, "run", run2):
                info, ok, _ = mod.resolve_provider("en0", GATEWAY, None)
            self.assertTrue(ok)
            self.assertEqual(info["provider"], "AS99999")


class TestRender(unittest.TestCase):
    RESULTS = {
        "router": (True, 0.004),
        "internet": (True, 0.012),
        "dns": (True, 0.020),
        "https": (False, None),
    }

    def test_label_escaping_and_cut(self):
        provider = {"asn": 131445, "provider": 'AI"S', "as_name": 'back\\slash "quoted"\n' + "A" * 200}
        text = mod.render(self.RESULTS, 1700000000, provider=provider, provider_ok=True)
        self.assertIn('provider="AI\\"S"', text)
        prefix = 'back\\\\slash \\"quoted\\"\\n'  # the escaped 18-char start of as_name
        self.assertIn(prefix + "A" * (100 - len("back\\slash \"quoted\"\n")) + '"} 1', text)
        self.assertNotIn("A" * (100 - len("back\\slash \"quoted\"\n") + 1), text)
        self.assertIn("network_wan_provider_lookup_success 1\n", text)

    def test_no_provider_emits_only_lookup_success(self):
        text = mod.render(self.RESULTS, 1700000000, provider=None, provider_ok=False)
        self.assertNotIn("network_wan_provider_info", text)
        self.assertIn("network_wan_provider_lookup_success 0\n", text)

    def test_existing_metrics_unchanged(self):
        text = mod.render(self.RESULTS, 1700000000, provider=None, provider_ok=False)
        self.assertIn("# HELP network_probe_success Whether the network probe succeeded (1) or failed (0).", text)
        self.assertIn("# TYPE network_probe_success gauge", text)
        self.assertIn('network_probe_success{probe="router"} 1', text)
        self.assertIn('network_probe_success{probe="internet"} 1', text)
        self.assertIn('network_probe_success{probe="dns"} 1', text)
        self.assertIn('network_probe_success{probe="https"} 0', text)
        self.assertIn("network_probe_duration_seconds{probe=\"router\"} 0.004000", text)
        self.assertIn("network_probe_duration_seconds{probe=\"internet\"} 0.012000", text)
        self.assertIn("network_probe_duration_seconds{probe=\"dns\"} 0.020000", text)
        self.assertNotIn("network_probe_duration_seconds{probe=\"https\"}", text)
        self.assertIn("network_probe_last_run_seconds 1700000000", text)
        for family in ("network_probe_success", "network_probe_duration_seconds",
                       "network_probe_last_run_seconds"):
            self.assertIn(f"# HELP {family} ", text)
            self.assertIn(f"# TYPE {family} gauge", text)


if __name__ == "__main__":
    unittest.main()