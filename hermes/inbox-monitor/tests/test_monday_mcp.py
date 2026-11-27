#!/usr/bin/python3 -I
"""Tests for monday_mcp.py: how it starts the monday MCP server (fixed paths, read-only API mode, the token only on
fd 3, never in argv or the exec environment).

Run: /usr/bin/python3 -I -B hermes/inbox-monitor/tests/test_monday_mcp.py
"""
import importlib.util, os, subprocess, tempfile, types, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
PATH = os.path.join(os.path.dirname(HERE), "monday_mcp.py")


def load():
    spec = importlib.util.spec_from_file_location("monday_mcp_under_test", PATH)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


class Start(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        dist = os.path.join(self.d, "node_modules", "@mondaydotcomorg", "monday-api-mcp", "dist")
        os.makedirs(dist)
        open(os.path.join(dist, "index.js"), "w").close()
        self.preload = os.path.join(self.d, "preload.cjs")
        open(self.preload, "w").close()
        self.node = os.path.join(self.d, "node")
        with open(self.node, "w") as f:
            f.write("#!/bin/sh\n")
        os.chmod(self.node, 0o755)
        self.m = load()
        self.m.INSTALL, self.m.NODE, self.m.PRELOAD, self.m.WORKDIR = self.d, self.node, self.preload, "/usr"
        self.m.ENTRY = os.path.join(dist, "index.js")
        self.calls, self.pipe = [], {}

        def pipe():
            return 7, 8

        def write(fd, data):
            self.pipe[fd] = data
            return len(data)
        self.m.os = types.SimpleNamespace(
            path=os.path, access=os.access, X_OK=os.X_OK, expanduser=os.path.expanduser,
            pipe=pipe, write=write, close=lambda fd: self.calls.append(("close", fd)),
            dup2=lambda a, b: self.calls.append(("dup2", a, b)),
            set_inheritable=lambda fd, v: self.calls.append(("inheritable", fd, v)),
            chdir=lambda p: self.calls.append(("chdir", p)),
            execve=lambda *a: self.calls.append(("execve",) + a))

    def run_with(self, token, rc=0):
        self.m.subprocess = types.SimpleNamespace(
            run=lambda *a, **k: subprocess.CompletedProcess(a, rc, stdout=token, stderr=""),
            TimeoutExpired=subprocess.TimeoutExpired)
        self.m.main()

    def test_token_goes_on_fd_3_only(self):
        self.run_with("secret-token\n")
        self.assertEqual(self.pipe, {8: b"secret-token"})
        self.assertIn(("dup2", 7, 3), self.calls)
        self.assertIn(("inheritable", 3, True), self.calls)
        self.assertIn(("chdir", "/usr"), self.calls)
        _, node, argv, env = [c for c in self.calls if c[0] == "execve"][0]
        self.assertEqual(argv[:5], [self.node, "--disable-sigusr1", "--require", self.preload, self.m.ENTRY])
        self.assertEqual(argv[5:], ["--read-only", "true", "--mode", "api", "--enable-dynamic-api-tools", "false"])
        self.assertEqual(env["HOME"], "/usr")  # the read-only work folder, not the user's home
        self.assertNotIn("secret-token", " ".join(argv) + " ".join(env.values()))
        self.assertNotIn("MONDAY_TOKEN", env)
        self.assertEqual(env["MONDAY_READONLYMODE"], "true")
        self.assertEqual(env["MONDAY_API_ENDPOINT"], "https://api.monday.com/v2")

    def test_environment_cant_redirect_it(self):
        os.environ["MONDAY_MCP_NODE"] = "/usr/bin/env"
        try:
            self.run_with("t")
        finally:
            del os.environ["MONDAY_MCP_NODE"]
        _, node, _, _ = [c for c in self.calls if c[0] == "execve"][0]
        self.assertEqual(node, self.node)

    def test_repo_copy_refuses_to_run(self):
        m = load()
        with self.assertRaises(SystemExit):
            m.main()

    def test_missing_token_never_starts_the_server(self):
        with self.assertRaises(SystemExit):
            self.run_with("", rc=44)
        self.assertEqual([c for c in self.calls if c[0] == "execve"], [])


if __name__ == "__main__":
    unittest.main()
