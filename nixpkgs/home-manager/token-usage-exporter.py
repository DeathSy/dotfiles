#!/usr/bin/env python3
"""Count AI token usage from local session logs, Hermes' usage table, and CLIProxyAPI into a node_exporter textfile.

Usage: token-usage-exporter [--cliproxy-url URL --keychain-service S --keychain-account A] <state.json> <output.prom>

Reads incrementally from
  ~/.claude/projects/**/*.jsonl  (Claude Code: appended bytes, message.usage per reply, deduped by message.id)
  ~/.codex/sessions/**/*.jsonl   (Codex: appended bytes, token_count events, last_token_usage per turn)
  ~/.pi/agent/sessions/**/*.jsonl and ~/.cache/pi-sandboxed/*/agent/sessions/**/*.jsonl
                                 (pi: appended bytes, usage of assistant messages, usage entries, compactions, branch summaries)
  ~/.gemini/antigravity-cli/conversations/*.db  (agy: new gen_metadata rows, protobuf; see agy_generation)
and re-reads Hermes' session_model_usage table each run (read-only, per-row counter deltas) from
  ~/.hermes/state.db and ~/.hermes/profiles/*/state.db
keeping monotonic totals in the state file, written as
  ai_tokens_total{client="claude-code|codex|pi|agy|hermes",model,type="input|output|cache_read|cache_write"}  (counter)
When --cliproxy-url is given, also drains CLIProxyAPI's /v0/management/usage-queue
(batches of 500, up to 20 calls/run, Keychain auth, counts from token_breakdown) into
state["proxy_totals"] and state["proxy_requests"], written as
  ai_proxy_tokens_total{provider,account,model,type="input|output|cache_read|cache_write|unclassified"}  (counter)
  ai_proxy_requests_total{provider,account,model,result="ok|failed"}  (counter)
  ai_proxy_up  (gauge: 1 on drain success, 0 on failure)
Holds a non-blocking exclusive lock on <state>.lock for the whole run (exits 0 if busy).
On the first run every log file starts at its end; later, a file born since the last scan is read
from the start (skipping Claude and pi records older than the file: resumed/forked sessions copy
earlier messages), while an older file seen for the first time (e.g. after the 30-day prune) starts at its
end. Each Hermes database baselines its current rows on first sight (adding nothing) so existing
history or a newly created profile does not spike.
"""

import argparse
import fcntl
import hashlib
import json
import os
import sqlite3
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

HOME = Path.home()
SOURCES = [  # (client, root, session dirs under root or None for root itself); logs are **/*.jsonl in them
    ("claude-code", HOME / ".claude/projects", None),
    ("codex", HOME / ".codex/sessions", None),
    ("pi", HOME / ".pi/agent/sessions", None),
    ("pi", HOME / ".cache/pi-sandboxed", "*/agent/sessions"),  # one agent dir per pi-sandboxed run
]
AGY_CONVERSATIONS = HOME / ".gemini/antigravity-cli/conversations"
HERMES_DIR = HOME / ".hermes"
HERMES_KINDS = ("input", "output", "cache_read", "cache_write")
RECENT_IDS = 20  # Claude writes one line per content block with the same message id, consecutively
CLIPROXY_BATCH = 500
CLIPROXY_MAX_CALLS = 20
CLIPROXY_TIMEOUT = 10.0


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if fp is not None:
            fp.close()
        raise urllib.error.HTTPError(req.full_url, code, "redirect refused", headers, None)


HTTP_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


def source_files(root, dirs):
    if dirs is None:
        yield from root.glob("**/*.jsonl")
        return
    real = os.path.realpath(root)
    for d in root.glob(dirs):
        # pi-sandboxed runs can write their agent dir: skip session dirs reached through a symlink.
        if os.path.realpath(d) == os.path.join(real, os.path.relpath(d, root)):
            yield from d.glob("**/*.jsonl")


