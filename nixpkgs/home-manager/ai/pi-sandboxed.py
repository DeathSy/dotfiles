"""pi-sandboxed: run pi (Qwen4) with a shell inside a macOS sandbox, so it can run its own checks.

Usage (from inside a linked git worktree):
  pi-sandboxed [pi options...]            pi with --tools read,edit,write,grep,find,ls,bash and
                                          --model workstation/qwen4-35b-a3b unless given
  pi-sandboxed --run -- <command> [args]  any command in the same sandbox (checks, tests)

The sandbox (pi-sandboxed.sb) lets it write only the worktree (never a `.git` path), read under
HOME only the worktree, its main checkout and toolchains (never credentials), reach only the Qwen4
gateway on localhost:18083, and signal only its own processes; no clipboard, Keychain or app launch. pi gets a per-run agent dir
holding just the `workstation` provider with the gateway key resolved here, outside the sandbox
(inside, `pass` is unreadable). That key is readable by the sandboxed shell for the run and is
deleted afterwards. Runs live in ~/.cache/pi-sandboxed/<run>; older than 7 days are pruned.
"""

import json
import os
import secrets
import shutil
import signal
import stat
import subprocess
import sys
import time

HOME = os.path.realpath(os.path.expanduser("~"))
STATE = os.path.join(HOME, ".cache", "pi-sandboxed")
PI_MODELS = os.path.join(HOME, ".pi", "agent", "models.json")
DEFAULT_MODEL = "workstation/qwen4-35b-a3b"
DEFAULT_TOOLS = "read,edit,write,grep,find,ls,bash"
KEEP_DAYS = 7
# Host-side commands (git, the key resolver) get this PATH, not the caller's.
TRUSTED_PATH = f"/etc/profiles/per-user/{os.environ.get('USER', '')}/bin:/run/current-system/sw/bin:/opt/homebrew/bin:/usr/bin:/bin"
GIT = shutil.which("git", path=TRUSTED_PATH) or "/usr/bin/git"


