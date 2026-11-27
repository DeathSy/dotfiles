#!/usr/bin/python3 -I
"""Tests for hermes-config-check's cron-job check: the block runs by itself with fake globals.

Run: /usr/bin/python3 -I -B nixpkgs/home-manager/ai/tests/test_hermes_config_check_cron.py
"""
import json, os, shutil, tempfile, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(os.path.dirname(HERE), "hermes-config-check.py")) as f:
    SRC = f.read()
BLOCK = SRC[SRC.index("# ── cron jobs"):SRC.index("# ── runtime")]
CFG = {"mcp_servers": {"inbox": {}, "personal": {}, "monday": {}}}


class CronJobs(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        os.makedirs(os.path.join(self.home, "cron"))

    def tearDown(self):
        shutil.rmtree(self.home)

    def problems(self, jobs, cfg=CFG):
        with open(os.path.join(self.home, "cron", "jobs.json"), "w") as f:
            json.dump({"jobs": jobs}, f)
        ns = {"os": os, "json": json, "home": self.home, "cfg": cfg, "problems": [],
              "spec": {"chat_only_servers": ["monday"]}}
        exec(BLOCK, ns)
        return ns["problems"]

    def test_native_only_list_is_reported(self):
        out = self.problems([{"name": "iso-docs-sync", "enabled_toolsets": ["terminal", "file"]}])
        self.assertEqual(len(out), 1)
        self.assertIn("iso-docs-sync", out[0])

    def test_lists_naming_a_server_or_no_mcp_are_fine(self):
        self.assertEqual(self.problems([
            {"name": "a", "enabled_toolsets": ["mcp-inbox"]},
            {"name": "b", "enabled_toolsets": ["terminal", "no_mcp"]},
            {"name": "c", "enabled_toolsets": ["personal", "file"]},
            {"name": "d", "enabled_toolsets": None},
            {"name": "e", "no_agent": True, "enabled_toolsets": ["terminal"]},
            {"name": "f", "enabled": False, "enabled_toolsets": ["terminal"]},
        ]), [])

    def test_missing_jobs_file_is_quiet(self):
        ns = {"os": os, "json": json, "home": self.home, "cfg": CFG, "problems": [], "spec": {}}
        exec(BLOCK, ns)
        self.assertEqual(ns["problems"], [])

    def test_unreadable_jobs_file_is_reported(self):
        with open(os.path.join(self.home, "cron", "jobs.json"), "w") as f:
            f.write("{not json")
        ns = {"os": os, "json": json, "home": self.home, "cfg": CFG, "problems": [], "spec": {}}
        exec(BLOCK, ns)
        self.assertEqual(len(ns["problems"]), 1)

    def test_string_toolsets_are_reported(self):
        out = self.problems([{"name": "s", "enabled_toolsets": "terminal"}])
        self.assertEqual(len(out), 1)
        self.assertIn("string", out[0])

    def test_job_naming_monday_is_reported(self):
        for toolsets in (["mcp-monday"], ["monday", "terminal"]):
            out = self.problems([{"name": "x", "enabled_toolsets": toolsets}])
            self.assertEqual(len(out), 1, toolsets)
            self.assertIn("chat-only", out[0])


if __name__ == "__main__":
    unittest.main()