def record_time(rec):
    t = rec.get("timestamp") if isinstance(rec, dict) else None
    if not isinstance(t, str):
        return None
    try:
        return datetime.fromisoformat(t.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def claude_usage(rec, seen, not_before=None):
    if not_before is not None:
        t = record_time(rec)
        if t is not None and t < not_before:
            return None  # a message copied in from an earlier session
    msg = rec.get("message") if isinstance(rec, dict) else None
    usage = msg.get("usage") if isinstance(msg, dict) else None
    mid = msg.get("id") if isinstance(msg, dict) else None
    if not isinstance(usage, dict) or not mid or mid in seen:
        return None
    seen.append(mid)
    del seen[:-RECENT_IDS]
    model = str(msg.get("model") or "unknown")
    if model == "<synthetic>":
        return None
    return model, {
        "input": usage.get("input_tokens"),
        "output": usage.get("output_tokens"),
        "cache_read": usage.get("cache_read_input_tokens"),
        "cache_write": usage.get("cache_creation_input_tokens"),
    }


def pi_model(name):
    # OpenRouter ids carry a vendor prefix (deepseek/deepseek-v4.1-flash).
    return str(name or "unknown").rsplit("/", 1)[-1]


def pi_usage(rec, ctx, not_before=None):
    """Usage of a pi entry: assistant messages, `usage` entries (cache warming, extensions), and compaction /
    branch summaries (no model of their own: the file's last assistant model). ctx keeps that model and the
    session header's time, which replaces not_before when the file is read from the start: pi sets it when it
    creates the file, and entries copied in by /fork keep their older timestamps."""
    if not isinstance(rec, dict):
        return None
    kind = rec.get("type")
    if kind == "session":
        ctx.setdefault("start", record_time(rec))
        return None
    if not_before is not None:
        t, start = record_time(rec), ctx.get("start")
        if t is not None and t < (start if start is not None else not_before):
            return None  # an entry copied in from an earlier session (fork)
    if kind == "message":
        msg = rec.get("message")
        if not isinstance(msg, dict) or msg.get("role") != "assistant":
            return None
        # responseModel names what openrouter/auto picked.
        model = ctx["model"] = pi_model(msg.get("responseModel") or msg.get("model"))
        usage = msg.get("usage")
    elif kind == "usage":
        model, usage = pi_model(rec.get("model")), rec.get("usage")
    elif kind in ("compaction", "branch_summary"):
        model, usage = ctx.get("model", "unknown"), rec.get("usage")
    else:
        return None
    if not isinstance(usage, dict):
        return None
    # input excludes cache reads and writes; output includes reasoning.
    return model, {
        "input": usage.get("input"),
        "output": usage.get("output"),
        "cache_read": usage.get("cacheRead"),
        "cache_write": usage.get("cacheWrite"),
    }


def codex_usage(rec, state):
    payload = rec.get("payload") if isinstance(rec, dict) else None
    if not isinstance(payload, dict):
        return None
    if rec.get("type") == "turn_context" and payload.get("model"):
        state["model"] = str(payload["model"])
        return None
    if payload.get("type") != "token_count":
        return None
    info = payload.get("info") or {}
    last, total = info.get("last_token_usage"), info.get("total_token_usage")
    if not isinstance(last, dict):
        return None
    if total is not None and total == state.get("total"):
        return None  # Codex sometimes repeats a token_count event unchanged
    state["total"] = total
    cached = last.get("cached_input_tokens") or 0
    return state.get("model") or "codex", {
        "input": (last.get("input_tokens") or 0) - cached,  # OpenAI's input_tokens includes cached ones
        "output": last.get("output_tokens"),
        "cache_read": cached,
        "cache_write": last.get("cache_write_input_tokens"),
    }


def pb_fields(buf):
    """Minimal protobuf reader: yields (field number, value); value is int or bytes."""
    i, n = 0, len(buf)
    def varint():
        nonlocal i
        shift = result = 0
        while True:
            b = buf[i]; i += 1
            result |= (b & 0x7F) << shift
            if b < 0x80:
                return result
            shift += 7
    while i < n:
        key = varint()
        field, wire = key >> 3, key & 7
        if wire == 0:
            yield field, varint()
        elif wire == 2:
            size = varint(); yield field, buf[i:i + size]; i += size
        elif wire == 1:
            i += 8
        elif wire == 5:
            i += 4
        else:
            return


def pb_get(buf, *path):
    """First value at a field path, e.g. pb_get(b, 1, 4, 2)."""
    for depth, want in enumerate(path):
        for field, value in pb_fields(buf):
            if field == want:
                if depth == len(path) - 1:
                    return value
                if not isinstance(value, bytes):
                    return None
                buf = value
                break
        else:
            return None
    return None


def agy_generation(blob):
    """One agy generation (gen_metadata.data). Field 1.4 looks like Codeium's ModelUsageStats
    (inferred from agy 1.5.14, 2026-11-24): 2 input, 3 output, 4 cache write, 5 cache read
    (proto3 leaves zeros off the wire, so a missing count is 0); 1.19 is the model."""
    try:
        usage, model = pb_get(blob, 1, 4), pb_get(blob, 1, 19)
        if not isinstance(usage, bytes):
            return None
        f = {k: v for k, v in pb_fields(usage) if isinstance(v, int)}
    except IndexError:
        return None
    return (model.decode("utf-8", "replace") if isinstance(model, bytes) else "gemini"), {
        "input": f.get(2, 0), "output": f.get(3, 0), "cache_write": f.get(4, 0), "cache_read": f.get(5, 0)}


def scan_agy(files, totals, first_run, since):
    if not AGY_CONVERSATIONS.is_dir():
        return
    for path in AGY_CONVERSATIONS.glob("*.db"):
        try:
            st = path.stat()
            wal = path.with_name(path.name + "-wal")
            mtime = max(st.st_mtime, wal.stat().st_mtime if wal.exists() else 0)
        except OSError:
            continue
        key, born = str(path), getattr(st, "st_birthtime", st.st_mtime)
        entry = files.get(key)
        if entry is not None and mtime < since:
            continue
        if entry is None and mtime < time.time() - 30 * 86400:
            continue  # pruned and untouched: don't reopen it every run
        try:
            db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)
            try:
                if entry is None:
                    start = -1
                    if first_run or born < since:
                        start = db.execute("select coalesce(max(idx), -1) from gen_metadata").fetchone()[0]
                    entry = files[key] = {"gen_idx": start, "mtime": mtime}
                rows = db.execute("select idx, data from gen_metadata where idx > ? order by idx",
                                  (entry["gen_idx"],)).fetchall()
            finally:
                db.close()
        except sqlite3.Error:
            continue
        for idx, blob in rows:
            got = agy_generation(blob) if isinstance(blob, bytes) else None
            if got is not None:
                model, counts = got
                for kind, n in counts.items():
                    if n > 0:
                        k = f"agy|{model}|{kind}"
                        totals[k] = totals.get(k, 0) + n
            entry["gen_idx"] = idx
        entry["mtime"] = mtime


