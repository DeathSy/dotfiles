#!/usr/bin/python3 -I
"""Tests for release_notes.py with fake kubectl, ECR, GitHub, monday and Slack.

Run: /usr/bin/python3 -I -B hermes/release-notes/tests/test_release_notes.py
"""
import copy, json, os, sys, tempfile, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import release_notes as rn  # noqa: E402

OWNER, ALICE, BOB = "UOWNER", "UALICE", "UBOB"
T0 = 1_800_000_000.0
SHA = {k: (k * 40)[:40] for k in "abcdef"}


def config(dry_run=False, envs=None):
    return {
        "dry_run": dry_run, "owner_slack_id": OWNER, "allowed_slack_ids": [OWNER, ALICE, BOB],
        "monday_account": "acme", "limits": {"per_hour": 20, "per_recipient_hour": 5},
        "people": [{"name": "Owner", "slack": OWNER, "monday": "1", "github": "owner"},
                   {"name": "Alice", "slack": ALICE, "monday": "2", "github": "alice"},
                   {"name": "Bob", "slack": BOB, "monday": "3", "github": "bob"}],
        "projects": {"mac": {"envs": envs or {"qa": {"context": "ctx", "namespaces": ["ns"], "aws_profile": "p",
                                                     "aws_region": "r"}},
                             "images": {"svc": {"repo": "org/svc", "boards": [10]}}}},
    }


def deployment(tag, digest="sha256:d1", replicas=1, gen=1, rev="1", volume=None):
    containers = [{"name": "svc", "image": f"123.dkr.ecr.r.amazonaws.com/svc:{tag}"}]
    vols = []
    if volume:
        containers = [{"name": "svc", "image": "public.ecr.aws/node:22@sha256:base"}]
        vols = [{"name": "app", "image": {"reference": f"123.dkr.ecr.r.amazonaws.com/svc:{volume}"}}]
    return {"metadata": {"name": "svc", "uid": "D1", "generation": gen,
                         "annotations": {"deployment.kubernetes.io/revision": rev}},
            "spec": {"replicas": replicas, "template": {"spec": {"containers": containers, "volumes": vols}}},
            "status": {"observedGeneration": gen, "replicas": replicas, "updatedReplicas": replicas,
                       "availableReplicas": replicas, "readyReplicas": replicas,
                       "conditions": [{"type": "Progressing", "reason": "NewReplicaSetAvailable"}]}}


def cluster(tag, digest="sha256:d1", rev="1", replicas=1, volume=None):
    d = deployment(tag, digest, replicas=replicas, rev=rev, volume=volume)
    rs = {"metadata": {"uid": f"RS{rev}", "creationTimestamp": "2027-01-15T08:00:00Z",
                       "annotations": {"deployment.kubernetes.io/revision": rev},
                       "ownerReferences": [{"uid": "D1"}]}}
    pods = [{"metadata": {"ownerReferences": [{"uid": f"RS{rev}"}]},
             "status": {"phase": "Running", "startTime": "2027-01-15T08:00:00Z",
                        "conditions": [{"type": "Ready", "status": "True"}],
                        "containerStatuses": [{"name": "svc", "imageID": f"x/svc@{digest}"}]}}
            for _ in range(replicas)]
    return {"deployments": {"items": [d]}, "replicasets": {"items": [rs]}, "pods": {"items": pods}}


class FakeIO:
    def __init__(self):
        self.t = T0
        self.cluster = cluster("1.0.0")
        self.kube_error = None
        self.ecr = {}
        self.tags = {"v1.0.0": SHA["a"], "v1.1.0": SHA["b"], "v1.2.0": SHA["c"]}
        self.order = [SHA["a"], SHA["b"], SHA["c"], SHA["d"]]   # linear history
        self.pulls = {}        # commit sha -> [pr]
        self.bodies = {}       # pr number -> body
        self.updates = {10: []}
        self.items_ = {"500": {"id": "500", "name": "Faster *KYC* <!here>", "creator_id": "2", "state": "active",
                               "board": {"id": "10"}}}
        self.posts, self.slack_fail, self.monday_fail = [], None, False

    def now(self):
        return self.t

    def keychain(self, account):
        if getattr(self, "locked", False):
            raise rn.EnvError("auth", "locked")
        return "token"

    def kubectl(self, ctx, ns, kind):
        if self.kube_error:
            raise rn.EnvError(self.kube_error)
        return copy.deepcopy(self.cluster[kind])

    def ecr_tags(self, ecfg, repo, digest):
        return self.ecr.get(digest, [])

    def gh(self, path):
        base, _, q = path.partition("?")
        parts = base.split("/")
        if "/git/ref/tags/" in base:
            t = parts[-1]
            if t not in self.tags:
                raise rn.Permanent("no tag")
            return {"object": {"type": "commit", "sha": self.tags[t]}}
        if "/compare/" in base:
            a, b = parts[-1].split("...")
            ia, ib = self.order.index(a), self.order.index(b)
            commits = self.order[ia + 1:ib + 1] if ib > ia else []
            status = "identical" if ia == ib else ("ahead" if ib > ia else "behind")
            return {"status": status, "total_commits": len(commits), "commits": [{"sha": c} for c in commits]}
        if base.endswith("/pulls") and "/commits/" in base:
            return copy.deepcopy(self.pulls.get(parts[-2], []))
        if "/commits/" in base:
            for full in self.order:
                if full.startswith(parts[-1]):
                    return {"sha": full}
            raise rn.Permanent("no commit")
        if base.endswith("/files"):
            return [{"filename": "apps/core/x.ts"}]
        if base == "user":
            return {"login": "owner"}
        raise AssertionError(path)

    def gh_graphql(self, query, strings, ints):
        n = ints["number"]
        body = self.bodies.get(n, "")
        return {"repository": {"pullRequest": {"body": body, "lastEditedAt": None, "mergedAt": "2027-01-15T07:00:00Z",
                                               "author": {"login": "alice"}, "userContentEdits": {"nodes": []}}}}

    def monday(self, query, variables=None):
        if self.monday_fail:
            raise rn.Transient("monday down")
        if "updates" in query:
            b = int(variables["b"][0])
            return {"boards": [{"updates": self.updates.get(b, []) if variables["p"] == 1 else []}]}
        return {"items": [self.items_[i] for i in variables["i"] if i in self.items_]}

    def slack(self, method, **kw):
        if method == "conversations.open":
            return {"ok": True, "channel": {"id": "D" + kw["users"]}}
        if method == "chat.postMessage":
            if self.slack_fail == "transient":
                raise rn.Transient("net")
            self.posts.append(kw)
            return {"ok": True, "ts": f"{len(self.posts)}.0"}
        if method == "chat.getPermalink":
            return {"ok": True, "permalink": "https://slack/p" + kw["message_ts"]}
        if method == "auth.test":
            return {"ok": True, "bot_id": "BJULY"}
        if method == "conversations.history":
            return {"ok": True, "messages": [{"ts": "9.0", "bot_id": p.get("bot_id", "BJULY"), "metadata": p.get("metadata")}
                                             for p in self.posts if p["channel"] == kw["channel"] and not p.get("thread_ts")]}
        if method == "conversations.replies":
            return {"ok": True, "messages": [{"ts": "9.0", "bot_id": p.get("bot_id", "BJULY"), "metadata": p.get("metadata")}
                                             for p in self.posts if p["channel"] == kw["channel"]
                                             and p.get("thread_ts") == kw["ts"]]}
        raise AssertionError(method)


