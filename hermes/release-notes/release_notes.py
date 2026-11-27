#!/usr/bin/python3 -I
"""July's automatic release notes, run by launchd every 10 minutes on garage-hq. No model is involved.

Each run:
1. Reads what each configured env runs: `kubectl get deployments/replicasets/pods` (read-only) per namespace.
   Only fully rolled-out Deployments count, and only pods of their current ReplicaSet. A slot is a container
   or an image volume whose image repository is listed for the project.
2. Turns the running image into an app commit: a semver tag -> the app repo's tag vX.Y.Z (or X.Y.Z); a sha tag
   (`<sha>`, `<sha>-manual`, `<sha>-<digits>`) -> that commit; a mutable tag on a container -> the pod's
   image digest looked up in ECR (its sha tag). Mutable image-volume refs are not used.
3. Compares with the last processed commit of that slot. The first sighting is a baseline (no notes). When
   the commit moved forward it lists the PRs merged in old..new (reverts cancel their original), finds each
   PR's monday item (a `monday: <url>` line or the one item link in the PR body as it was at merge time, or
   else one update on an allowed board that links the PR and was written by the owner or the PR's author),
   and queues one note per item for the item's creator. A slot advances only once all of that succeeded.
4. Sends queued notes as a bot DM from a fixed Thai template, after re-checking that the env/project is
   still enabled and live, the item and its creator are unchanged, the recipient is still allowed, the slot
   still runs that commit or a newer one, and the rate limits. dry_run notes go to the owner only.
5. DMs the owner one English summary of what happened (each condition reported once).

Nothing here decides who gets a message except code: the recipient is the item creator's Slack id from the
Nix-built people map, and it must be the owner or an allowlisted colleague.

Config: $RELEASE_NOTES_CONFIG (JSON from Nix). State: $RELEASE_NOTES_STATE (default
~/.local/state/release-notes): state.json (atomic writes), ledger.jsonl (ids only, no names or text), .lock.
"""
import datetime, fcntl, fnmatch, hashlib, json, os, re, subprocess, sys, time, urllib.error, urllib.parse, urllib.request

HOUR = 3600
STUCK = 6 * HOUR          # a slot or note that keeps failing transiently gets one summary line after this
UNSETTLED = HOUR          # mixed digests / an incomplete rollout this long -> one summary line
AUTH_REPEAT = 12 * HOUR   # expired-login reminder at most this often per env
CLAIM_UNKNOWN = HOUR      # a claimed note not found in the DM after this long -> "unknown outcome"
RUN_BUDGET = 8 * 60       # stop starting new work after this many seconds
MAX_COMMITS = 500         # larger ranges are reported, not announced
MAX_PRS_PER_SLOT = 60     # after the monorepo path filter
MAX_PRS_SCANNED = 300     # before it
MONDAY_PAGES = 200
SEMVER = re.compile(r"^v?\d+(?:\.\d+){1,3}$")
SHA_TAG = re.compile(r"^([0-9a-f]{7,40})(?:-(?:manual|\d{4,8}))?$")
PR_URL = re.compile(r"https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/(\d+)(?![\d])")
REVERT = re.compile(r'^Revert "(.+)"$')
JULY_LINE = re.compile(r"^july-task:[ \t]*(july-[A-Za-z0-9_.-]+)[ \t]*$", re.M)
TASK_ID = re.compile(r"^july-[A-Za-z0-9_.-]{1,80}$")
CHANNEL_RE = re.compile(r"^[CDG][A-Z0-9]{6,15}$")
THREAD_RE = re.compile(r"^\d{9,11}\.\d{6}$")
LONG_LIVED = {"main", "master", "develop", "dev", "staging"}
REVERT_REF = re.compile(r"(?:^|\s)Reverts\s+(?:([\w.-]+/[\w.-]+))?#(\d+)", re.M)
ENV_LABEL = {"dev": "DEV", "qa": "QA", "uat": "UAT", "prod": "PROD"}


class Transient(Exception):
    pass


class Permanent(Exception):
    pass


class EnvError(Exception):
    """kubectl/aws could not run: kind is auth, tool, network or other."""
    def __init__(self, kind, msg=""):
        super().__init__(msg or kind)
        self.kind = kind


def classify(stderr):
    s = stderr.lower()
    if "executable file not found" in s or "no such file or directory" in s and "exec" in s:
        return "tool"
    if any(k in s for k in ("sso", "token has expired", "expired", "credentials", "you must be logged in")):
        return "auth"
    if any(k in s for k in ("unable to connect", "i/o timeout", "no such host", "connection refused",
                             "timeout", "network is unreachable", "tls handshake")):
        return "network"
    return "other"