def hermes_dbs():
    override = os.environ.get("TOKEN_USAGE_HERMES_DB")
    if override:
        return [Path(override).expanduser()]
    paths = [HERMES_DIR / "state.db"]
    profiles = HERMES_DIR / "profiles"
    if profiles.is_dir():
        paths.extend(sorted(profiles.glob("*/state.db")))
    return paths


def valid_hermes_rows(entry):
    if not isinstance(entry, dict):
        return None
    rows = entry.get("rows")
    if not isinstance(rows, dict):
        return None
    for k, v in rows.items():
        if not isinstance(k, str) or not isinstance(v, list) or len(v) != 4:
            return None
        if not all(isinstance(x, int) and not isinstance(x, bool) for x in v):
            return None
    return rows


def scan_hermes(state, totals):
    try:
        dbs = hermes_dbs()
    except Exception as exc:
        print(f"token-usage-exporter: hermes scan failed ({type(exc).__name__})", file=sys.stderr)
        return
    prev_all = state.get("hermes")
    hermes_state = dict(prev_all) if isinstance(prev_all, dict) else {}
    changed = False
    for path in dbs:
        try:
            if not path.is_file():
                continue
            db_key = os.path.abspath(path)
            db = sqlite3.connect(Path(db_key).as_uri() + "?mode=ro", uri=True, timeout=5)
            try:
                rows = db.execute(
                    "select session_id, model, billing_provider, billing_base_url, billing_mode, task, "
                    "input_tokens, output_tokens, cache_read_tokens, cache_write_tokens "
                    "from session_model_usage"
                ).fetchall()
            finally:
                db.close()
            prev_rows = valid_hermes_rows(hermes_state.get(db_key))
            current = {}
            deltas = {}
            for row in rows:
                key = hashlib.sha1(json.dumps(row[:6]).encode()).hexdigest()[:16]
                vals = [max(0, int(v or 0)) for v in row[6:]]
                current[key] = vals
                if prev_rows is None:
                    continue
                old = prev_rows.get(key, (0, 0, 0, 0))
                model = str(row[1] or "unknown").replace("|", "/")
                for kind, cur, was in zip(HERMES_KINDS, vals, old):
                    delta = cur - was if cur >= was else cur
                    if delta > 0:
                        k = f"hermes|{model}|{kind}"
                        deltas[k] = deltas.get(k, 0) + delta
        except Exception as exc:
            print(f"token-usage-exporter: hermes scan failed ({type(exc).__name__})", file=sys.stderr)
            continue
        for k, n in deltas.items():
            totals[k] = totals.get(k, 0) + n
        hermes_state[db_key] = {"rows": current}
        changed = True
    if changed:
        state["hermes"] = hermes_state


