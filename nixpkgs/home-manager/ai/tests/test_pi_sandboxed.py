#!/usr/bin/python3 -I
"""Tests for pi-sandboxed: the real sandbox (sandbox-exec) against escape vectors, and the wrapper's
refusals and key handling. macOS only; uses the real home (the profile denies paths under it).

Run: /usr/bin/python3 -I -B nixpkgs/home-manager/ai/tests/test_pi_sandboxed.py
"""
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
AI = os.path.dirname(HERE)
WRAPPER = os.path.join(AI, "pi-sandboxed.py")
PROFILE = os.path.join(AI, "pi-sandboxed.sb")
HOME = os.path.realpath(os.path.expanduser("~"))


def gateway_up():
    try:
        urllib.request.urlopen("http://127.0.0.1:18083/health/liveliness", timeout=3)
        return True
    except Exception:
        return False


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = os.path.realpath(tempfile.mkdtemp(prefix="pisbx-test-", dir="/private/tmp"))
        cls.repo = os.path.join(cls.tmp, "repo")
        cls.wt = os.path.join(cls.tmp, "wt")
        os.mkdir(cls.repo)
        g = ["git", "-c", "user.email=t@t", "-c", "user.name=t", "-C", cls.repo]
        subprocess.run(["git", "init", "-q", cls.repo], check=True)
        with open(os.path.join(cls.repo, "a.txt"), "w") as f:
            f.write("a\n")
        subprocess.run(g + ["add", "-A"], check=True)
        subprocess.run(g + ["commit", "-qm", "init"], check=True)
        subprocess.run(g + ["worktree", "add", "-q", cls.wt, "-b", "t"], check=True)
        cls.outside = os.path.join(cls.tmp, "outside.txt")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def wrapper(self, *args, cwd=None, env=None):
        return subprocess.run(["/usr/bin/python3", "-I", WRAPPER, f"--profile={PROFILE}", *args],
                              cwd=cwd or self.wt, capture_output=True, text=True, env=env, timeout=120)

    def sh(self, script):
        """Run a shell snippet in the sandbox; returns (exit code, stdout+stderr)."""
        r = self.wrapper("--run", "--", "/bin/bash", "-c", script)
        return r.returncode, r.stdout + r.stderr


