#!/usr/bin/python3 -I
"""Tests for monday_mcp.py: how it starts the monday MCP server (read-only mode, token only in the environment).

Run: /usr/bin/python3 -I -B hermes/inbox-monitor/tests/test_monday_mcp.py
"""
import importlib.util, os, subprocess, tempfile, types, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
PATH = os.path.join(os.path.dirname(HERE), "monday_mcp.py")


def load(env):
    old = dict(os.environ)
    os.environ.update(env)
    try:
        spec = importlib.util.spec_from_file_location("monday_mcp_under_test", PATH)
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        return m
    finally:
        os.environ.clear()
        os.environ.update(old)


class Start(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        entry = os.path.join(self.d, "node_modules", "@mondaydotcomorg", "monday-api-mcp", "dist")
        os.makedirs(entry)
        open(os.path.join(entry, "index.js"), "w").close()
        self.node = os.path.join(self.d, "node")
        with open(self.node, "w") as f:
            f.write("#!/bin/sh\n")
        os.chmod(self.node, 0o755)
        self.m = load({"MONDAY_MCP_DIR": self.d, "MONDAY_MCP_NODE": self.node})
        self.calls = []
        self.m.os = types.SimpleNamespace(**{k: getattr(os, k) for k in ("path", "access", "X_OK")},
                                          chdir=lambda p: self.calls.append(("chdir", p)),
                                          execve=lambda *a: self.calls.append(("execve",) + a))

    def run_with(self, token, rc=0):
        self.m.subprocess = types.SimpleNamespace(
            run=lambda *a, **k: subprocess.CompletedProcess(a, rc, stdout=token, stderr=""),
            TimeoutExpired=subprocess.TimeoutExpired)
        self.m.main()

    def test_read_only_with_a_value_and_token_only_in_env(self):
        self.run_with("secret-token\n")
        (_, path), (_, node, argv, env) = self.calls
        self.assertEqual(path, self.d)                      # dotenv never sees Hermes' folder
        self.assertEqual(argv[-2:], ["--read-only", "true"])  # a bare --read-only is ignored by its parser
        self.assertEqual(env["MONDAY_READONLYMODE"], "true")
        self.assertEqual(env["MONDAY_TOKEN"], "secret-token")
        self.assertNotIn("secret-token", " ".join(argv))
        self.assertEqual(set(env), {"MONDAY_TOKEN", "MONDAY_READONLYMODE", "PATH", "HOME", "NODE_ENV"})

    def test_missing_token_never_starts_the_server(self):
        with self.assertRaises(SystemExit):
            self.run_with("", rc=44)
        self.assertEqual(self.calls, [])


if __name__ == "__main__":
    unittest.main()