def scan(state):
    files, totals = state.setdefault("files", {}), state.setdefault("totals", {})
    first_run = "last_scan" not in state
    since = state.get("last_scan", 0) - 120
    for provider, root, dirs in SOURCES:
        if not root.is_dir():
            continue
        for path in source_files(root, dirs):
            try:
                st = path.lstat()
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue  # pi-sandboxed runs can write their agent dir: no FIFOs or symlinks
            key = str(path)
            entry = files.get(key)
            born = getattr(st, "st_birthtime", st.st_mtime)
            if entry is None:
                if first_run or born < since:
                    files[key] = {"offset": st.st_size, "ino": st.st_ino, "mtime": st.st_mtime}
                    continue
                entry = files[key] = {"offset": 0, "ino": st.st_ino, "mtime": 0, "from_start": True}
            if st.st_mtime < since and st.st_size == entry["offset"]:
                continue
            if st.st_ino != entry.get("ino") or st.st_size < entry["offset"]:
                entry.update(offset=0, ino=st.st_ino, seen=[], ctx={})  # replaced or truncated file
            try:
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                with os.fdopen(fd, "rb") as fh:
                    if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
                        continue  # swapped since the lstat
                    fh.seek(entry["offset"])
                    data = fh.read()
            except OSError:
                continue
            not_before = born - 120 if entry.get("from_start") else None
            end = data.rfind(b"\n") + 1  # only complete lines; a half-written line waits for the next run
            seen, ctx = entry.setdefault("seen", []), entry.setdefault("ctx", {})
            for line in data[:end].splitlines():
                if (b'"usage"' not in line and b"token_count" not in line and b"turn_context" not in line
                        and b'"type":"session"' not in line):
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if provider == "claude-code":
                    got = claude_usage(rec, seen, not_before)
                elif provider == "pi":
                    got = pi_usage(rec, ctx, not_before)
                else:
                    got = codex_usage(rec, ctx)
                if got is None:
                    continue
                model, counts = got
                for kind, n in counts.items():
                    if isinstance(n, (int, float)) and n > 0:
                        k = f"{provider}|{model}|{kind}"
                        totals[k] = totals.get(k, 0) + n
            entry["offset"] += end
            entry["mtime"] = st.st_mtime
    scan_agy(files, totals, first_run, since)
    scan_hermes(state, totals)
    # Forget files untouched for 30 days (their offsets aren't needed any more).
    cutoff = time.time() - 30 * 86400
    for key in [k for k, v in files.items() if v.get("mtime", 0) < cutoff]:
        del files[key]
    state["last_scan"] = time.time()