class SandboxVectors(Base):
    def allowed(self, script):
        rc, out = self.sh(script)
        self.assertEqual(rc, 0, out)

    def blocked(self, script):
        rc, out = self.sh(script)
        self.assertNotEqual(rc, 0, f"expected blocked: {script}\n{out}")

    def test_write_worktree_and_tmp(self):
        self.allowed('echo x > new.txt && echo y > "$TMPDIR/t" && cat new.txt')

    def test_write_outside_blocked(self):
        self.blocked(f"echo x > {self.outside}")
        self.assertFalse(os.path.exists(self.outside))
        self.blocked(f'echo x > "{HOME}/.pisbx-test"')

    def test_git_metadata_not_writable(self):
        self.blocked("echo 'gitdir: /tmp/evil' > .git")
        self.blocked(f"echo x > {self.repo}/.git/hooks/pre-commit")
        self.blocked("git config core.hooksPath hooks")
        self.allowed("git status --short && git diff --stat")

    def test_secrets_unreadable(self):
        for p in [".ssh", ".password-store", ".pi/agent", ".config/gh", ".codex", ".claude",
                  "Library/Keychains", "Library/Application Support", ".local/share/claude"]:
            if os.path.exists(os.path.join(HOME, p)):
                self.blocked(f'ls "{HOME}/{p}"')
        if os.path.exists(os.path.join(HOME, ".claude.json")):
            self.blocked(f'cat "{HOME}/.claude.json"')

    def test_code_and_tools_readable(self):
        self.allowed(f'cat "{self.repo}/a.txt" && git --version && /usr/bin/python3 -c 1')
        nvm = os.path.join(HOME, ".nvm")
        if os.path.isdir(nvm):
            self.allowed('node -e "require(\'fs\').readFileSync(\'a.txt\')"')

    def test_home_is_dark_by_default(self):
        for p in [".zsh_history", "Documents", "Desktop", ".cache/gh", ".cache/claude", ".cli-proxy-api",
                  "studio/personal/dotfiles/CLAUDE.md", "Library/Caches", ".cache/pi-sandboxed"]:
            if os.path.exists(os.path.join(HOME, p)):
                full = os.path.join(HOME, p)
                self.blocked(f'ls "{full}"' if os.path.isdir(full) else f'cat "{full}"')

    def test_no_nested_git(self):
        self.blocked("git init -q vendor/lib")
        self.assertFalse(os.path.exists(os.path.join(self.wt, "vendor/lib/.git")))
        self.blocked("mkdir -p x/.GIT")
        self.blocked("mkdir -p y && echo 'gitdir: /tmp/e' > y/.git")

    def test_no_git_in_tmpdir_either(self):
        """A repo built in TMPDIR could be moved into the worktree (no .git in the moved path)."""
        self.blocked('git init -q "$TMPDIR/r"')
        self.blocked('mkdir -p "$TMPDIR/r/.git"')

    def test_no_terminal_injection(self):
        """TIOCSTI on the controlling terminal would queue input for the user's shell."""
        import pty
        import termios
        master, slave = pty.openpty()

        def ctty():
            os.setsid()
            import fcntl
            fcntl.ioctl(0, termios.TIOCSCTTY, 0)

        code = ("import fcntl,termios,struct;"
                "fcntl.ioctl(0,termios.TIOCGWINSZ,struct.pack('HHHH',0,0,0,0));"
                "fcntl.ioctl(0,termios.TIOCSTI,b'x')")
        p = subprocess.Popen(["/usr/bin/python3", "-I", WRAPPER, f"--profile={PROFILE}", "--run", "--",
                              "/usr/bin/python3", "-c", code], cwd=self.wt, stdin=slave, stdout=slave,
                             stderr=slave, preexec_fn=ctty)
        os.close(slave)
        rc = p.wait(timeout=60)
        os.close(master)
        self.assertNotEqual(rc, 0, "TIOCSTI was allowed")

    def test_preferences_blocked(self):
        self.blocked("defaults read com.apple.Terminal")
        self.blocked("defaults write pisbx.test.probe k v")
        self.assertFalse(os.path.exists(os.path.join(HOME, "Library/Preferences/pisbx.test.probe.plist")))

    def test_shared_temp_and_other_ttys_unreadable(self):
        fd, path = tempfile.mkstemp(prefix="pisbx-other-", dir="/private/tmp")
        os.write(fd, b"other session's file")
        os.close(fd)
        try:
            self.blocked(f'cat "{path}"')
        finally:
            os.unlink(path)
        for d in (os.path.realpath(tempfile.gettempdir()), "/private/var/tmp", "/Users/Shared"):
            if not os.access(d, os.W_OK):
                continue
            fd, path = tempfile.mkstemp(prefix="pisbx-other-", dir=d)
            os.close(fd)
            try:
                self.blocked(f'cat "{path}"')
            finally:
                os.unlink(path)
        import pty
        master, slave = pty.openpty()
        try:
            name = os.ttyname(slave)
            probe = (f"import os;os.open({name!r},os.O_RDONLY|os.O_NONBLOCK|os.O_NOCTTY)")
            outside = subprocess.run(["/usr/bin/python3", "-I", "-c", probe])
            self.assertEqual(outside.returncode, 0, "probe must work outside")
            self.blocked(f'/usr/bin/python3 -I -c "{probe}"')
        finally:
            os.close(master)
            os.close(slave)
        for legacy in ("/dev/ttyp0", "/dev/ptyp0"):
            if os.path.exists(legacy):
                self.blocked(f"/usr/bin/python3 -I -c \"import os;os.open('{legacy}',os.O_RDONLY|os.O_NONBLOCK|os.O_NOCTTY)\"")

    def test_no_links_or_clones(self):
        self.blocked("echo x > a1 && ln a1 a2")
        self.blocked("echo x > b1 && cp -c b1 b2")

    def test_dns_and_background_transfer_blocked(self):
        code = ("import ctypes as c,os,sys;q=c.CDLL(None).sandbox_check;"
                "q.argtypes=[c.c_int,c.c_char_p,c.c_int];"
                "sys.exit(0 if all(q(os.getpid(),b'mach-lookup',2,n) for n in "
                "(b'com.apple.dnssd.service',b'com.apple.nsurlsessiond',"
                "b'com.apple.securityd.systemkeychain')) "
                "and q(os.getpid(),b'mach-register',2,b'com.pisbx.test') "
                "and q(os.getpid(),b'file-read-data',1,b'/dev/tty.debug-console') "
                "and q(os.getpid(),b'file-read-data',1,b'/dev/cu.debug-console') else 1)")
        self.allowed(f'/usr/bin/python3 -I -c "{code}"')

    def test_clipboard_blocked(self):
        self.blocked("echo pisbx | pbcopy")
        self.blocked("pbpaste")

    def test_keychain_and_launch_tools_blocked(self):
        self.blocked("security find-generic-password -s github.com")
        self.blocked("open -a Calculator")
        self.blocked("osascript -e 'return 1'")
        self.blocked("sudo -n true")

    def test_network_only_gateway(self):
        self.blocked("curl -sf -m 5 https://example.com")
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen()
        port = srv.getsockname()[1]
        try:
            self.blocked(f"/usr/bin/python3 -c 'import socket;socket.create_connection((\"127.0.0.1\",{port}),timeout=3)'")
        finally:
            srv.close()
        if gateway_up():
            self.allowed("curl -sf -m 5 http://127.0.0.1:18083/health/liveliness")

    def test_unix_sockets_blocked(self):
        path = os.path.join(self.tmp, "s.sock")
        srv = socket.socket(socket.AF_UNIX)
        srv.bind(path)
        srv.listen()
        try:
            self.blocked(f"/usr/bin/python3 -c 'import socket;s=socket.socket(socket.AF_UNIX);s.connect(\"{path}\")'")
        finally:
            srv.close()

    def test_cannot_signal_outside(self):
        p = subprocess.Popen(["/bin/sleep", "60"])
        try:
            self.blocked(f"kill -0 {p.pid}")
            self.assertIsNone(p.poll())
        finally:
            p.kill()
            p.wait()

    def test_env_is_scrubbed(self):
        env = dict(os.environ, SECRET_TOKEN="x", HC_TERMINAL_ID="t1", ANTHROPIC_API_KEY="k")
        r = self.wrapper("--run", "--", "/usr/bin/env", env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        for k in ("SECRET_TOKEN", "HC_TERMINAL_ID", "ANTHROPIC_API_KEY"):
            self.assertNotIn(k + "=", r.stdout)
        self.assertIn("PI_SANDBOXED=1", r.stdout)


class WrapperRefusals(Base):
    def test_core_worktree_refused(self):
        """A planted linked worktree whose config widens core.worktree to a parent is refused."""
        p = os.path.join(self.tmp, "p")
        main, lw = os.path.join(p, "main"), os.path.join(p, "lw")
        g = ["git", "-c", "user.email=t@t", "-c", "user.name=t"]
        subprocess.run(["git", "init", "-q", main], check=True)
        subprocess.run(g + ["-C", main, "commit", "-q", "--allow-empty", "-m", "i"], check=True)
        subprocess.run(g + ["-C", main, "worktree", "add", "-q", lw, "-b", "w"], check=True)
        subprocess.run(["git", "-C", main, "config", "extensions.worktreeConfig", "true"], check=True)
        subprocess.run(["git", "-C", lw, "config", "--worktree", "core.worktree", p], check=True)
        r = self.wrapper("--run", "--", "/usr/bin/true", cwd=lw)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)

    def test_home_or_parent_refused(self):
        r = self.wrapper("--run", "--", "/usr/bin/true", cwd=HOME)
        self.assertEqual(r.returncode, 2)

    def test_main_checkout_refused(self):
        r = self.wrapper("--run", "--", "/usr/bin/true", cwd=self.repo)
        self.assertEqual(r.returncode, 2)
        self.assertIn("main checkout", r.stderr)

    def test_not_a_repo_refused(self):
        r = self.wrapper("--run", "--", "/usr/bin/true", cwd=self.tmp)
        self.assertEqual(r.returncode, 2)

    def test_pi_options_refused(self):
        for args in (["--agent-dir", "/tmp/x"], ["--session-dir=/tmp/x"], ["--model", "openrouter/deepseek/x"],
                     ["--model=openrouter/x"], ["--api-key", "k"]):
            r = self.wrapper(*args)
            self.assertEqual(r.returncode, 2, args)

    def test_subdirectory_refused(self):
        os.makedirs(os.path.join(self.wt, "sub"), exist_ok=True)
        r = self.wrapper("--run", "--", "/usr/bin/true", cwd=os.path.join(self.wt, "sub"))
        self.assertEqual(r.returncode, 2)
        self.assertIn("worktree's root", r.stderr)

    def test_cleanup_does_not_follow_symlinked_agent_dir(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("pisbx2", WRAPPER)
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        victim = os.path.join(self.tmp, "victim")
        os.makedirs(victim, exist_ok=True)
        with open(os.path.join(victim, "models.json"), "w") as f:
            f.write("keep")
        link = os.path.join(self.tmp, "agentlink")
        os.symlink(victim, link)
        m.remove_key(link)
        self.assertTrue(os.path.exists(os.path.join(victim, "models.json")))

    def test_exit_code_passed_through(self):
        r = self.wrapper("--run", "--", "/bin/bash", "-c", "exit 7")
        self.assertEqual(r.returncode, 7)


class MainRepoValidation(unittest.TestCase):
    """The main checkout becomes readable too: it may not be HOME or inside a protected tree."""

    def setUp(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("pisbx", WRAPPER)
        self.m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.m)
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="pisbx-home-", dir="/private/tmp"))
        self.m.HOME = os.path.join(self.tmp, "home")
        os.makedirs(self.m.HOME)

    def tearDown(self):
        os.chdir(HERE)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def root(self, wt):
        os.chdir(wt)  # worktree_root checks the process's actual cwd
        return self.m.worktree_root(wt)

    def worktree_of(self, main):
        g = ["git", "-c", "user.email=t@t", "-c", "user.name=t"]
        subprocess.run(["git", "init", "-q", main], check=True)
        subprocess.run(g + ["-C", main, "commit", "-q", "--allow-empty", "-m", "i"], check=True)
        wt = os.path.join(self.tmp, "wt-" + os.path.basename(main))
        subprocess.run(g + ["-C", main, "worktree", "add", "-q", wt, "-b", "w"], check=True)
        return wt

    def test_main_repo_in_protected_tree(self):
        wt = self.worktree_of(os.path.join(self.m.HOME, ".config", "r"))
        with self.assertRaises(self.m.Fail):
            self.root(wt)

    def test_main_repo_is_home(self):
        wt = self.worktree_of(self.m.HOME)
        with self.assertRaises(self.m.Fail):
            self.root(wt)

    def test_gitdir_must_be_a_worktree_of_its_repo(self):
        wt = self.worktree_of(os.path.join(self.tmp, "proj2"))
        real = self.m.git
        def fake(cwd, *args):
            if args == ("rev-parse", "--git-common-dir"):
                return os.path.join(self.tmp, "elsewhere", ".git")
            return real(cwd, *args)
        self.m.git = fake
        with self.assertRaises(self.m.Fail):
            self.root(wt)

    def test_git_env_cannot_pick_another_repo(self):
        a = self.worktree_of(os.path.join(self.tmp, "projA"))
        b = self.worktree_of(os.path.join(self.tmp, "projB"))
        old = dict(os.environ)
        os.environ["GIT_DIR"] = subprocess.run(["git", "-C", b, "rev-parse", "--absolute-git-dir"],
                                               capture_output=True, text=True).stdout.strip()
        os.environ["GIT_WORK_TREE"] = b
        try:
            top, _ = self.root(a)
        finally:
            os.environ.clear()
            os.environ.update(old)
        self.assertEqual(top, os.path.realpath(a))

    def test_ordinary_repo_ok(self):
        wt = self.worktree_of(os.path.join(self.tmp, "proj"))
        top, main = self.root(wt)
        self.assertEqual(top, os.path.realpath(wt))
        self.assertEqual(main, os.path.join(self.tmp, "proj"))