def pr(n, sha, title="Add feature", head="feat/x", body=None, author="owner", created="2027-01-15T06:00:00Z"):
    return {"number": n, "html_url": f"https://github.com/org/svc/pull/{n}", "title": title, "merged_at": "2027",
            "merge_commit_sha": sha, "head": {"ref": head}, "body": body or "", "user": {"login": author},
            "created_at": created}


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.io = FakeIO()
        self.cfg = config()

    def run_once(self):
        store = rn.Store(self.dir)
        r = rn.Run(self.cfg, self.cfg["people"], self.io, store)
        r.main()
        self.io.t += 600
        return r

    def state(self):
        with open(os.path.join(self.dir, "state.json")) as f:
            return json.load(f)

    def notes_to(self, who):
        return [p for p in self.io.posts if p["channel"] == "D" + who]

    def ship(self, tag, digest, rev):
        self.io.cluster = cluster(tag, digest, rev=rev)


class Flow(Base):
    def setUp(self):
        super().setUp()
        self.io.pulls[SHA["b"]] = [pr(7, SHA["b"])]
        self.io.bodies[7] = "Does things\nmonday: https://acme.monday.com/boards/10/pulses/500\n"

    def test_baseline_then_note_to_item_creator(self):
        self.run_once()
        self.assertEqual(self.io.posts, [])
        self.ship("1.1.0", "sha256:d2", "2")
        self.run_once()
        notes = self.notes_to(ALICE)
        self.assertEqual(len(notes), 1)
        self.assertIn("ปล่อยขึ้น QA แล้ว", notes[0]["text"])
        self.assertIn("&lt;!here&gt;", notes[0]["text"])            # escaped fallback
        self.assertEqual(notes[0]["unfurl_links"], "false")
        self.assertEqual(notes[0]["metadata"]["event_type"], "july_release_note")
        summary = self.notes_to(OWNER)
        self.assertTrue(summary and "Sent to Alice" in summary[-1]["text"])

    def test_no_double_send(self):
        self.run_once()
        self.ship("1.1.0", "sha256:d2", "2")
        self.run_once()
        self.run_once()
        self.assertEqual(len(self.notes_to(ALICE)), 1)

    def test_dry_run_goes_to_owner_only_and_never_backfills(self):
        self.cfg["dry_run"] = True
        self.run_once()
        self.ship("1.1.0", "sha256:d2", "2")
        self.run_once()
        self.assertEqual(self.notes_to(ALICE), [])
        self.assertIn("would send to Alice", self.notes_to(OWNER)[-1]["text"])
        self.cfg["dry_run"] = False
        self.run_once()
        self.assertEqual(self.notes_to(ALICE), [])

    def test_rollback_reports_and_sends_nothing(self):
        self.ship("1.1.0", "sha256:d2", "2")
        self.run_once()
        self.ship("1.0.0", "sha256:d1", "3")
        self.run_once()
        self.assertEqual(self.notes_to(ALICE), [])
        self.assertIn("rolled back", self.notes_to(OWNER)[-1]["text"])

    def test_auth_error_holds_and_reports_once(self):
        self.run_once()
        self.io.kube_error = "auth"
        self.ship("1.1.0", "sha256:d2", "2")
        self.run_once()
        self.run_once()
        owner = [p["text"] for p in self.notes_to(OWNER)]
        self.assertEqual(sum("aws sso login" in t for t in owner), 1)
        self.io.kube_error = None
        self.run_once()
        self.assertEqual(len(self.notes_to(ALICE)), 1)

    def test_unmapped_creator_is_skipped(self):
        self.io.items_["500"]["creator_id"] = "99"
        self.run_once()
        self.ship("1.1.0", "sha256:d2", "2")
        self.run_once()
        self.assertEqual([p for p in self.io.posts if p["channel"] != "D" + OWNER], [])
        self.assertIn("people map", self.notes_to(OWNER)[-1]["text"])

    def test_monday_down_at_send_keeps_note(self):
        self.run_once()
        self.ship("1.1.0", "sha256:d2", "2")
        store = rn.Store(self.dir)
        r = rn.Run(self.cfg, self.cfg["people"], self.io, store)
        orig = r.deliver
        r.deliver = lambda: None
        r.main()                                      # queues the note only
        r.deliver = orig
        self.io.monday_fail = True
        r2 = rn.Run(self.cfg, self.cfg["people"], self.io, rn.Store(self.dir))
        r2.deliver()
        self.assertEqual([n["status"] for n in r2.s["outbox"].values()], ["pending"])

    def test_ambiguous_post_recovered_from_dm_history(self):
        self.run_once()
        self.ship("1.1.0", "sha256:d2", "2")
        self.io.slack_fail = "transient"
        self.run_once()
        st = self.state()
        self.assertEqual([n["status"] for n in st["outbox"].values()], ["claimed"])
        self.io.slack_fail = None
        self.io.posts.append({"channel": "DUALICE", "metadata": {"event_type": "july_release_note",
                                                                 "event_payload": {"key": list(st["outbox"])[0]}}})
        self.run_once()
        st = self.state()
        self.assertEqual([n["status"] for n in st["outbox"].values()], ["sent"])

    def test_rate_limit_holds(self):
        self.cfg["limits"]["per_recipient_hour"] = 0
        self.run_once()
        self.ship("1.1.0", "sha256:d2", "2")
        self.run_once()
        self.assertEqual(self.notes_to(ALICE), [])
        self.assertIn("rate limit", self.notes_to(OWNER)[-1]["text"])