def host_env():
    """Environment for host-side commands: trusted PATH, and no GIT_* variables (GIT_DIR or
    GIT_WORK_TREE would pick a repository other than the cwd's)."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["PATH"] = TRUSTED_PATH
    return env
# Trees the worktree must not be inside: the sandbox re-allows reading the worktree, which would
# otherwise reopen these.
PROTECTED = [".ssh", ".gnupg", ".password-store", ".aws", ".config", ".codex", ".claude", ".pi",
             ".hermes", ".gemini", ".docker", ".kube", ".local", ".cache", "Library",
             "studio/personal/dotfiles-private"]
REFUSED_PI_OPTS = ("--agent-dir", "--session-dir", "--provider", "--api-key")


class Fail(Exception):
    pass


def git(cwd, *args):
    # Runs outside the sandbox on a tree the model may have touched: no fsmonitor, no hooks.
    r = subprocess.run([GIT, "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null",
                        "-C", cwd, *args], capture_output=True, text=True,
                       env=host_env())
    if r.returncode != 0:
        raise Fail("not inside a git worktree (run pi-sandboxed from the task's worktree)")
    return r.stdout.strip()


def inside(path, root):
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def worktree_root(cwd):
    """(worktree, main repo) for the linked worktree containing cwd. Refuses a main checkout, a
    worktree moved by core.worktree, nested repos and anything over HOME or a protected tree."""
    top = os.path.realpath(git(cwd, "rev-parse", "--show-toplevel"))
    gitdir = os.path.realpath(git(cwd, "rev-parse", "--absolute-git-dir"))
    common = os.path.realpath(os.path.join(cwd, git(cwd, "rev-parse", "--git-common-dir")))
    if gitdir == common:
        raise Fail(f"{top} is a main checkout, not a linked worktree (git worktree add <path> -b <branch>)")
    # Run from the worktree root, and the directory we're actually in must be the one git described
    # (same inode): a path swapped between validation and launch can't redirect the sandbox.
    here, there = os.stat("."), os.stat(top)
    if os.path.realpath(cwd) != top or (here.st_dev, here.st_ino) != (there.st_dev, there.st_ino):
        raise Fail(f"run pi-sandboxed from the worktree's root ({top})")
    if os.path.dirname(gitdir) != os.path.join(common, "worktrees"):
        raise Fail(f"{top}: its git dir isn't one of its repo's worktrees")
    # The worktree git itself registered (<common>/worktrees/<id>/gitdir -> <worktree>/.git) must be
    # the toplevel: core.worktree in a planted config could otherwise widen the sandbox.
    try:
        with open(os.path.join(gitdir, "gitdir")) as f:
            registered = os.path.dirname(os.path.realpath(f.read().strip()))
    except OSError:
        raise Fail("can't read the worktree's registration in its git dir")
    if registered != top or subprocess.run(
            [GIT, "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", "-C", cwd,
             "config", "--get", "core.worktree"], capture_output=True, env=host_env()).returncode == 0:
        raise Fail(f"{top} isn't the worktree git registered (core.worktree is set?)")
    if inside(gitdir, top) or inside(common, top):
        raise Fail(f"{top} contains its own git dir (a repo nested in another task's tree?)")
    main_repo = os.path.dirname(common) if os.path.basename(common) == ".git" else common
    # Both trees become readable in the sandbox: neither may cover HOME or a protected tree.
    for label, tree in (("worktree", top), ("main checkout", main_repo)):
        if not tree.startswith("/") or inside(HOME, tree):
            raise Fail(f"refusing {label} {tree}")
        for p in PROTECTED:
            prot = os.path.join(HOME, p)
            if inside(tree, prot) or inside(prot, tree):
                raise Fail(f"refusing a {label} at or around ~/{p}")
    return top, main_repo


def resolve_key(value):
    """pi's apiKey: a literal, or "!<shell command>" (run here, outside the sandbox)."""
    if isinstance(value, str) and value.startswith("!"):
        r = subprocess.run(value[1:], shell=True, capture_output=True, text=True, timeout=30, cwd=HOME,
                           env=host_env())
        lines = r.stdout.splitlines()
        if r.returncode != 0 or not lines or not lines[0].strip():
            raise Fail("couldn't resolve the workstation gateway key (pass show ...)")
        return lines[0].strip()
    if not isinstance(value, str) or not value:
        raise Fail("the workstation provider in ~/.pi/agent/models.json has no apiKey")
    return value


def write_models(agent_dir):
    try:
        with open(PI_MODELS) as f:
            provider = json.load(f)["providers"]["workstation"]
    except (OSError, ValueError, KeyError, TypeError):
        raise Fail("no `workstation` provider in ~/.pi/agent/models.json")
    provider = dict(provider, apiKey=resolve_key(provider.get("apiKey")))
    path = os.path.join(agent_dir, "models.json")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump({"providers": {"workstation": provider}}, f)
    except BaseException:
        os.unlink(path)  # no partial key file left behind
        raise
    return path