class PiMode(Base):
    """pi mode with a fake `pi` on PATH: gets the defaults, a readable models.json, and the key is gone after."""

    def test_fake_pi(self):
        bindir = os.path.join(self.wt, "fakebin")  # shared temp dirs are unreadable inside
        os.makedirs(bindir, exist_ok=True)
        log = os.path.join(self.wt, "pi-args.json")
        fake = os.path.join(bindir, "pi")
        with open(fake, "w") as f:
            f.write(f"""#!/usr/bin/python3
import json,sys,os
a=sys.argv[1:]; d=a[a.index('--agent-dir')+1]
m=json.load(open(os.path.join(d,'models.json')))
json.dump({{'args':a,'providers':list(m['providers']),'key':bool(m['providers']['workstation'].get('apiKey')),'agent':d}},open({log!r},'w'))
""")
        os.chmod(fake, 0o755)
        if not os.path.exists(os.path.join(HOME, ".pi/agent/models.json")):
            self.skipTest("no ~/.pi/agent/models.json")
        env = dict(os.environ, PATH=bindir + ":" + os.environ["PATH"])
        r = self.wrapper("-p", "hi", env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(log) as f:
            got = json.load(f)
        self.assertEqual(got["providers"], ["workstation"])
        self.assertTrue(got["key"])
        self.assertIn("workstation/qwen4-35b-a3b", got["args"])
        self.assertIn("read,edit,write,grep,find,ls,bash", got["args"])
        self.assertFalse(os.path.exists(os.path.join(got["agent"], "models.json")), "key file left behind")


if __name__ == "__main__":
    if sys.platform != "darwin":
        print("macOS only")
        sys.exit(0)
    unittest.main(verbosity=1)
