"""pi-sandboxed: run pi (Qwen4) with a shell inside a macOS sandbox, so it can run its own checks.

Usage (from inside a linked git worktree):
  pi-sandboxed [pi options...]            pi with --tools read,edit,write,grep,find,ls,bash and
                                          --model workstation/qwen4-35b-a3b unless given
  pi-sandboxed --run -- <command> [args]  any command in the same sandbox (checks, tests)

The sandbox (pi-sandboxed.sb) lets it write only the worktree, read no credentials, reach only the
Qwen4 gateway on localhost:18083, and signal only its own processes. pi gets a per-run agent dir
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
# Trees the worktree must not be inside: the sandbox re-allows reading the worktree, which would
# otherwise reopen these.
PROTECTED = [".ssh", ".gnupg", ".password-store", ".aws", ".config", ".codex", ".claude", ".pi",
             ".hermes", ".gemini", ".docker", ".kube", ".local", ".cache", "Library",
             "studio/personal/dotfiles-private"]
REFUSED_PI_OPTS = ("--agent-dir", "--session-dir", "--provider", "--api-key")


class Fail(Exception):
    pass


def git(cwd, *args):
    r = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True)
    if r.returncode != 0:
        raise Fail("not inside a git worktree (run pi-sandboxed from the task's worktree)")
    return r.stdout.strip()


def worktree_root(cwd):
    """The linked worktree containing cwd; refuses a main checkout and protected locations."""
    top = os.path.realpath(git(cwd, "rev-parse", "--show-toplevel"))
    gitdir = os.path.realpath(git(cwd, "rev-parse", "--absolute-git-dir"))
    common = os.path.realpath(os.path.join(cwd, git(cwd, "rev-parse", "--git-common-dir")))
    if gitdir == common:
        raise Fail(f"{top} is a main checkout, not a linked worktree (git worktree add <path> -b <branch>)")
    if top in ("/", HOME) or not top.startswith("/"):
        raise Fail(f"refusing worktree {top}")
    for p in PROTECTED:
        prot = os.path.join(HOME, p)
        if top == prot or top.startswith(prot + os.sep):
            raise Fail(f"refusing a worktree inside ~/{p}")
    return top


def resolve_key(value):
    """pi's apiKey: a literal, or "!<shell command>" (run here, outside the sandbox)."""
    if isinstance(value, str) and value.startswith("!"):
        r = subprocess.run(value[1:], shell=True, capture_output=True, text=True, timeout=30)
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
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"providers": {"workstation": provider}}, f)
    return path


def prune():
    cutoff = time.time() - KEEP_DAYS * 86400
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
        except OSError:
            pass


def pi_command(args):
    for a in args:
        if a.split("=", 1)[0] in REFUSED_PI_OPTS:
            raise Fail(f"{a.split('=', 1)[0]} is set by pi-sandboxed")
    model = None
    for i, a in enumerate(args):
        if a == "--model" and i + 1 < len(args):
            model = args[i + 1]
        elif a.startswith("--model="):
            model = a.split("=", 1)[1]
    if model is not None and not model.startswith("workstation/"):
        raise Fail("only workstation/* models work in the sandbox (it reaches only the Qwen4 gateway)")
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

    top = worktree_root(os.getcwd())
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
        sb = ["/usr/bin/sandbox-exec", "-f", profile, "-D", f"HOME={HOME}", "-D", f"WORKTREE={top}",
              "-D", f"SBXTMP={tmp_dir}", "-D", f"AGENTDIR={agent_dir}", *cmd]
        child = subprocess.Popen(sb, env=env)
        signal.signal(signal.SIGTERM, lambda *_: child.send_signal(signal.SIGTERM))
        signal.signal(signal.SIGINT, signal.SIG_IGN)  # the terminal's Ctrl-C reaches the child too
        rc = child.wait()
        return 128 - rc if rc < 0 else rc
    finally:
        if models:
            try:
                os.unlink(models)
            except OSError:
                pass


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except Fail as e:
        print(f"pi-sandboxed: {e}", file=sys.stderr)
        sys.exit(2)