class Evidence(Base):
    def test_update_link_by_pr_author_counts(self):
        self.io.pulls[SHA["b"]] = [pr(7, SHA["b"])]
        self.io.updates[10] = [{"id": "u1", "item_id": "500", "creator_id": "2", "created_at": "2027-01-01",
                                "text_body": "PR: https://github.com/org/svc/pull/7", "body": ""}]
        self.run_once()
        self.ship("1.1.0", "sha256:d2", "2")
        self.run_once()
        self.assertEqual(len(self.notes_to(ALICE)), 1)

    def test_update_by_someone_else_does_not_count(self):
        self.io.pulls[SHA["b"]] = [pr(7, SHA["b"])]
        self.io.updates[10] = [{"id": "u1", "item_id": "500", "creator_id": "3", "created_at": "2027-01-01",
                                "text_body": "https://github.com/org/svc/pull/7", "body": ""}]
        self.run_once()
        self.ship("1.1.0", "sha256:d2", "2")
        self.run_once()
        self.assertEqual(self.notes_to(ALICE) + self.notes_to(BOB), [])

    def test_pr_number_boundary(self):
        self.io.pulls[SHA["b"]] = [pr(7, SHA["b"])]
        self.io.updates[10] = [{"id": "u1", "item_id": "500", "creator_id": "2", "created_at": "2027-01-01",
                                "text_body": "https://github.com/org/svc/pull/77", "body": ""}]
        self.run_once()
        self.ship("1.1.0", "sha256:d2", "2")
        self.run_once()
        self.assertEqual(self.notes_to(ALICE), [])

    def test_board_not_allowed(self):
        self.io.pulls[SHA["b"]] = [pr(7, SHA["b"])]
        self.io.bodies[7] = "https://acme.monday.com/boards/99/pulses/500"
        self.run_once()
        self.ship("1.1.0", "sha256:d2", "2")
        self.run_once()
        self.assertEqual(self.notes_to(ALICE), [])

    def test_two_item_links_need_a_monday_line(self):
        self.io.pulls[SHA["b"]] = [pr(7, SHA["b"])]
        self.io.bodies[7] = ("https://acme.monday.com/boards/10/pulses/500 related "
                             "https://acme.monday.com/boards/10/pulses/501")
        self.run_once()
        self.ship("1.1.0", "sha256:d2", "2")
        self.run_once()
        self.assertEqual(self.notes_to(ALICE), [])

    def test_revert_pair_cancels(self):
        self.io.pulls[SHA["b"]] = [pr(7, SHA["b"])]
        self.io.pulls[SHA["c"]] = [pr(8, SHA["c"], title='Revert "Add feature"', body="Reverts org/svc#7")]
        self.io.bodies[7] = "monday: https://acme.monday.com/boards/10/pulses/500"
        self.run_once()
        self.ship("1.2.0", "sha256:d3", "2")
        self.run_once()
        self.assertEqual(self.notes_to(ALICE), [])

    def test_revert_of_revert_brings_original_back(self):
        self.io.order = [SHA["a"], SHA["b"], SHA["c"], SHA["d"], SHA["e"]]
        self.io.tags["v1.3.0"] = SHA["d"]
        self.io.pulls[SHA["b"]] = [pr(7, SHA["b"])]
        self.io.pulls[SHA["c"]] = [pr(8, SHA["c"], title='Revert "Add feature"', body="Reverts org/svc#7")]
        self.io.pulls[SHA["d"]] = [pr(9, SHA["d"], title='Revert "Revert "Add feature""', body="Reverts org/svc#8")]
        self.io.bodies[7] = "monday: https://acme.monday.com/boards/10/pulses/500"
        self.run_once()
        self.ship("1.3.0", "sha256:d4", "2")
        self.run_once()
        self.assertEqual(len(self.notes_to(ALICE)), 1)

    def test_promotion_pr_not_bound(self):
        self.io.pulls[SHA["b"]] = [pr(7, SHA["b"], head="develop",
                                      body="monday: https://acme.monday.com/boards/10/pulses/500")]
        self.io.bodies[7] = "monday: https://acme.monday.com/boards/10/pulses/500"
        self.run_once()
        self.ship("1.1.0", "sha256:d2", "2")
        self.run_once()
        self.assertEqual(self.notes_to(ALICE), [])


class Images(Base):
    def test_latest_resolved_through_ecr(self):
        self.io.pulls[SHA["b"]] = [pr(7, SHA["b"])]
        self.io.bodies[7] = "monday: https://acme.monday.com/boards/10/pulses/500"
        self.io.ecr = {"sha256:d1": ["latest", SHA["a"][:7]], "sha256:d2": ["latest", SHA["b"][:7]]}
        self.io.cluster = cluster("latest", "sha256:d1")
        self.run_once()
        self.io.cluster = cluster("latest", "sha256:d2", rev="1")    # same RS, new digest (Always pull)
        self.run_once()
        self.assertEqual(len(self.notes_to(ALICE)), 1)

    def test_mutable_volume_ref_reported(self):
        self.io.cluster = cluster("x", volume="latest")
        self.run_once()
        self.assertIn("mutable tag", self.notes_to(OWNER)[-1]["text"])

    def test_volume_semver_counts(self):
        self.io.pulls[SHA["b"]] = [pr(7, SHA["b"])]
        self.io.bodies[7] = "monday: https://acme.monday.com/boards/10/pulses/500"
        self.io.cluster = cluster("x", volume="1.0.0")
        self.run_once()
        self.io.cluster = cluster("x", volume="1.1.0", rev="2")
        self.run_once()
        self.assertEqual(len(self.notes_to(ALICE)), 1)

    def test_incomplete_rollout_waits(self):
        self.io.pulls[SHA["b"]] = [pr(7, SHA["b"])]
        self.io.bodies[7] = "monday: https://acme.monday.com/boards/10/pulses/500"
        self.run_once()
        c = cluster("1.1.0", "sha256:d2", rev="2")
        c["deployments"]["items"][0]["status"]["availableReplicas"] = 0
        self.io.cluster = c
        self.run_once()
        self.assertEqual(self.notes_to(ALICE), [])
        self.ship("1.1.0", "sha256:d2", "2")
        self.run_once()
        self.assertEqual(len(self.notes_to(ALICE)), 1)