def remove_key(agent_dir, older_than=None):
    """Unlink agent_dir/models.json without following a symlinked agent dir."""
    try:
        dfd = os.open(agent_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return
    try:
        if older_than is None or os.stat("models.json", dir_fd=dfd, follow_symlinks=False).st_mtime < older_than:
            os.unlink("models.json", dir_fd=dfd)
    except OSError:
        pass
    finally:
        os.close(dfd)


def prune():
    """Drop runs older than KEEP_DAYS, and gateway keys a killed run left behind (older than a day)."""
    now = time.time()
    cutoff = now - KEEP_DAYS * 86400
    try:
        entries = os.listdir(STATE)
    except OSError:
        return
    for name in entries:
        p = os.path.join(STATE, name)
        try:
            st = os.lstat(p)
            if stat.S_ISDIR(st.st_mode) and st.st_mtime < cutoff:
                shutil.rmtree(p, ignore_errors=True)
                continue
            remove_key(os.path.join(p, "agent"), older_than=now - 86400)
        except OSError:
            pass


def pi_command(args):
    for a in args:
        if a.split("=", 1)[0] in REFUSED_PI_OPTS:
            raise Fail(f"{a.split('=', 1)[0]} is set by pi-sandboxed")
    models = [args[i + 1] for i, a in enumerate(args) if a == "--model" and i + 1 < len(args)]
    models += [a.split("=", 1)[1] for a in args if a.startswith("--model=")]
    if any(not m.startswith("workstation/") for m in models):
        raise Fail("only workstation/* models work in the sandbox (it reaches only the Qwen4 gateway)")
    model = models[-1] if models else None
    pi = shutil.which("pi") or "/opt/homebrew/bin/pi"
    extra = []
    if model is None:
        extra += ["--model", DEFAULT_MODEL]
    if not any(a == "--tools" or a.startswith("--tools=") for a in args):
        extra += ["--tools", DEFAULT_TOOLS]
    return [pi, *extra, *args]


def main(argv):
    if len(argv) < 1 or not argv[0].startswith("--profile="):
        raise Fail("internal: missing --profile")
    profile = argv[0].split("=", 1)[1]
    args = argv[1:]
    if args[:1] in (["-h"], ["--help"]):
        print(__doc__.strip())
        return 0
    run_mode = args[:1] == ["--run"]
    if run_mode:
        args = args[1:]
        if args[:1] == ["--"]:
            args = args[1:]
        if not args:
            raise Fail("--run needs a command")

    top, main_repo = worktree_root(os.getcwd())
    # Interactive pi needs the terminal's foreground group, so with any terminal attached the child
    # stays in our group (Ctrl-C reaches both; reading /dev/tty from a background group would stop
    # it). Non-interactive runs get their own group, killed whole afterwards so no sandboxed
    # background process keeps editing the worktree. A child that calls setsid() escapes the
    # reaping: see the docs.
    own_group = not any(os.isatty(fd) for fd in (0, 1, 2))
    holder = {"pending": []}

    def forward(signum, _frame):
        c = holder.get("child")
        if c is None:
            holder["pending"].append(signum)
        elif c.poll() is None and (own_group or signum != signal.SIGINT):
            c.send_signal(signum)  # a tty's Ctrl-C already reached the child itself

    # Handlers before the key exists, so a TERM/HUP can't strand it. A Python handler (not SIG_IGN)
    # for SIGINT: an ignored signal would stay ignored in the child after exec.
    for s in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(s, forward)

    os.makedirs(STATE, mode=0o700, exist_ok=True)
    prune()
    run_dir = os.path.join(STATE, time.strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(3))
    agent_dir, tmp_dir = os.path.join(run_dir, "agent"), os.path.join(run_dir, "tmp")
    for d in (run_dir, agent_dir, tmp_dir):
        os.mkdir(d, 0o700)
    models = None
    try:
        if run_mode:
            cmd = args
        else:
            models = write_models(agent_dir)
            cmd = pi_command(args) + ["--agent-dir", agent_dir]
        env = {
            "HOME": HOME, "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "TERM": os.environ.get("TERM", "dumb"), "LANG": os.environ.get("LANG", "en_US.UTF-8"),
            "USER": os.environ.get("USER", ""), "LOGNAME": os.environ.get("LOGNAME", ""),
            "SHELL": "/bin/bash", "TMPDIR": tmp_dir, "GIT_OPTIONAL_LOCKS": "0",
            "PI_SKIP_VERSION_CHECK": "1", "PI_SANDBOXED": "1",
        }
        tty = next((os.ttyname(fd) for fd in (0, 1, 2) if os.isatty(fd)), "/dev/null")
        sb = ["/usr/bin/sandbox-exec", "-f", profile, "-D", f"HOME={HOME}", "-D", f"WORKTREE={top}",
              "-D", f"MAINREPO={main_repo}", "-D", f"SBXTMP={tmp_dir}", "-D", f"AGENTDIR={agent_dir}",
              "-D", f"TTY={os.path.realpath(tty)}", *cmd]
        if holder["pending"]:
            return 128 + holder["pending"][0]
        child = holder["child"] = subprocess.Popen(sb, env=env,
                                                   preexec_fn=os.setpgrp if own_group else None)
        for signum in holder["pending"]:
            child.send_signal(signum)
        rc = child.wait()
        if own_group:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except OSError:
                pass
        return 128 - rc if rc < 0 else rc
    finally:
        if models:
            remove_key(agent_dir)


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except Fail as e:
        print(f"pi-sandboxed: {e}", file=sys.stderr)
        sys.exit(2)