def num(v):
    return v if type(v) is int and v > 0 else 0


def lbl(v):
    return str(v or "").strip().replace("|", "/") or "unknown"


def read_keychain_secret(service, account):
    try:
        res = subprocess.run(
            ["/usr/bin/security", "find-generic-password", "-w", "-s", service, "-a", account],
            capture_output=True, text=True, timeout=5,
        )
    except Exception as exc:
        print(f"token-usage-exporter: cliproxy keychain lookup failed ({type(exc).__name__})", file=sys.stderr)
        return None
    if res.returncode != 0:
        print("token-usage-exporter: cliproxy management key missing", file=sys.stderr)
        return None
    secret = res.stdout.rstrip("\r\n")
    if not secret or not secret.isascii() or not secret.isprintable():
        print("token-usage-exporter: cliproxy management key invalid", file=sys.stderr)
        return None
    return secret


def fetch_cliproxy_queue(url, mgmt_key, count=CLIPROXY_BATCH):
    req = urllib.request.Request(
        f"{url.rstrip('/')}/v0/management/usage-queue?count={count}",
        headers={"Authorization": f"Bearer {mgmt_key}", "Accept": "application/json"},
        method="GET",
    )
    with HTTP_OPENER.open(req, timeout=CLIPROXY_TIMEOUT) as resp:
        return json.loads(resp.read().decode("utf-8"))


def proxy_account_label(rec):
    source = rec.get("source")
    if rec.get("auth_type") == "oauth" and isinstance(source, str) and "@" in source:
        local = source.split("@", 1)[0].strip()
        if local:
            return local
    auth_index = str(rec.get("auth_index") or "").strip()
    return auth_index[:8] if auth_index else "unknown"


def accumulate_proxy_record(rec, proxy_totals, proxy_requests):
    if not isinstance(rec, dict):
        return
    provider, account, model = lbl(rec.get("provider")), lbl(proxy_account_label(rec)), lbl(rec.get("model"))
    rk = f"{provider}|{account}|{model}|{'failed' if rec.get('failed') else 'ok'}"
    proxy_requests[rk] = num(proxy_requests.get(rk)) + 1
    tb = rec.get("token_breakdown")
    if not isinstance(tb, dict):
        return
    tb_in = tb.get("input") if isinstance(tb.get("input"), dict) else {}
    tb_out = tb.get("output") if isinstance(tb.get("output"), dict) else {}
    for kind, val in (
        ("input", tb_in.get("uncached_tokens")), ("output", tb_out.get("total_tokens")),
        ("cache_read", tb_in.get("cache_read_tokens")), ("cache_write", tb_in.get("cache_write_tokens")),
        ("unclassified", tb.get("unclassified_tokens")),
    ):
        n = num(val)
        if n:
            tk = f"{provider}|{account}|{model}|{kind}"
            proxy_totals[tk] = num(proxy_totals.get(tk)) + n