class Message(unittest.TestCase):
    def test_link_hosts_are_checked(self):
        cfg = config()
        r = rn.Run(cfg, cfg["people"], FakeIO(), rn.Store(tempfile.mkdtemp()))
        note = {"env": "qa", "board": "10", "item": "500", "name": "x", "shown": "1.1.0", "service": "svc",
                "prs": [{"n": 1, "url": "https://evil.example/pull/1", "title": "t"}]}
        with self.assertRaises(rn.Permanent):
            r.message(note, False)

    def test_tags(self):
        self.assertEqual(rn.tag_kind("1.9.6.3"), "semver")
        self.assertEqual(rn.tag_kind("e9614a4-manual"), "sha")
        self.assertEqual(rn.tag_kind("67ea87c-111326"), "sha")
        self.assertIsNone(rn.tag_kind("latest"))
        self.assertEqual(rn.parse_image("123.dkr.ecr.r.amazonaws.com/mac-core:9640477@sha256:ee")[1:],
                         ("mac-core", "9640477", "sha256:ee"))


class Review(Base):
    """Cases from the T1 code review."""

    def setUp(self):
        super().setUp()
        self.io.pulls[SHA["b"]] = [pr(7, SHA["b"])]
        self.io.bodies[7] = "monday: https://acme.monday.com/boards/10/pulses/500"

    def queue_only(self):
        r = rn.Run(self.cfg, self.cfg["people"], self.io, rn.Store(self.dir))
        r.deliver = lambda: None
        r.main()
        self.io.t += 600
        return r

    def test_permanent_range_error_advances_slot(self):
        self.run_once()
        self.ship("1.1.0", "sha256:d2", "2")
        real = self.io.gh
        self.io.gh = lambda path: (_ for _ in ()).throw(rn.Permanent("compare 404")) if "/compare/" in path else real(path)
        self.run_once()
        self.assertEqual(self.state()["slots"]["mac/qa/ns/svc/c:svc"]["sha"], SHA["b"])
        self.io.gh = real
        self.io.pulls[SHA["c"]] = [pr(8, SHA["c"])]
        self.io.bodies[8] = "monday: https://acme.monday.com/boards/10/pulses/500"
        self.ship("1.2.0", "sha256:d3", "3")
        self.run_once()
        notes = self.notes_to(ALICE)
        self.assertEqual(len(notes), 1)
        self.assertIn("/pull/8", notes[0]["text"])
        self.assertNotIn("/pull/7", notes[0]["text"])

    def test_note_waits_while_deployment_mid_rollout(self):
        self.run_once()
        self.ship("1.1.0", "sha256:d2", "2")
        self.queue_only()
        c = cluster("1.2.0", "sha256:d3", rev="3")
        c["deployments"]["items"][0]["status"]["updatedReplicas"] = 0
        self.io.cluster = c
        self.run_once()
        self.assertEqual([n["status"] for n in self.state()["outbox"].values()], ["pending"])

    def test_more_than_25_items_are_checked_in_chunks(self):
        r = rn.Run(self.cfg, self.cfg["people"], self.io, rn.Store(self.dir))
        for i in range(60):
            self.io.items_[str(1000 + i)] = {"id": str(1000 + i), "name": "x", "creator_id": "2", "state": "active",
                                             "board": {"id": "10"}}
        calls = []
        real = self.io.monday
        self.io.monday = lambda q, v=None: (calls.append(len(v["i"])), real(q, v))[1]
        got = r.items({str(1000 + i) for i in range(60)})
        self.assertEqual(len(got), 60)
        self.assertTrue(all(n <= 25 for n in calls))

    def test_removed_project_with_pending_note_does_not_crash(self):
        self.run_once()
        self.ship("1.1.0", "sha256:d2", "2")
        self.queue_only()
        self.cfg = config(envs={"uat": {"context": "ctx", "namespaces": ["ns"], "aws_profile": "p", "aws_region": "r"}})
        self.run_once()
        st = self.state()
        self.assertEqual([n["status"] for n in st["outbox"].values()], ["skipped"])
        self.assertEqual(self.notes_to(ALICE), [])

    def test_readded_env_starts_from_baseline(self):
        self.run_once()
        self.cfg["projects"]["mac"]["envs"]["qa"]["enabled"] = False
        self.run_once()
        self.ship("1.1.0", "sha256:d2", "2")
        self.cfg["projects"]["mac"]["envs"]["qa"]["enabled"] = True
        self.run_once()
        self.assertEqual(self.notes_to(ALICE), [])

    def test_failed_summary_is_repeated(self):
        self.io.cluster = cluster("x", volume="latest")
        real = self.io.slack
        self.io.slack = lambda m, **kw: {"ok": False, "error": "channel_not_found"} if m == "chat.postMessage" else real(m, **kw)
        self.run_once()
        self.io.slack = real
        self.run_once()
        self.assertIn("mutable tag", self.notes_to(OWNER)[-1]["text"])

    def test_creator_change_between_queue_and_send(self):
        self.run_once()
        self.ship("1.1.0", "sha256:d2", "2")
        self.queue_only()
        self.io.items_["500"]["creator_id"] = "3"
        self.run_once()
        self.assertEqual(self.notes_to(ALICE) + self.notes_to(BOB), [])

    def test_rollback_between_queue_and_send_reopens(self):
        self.run_once()
        self.ship("1.1.0", "sha256:d2", "2")
        self.queue_only()
        self.ship("1.0.0", "sha256:d1", "3")
        self.run_once()
        self.assertEqual(self.notes_to(ALICE), [])
        self.ship("1.1.0", "sha256:d2", "4")
        self.run_once()
        self.assertEqual(len(self.notes_to(ALICE)), 1)

    def test_deleted_monday_update_stops_binding(self):
        self.io.bodies[7] = ""
        self.io.updates[10] = [{"id": "u1", "item_id": "500", "creator_id": "1", "created_at": "2027-01-01",
                                "text_body": "https://github.com/org/svc/pull/7", "body": ""}]
        self.run_once()
        self.io.updates[10] = []
        self.ship("1.1.0", "sha256:d2", "2")
        self.run_once()
        self.assertEqual(self.notes_to(ALICE), [])

    def test_body_as_of_merge_uses_edit_history(self):
        def gql(query, strings, ints):
            return {"repository": {"pullRequest": {
                "body": "monday: https://acme.monday.com/boards/10/pulses/999", "lastEditedAt": "2027-01-16T00:00:00Z",
                "mergedAt": "2027-01-15T07:00:00Z", "author": {"login": "alice"},
                "userContentEdits": {"nodes": [
                    {"editedAt": "2027-01-16T00:00:00Z", "deletedAt": None,
                     "diff": "monday: https://acme.monday.com/boards/10/pulses/999"},
                    {"editedAt": "2027-01-14T00:00:00Z", "deletedAt": None,
                     "diff": "monday: https://acme.monday.com/boards/10/pulses/500"}]}}}}
        self.io.gh_graphql = gql
        self.run_once()
        self.ship("1.1.0", "sha256:d2", "2")
        self.run_once()
        self.assertEqual(len(self.notes_to(ALICE)), 1)

    def test_path_globs_filter_monorepo_prs(self):
        self.cfg["projects"]["mac"]["images"]["svc"]["paths"] = ["apps/portal/**"]
        self.run_once()
        self.ship("1.1.0", "sha256:d2", "2")
        self.run_once()
        self.assertEqual(self.notes_to(ALICE), [])   # the PR only touches apps/core

    def test_mixed_digests_wait(self):
        self.run_once()
        c = cluster("latest", "sha256:d2", rev="2", replicas=2)
        c["pods"]["items"][1]["status"]["containerStatuses"][0]["imageID"] = "x/svc@sha256:other"
        self.io.cluster = c
        self.run_once()
        self.assertEqual(self.notes_to(ALICE), [])

    def test_pods_of_another_replicaset_ignored(self):
        self.run_once()
        c = cluster("1.1.0", "sha256:d2", rev="2")
        c["pods"]["items"][0]["metadata"]["ownerReferences"] = [{"uid": "MIGRATION-JOB"}]
        self.io.cluster = c
        self.run_once()
        self.assertEqual(self.notes_to(ALICE), [])

    def test_progress_deadline_exceeded_waits(self):
        self.run_once()
        c = cluster("1.1.0", "sha256:d2", rev="2")
        c["deployments"]["items"][0]["status"]["conditions"] = [{"type": "Progressing", "reason": "ProgressDeadlineExceeded"}]
        self.io.cluster = c
        self.run_once()
        self.assertEqual(self.notes_to(ALICE), [])

    def test_ratelimited_post_goes_back_to_pending(self):
        self.run_once()
        self.ship("1.1.0", "sha256:d2", "2")
        real = self.io.slack
        self.io.slack = lambda m, **kw: {"ok": False, "error": "ratelimited"} if m == "chat.postMessage" else real(m, **kw)
        self.run_once()
        self.assertEqual([n["status"] for n in self.state()["outbox"].values()], ["pending"])
        self.io.slack = real
        self.run_once()
        self.assertEqual(len(self.notes_to(ALICE)), 1)

    def test_dry_preview_is_escaped_once(self):
        self.cfg["dry_run"] = True
        self.run_once()
        self.ship("1.1.0", "sha256:d2", "2")
        self.run_once()
        text = self.notes_to(OWNER)[-1]["text"]
        self.assertIn("&lt;!here&gt;", text)
        self.assertNotIn("&amp;lt;", text)

    # stage-2 code review cases

    def test_held_note_not_sent_when_running_image_is_unresolvable(self):
        self.run_once()
        self.ship("1.1.0", "sha256:d2", "2")
        self.queue_only()
        self.ship("latest", "sha256:unknown", "3")      # rolled to an image with no commit tag
        self.run_once()
        self.assertEqual(self.notes_to(ALICE), [])
        self.assertEqual([n["status"] for n in self.state()["outbox"].values()], ["pending"])

    def test_self_referencing_revert_does_not_hang(self):
        self.io.pulls[SHA["b"]] = [pr(7, SHA["b"], title="Odd", body="Reverts org/svc#7")]
        self.run_once()
        self.ship("1.1.0", "sha256:d2", "2")
        self.run_once()                                   # returns, no infinite loop
        self.assertIn("revert chain", self.notes_to(OWNER)[-1]["text"])

    def test_direct_git_revert_commit_cancels_pr(self):
        real = self.io.gh
        def gh(path):
            d = real(path)
            if "/compare/" in path and "per_page=100" in path:
                for c in d["commits"]:
                    if c["sha"] == SHA["c"]:
                        c["commit"] = {"message": f"Revert stuff\n\nThis reverts commit {SHA['b']}."}
            return d
        self.io.gh = gh
        self.run_once()
        self.ship("1.2.0", "sha256:d3", "2")
        self.run_once()
        self.assertEqual(self.notes_to(ALICE), [])

    def test_revert_in_one_env_keeps_other_env_notes(self):
        self.cfg["projects"]["mac"]["envs"]["dev"] = {"context": "ctx2", "namespaces": ["ns"], "aws_profile": "p",
                                                      "aws_region": "r"}
        self.run_once()
        self.ship("1.1.0", "sha256:d2", "2")
        self.queue_only()                                 # notes queued for dev and qa
        st = self.state()
        self.assertEqual(sorted(n["env"] for n in st["outbox"].values()), ["dev", "qa"])
        r = rn.Run(self.cfg, self.cfg["people"], self.io, rn.Store(self.dir))
        r.reverts("org/svc", {9: pr(9, SHA["c"], title='Revert "Add feature"', body="Reverts org/svc#7")}, "dev")
        r.st.save()
        st = self.state()
        by_env = {n["env"]: n["status"] for n in st["outbox"].values()}
        self.assertEqual(by_env, {"dev": "skipped", "qa": "pending"})

    def test_tag_and_digest_must_agree(self):
        self.io.ecr = {"sha256:d2": ["1.0.0"]}             # the registry says d2 is 1.0.0, the pin says 1.1.0
        self.run_once()
        c = cluster("1.1.0@sha256:d2", "sha256:d2", rev="2")
        self.io.cluster = c
        self.run_once()
        self.assertEqual(self.notes_to(ALICE), [])
        self.assertIn("not a registry tag", self.notes_to(OWNER)[-1]["text"])

    def test_env_switched_while_monday_down_drops_queued_note(self):
        self.run_once()
        self.ship("1.1.0", "sha256:d2", "2")
        self.queue_only()
        self.io.monday_fail = True
        self.cfg["projects"]["mac"]["envs"]["qa"]["enabled"] = False
        self.run_once()
        self.cfg["projects"]["mac"]["envs"]["qa"]["enabled"] = True
        self.io.monday_fail = False
        self.run_once()
        self.assertEqual(self.notes_to(ALICE), [])

    def test_unresolved_claims_count_against_the_limit(self):
        self.cfg["limits"]["per_recipient_hour"] = 1
        self.io.pulls[SHA["c"]] = [pr(8, SHA["c"])]
        self.io.bodies[8] = "monday: https://acme.monday.com/boards/10/pulses/501"
        self.io.items_["501"] = dict(self.io.items_["500"], id="501")
        self.run_once()
        self.ship("1.1.0", "sha256:d2", "2")
        self.io.slack_fail = "transient"
        self.run_once()                                   # first note claimed, outcome unknown
        self.io.slack_fail = None
        self.io.t += 2 * 3600
        self.ship("1.2.0", "sha256:d3", "3")
        self.run_once()
        self.assertEqual(self.notes_to(ALICE), [])        # held: the unknown claim still counts

    # fix re-review cases
    def test_two_projects_sync_every_board(self):
        self.cfg["projects"]["aaa"] = {"envs": {"qa": {"context": "ctx", "namespaces": ["other"], "aws_profile": "p",
                                                       "aws_region": "r"}},
                                       "images": {"zzz": {"repo": "org/zzz", "boards": [20]}}}
        self.io.bodies[7] = ""
        self.io.updates[10] = [{"id": "u1", "item_id": "500", "creator_id": "1", "created_at": "2027-01-01",
                                "text_body": "https://github.com/org/svc/pull/7", "body": ""}]
        self.run_once()
        self.ship("1.1.0", "sha256:d2", "2")
        self.run_once()
        self.assertEqual(len(self.notes_to(ALICE)), 1)

    def test_fatal_error_post_stays_claimed(self):
        self.run_once()
        self.ship("1.1.0", "sha256:d2", "2")
        real = self.io.slack
        self.io.slack = lambda m, **kw: {"ok": False, "error": "fatal_error"} if m == "chat.postMessage" else real(m, **kw)
        self.run_once()
        self.assertEqual([n["status"] for n in self.state()["outbox"].values()], ["claimed"])

    def test_failed_summary_keeps_dry_previews(self):
        self.cfg["dry_run"] = True
        self.run_once()
        self.ship("1.1.0", "sha256:d2", "2")
        real = self.io.slack
        self.io.slack = lambda m, **kw: {"ok": False, "error": "x"} if m == "chat.postMessage" else real(m, **kw)
        self.run_once()
        self.io.slack = real
        self.run_once()
        self.assertIn("would send to Alice", self.notes_to(OWNER)[-1]["text"])
        self.run_once()
        self.assertEqual(sum("would send" in p["text"] for p in self.notes_to(OWNER)), 1)

    def test_chain_through_ambiguous_revert_touches_nothing(self):
        r = rn.Run(self.cfg, self.cfg["people"], self.io, rn.Store(self.dir))
        prs = {5: pr(5, SHA["b"], title='Revert "fix typo"'),          # ambiguous: no unique original
               6: pr(6, SHA["c"], title="x", body="Reverts org/svc#5"),
               8: pr(8, SHA["d"], title="y", body="Reverts org/svc#6")}
        drop = r.reverts("org/svc", prs, "qa")
        self.assertEqual(drop, {5, 6, 8})

    def test_one_shot_line_survives_failed_summary(self):
        self.io.bodies[7] = ""                       # no task: a one-shot "no monday task found" line
        self.run_once()
        self.ship("1.1.0", "sha256:d2", "2")
        real = self.io.slack
        self.io.slack = lambda m, **kw: {"ok": False, "error": "x"} if m == "chat.postMessage" else real(m, **kw)
        self.run_once()
        self.io.slack = real
        self.run_once()
        self.assertIn("no monday task found", self.notes_to(OWNER)[-1]["text"])
        self.run_once()
        self.assertEqual(sum("no monday task found" in p["text"] for p in self.notes_to(OWNER)), 1)

    def test_history_429_on_old_claim_keeps_it_claimed(self):
        self.run_once()
        self.ship("1.1.0", "sha256:d2", "2")
        self.io.slack_fail = "transient"
        self.run_once()
        self.io.slack_fail = None
        self.io.t += 2 * 3600                        # the claim is now older than the unknown window
        real = self.io.slack
        self.io.slack = lambda m, **kw: {"ok": False, "error": "ratelimited"} if m == "conversations.history" else real(m, **kw)
        self.run_once()
        self.assertEqual([n["status"] for n in self.state()["outbox"].values()], ["claimed"])

    def test_long_summary_is_split_across_runs(self):
        r = rn.Run(self.cfg, self.cfg["people"], self.io, rn.Store(self.dir))
        for i in range(150):
            r.report(f"k{i}", f"line {i}")
        r.summary()
        self.assertEqual(len(r.s["unsent"]), 50)
        self.assertNotIn("k120", r.s["reported"])
        self.assertIn("k10", r.s["reported"])

    def test_escaped_size_is_capped(self):
        r = rn.Run(self.cfg, self.cfg["people"], self.io, rn.Store(self.dir))
        for i in range(10):
            r.report(f"amp{i}", "&" * 3400)
        r.summary()
        posted = self.notes_to(OWNER)[-1]["text"]
        self.assertLess(len(posted), 40000)