# ── outside world ──────────────────────────────────────────────────────────────────────────────────────
class IO:
    """Every external call. Tests replace it."""

    def __init__(self, cfg):
        self.cfg = cfg
        self._tokens = {}

    def now(self):
        return time.time()

    def _run(self, argv, timeout, env=None):
        try:
            p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout,
                               env={**os.environ, **(env or {})})
        except FileNotFoundError:
            raise EnvError("tool", argv[0])
        except subprocess.TimeoutExpired:
            raise EnvError("network", f"{argv[0]} timed out")
        return p.returncode, p.stdout, p.stderr

    def kubectl(self, context, namespace, kind):
        rc, out, err = self._run(["kubectl", "--context", context, "-n", namespace, "get", kind, "-o", "json",
                                  "--request-timeout=20s"], 45)
        if rc != 0:
            raise EnvError(classify(err), err.strip().splitlines()[-1][:200] if err.strip() else "kubectl failed")
        return json.loads(out)

    def ecr_tags(self, env_cfg, repository, digest):
        argv = ["aws", "ecr", "describe-images", "--region", env_cfg["aws_region"], "--repository-name", repository,
                "--image-ids", f"imageDigest={digest}", "--output", "json"]
        if env_cfg.get("registry_id"):
            argv += ["--registry-id", env_cfg["registry_id"]]
        rc, out, err = self._run(argv, 45, {"AWS_PROFILE": env_cfg["aws_profile"]})
        if rc != 0:
            if "ImageNotFound" in err or "RepositoryNotFound" in err:
                return []
            raise EnvError(classify(err), "aws ecr failed")
        tags = []
        for d in json.loads(out).get("imageDetails", []):
            tags += d.get("imageTags") or []
        return tags

    def gh(self, path):
        """GET a GitHub REST path (with query string). 404/422 -> Permanent."""
        rc, out, err = self._run(["gh", "api", "-H", "Accept: application/vnd.github+json", path], 60)
        if rc != 0:
            if re.search(r"HTTP (404|422)", err):
                raise Permanent(f"GitHub {path.split('?')[0]}: not found")
            raise Transient(f"GitHub call failed ({err.strip()[:120]})")
        return json.loads(out)

    def gh_graphql(self, query, strings, ints):
        assert query.lstrip().startswith("query"), "read-only GraphQL only"
        argv = ["gh", "api", "graphql", "-f", f"query={query}"]
        for k, v in strings.items():
            argv += ["-f", f"{k}={v}"]
        for k, v in ints.items():
            argv += ["-F", f"{k}={int(v)}"]
        rc, out, err = self._run(argv, 60)
        try:
            d = json.loads(out) if out.strip() else {}
        except ValueError:
            d = {}
        errors = d.get("errors") or []
        if any(e.get("type") in ("NOT_FOUND", "FORBIDDEN") for e in errors):
            raise Permanent(f"GitHub GraphQL: {errors[0].get('message', '')[:120]}")
        if rc != 0 or errors or "data" not in d:
            raise Transient(f"GitHub GraphQL failed ({err.strip()[:120]})")
        return d["data"]

    def keychain(self, account):
        if account not in self._tokens:
            rc, out, _ = self._run(["/usr/bin/security", "find-generic-password", "-s", "hermes-agent", "-a", account,
                                    "-w"], 10)
            if rc != 0 or not out.strip():
                raise EnvError("auth", f"Keychain item hermes-agent/{account} missing or locked")
            self._tokens[account] = out.strip()
        return self._tokens[account]

    def monday(self, query, variables=None):
        assert query.lstrip().startswith("query"), "read-only monday queries only"
        req = urllib.request.Request("https://api.monday.com/v2",
                                     data=json.dumps({"query": query, "variables": variables or {}}).encode(),
                                     headers={"Authorization": self.keychain("monday-api-token"),
                                              "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=40) as r:
                d = json.load(r)
        except (OSError, ValueError) as e:
            raise Transient(f"monday request failed ({e.__class__.__name__})")
        if d.get("errors") or d.get("error_message"):
            raise Transient("monday API error")
        return d["data"]

    def slack(self, method, **params):
        """Form-encoded Slack Web API call with the bot token. Returns the JSON body (ok may be false).
        Network trouble raises Transient: the caller treats a post as ambiguous then."""
        data = urllib.parse.urlencode({k: (json.dumps(v) if isinstance(v, (dict, list)) else v)
                                       for k, v in params.items() if v is not None}).encode()
        req = urllib.request.Request(f"https://slack.com/api/{method}", data=data,
                                     headers={"Authorization": f"Bearer {self.keychain('slack-bot-token')}",
                                              "Content-Type": "application/x-www-form-urlencoded"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code == 429:  # Slack's rate limit: the call was refused, nothing was posted
                return {"ok": False, "error": "ratelimited"}
            raise Transient(f"Slack {method} failed (HTTP {e.code})")
        except (OSError, ValueError) as e:
            raise Transient(f"Slack {method} failed ({e.__class__.__name__})")


# ── small helpers ──────────────────────────────────────────────────────────────────────────────────────
def ts(iso):
    if not iso:
        return None
    return datetime.datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()


def parse_image(ref):
    """'host/path/name:tag@sha256:d' -> (path, name, tag, digest). host is dropped when it looks like one."""
    digest = None
    if "@" in ref:
        ref, digest = ref.split("@", 1)
    tag = None
    last = ref.rsplit("/", 1)[-1]
    if ":" in last:
        ref, tag = ref.rsplit(":", 1)
    parts = ref.split("/")
    if len(parts) > 1 and ("." in parts[0] or ":" in parts[0] or parts[0] == "localhost"):
        parts = parts[1:]
    return "/".join(parts), parts[-1], tag, digest


def tag_kind(tag):
    if tag and SEMVER.match(tag):
        return "semver"
    if tag and SHA_TAG.match(tag):
        return "sha"
    return None


def env_mode(cfg, project, env):
    """'live', 'dry' or None (off)."""
    p = cfg["projects"].get(project)
    e = (p or {}).get("envs", {}).get(env)
    if p is None or e is None or not p.get("enabled", True) or not e.get("enabled", True):
        return None
    if cfg.get("dry_run", True) or p.get("dry_run") or e.get("dry_run"):
        return "dry"
    return "live"


def one_line(s, limit):
    s = re.sub(r"\s+", " ", s or "").strip()
    return s if len(s) <= limit else s[:limit - 1] + "…"


def slack_escape(s):
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


# ── state ──────────────────────────────────────────────────────────────────────────────────────────────
class Store:
    def __init__(self, state_dir):
        self.dir = state_dir
        os.makedirs(state_dir, mode=0o700, exist_ok=True)
        self.path = os.path.join(state_dir, "state.json")
        try:
            with open(self.path) as f:
                self.s = json.load(f)
        except FileNotFoundError:
            self.s = {}
        for k in ("slots", "modes", "outbox", "noted", "reported", "open", "monday"):
            self.s.setdefault(k, {})

    def save(self):
        tmp = self.path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(self.s, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)
        dfd = os.open(self.dir, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)

    def ledger(self, **entry):
        fd = os.open(os.path.join(self.dir, "ledger.jsonl"), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a") as f:
            f.write(json.dumps(entry) + "\n")


class Run:
    def __init__(self, cfg, people, io, store):
        self.cfg, self.io, self.st = cfg, io, store
        self.s = store.s
        self.people = people
        self.by_monday = {str(p["monday"]): p for p in people if p.get("monday")}
        self.by_github = {p["github"].lower(): p for p in people if p.get("github")}
        self.by_slack = {p["slack"]: p for p in people}
        self.allowed = set(cfg["allowed_slack_ids"])
        self.owner = cfg["owner_slack_id"]
        self.owner_monday = str((self.by_slack.get(self.owner) or {}).get("monday") or "")
        self.account = cfg["monday_account"]
        self.lines = []          # summary lines for the owner: [condition key or None, text]
        self.staged = {}         # condition keys of this run's lines; marked reported once the summary is posted
        self.observed = {}       # slot key -> observation, this run
        self.present = set()     # project/env/ns/deployment seen in a successful listing (settled or not)
        self.synced = False      # monday index refreshed this run
        self.resolved = {}       # slot key -> sha this run resolved the running image to
        self.ledger = self.load_ledger(cfg.get("july_task_ledger"))
        self._gh_login = None
        self.env_ok = set()      # project/env read successfully this run
        self.started = io.now()
        self.compare_cache = {}

    @staticmethod
    def load_ledger(path):
        """July's task ledger (july_task.py): task id -> {requester, channel, thread_ts, github, started_at, monday}."""
        out, dup = {}, set()
        if not path:
            return out
        def good(r):
            return (isinstance(r, dict) and isinstance(r.get("id"), str) and TASK_ID.match(r["id"])
                    and all(isinstance(r.get(k), str) for k in ("requester", "channel", "thread_ts", "github"))
                    and isinstance(r.get("started_at"), (int, float)) and not isinstance(r.get("started_at"), bool)
                    and (r.get("monday") is None or isinstance(r.get("monday"), str)))
        try:
            with open(path, errors="replace") as f:
                for line in f:
                    try:
                        r = json.loads(line)
                    except (ValueError, RecursionError):
                        continue
                    if not good(r):
                        continue
                    if r["id"] in out:
                        dup.add(r["id"])  # an id used twice can't tell which task a PR belongs to
                    out[r["id"]] = r
        except (FileNotFoundError, OSError):
            pass
        for i in dup:
            out[i] = {"id": i, "duplicate": True}
        return out

    def gh_login(self):
        if self._gh_login is None:
            self._gh_login = (self.io.gh("user").get("login") or "").lower()
        return self._gh_login

    # summary ----------------------------------------------------------------------------------------------
    def report(self, key, text, repeat=None):
        """Queue a summary line once per key (or again after `repeat` seconds)."""
        if key:
            last = self.s["reported"].get(key)
            if key in self.staged or last and (repeat is None or self.io.now() - last < repeat):
                return
            self.staged[key] = self.io.now()
        self.lines.append([key, text])

    def age(self, key, first_key, text):
        """Track how long something has been failing; report after STUCK, then daily."""
        first = self.s["open"].setdefault(first_key, self.io.now())
        if self.io.now() - first > STUCK:
            self.report(key, text, repeat=24 * HOUR)

    def clear_age(self, first_key):
        self.s["open"].pop(first_key, None)

    def out_of_time(self):
        return self.io.now() - self.started > RUN_BUDGET

    # observation ------------------------------------------------------------------------------------------
    def observe_env(self, project, env, ecfg, images):
        """Return {slot key: observation} for fully rolled-out slots of this env."""
        out = {}
        for ns in ecfg["namespaces"]:
            ctx = ecfg["context"]
            deps = self.io.kubectl(ctx, ns, "deployments")["items"]
            rss = self.io.kubectl(ctx, ns, "replicasets")["items"]
            pods = self.io.kubectl(ctx, ns, "pods")["items"]
            again = {d["metadata"]["uid"]: d for d in self.io.kubectl(ctx, ns, "deployments")["items"]}
            for d in deps:
                for key, obs in self.observe_deployment(project, env, ecfg, ns, d, rss, pods, again, images):
                    out[key] = obs
        return out

    def observe_deployment(self, project, env, ecfg, ns, d, rss, pods, again, images):
        md, spec, status = d["metadata"], d.get("spec", {}), d.get("status", {})
        name, uid = md["name"], md["uid"]
        tmpl = spec.get("template", {}).get("spec", {})
        slots = []
        for c in tmpl.get("containers", []):
            path, base, tag, digest = parse_image(c.get("image", ""))
            if base in images:
                slots.append(("c", c["name"], path, base, tag, digest))
        for v in tmpl.get("volumes", []) or []:
            ref = (v.get("image") or {}).get("reference")
            if ref:
                path, base, tag, digest = parse_image(ref)
                if base in images:
                    slots.append(("v", v["name"], path, base, tag, digest))
        if not slots:
            return []
        dkey = f"{project}/{env}/{ns}/{name}"
        self.present.add(dkey)
        replicas = spec.get("replicas", 1)
        if replicas == 0:
            return []
        rev = (md.get("annotations") or {}).get("deployment.kubernetes.io/revision")
        later = again.get(uid)
        conds = {c.get("type"): c for c in status.get("conditions", []) or []}
        settled = (later is not None
                   and later["metadata"].get("generation") == md.get("generation")
                   and (later["metadata"].get("annotations") or {}).get("deployment.kubernetes.io/revision") == rev
                   and status.get("observedGeneration", 0) >= md.get("generation", 0)
                   and status.get("replicas") == status.get("updatedReplicas") == status.get("availableReplicas")
                   == status.get("readyReplicas") == replicas
                   and (conds.get("Progressing") or {}).get("reason") != "ProgressDeadlineExceeded")
        rs = [r for r in rss
              if any(o.get("uid") == uid for o in r["metadata"].get("ownerReferences", []) or [])
              and (r["metadata"].get("annotations") or {}).get("deployment.kubernetes.io/revision") == rev]
        mine = []
        if settled and len(rs) == 1:
            rsuid = rs[0]["metadata"]["uid"]
            mine = [p for p in pods
                    if any(o.get("uid") == rsuid for o in p["metadata"].get("ownerReferences", []) or [])
                    and not p["metadata"].get("deletionTimestamp")
                    and p.get("status", {}).get("phase") == "Running"
                    and any(c.get("type") == "Ready" and c.get("status") == "True"
                            for c in p.get("status", {}).get("conditions", []) or [])]
        if not settled or len(rs) != 1 or len(mine) != replicas:
            self.age_unsettled(dkey, f"{dkey}: the rollout hasn't completed for over an hour; no notes until it does.")
            return []
        rs_md = rs[0]["metadata"]
        starts = [ts(p["status"].get("startTime")) for p in mine if p["status"].get("startTime")]
        result = []
        for kind, sname, path, base, tag, digest in slots:
            key = f"{dkey}/{kind}:{sname}"
            if kind == "c":
                ids = {(cs.get("imageID") or "").split("@")[-1] for p in mine
                       for cs in p["status"].get("containerStatuses", []) or [] if cs.get("name") == sname}
                ids.discard("")
                if len(ids) != 1:
                    self.age_unsettled(key, f"{key}: pods run different images for over an hour; no notes.")
                    continue
                value = ids.pop()
            else:
                if not tag_kind(tag) and not digest:
                    self.report(f"mutable:{key}:{tag}",
                                f"{key}: image volume uses the mutable tag `{tag}`; release notes need a version or sha tag.")
                    continue
                value = f"{tag}@{digest}" if digest else tag
            self.s["open"].pop(f"unsettled:{key}", None)
            result.append((key, {"project": project, "env": env, "deployment": name, "image": base, "path": path,
                                 "tag": tag, "kind": kind, "value": value, "rs": rs_md["uid"], "pinned": bool(digest),
                                 "rs_created": ts(rs_md.get("creationTimestamp")),
                                 "pod_start": max(starts) if starts else None}))
        self.s["open"].pop(f"unsettled:{dkey}", None)
        return result

    def age_unsettled(self, key, text):
        first = self.s["open"].setdefault(f"unsettled:{key}", self.io.now())
        if self.io.now() - first > UNSETTLED:
            self.report(f"unsettled:{key}:{int(first)}", text)

    # commit resolution ------------------------------------------------------------------------------------
    def resolve(self, obs, ecfg, img):
        """Observation -> full commit sha of the app repo. Permanent if it can't be known."""
        repo = img["repo"]
        tag, kind = obs["tag"], tag_kind(obs["tag"])
        if kind and obs["kind"] == "c" and obs.get("pinned"):
            # `<tag>@sha256:...`: Kubernetes runs the digest, so the tag must be one of the digest's registry tags
            if tag not in self.io.ecr_tags(ecfg, obs["path"], obs["value"]):
                raise Permanent(f"{obs['image']}: tag {tag} is not a registry tag of the running digest")
        if kind == "semver":
            for t in ([tag] if tag.startswith("v") else [f"v{tag}", tag]):
                try:
                    ref = self.io.gh(f"repos/{repo}/git/ref/tags/{urllib.parse.quote(t)}")
                except Permanent:
                    continue
                o = ref["object"]
                if o["type"] == "tag":
                    o = self.io.gh(f"repos/{repo}/git/tags/{o['sha']}")["object"]
                return o["sha"], tag
            raise Permanent(f"no tag v{tag.lstrip('v')} in {repo}")
        if kind == "sha":
            short = SHA_TAG.match(tag).group(1)
            return self.io.gh(f"repos/{repo}/commits/{short}")["sha"], short[:7]
        if obs["kind"] != "c":
            raise Permanent("mutable image-volume ref")
        tags = self.io.ecr_tags(ecfg, obs["path"], obs["value"])
        shas = []
        for t in tags:
            if tag_kind(t) == "sha":
                try:
                    shas.append(self.io.gh(f"repos/{repo}/commits/{SHA_TAG.match(t).group(1)}")["sha"])
                except Permanent:
                    pass
        shas = list(dict.fromkeys(shas))
        if not shas:
            raise Permanent(f"the running image of {obs['image']} has no commit tag in the registry")
        best = shas[0]
        for s in shas[1:]:
            st = self.compare_status(repo, best, s)
            if st == "ahead":
                best = s
            elif st == "diverged":
                raise Permanent(f"the running image of {obs['image']} carries unrelated commit tags")
        return best, best[:7]

    def compare_status(self, repo, base, head):
        k = (repo, base, head)
        if k not in self.compare_cache:
            if base == head:
                self.compare_cache[k] = "identical"
            else:
                self.compare_cache[k] = self.io.gh(f"repos/{repo}/compare/{base}...{head}?per_page=1")["status"]
        return self.compare_cache[k]

    def commits_between(self, repo, base, head):
        shas, page = [], 1
        while True:
            d = self.io.gh(f"repos/{repo}/compare/{base}...{head}?per_page=100&page={page}")
            if d.get("total_commits", 0) > MAX_COMMITS:
                raise Permanent(f"{d['total_commits']} commits between the two versions; too many to announce")
            batch = [(c["sha"], (c.get("commit") or {}).get("message") or "") for c in d.get("commits", [])]
            shas += batch
            if len(batch) < 100 or len(shas) >= d.get("total_commits", 0):
                return shas
            page += 1

    def prs_between(self, repo, base, head, paths, env):
        commits = self.commits_between(repo, base, head)
        inrange = {c for c, _ in commits}
        direct = {m.group(1) for _, msg in commits for m in re.finditer(r"This reverts commit ([0-9a-f]{40})", msg)}
        prs = {}
        for sha, _ in commits:
            for pr in self.io.gh(f"repos/{repo}/commits/{sha}/pulls?per_page=100"):
                if pr.get("merged_at") and pr.get("merge_commit_sha") in inrange:
                    prs[pr["number"]] = pr
        for n in [n for n, p in prs.items() if p.get("merge_commit_sha") in direct]:
            del prs[n]  # reverted by a plain `git revert` commit in the same range
        if len(prs) > MAX_PRS_SCANNED:
            raise Permanent(f"{len(prs)} PRs between the two versions; too many to announce")
        if paths:
            prs = {n: p for n, p in prs.items() if self.touches(repo, n, paths)}
        if len(prs) > MAX_PRS_PER_SLOT:
            raise Permanent(f"{len(prs)} PRs between the two versions; too many to announce")
        drop = self.reverts(repo, prs, env)
        return [prs[n] for n in sorted(prs) if n not in drop]

    def reverts(self, repo, prs, env):
        """PR numbers to leave out: reverts and what they revert, by GitHub's "Reverts owner/repo#N" body ref, or
        by title when exactly one PR in the range has the reverted title. A revert of a revert brings the
        original back (odd/even parity). Unsent notes for a reverted PR are cancelled."""
        by_title = {}
        for n, p in prs.items():
            by_title.setdefault(re.sub(r"\s*\(#\d+\)$", "", p["title"] or ""), []).append(n)
        target = {}
        for n, p in prs.items():
            m = REVERT_REF.search(p.get("body") or "")
            if m and (m.group(1) or repo).lower() == repo.lower():
                target[n] = int(m.group(2))
                continue
            t = REVERT.match(re.sub(r"\s*\(#\d+\)$", "", p["title"] or ""))
            if t:
                cands = by_title.get(t.group(1), [])
                if len(cands) == 1:
                    target[n] = cands[0]
                else:
                    target[n] = None
                    self.report(f"revert:{repo}#{n}", f"{repo}#{n} is a revert whose original isn't clear; "
                                                      "no note for it.")
        drop = set(target)
        for n in sorted(target):
            t, depth, seen = target[n], 1, {n}
            while t in target and target[t] is not None and t not in seen:
                seen.add(t)
                t, depth = target[t], depth + 1
            if t is None or t in seen or target.get(t, 0) is None:
                self.report(f"revert:{repo}#{n}", f"{repo}#{n}: revert chain loops or is unclear; no note for it.")
                continue
            root_reverted = depth % 2 == 1
            if t in prs:
                if root_reverted:
                    drop.add(t)
                else:
                    drop.discard(t)
            elif root_reverted:
                for nid, note in self.s["outbox"].items():
                    if (note["repo"] == repo and note["env"] == env and note["status"] in ("pending", "held")
                            and any(x["n"] == t for x in note["prs"])):
                        note["prs"] = [x for x in note["prs"] if x["n"] != t]
                        self.s["noted"].pop(f"{note['item']}|{env}|{repo}|{t}", None)
                        if not note["prs"]:
                            note.update(status="skipped", reason=f"#{t} was reverted")
                self.report(f"revert:{repo}#{n}", f"{repo}#{n} reverts #{t} from an earlier deploy; no note.")
        return drop

    def touches(self, repo, number, paths):
        page = 1
        while True:
            files = self.io.gh(f"repos/{repo}/pulls/{number}/files?per_page=100&page={page}")
            for f in files:
                if any(fnmatch.fnmatchcase(f["filename"], g) for g in paths):
                    return True
            if len(files) < 100:
                return False
            page += 1

    # PR -> monday item ------------------------------------------------------------------------------------
    PR_QUERY = ("query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,name:$name){"
                "pullRequest(number:$number){body lastEditedAt mergedAt author{login} "
                "userContentEdits(first:100){nodes{editedAt deletedAt diff}}}}}")

    def body_at_merge(self, repo, number):
        owner, name = repo.split("/")
        pr = self.io.gh_graphql(self.PR_QUERY, {"owner": owner, "name": name}, {"number": number})
        pr = pr["repository"]["pullRequest"]
        merged, edited = ts(pr["mergedAt"]), ts(pr.get("lastEditedAt"))
        author = ((pr.get("author") or {}).get("login") or "").lower()
        if edited is None or edited <= merged:
            return (pr["body"] or "").replace("\r\n", "\n"), author
        edits = sorted((e for e in pr["userContentEdits"]["nodes"]
                        if e.get("editedAt") and ts(e["editedAt"]) <= merged),
                       key=lambda e: ts(e["editedAt"]), reverse=True)
        if edits and edits[0].get("diff") is not None and not edits[0].get("deletedAt"):
            return edits[0]["diff"].replace("\r\n", "\n"), author
        raise Permanent(f"{repo}#{number}: its description as of the merge can't be read")

    def item_links(self, body):
        acct = re.escape(self.account)
        url = rf"https://{acct}\.monday\.com/boards/(\d+)(?:/views/\d+)?/pulses/(\d+)"
        line = re.findall(rf"^monday:\s*{url}\s*$", body, re.M)
        if line:
            return {(b, i) for b, i in line}
        return {(b, i) for b, i in re.findall(url + r"(?![\d])", body)}

    def sync_monday(self, boards):
        """Index the allowed boards' updates by id: {update id: {item, creator, board, created, prs}}. Each run re-reads
        updates newer than (last newest - 2 days); in that window, updates that vanished are dropped and edited
        ones replaced, so a corrected or deleted link stops binding."""
        if self.synced:
            return
        ups_idx = self.s["monday"].setdefault("updates", {})
        synced = self.s["monday"].setdefault("synced", {})
        q = ("query($b:[ID!],$p:Int!){boards(ids:$b){updates(limit:100,page:$p)"
             "{id item_id creator_id created_at text_body body}}}")
        for b in sorted({str(x) for x in boards}):
            since = synced.get(b)
            newest, seen, complete = since, set(), False
            for page in range(1, MONDAY_PAGES + 1):
                if self.out_of_time():
                    raise Transient("out of time while reading monday")
                bd = self.io.monday(q, {"b": [b], "p": page})["boards"]
                ups = bd[0]["updates"] if bd else []
                for u in ups:
                    uid = str(u["id"])
                    seen.add(uid)
                    prs = sorted({f"https://github.com/{r}/pull/{n}".lower()
                                  for r, n in PR_URL.findall(f"{u.get('text_body') or ''} {u.get('body') or ''}")})
                    if prs:
                        ups_idx[uid] = {"item": str(u["item_id"]), "creator": str(u.get("creator_id")), "board": b,
                                        "created": u.get("created_at") or "", "prs": prs}
                    else:
                        ups_idx.pop(uid, None)
                    newest = max(newest or "", u.get("created_at") or "")
                old = since and ups and all((u.get("created_at") or "") < since for u in ups)
                if len(ups) < 100 or old:
                    complete = True
                    break
            if complete:
                for uid, u in list(ups_idx.items()):
                    if u["board"] == b and (not since or u["created"] >= since) and uid not in seen:
                        del ups_idx[uid]
            if newest:
                synced[b] = (datetime.datetime.fromisoformat(newest.replace("Z", "+00:00"))
                             - datetime.timedelta(days=2)).isoformat().replace("+00:00", "Z")
        self.s["monday"].pop("prs", None)  # pre-release index format
        self.synced = True

    def monday_hits(self, link):
        link = link.lower()
        return [u for u in self.s["monday"].get("updates", {}).values() if link in u["prs"]]

    def july_task_for_pr(self, repo, pr, body):
        """-> the ledger record of the July task this PR came from, or None. The PR must name exactly one task
        (`july-task: <id>` line), sit on that task's branch (`july/<id>...`), be opened by the owner's GitHub
        account after the task started, in the task's repo; the recipient comes from the ledger, never the PR."""
        ids = set(JULY_LINE.findall(body))
        if not ids:
            return None
        link = pr["html_url"]
        tid = ids.pop() if len(ids) == 1 else None
        rec = self.ledger.get(tid) if tid else None
        head = ((pr.get("head") or {}).get("ref") or "")
        why = None
        if tid is None:
            why = "names several July tasks"
        elif rec is None:
            why = f"names July task {tid}, which July never started"
        elif rec.get("duplicate"):
            why = f"names July task {tid}, an id July used twice"
        elif head != f"july/{tid}" and not head.startswith(f"july/{tid}-"):
            why = f"isn't on the task's branch (july/{tid}-…)"
        elif (rec.get("github") or "") != repo.lower():
            why = "is in another repo than the task"
        elif (ts(pr.get("created_at")) or 0) < (rec.get("started_at") or 0):
            why = "was opened before the task started"
        elif not self.gh_login() or ((pr.get("user") or {}).get("login") or "").lower() != self.gh_login():
            why = "wasn't opened by the owner's GitHub account"
        elif rec.get("requester") not in self.allowed or rec.get("requester") not in self.by_slack \
                or not CHANNEL_RE.match(rec.get("channel") or "") \
                or not THREAD_RE.match(rec.get("thread_ts") or ""):
            why = "has a task record July can't reply to"
        if why:
            self.report(f"july:{repo}#{pr['number']}", f"{link} {why}; no thread note.")
            return None
        return rec

    def item_for_pr(self, repo, pr, boards, body, author, quiet=False):
        """-> monday item id (str), or None with a summary line (none when quiet). Permanent/Transient propagate."""
        number, link = pr["number"], pr["html_url"]
        boards = {str(b) for b in boards}
        links = self.item_links(body)
        if links:
            bad = {b for b, _ in links if b not in boards}
            items = {i for _, i in links}
            if bad:
                self.report(f"board:{repo}#{number}", f"{link} links a monday item on a board not allowed for {repo}; no note.")
                return None
            if len(items) > 1:
                self.report(f"multi:{repo}#{number}", f"{link} links {len(items)} monday items; no note (add one `monday: <url>` line).")
                return None
            return items.pop()
        hits = self.monday_hits(link)
        authors = {self.owner_monday} | ({str(self.by_github[author].get("monday") or "")} if author in self.by_github else set())
        authors -= {"", "None"}
        items = {h["item"] for h in hits if h["board"] in boards and h["creator"] in authors}
        if len(items) == 1:
            return items.pop()
        if len(items) > 1:
            self.report(f"multi:{repo}#{number}", f"{link} is linked from {len(items)} monday items; no note.")
        elif not quiet:
            self.report(f"nomatch:{repo}#{number}", f"{link} ({one_line(pr.get('title'), 80)}): no monday task found; no note.")
        return None

    def items(self, ids):
        """{id: item} for the ids monday returns. An id is absent only when monday returned nothing for it alone."""
        q = "query($i:[ID!]){items(ids:$i,limit:25){id name creator_id state board{id}}}"
        ids, out = sorted(ids), {}
        for i in range(0, len(ids), 25):
            for it in self.io.monday(q, {"i": ids[i:i + 25]})["items"]:
                out[str(it["id"])] = it
        for i in [x for x in ids if x not in out]:
            for it in self.io.monday(q, {"i": [i]})["items"]:
                out[str(it["id"])] = it
        return out

    # per-slot change handling -----------------------------------------------------------------------------
    def process_slot(self, key, obs, ecfg, img, mode):
        prev = self.s["slots"].get(key)
        if prev and prev["value"] == obs["value"]:
            if not prev.get("unresolved"):
                self.resolved[key] = prev["sha"]
            return
        repo = img["repo"]
        try:
            sha, shown = self.resolve(obs, ecfg, img)
        except Permanent as e:
            self.report(f"resolve:{key}:{obs['value']}", f"{key}: {e}; no notes for this deploy.")
            if prev:
                prev.update(value=obs["value"], unresolved=True)  # keep sha as the next range's base
            return
        new = {"value": obs["value"], "sha": sha, "shown": shown, "rs": obs["rs"], "image": obs["image"]}
        self.resolved[key] = sha
        if not prev:
            self.s["slots"][key] = new
            return
        if prev["sha"] == sha:
            self.s["slots"][key] = new
            return
        try:
            status = self.compare_status(repo, prev["sha"], sha)
            prs = self.prs_between(repo, prev["sha"], sha, img.get("paths"), obs["env"]) if status == "ahead" else []
        except Permanent as e:
            self.report(f"range:{key}:{sha}", f"{key}: {e}; no notes for the deploy of {shown}.")
            self.s["slots"][key] = new
            return
        if status == "behind":
            self.s["slots"][key] = new
            self.rollback(key, obs, prev, sha)
            return
        if status != "ahead":
            self.report(f"diverged:{key}:{sha}", f"{key}: now runs {shown}, which is not a successor of {prev['shown']}; no notes.")
            self.s["slots"][key] = new
            return
        deployed = obs["rs_created"] if obs["rs"] != prev.get("rs") else (obs["pod_start"] or self.io.now())
        per_item, per_task = {}, {}
        for pr in prs:
            number = pr["number"]
            head = ((pr.get("head") or {}).get("ref") or "")
            if head in LONG_LIVED or head.startswith("release/"):
                # a promotion PR (develop -> main): the PRs merged into its head carry the tasks
                self.report(f"promo:{repo}#{number}", f"{pr['html_url']} merges `{head}` (a promotion PR); not bound to a task.")
                continue
            try:
                body, author = self.body_at_merge(repo, number)
                rec = self.july_task_for_pr(repo, pr, body)
                item = self.item_for_pr(repo, pr, img.get("boards", []), body, author, quiet=rec is not None)
            except Permanent as e:
                self.report(f"pr:{repo}#{number}", f"{e}; no note.")
                continue
            if rec:
                per_task.setdefault(rec["id"], (rec, []))[1].append(pr)
            if item:
                per_item.setdefault(item, []).append(pr)
        infos = self.items(set(per_item))
        base = {"status": "pending", "created": self.io.now(), "env": obs["env"], "project": obs["project"],
                "repo": repo, "slot": key, "sha": sha, "shown": shown, "service": obs["deployment"],
                "deployed": deployed, "mode": mode}

        def fresh_prs(item_key, plist):
            fresh = [p for p in plist if f"{item_key}|{obs['env']}|{repo}|{p['number']}" not in self.s["noted"]]
            for p in fresh:
                self.s["noted"][f"{item_key}|{obs['env']}|{repo}|{p['number']}"] = self.io.now()
            return fresh

        def add(item_key, fresh, **extra):
            note = dict(base, item=item_key, prs=[{"n": p["number"], "url": p["html_url"],
                                                  "title": one_line(p["title"], 120)} for p in fresh], **extra)
            nid = hashlib.sha256(f"{item_key}|{obs['env']}|{repo}|{sha}|{[p['number'] for p in fresh]}".encode()).hexdigest()[:20]
            self.s["outbox"][nid] = note
            return nid, note

        thread_people = {}  # PR number -> {Slack id: thread note id}
        for tid, (rec, plist) in per_task.items():
            fresh = fresh_prs(f"july:{tid}", plist)
            if fresh:
                tnid, _ = add(f"july:{tid}", fresh, kind="thread", task=tid, to=rec["requester"],
                              channel=rec["channel"], thread_ts=rec["thread_ts"])
                for p in fresh:
                    thread_people.setdefault(p["number"], {})[rec["requester"]] = tnid
        for item, plist in per_item.items():
            info = infos.get(item)
            creator = (self.by_monday.get(str((info or {}).get("creator_id"))) or {}).get("slack")
            fresh = fresh_prs(item, plist)
            if not fresh:
                continue
            # PRs the same person also gets in a task thread: their DM stands by (one note per thread note) and goes
            # out only if that thread note doesn't; the other PRs get the usual DM
            groups = {}
            for p in fresh:
                groups.setdefault(thread_people.get(p["number"], {}).get(creator), []).append(p)
            if not info or info.get("state") != "active":
                nid, _ = add(item, fresh, status="skipped", reason="monday item not found or not active")
                self.report(f"skip:{nid}", f"{repo}: monday item {item} is gone or archived; no note.")
            else:
                for tnid, group in groups.items():
                    add(item, group, name=one_line(info["name"], 150), board=str(info["board"]["id"]),
                        creator=str(info["creator_id"]), **({"standby": [tnid]} if tnid else {}))
        self.s["slots"][key] = new

    def rollback(self, key, obs, prev, sha):
        sent = [n for n in self.s["outbox"].values()
                if n["slot"] == key and n["status"] == "sent" and n["sha"] == prev["sha"]]
        extra = f" Notes already sent for {prev['shown']}: {len(sent)}." if sent else ""
        self.report(f"rollback:{key}:{sha}", f"{key}: rolled back from {prev['shown']} to {sha[:7]}.{extra}")

    # sending ----------------------------------------------------------------------------------------------
    @staticmethod
    def title(n):
        if n.get("kind") == "thread":
            return n["prs"][0]["title"] if n.get("prs") else n["item"]
        return n.get("name") or n["item"]

    def bot_id(self):
        if not getattr(self, "_bot_id", None):
            try:
                r = self.io.slack("auth.test")
            except Transient:
                return None
            self._bot_id = r.get("bot_id") if r.get("ok") else None
        return self._bot_id

    def recipient(self, note):
        if note.get("kind") == "thread":
            p = self.by_slack.get(note.get("to") or "")
            return p if p and p["slack"] in self.allowed else None
        p = self.by_monday.get(note.get("creator") or "")
        if not p or p["slack"] not in self.allowed:
            return None
        return p

    def message(self, note, late):
        env = ENV_LABEL.get(note["env"], note["env"].upper())
        name = note["prs"][0]["title"] if note.get("kind") == "thread" else note["name"]
        head = f"🚀 ปล่อยขึ้น {env} แล้ว: {name}" + (" (แจ้งช้า)" if late else "")
        parts = [("t", head + "\n"), ("t", f"เวอร์ชัน: {note['shown']} ({note['service']})\n")]
        if note.get("kind") == "thread":
            item_url = (self.ledger.get(note.get("task")) or {}).get("monday") or ""
            m = re.match(rf"^https://{re.escape(self.account)}\.monday\.com/boards/(\d+)(?:/views/\d+)?/pulses/\d+$", item_url)
            imgs = (self.cfg["projects"].get(note["project"]) or {}).get("images") or {}
            boards = {str(b) for i in imgs.values() if i.get("repo") == note["repo"] for b in i.get("boards", [])}
            if not m or m.group(1) not in boards:
                item_url = ""
        else:
            item_url = f"https://{self.account}.monday.com/boards/{note['board']}/pulses/{note['item']}"
        if item_url:
            parts += [("t", "งาน: "), ("l", item_url, item_url), ("t", "\n")]
        for p in note["prs"]:
            parts += [("t", "PR: "), ("l", p["url"], p["url"]), ("t", f" ({p['title']})\n")]
        parts.append(("t", "มีคำถามติดต่อพี่โอติสได้เลย — July"))
        elements, plain = [], []
        hosts = {f"{self.account}.monday.com", "github.com"}
        for part in parts:
            if part[0] == "l":
                if urllib.parse.urlparse(part[1]).hostname not in hosts or urllib.parse.urlparse(part[1]).scheme != "https":
                    raise Permanent("unexpected link host")
                elements.append({"type": "link", "url": part[1], "text": part[2]})
                plain.append(part[2])
            else:
                elements.append({"type": "text", "text": part[1]})
                plain.append(part[1])
        blocks = [{"type": "rich_text", "elements": [{"type": "rich_text_section", "elements": elements}]}]
        return slack_escape("".join(plain)), blocks, "".join(plain)

    def deliver(self):
        out = self.s["outbox"]
        live = [n for n in out.values() if n["status"] in ("pending", "held", "claimed")]
        if not live:
            return
        try:
            infos = self.items({n["item"] for n in live if n.get("kind") != "thread"})
        except (Transient, EnvError):
            infos = None  # couldn't check: nothing is skipped or sent this run, claims are still recovered
        now = self.io.now()
        def recent(n):
            if n["status"] == "claimed":
                return True  # unresolved: always counts
            if n["status"] == "unknown":
                return now - n.get("claimed_at", 0) < CLAIM_UNKNOWN + HOUR
            return n["status"] == "sent" and now - float(n.get("ts") or 0) < HOUR
        sent_hour = [n for n in out.values() if recent(n)]
        for nid, n in sorted(out.items(), key=lambda kv: kv[1]["created"]):
            try:
                if n["status"] == "claimed":
                    self.recover(nid, n)
                elif n["status"] in ("pending", "held") and not self.out_of_time():
                    mode = env_mode(self.cfg, n["project"], n["env"])
                    if mode is None or mode != n["mode"]:
                        self.skip(nid, n, "its env is off or dry_run changed since it was queued")
                    elif self.recipient(n) is None:
                        self.skip(nid, n, "its creator isn't in the people map or isn't allowed")
                    elif infos is not None or n.get("kind") == "thread":
                        self.deliver_one(nid, n, infos or {}, sent_hour)
            except Permanent as e:
                self.skip(nid, n, str(e))
            except (Transient, EnvError):
                continue  # couldn't check or send now; the note stays queued

    def skip(self, nid, n, why, reopen=False):
        n.update(status="skipped", reason=why)
        if reopen:  # its revision isn't running: the same PRs may be announced if they ship again
            for p in n["prs"]:
                self.s["noted"].pop(f"{n['item']}|{n['env']}|{n['repo']}|{p['n']}", None)
        self.report(f"skip:{nid}", f"Not sent ({why}): {self.title(n)} ({n['env']}).")
        self.st.ledger(at=self.io.now(), id=nid, status="skipped", item=n["item"], env=n["env"], repo=n["repo"])

    def deliver_one(self, nid, n, infos, sent_hour):
        now = self.io.now()
        if n.get("standby"):
            states = {(self.s["outbox"].get(t) or {}).get("status") for t in n["standby"]}
            if states & {"sent", "unknown", "dry"}:
                n.update(status="covered", reason="the same person got it in the task thread")
                return
            if None in states:  # the thread note was pruned long ago: don't risk a duplicate
                n.update(status="covered", reason="its thread note is no longer on record")
                self.report(f"skip:{nid}", f"Not sent (its thread note is no longer on record): {self.title(n)} ({n['env']}).")
                return
            if states & {"pending", "held", "claimed"}:
                return  # wait for the thread note
            # the thread note failed or was skipped: send this DM instead
        mode = env_mode(self.cfg, n["project"], n["env"])
        info = infos.get(n["item"])
        person = self.recipient(n)
        img = (self.cfg["projects"][n["project"]].get("images") or {}) if mode else {}
        boards = {str(b) for i in img.values() if i.get("repo") == n["repo"] for b in i.get("boards", [])}
        why = None
        rec = self.ledger.get(n.get("task")) if n.get("kind") == "thread" else None
        if mode is None:
            why = "its env or project is switched off"
        elif mode != n["mode"]:
            why = "dry_run changed since it was queued"
        elif n.get("kind") == "thread":
            if not rec or (rec.get("requester"), rec.get("channel"), rec.get("thread_ts")) != (
                    n["to"], n["channel"], n["thread_ts"]):
                why = "its July task record changed or is gone"
            elif person is None:
                why = "the person who asked isn't allowed or mapped any more"
        elif not info or info.get("state") != "active":
            why = "the monday item is gone or archived"
        elif str(info["creator_id"]) != n["creator"] or str(info["board"]["id"]) != n["board"]:
            why = "the monday item's creator or board changed"
        elif n["board"] not in boards:
            why = "the item's board is not allowed for this repo"
        elif person is None:
            why = "its recipient isn't in the people map or isn't allowed"
        if why:
            return self.skip(nid, n, why)
        if self.observed.get(n["slot"]) is None:
            if f"{n['project']}/{n['env']}" not in self.env_ok or n["slot"].rsplit("/", 1)[0] in self.present:
                self.age(f"wait:{nid}", f"wait:{nid}", f"Still waiting to send {self.title(n)} ({n['env']}): its "
                                                       "service hasn't settled or can't be read.")
                return  # env unreadable, or the Deployment is mid-rollout: wait
            return self.skip(nid, n, "the service is no longer running", reopen=True)
        cur_sha = self.resolved.get(n["slot"])
        if cur_sha is None:
            self.age(f"wait:{nid}", f"wait:{nid}", f"Still waiting to send {self.title(n)} ({n['env']}): the running "
                                                   "image can't be matched to a commit.")
            return  # this run couldn't tell which commit runs: wait
        if cur_sha != n["sha"] and self.compare_status(n["repo"], n["sha"], cur_sha) != "ahead":
            return self.skip(nid, n, "rolled back before it was sent", reopen=True)
        late = n.get("deployed") is not None and now - n["deployed"] > HOUR
        text, blocks, plain = self.message(n, late)
        if n["mode"] == "dry":
            n.update(status="dry")
            if n.get("kind") == "thread":
                where = f"reply in {person['name']}'s July thread" + (" (and copy you)" if n["to"] != self.owner else "")
            else:
                where = f"send to {person['name']}"
            self.lines.append([None, f"[dry run] would {where}:\n{plain}"])
            self.st.ledger(at=now, id=nid, status="dry", item=n["item"], env=n["env"], repo=n["repo"], to=person["slack"])
            return
        mine = [x for x in sent_hour if x.get("to") == person["slack"]]
        limits = self.cfg.get("limits", {})
        if len(sent_hour) >= limits.get("per_hour", 20) or len(mine) >= limits.get("per_recipient_hour", 5):
            if n["status"] != "held":
                self.report(f"held:{nid}", f"Held by the rate limit: {self.title(n)} ({n['env']}) for {person['name']}.")
            n["status"] = "held"
            return
        self.send(nid, n, person, text, blocks)
        sent_hour.append(n)

    def send(self, nid, n, person, text, blocks):
        if n.get("kind") == "thread":
            self.io.keychain("slack-bot-token")  # a locked Keychain must fail before the claim, not after
            channel = n["channel"]  # the thread where the task was asked for
        else:
            try:
                ch = self.io.slack("conversations.open", users=person["slack"])
            except Transient:
                return
            if ch.get("error") == "ratelimited":
                return
            if not ch.get("ok"):
                self.report(f"open:{nid}", f"Couldn't open a DM with {person['name']} ({ch.get('error')}); note not sent.")
                return
            channel = ch["channel"]["id"]
        n.update(status="claimed", channel=channel, claimed_at=self.io.now(), to=person["slack"])
        self.st.save()
        self.st.ledger(at=self.io.now(), id=nid, status="claimed", item=n["item"], env=n["env"], repo=n["repo"],
                       to=person["slack"])
        try:
            r = self.io.slack("chat.postMessage", channel=n["channel"], text=text, blocks=blocks,
                              thread_ts=n.get("thread_ts") if n.get("kind") == "thread" else None,
                              unfurl_links="false", unfurl_media="false",
                              metadata={"event_type": "july_release_note", "event_payload": {"key": nid}})
        except Transient:
            return  # ambiguous: recover() looks for it next run
        if r.get("ok"):
            self.mark_sent(nid, n, r["ts"])
        elif r.get("error") == "ratelimited":
            n.update(status="pending")  # refused for now, nothing was posted: try again next run
            n.pop("claimed_at", None)
        elif r.get("error") in ("internal_error", "fatal_error", "request_timeout", "service_unavailable"):
            return  # may have been posted after all: recover() decides from the DM history
        else:
            n.update(status="failed", reason=r.get("error"))
            self.report(f"failed:{nid}", f"Slack refused the note for {person['name']} ({r.get('error')}).")
            self.st.ledger(at=self.io.now(), id=nid, status="failed", item=n["item"], env=n["env"], repo=n["repo"])

    def mark_sent(self, nid, n, msg_ts):
        link = None
        try:
            r = self.io.slack("chat.getPermalink", channel=n["channel"], message_ts=msg_ts)
            link = r.get("permalink") if r.get("ok") else None
        except Transient:
            pass
        n.update(status="sent", ts=msg_ts, permalink=link)
        p = self.by_slack.get(n["to"], {})
        if n.get("kind") == "thread" and n["to"] != self.owner:
            self.copy_to_owner(n, p.get("name", n["to"]), link)
        self.lines.append([None, f"Sent to {p.get('name', n['to'])}: {self.title(n)} ({n['env']}) {link or ''}".rstrip()])
        self.st.ledger(at=self.io.now(), id=nid, status="sent", item=n["item"], env=n["env"], repo=n["repo"],
                       to=n["to"])

    def copy_to_owner(self, n, name, link):
        """The owner gets a copy of every thread note (best effort; a lost copy only shows in the summary)."""
        text, _, _ = self.message(n, False)
        head = f"สำเนา: ส่งในเธรดของ {slack_escape(name)} แล้ว" + (f" {link}" if link else "")
        try:
            ch = self.io.slack("conversations.open", users=self.owner)
            r = self.io.slack("chat.postMessage", channel=ch["channel"]["id"], text=f"{head}\n{text}",
                              unfurl_links="false", unfurl_media="false") if ch.get("ok") else ch
        except Transient as e:
            r = {"ok": False, "error": str(e)}
        if not r.get("ok"):
            self.lines.append([None, f"Copy of the note in {name}'s thread didn't reach you ({r.get('error')}): {link or ''}"])

    def recover(self, nid, n):
        if not self.bot_id():  # can't tell July's own messages apart right now: try again next run
            return self.age(f"recover:{nid}", f"recover:{nid}", f"Still can't check whether a note reached its "
                            f"recipient ({self.title(n)}, {n['env']}); Slack won't say who July is (auth.test).")
        cursor = None
        for _ in range(20):
            try:
                if n.get("kind") == "thread":
                    r = self.io.slack("conversations.replies", channel=n["channel"], ts=n["thread_ts"],
                                      oldest=str(n["claimed_at"] - 60), include_all_metadata="true", limit="200",
                                      cursor=cursor)
                else:
                    r = self.io.slack("conversations.history", channel=n["channel"], oldest=str(n["claimed_at"] - 60),
                                      include_all_metadata="true", limit="200", cursor=cursor)
            except Transient:
                return self.age(f"recover:{nid}", f"recover:{nid}", f"Still can't check whether a note reached "
                                f"its recipient ({self.title(n)}, {n['env']}); the DM or thread history is unreadable.")
            if r.get("error") in ("ratelimited", "service_unavailable", "internal_error", "fatal_error",
                                  "request_timeout"):
                return self.age(f"recover:{nid}", f"recover:{nid}", f"Still can't check whether a note reached "
                                f"its recipient ({self.title(n)}, {n['env']}); Slack keeps refusing.")
            if not r.get("ok"):
                self.report(f"history:{r.get('error')}", f"Can't read July's DMs or task threads to check sent notes "
                                                          f"({r.get('error')}); check the bot's im:history scope.")
                break
            for m in r.get("messages", []):
                md = m.get("metadata") or {}
                if (md.get("event_type") == "july_release_note" and (md.get("event_payload") or {}).get("key") == nid
                        and m.get("bot_id") and m.get("bot_id") == self.bot_id()):
                    self.clear_age(f"recover:{nid}")
                    self.mark_sent(nid, n, m["ts"])
                    return
            cursor = (r.get("response_metadata") or {}).get("next_cursor")
            if not cursor:
                break
        if self.io.now() - n["claimed_at"] > CLAIM_UNKNOWN:
            self.clear_age(f"recover:{nid}")
            n.update(status="unknown")
            p = self.by_slack.get(n["to"], {})
            self.report(f"unknown:{nid}", f"Unknown whether the note reached {p.get('name', n['to'])}: "
                                          f"{self.title(n)} ({n['env']}). Check July's DM or the task thread.")

    # run --------------------------------------------------------------------------------------------------
    def forget_removed(self):
        """Drop state of envs and images no longer configured, so re-adding them later starts from a baseline."""
        live = {f"{pr}/{e}" for pr, p in self.cfg["projects"].items() for e in (p.get("envs") or {})}
        self.s["modes"] = {k: v for k, v in self.s["modes"].items() if k in live}
        keep = {}
        for k, v in self.s["slots"].items():
            pr, env = k.split("/")[:2]
            if f"{pr}/{env}" in live and v.get("image", "") in ((self.cfg["projects"][pr].get("images") or {}).keys() | {""}):
                keep[k] = v
        self.s["slots"] = keep

    def prune(self):
        now = self.io.now()
        self.s["outbox"] = {k: n for k, n in self.s["outbox"].items()
                            if n["status"] in ("pending", "held", "claimed") or now - n["created"] < 30 * 24 * HOUR}
        self.s["noted"] = {k: t for k, t in self.s["noted"].items() if now - t < 365 * 24 * HOUR}
        self.s["reported"] = {k: t for k, t in self.s["reported"].items() if now - t < 90 * 24 * HOUR}
        self.s["open"] = {k: t for k, t in self.s["open"].items() if now - t < 30 * 24 * HOUR}

    def main(self):
        cfg = self.cfg
        self.forget_removed()
        self.prune()
        # one monday read per run, for every board of every project that has an env on
        boards = {b for pr, p in cfg["projects"].items() if any(env_mode(cfg, pr, e) for e in (p.get("envs") or {}))
                  for i in (p.get("images") or {}).values() for b in i.get("boards", [])}
        monday_ok = True
        try:
            if boards:
                self.sync_monday(boards)
            self.clear_age("monday")
        except (Transient, EnvError) as e:
            monday_ok = False
            self.age("monday:stuck", "monday", f"monday reads keep failing ({e}).")
        for project, p in sorted(cfg["projects"].items()):
            for env, ecfg in sorted((p.get("envs") or {}).items()):
                penv = f"{project}/{env}"
                mode = env_mode(cfg, project, env)
                if self.s["modes"].get(penv) != mode:
                    # switched on/off or dry<->live: start over from what runs now (never back-fill), and drop
                    # notes queued under the old mode
                    self.s["slots"] = {k: v for k, v in self.s["slots"].items() if not k.startswith(penv + "/")}
                    self.s["modes"][penv] = mode
                    for nid, n in self.s["outbox"].items():
                        if f"{n['project']}/{n['env']}" == penv and n["status"] in ("pending", "held"):
                            self.skip(nid, n, "its env was switched or dry_run changed")
                if mode is None or self.out_of_time():
                    continue
                images = p.get("images") or {}
                try:
                    obs = self.observe_env(project, env, ecfg, images)
                except EnvError as e:
                    if e.kind == "auth":
                        self.report(f"auth:{penv}", f"{penv}: can't read the cluster (login expired?). "
                                    f"Run `aws sso login` for its profile; notes wait until then.", repeat=AUTH_REPEAT)
                    else:
                        self.age(f"env:{penv}:{e.kind}", f"env:{penv}", f"{penv}: cluster read keeps failing ({e.kind}).")
                    continue
                self.clear_age(f"env:{penv}")
                self.env_ok.add(penv)
                self.observed.update(obs)
                if not monday_ok:
                    # without the task index no new deploy is processed (redone next run); unchanged slots still
                    # count as running their commit, so queued notes that don't need monday can go out
                    for key, o in obs.items():
                        prev = self.s["slots"].get(key)
                        if prev and prev["value"] == o["value"] and not prev.get("unresolved"):
                            self.resolved[key] = prev["sha"]
                    continue
                for key, o in sorted(obs.items()):
                    if self.out_of_time():
                        break
                    snapshot = json.dumps([self.s["slots"].get(key), self.s["outbox"], self.s["noted"]])
                    try:
                        self.process_slot(key, o, ecfg, images[o["image"]], mode)
                        self.clear_age(f"slot:{key}")
                    except (Transient, EnvError) as e:
                        # undo partial work for this slot; it is redone next run
                        prev, self.s["outbox"], self.s["noted"] = json.loads(snapshot)
                        if prev is None:
                            self.s["slots"].pop(key, None)
                        else:
                            self.s["slots"][key] = prev
                        self.age(f"slot:{key}:stuck", f"slot:{key}", f"{key}: still failing after 6 h ({e}).")
                    except Permanent as e:
                        self.report(f"perm:{key}:{o['value']}", f"{key}: {e}; no notes for this deploy.")
                        if key in self.s["slots"]:
                            self.s["slots"][key].update(value=o["value"], unresolved=True)
                self.st.save()
        self.deliver()
        self.st.save()
        self.summary()
        self.s["last_ok_at"] = self.io.now()
        self.st.save()
        metric(self.s["last_ok_at"])

    def summary(self):
        """Post [key, text] lines to the owner: last run's unposted ones first (unless reported again this run), at
        most 100 lines / 35k chars per message; the rest waits for the next run. Keys are marked reported only
        once their line was posted."""
        carried = [l for l in self.s.get("unsent", []) if not (l[0] and l[0] in self.staged)]
        lines = carried + self.lines
        if not lines:
            self.s["unsent"] = []
            return
        batch, size = [], 0
        for l in lines:
            n = len(slack_escape(l[1])) + 4
            if len(batch) >= 100 or size + n > 35000:
                break
            batch.append(l)
            size += n
        rest = lines[len(batch):] if batch else lines[1:]
        body = [slack_escape(t) for _, t in batch] if batch else [slack_escape(lines[0][1])[:35000]]
        if not batch:  # a single oversized line
            batch = [lines[0]]
        text = "Release notes:\n" + "\n".join(f"• {t}" for t in body)
        if rest:
            text += f"\n• … {len(rest)} more in the next summary."
        try:
            ch = self.io.slack("conversations.open", users=self.owner)
            r = self.io.slack("chat.postMessage", channel=ch["channel"]["id"], text=text,
                              unfurl_links="false", unfurl_media="false") if ch.get("ok") else ch
        except Transient as e:
            r = {"ok": False, "error": str(e)}
        if r.get("ok"):
            now = self.io.now()
            self.s["reported"].update({k: now for k, _ in batch if k})
            self.s["unsent"] = rest[-300:]
        else:
            self.s["unsent"] = lines[-300:]
            if len(lines) > 300:
                self.s["unsent"][0] = [None, f"… {len(lines) - 299} older summary lines were dropped."]
            print(f"release-notes: owner summary not sent ({r.get('error')}); its lines wait for the next run")


def metric(last_ok):
    """release_notes_last_ok_timestamp for node_exporter (secret-free; scraped like the other textfiles)."""
    d = os.environ.get("RELEASE_NOTES_TEXTFILE_DIR")
    if not d or not os.path.isdir(d):
        return
    tmp = os.path.join(d, ".release_notes.prom.tmp")
    with open(tmp, "w") as f:
        f.write("# HELP release_notes_last_ok_timestamp Last complete release-notes run.\n"
                "# TYPE release_notes_last_ok_timestamp gauge\n"
                f"release_notes_last_ok_timestamp {int(last_ok)}\n")
    os.replace(tmp, os.path.join(d, "release_notes.prom"))


def load_config():
    with open(os.environ["RELEASE_NOTES_CONFIG"]) as f:
        cfg = json.load(f)
    people = cfg.get("people") or []
    allowed = set(cfg["allowed_slack_ids"])
    if cfg["owner_slack_id"] not in allowed or any(p["slack"] not in allowed for p in people):
        raise SystemExit("release-notes: the people map names a Slack id outside the allowlist")
    return cfg, people


def main():
    cfg, people = load_config()
    state_dir = os.environ.get("RELEASE_NOTES_STATE") or os.path.expanduser("~/.local/state/release-notes")
    os.makedirs(state_dir, mode=0o700, exist_ok=True)
    lock = open(os.path.join(state_dir, ".lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return
    store = Store(state_dir)
    try:
        Run(cfg, people, IO(cfg), store).main()
    except EnvError as e:
        print(f"release-notes: {e.kind}: {e}")
        store.save()
        sys.exit(1)


if __name__ == "__main__":
    main()