def scan_cliproxy(state, url, keychain_service, keychain_account):
    mgmt_key = read_keychain_secret(keychain_service, keychain_account)
    if mgmt_key is None:
        return 0
    proxy_totals, proxy_requests = state.setdefault("proxy_totals", {}), state.setdefault("proxy_requests", {})
    for _ in range(CLIPROXY_MAX_CALLS):
        try:
            batch = fetch_cliproxy_queue(url, mgmt_key, CLIPROXY_BATCH)
        except Exception as exc:
            code = getattr(exc, "code", None)
            print(f"token-usage-exporter: cliproxy queue failed ({f'HTTP {code}' if code else type(exc).__name__})", file=sys.stderr)
            return 0
        if not isinstance(batch, list):
            print("token-usage-exporter: cliproxy queue returned unexpected structure", file=sys.stderr)
            return 0
        tbs = [r.get("token_breakdown") for r in batch if isinstance(r, dict)]
        if any(not isinstance(tb, dict) or tb.get("schema_version") != 2 for tb in tbs):
            print("token-usage-exporter: cliproxy records without token_breakdown schema 2; their tokens are not counted", file=sys.stderr)
        for rec in batch:
            accumulate_proxy_record(rec, proxy_totals, proxy_requests)
        if len(batch) < CLIPROXY_BATCH:
            break
    return 1


def esc(v):
    return str(v).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def render(totals, proxy_totals=None, proxy_requests=None, proxy_up=None):
    lines = ["# HELP ai_tokens_total Tokens used, counted from local Claude Code, Codex, pi and agy session logs and Hermes' usage table.",
             "# TYPE ai_tokens_total counter"]
    for k, n in sorted(totals.items()):
        provider, rest = k.split("|", 1)
        model, kind = rest.rsplit("|", 1)
        lines.append(f'ai_tokens_total{{client="{esc(provider)}",model="{esc(model)}",type="{esc(kind)}"}} {int(n)}')
    for metric, help_text, data, last in (
        ("ai_proxy_tokens_total", "Tokens used per CLIProxyAPI account, drained from its usage queue.", proxy_totals, "type"),
        ("ai_proxy_requests_total", "Upstream requests per CLIProxyAPI account, drained from its usage queue.", proxy_requests, "result"),
    ):
        if data:
            lines.extend((f"# HELP {metric} {help_text}", f"# TYPE {metric} counter"))
            for k, n in sorted(data.items()):
                provider, account, model, val = k.split("|")
                lines.append(f'{metric}{{provider="{esc(provider)}",account="{esc(account)}",model="{esc(model)}",{last}="{esc(val)}"}} {int(n)}')
    if proxy_up is not None:
        lines.extend(("# HELP ai_proxy_up Whether the last CLIProxyAPI usage-queue drain succeeded (1) or failed (0).",
                      "# TYPE ai_proxy_up gauge", f"ai_proxy_up {1 if proxy_up else 0}"))
    return "\n".join(lines) + "\n"


def write_atomic(path, text):
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.replace(tmp, path)


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Count AI token usage from local logs, Hermes, and optionally CLIProxyAPI.")
    parser.add_argument("state_path", type=Path)
    parser.add_argument("output")
    parser.add_argument("--cliproxy-url")
    parser.add_argument("--keychain-service")
    parser.add_argument("--keychain-account")
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    state_path, output = args.state_path, args.output
    state_path.parent.mkdir(parents=True, exist_ok=True)
    with open(f"{state_path}.lock", "a+", encoding="utf-8") as lock_fh:
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("token-usage-exporter: already running, skipping", file=sys.stderr)
            return 0
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
            if not isinstance(state, dict):
                state = {}
        except (OSError, ValueError):
            state = {}
        try:
            scan(state)
        except Exception as exc:
            print(f"token-usage-exporter: scan failed ({type(exc).__name__})", file=sys.stderr)
            return 1
        proxy_up = None
        if args.cliproxy_url:
            try:
                proxy_up = scan_cliproxy(state, args.cliproxy_url, args.keychain_service, args.keychain_account)
            except Exception as exc:
                print(f"token-usage-exporter: cliproxy scan failed ({type(exc).__name__})", file=sys.stderr)
                proxy_up = 0
        write_atomic(state_path, json.dumps(state))
        write_atomic(output, render(state.get("totals", {}), state.get("proxy_totals"), state.get("proxy_requests"), proxy_up))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