class JulyTasks(Base):
    """Release notes for tasks someone asked July for in Slack."""

    TID = "july-saas-ab12"

    def setUp(self):
        super().setUp()
        self.ledger = os.path.join(self.dir, "ledger.jsonl")
        self.cfg["july_task_ledger"] = self.ledger
        self.write_task(requester=ALICE)
        self.io.pulls[SHA["b"]] = [pr(7, SHA["b"], head=f"july/{self.TID}-banner")]
        self.io.bodies[7] = f"Adds a banner\njuly-task: {self.TID}\n"

    def write_task(self, requester, tid=None, github="org/svc", monday=None):
        with open(self.ledger, "a") as f:
            f.write(json.dumps({"id": tid or self.TID, "project": "saas", "github": github, "requester": requester,
                                "channel": "C0123456789", "thread_ts": "1790000000.123456",
                                "started_at": rn.ts("2027-01-15T05:00:00Z"), "monday": monday}) + "\n")

    def deploy(self):
        self.run_once()
        self.ship("1.1.0", "sha256:d2", "2")
        self.run_once()

    def thread_posts(self):
        return [p for p in self.io.posts if p.get("thread_ts") == "1790000000.123456"]

    def test_reply_in_task_thread_and_copy_owner(self):
        self.deploy()
        posts = self.thread_posts()
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0]["channel"], "C0123456789")
        self.assertIn("ปล่อยขึ้น QA แล้ว: Add feature", posts[0]["text"])
        copies = [p for p in self.notes_to(OWNER) if p["text"].startswith("สำเนา")]
        self.assertEqual(len(copies), 1)
        self.assertIn("Alice", copies[0]["text"])

    def test_owner_request_gets_no_extra_copy(self):
        with open(self.ledger, "w"):
            pass
        self.write_task(requester=OWNER)
        self.deploy()
        self.assertEqual(len(self.thread_posts()), 1)
        self.assertEqual([p for p in self.notes_to(OWNER) if p["text"].startswith("สำเนา")], [])

    def test_monday_creator_is_the_requester_one_note(self):
        self.io.bodies[7] += "monday: https://acme.monday.com/boards/10/pulses/500\n"   # item 500 is Alice's
        self.deploy()
        self.assertEqual(len(self.thread_posts()), 1)
        self.assertEqual(self.notes_to(ALICE), [])

    def test_monday_creator_differs_both_get_one(self):
        self.io.items_["500"]["creator_id"] = "3"                                      # Bob's card
        self.io.bodies[7] += "monday: https://acme.monday.com/boards/10/pulses/500\n"
        self.deploy()
        self.assertEqual(len(self.thread_posts()), 1)
        self.assertEqual(len(self.notes_to(BOB)), 1)

    def test_wrong_branch_gets_no_thread_note(self):
        self.io.pulls[SHA["b"]] = [pr(7, SHA["b"], head="feat/other")]
        self.deploy()
        self.assertEqual(self.thread_posts(), [])
        self.assertIn("task's branch", self.notes_to(OWNER)[-1]["text"])

    def test_pr_by_someone_else_gets_no_thread_note(self):
        self.io.pulls[SHA["b"]] = [pr(7, SHA["b"], head=f"july/{self.TID}-x", author="mallory")]
        self.deploy()
        self.assertEqual(self.thread_posts(), [])

    def test_unknown_task_id_gets_no_thread_note(self):
        self.io.bodies[7] = "july-task: july-saas-ffff\n"
        self.io.pulls[SHA["b"]] = [pr(7, SHA["b"], head="july/july-saas-ffff-x")]
        self.deploy()
        self.assertEqual(self.thread_posts(), [])

    def test_pr_opened_before_task_started(self):
        self.io.pulls[SHA["b"]] = [pr(7, SHA["b"], head=f"july/{self.TID}-x", created="2027-01-14T00:00:00Z")]
        self.deploy()
        self.assertEqual(self.thread_posts(), [])

    def test_requester_not_allowed(self):
        with open(self.ledger, "w"):
            pass
        self.write_task(requester="USTRANGER")
        self.deploy()
        self.assertEqual(self.thread_posts(), [])

    def test_ambiguous_thread_post_recovered_from_replies(self):
        self.run_once()
        self.ship("1.1.0", "sha256:d2", "2")
        self.io.slack_fail = "transient"
        self.run_once()
        st = self.state()
        self.assertEqual([n["status"] for n in st["outbox"].values()], ["claimed"])
        self.io.slack_fail = None
        self.io.posts.append({"channel": "C0123456789", "thread_ts": "1790000000.123456",
                              "metadata": {"event_type": "july_release_note",
                                                                     "event_payload": {"key": list(st["outbox"])[0]}}})
        self.run_once()
        self.assertEqual([n["status"] for n in self.state()["outbox"].values()], ["sent"])

    def test_dry_run_preview_names_the_thread(self):
        self.cfg["dry_run"] = True
        self.deploy()
        self.assertEqual(self.thread_posts(), [])
        self.assertIn("reply in Alice's July thread", self.notes_to(OWNER)[-1]["text"])

    def test_thread_note_sent_while_monday_is_down(self):
        self.run_once()
        self.ship("1.1.0", "sha256:d2", "2")
        r = rn.Run(self.cfg, self.cfg["people"], self.io, rn.Store(self.dir))
        r.deliver = lambda: None
        r.main()
        self.io.t += 600
        self.io.monday_fail = True
        self.run_once()
        self.assertEqual(len(self.thread_posts()), 1)

    # T5 review cases
    def test_two_task_ids_in_one_pr(self):
        self.io.bodies[7] = f"july-task: {self.TID}\njuly-task: july-saas-cd34\n"
        self.deploy()
        self.assertEqual(self.thread_posts(), [])

    def test_repo_mismatch(self):
        with open(self.ledger, "w"):
            pass
        self.write_task(requester=ALICE, github="org/other")
        self.deploy()
        self.assertEqual(self.thread_posts(), [])

    def test_branch_needs_a_delimiter(self):
        self.io.pulls[SHA["b"]] = [pr(7, SHA["b"], head=f"july/{self.TID}9-x")]
        self.deploy()
        self.assertEqual(self.thread_posts(), [])

    def test_malformed_ledger_lines_are_skipped(self):
        with open(self.ledger, "ab") as f:
            f.write(b'{"id": ["x"]}\n\xff\xfe not json\n{"id": "july-x-1", "started_at": "soon"}\n')
        self.deploy()
        self.assertEqual(len(self.thread_posts()), 1)

    def test_reused_task_id_gets_no_thread_note(self):
        self.write_task(requester=BOB)
        self.deploy()
        self.assertEqual(self.thread_posts(), [])
        self.assertIn("used twice", self.notes_to(OWNER)[-1]["text"])

    def test_requester_allowed_but_not_mapped(self):
        self.cfg["allowed_slack_ids"].append("UNOMAP")
        with open(self.ledger, "w"):
            pass
        self.write_task(requester="UNOMAP")
        self.deploy()
        self.assertEqual(self.thread_posts(), [])

    def test_record_changed_before_send(self):
        self.run_once()
        self.ship("1.1.0", "sha256:d2", "2")
        r = rn.Run(self.cfg, self.cfg["people"], self.io, rn.Store(self.dir))
        r.deliver = lambda: None
        r.main()
        self.io.t += 600
        with open(self.ledger, "w"):
            pass
        self.write_task(requester=BOB)
        self.run_once()
        self.assertEqual(self.thread_posts(), [])

    def test_failed_thread_note_falls_back_to_the_monday_dm(self):
        self.io.bodies[7] += "monday: https://acme.monday.com/boards/10/pulses/500\n"   # Alice's card too
        real = self.io.slack
        self.io.slack = lambda m, **kw: ({"ok": False, "error": "is_archived"}
                                         if m == "chat.postMessage" and kw.get("thread_ts") else real(m, **kw))
        self.deploy()
        self.io.slack = real
        self.run_once()
        self.assertEqual(self.thread_posts(), [])
        self.assertEqual(len(self.notes_to(ALICE)), 1)

    def test_sent_thread_note_covers_the_monday_dm(self):
        self.io.bodies[7] += "monday: https://acme.monday.com/boards/10/pulses/500\n"
        self.deploy()
        self.run_once()
        self.assertEqual(len(self.thread_posts()), 1)
        self.assertEqual(self.notes_to(ALICE), [])

    def test_locked_keychain_fails_before_the_claim(self):
        self.run_once()
        self.ship("1.1.0", "sha256:d2", "2")
        self.io.locked = True
        self.run_once()
        self.assertEqual([n["status"] for n in self.state()["outbox"].values()], ["pending"])
        self.io.locked = False
        self.run_once()
        self.assertEqual(len(self.thread_posts()), 1)

    def test_owner_copy_failure_is_reported(self):
        real = self.io.slack
        self.io.slack = lambda m, **kw: ({"ok": False, "error": "x"}
                                         if m == "chat.postMessage" and kw.get("text", "").startswith("สำเนา")
                                         else real(m, **kw))
        self.deploy()
        self.assertEqual(len(self.thread_posts()), 1)
        self.assertIn("didn't reach you", self.notes_to(OWNER)[-1]["text"])

    def test_reverted_pr_is_not_the_headline(self):
        self.io.pulls[SHA["b"]] = [pr(7, SHA["b"], head=f"july/{self.TID}-a", title="First"),
                                   pr(6, SHA["b"], head=f"july/{self.TID}-b", title="Second")]
        self.io.bodies[6] = self.io.bodies[7]
        self.run_once()
        self.ship("1.1.0", "sha256:d2", "2")
        r = rn.Run(self.cfg, self.cfg["people"], self.io, rn.Store(self.dir))
        r.deliver = lambda: None
        r.main()
        r.reverts("org/svc", {9: pr(9, SHA["c"], title='Revert "x"', body="Reverts org/svc#6")}, "qa")
        r.st.save()
        self.io.t += 600
        self.run_once()
        posts = self.thread_posts()
        self.assertEqual(len(posts), 1)
        self.assertIn("แล้ว: First", posts[0]["text"])
        self.assertNotIn("Second", posts[0]["text"])

    def test_recovery_ignores_another_apps_message(self):
        self.run_once()
        self.ship("1.1.0", "sha256:d2", "2")
        self.io.slack_fail = "transient"
        self.run_once()
        self.io.slack_fail = None
        nid = list(self.state()["outbox"])[0]
        self.io.posts.append({"channel": "C0123456789", "thread_ts": "1790000000.123456", "bot_id": "BOTHER",
                              "metadata": {"event_type": "july_release_note", "event_payload": {"key": nid}}})
        self.run_once()
        self.assertEqual([n["status"] for n in self.state()["outbox"].values()], ["claimed"])

    def test_card_with_a_task_pr_and_an_ordinary_pr(self):
        self.io.bodies[7] += "monday: https://acme.monday.com/boards/10/pulses/500\n"     # Alice's task + card
        self.io.pulls[SHA["b"]].append(pr(8, SHA["b"], title="Ordinary"))
        self.io.bodies[8] = "monday: https://acme.monday.com/boards/10/pulses/500\n"      # same card, no task
        self.deploy()
        self.run_once()
        self.assertEqual(len(self.thread_posts()), 1)
        dms = self.notes_to(ALICE)
        self.assertEqual(len(dms), 1)
        self.assertIn("/pull/8", dms[0]["text"])
        self.assertNotIn("/pull/7", dms[0]["text"])

    def test_crlf_pr_body(self):
        self.io.bodies[7] = f"Adds a banner\r\njuly-task: {self.TID}\r\n"
        self.deploy()
        self.assertEqual(len(self.thread_posts()), 1)

    def test_recovery_waits_when_auth_test_fails(self):
        self.run_once()
        self.ship("1.1.0", "sha256:d2", "2")
        self.io.slack_fail = "transient"
        self.run_once()
        self.io.slack_fail = None
        self.io.t += 2 * 3600
        real = self.io.slack
        self.io.slack = lambda m, **kw: {"ok": False, "error": "ratelimited"} if m == "auth.test" else real(m, **kw)
        self.run_once()
        self.assertEqual([n["status"] for n in self.state()["outbox"].values()], ["claimed"])


class SlackIO(unittest.TestCase):
    def test_http_429_is_ratelimited(self):
        import urllib.error, urllib.request
        io = rn.IO({})
        io._tokens["slack-bot-token"] = "x"
        real = urllib.request.urlopen
        def boom(*a, **k):
            raise urllib.error.HTTPError("u", 429, "Too Many Requests", {}, None)
        urllib.request.urlopen = boom
        try:
            self.assertEqual(io.slack("chat.postMessage", channel="D", text="t"), {"ok": False, "error": "ratelimited"})
        finally:
            urllib.request.urlopen = real


class Static(unittest.TestCase):
    def test_every_query_is_read_only(self):
        import re
        with open(rn.__file__) as f:
            src = f.read()
        for q in re.findall(r'"(query[^"]*|mutation[^"]*)', src):
            self.assertTrue(q.startswith("query"), q)
        self.assertNotIn("mutation", src)

    def test_load_config_rejects_unknown_slack_id(self):
        cfg = config()
        cfg["people"].append({"name": "X", "slack": "UOUTSIDER", "monday": "9"})
        path = os.path.join(tempfile.mkdtemp(), "c.json")
        with open(path, "w") as f:
            json.dump(cfg, f)
        os.environ["RELEASE_NOTES_CONFIG"] = path
        with self.assertRaises(SystemExit):
            rn.load_config()


class Deadman(unittest.TestCase):
    def test_release_notes_check(self):
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(HERE)), "inbox-monitor"))
        import deadman
        d = tempfile.mkdtemp()
        sent = []
        deadman.send = lambda text: sent.append(text) or True
        os.environ["RELEASE_NOTES_STATE"] = d
        mine = {}
        with open(os.path.join(d, "state.json"), "w") as f:
            json.dump({"last_ok_at": 1000}, f)
        deadman.release_notes_check(1000 + 60, mine)
        self.assertEqual(sent, [])
        deadman.release_notes_check(1000 + 2 * 3600, mine)
        self.assertEqual(len(sent), 1)
        deadman.release_notes_check(1000 + 3 * 3600, mine)
        self.assertEqual(len(sent), 1)
        with open(os.path.join(d, "state.json"), "w") as f:
            json.dump({"last_ok_at": 1000 + 3 * 3600}, f)
        deadman.release_notes_check(1000 + 3 * 3600 + 60, mine)
        self.assertEqual(sent[-1], "Release notes recovered.")
        del os.environ["RELEASE_NOTES_STATE"]


if __name__ == "__main__":
    unittest.main()
