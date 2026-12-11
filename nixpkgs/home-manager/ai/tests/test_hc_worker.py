#!/usr/bin/python3 -I
"""Tests for hc-worker: pure tidy layout logic, anchor/descendant walk, RPC retry loop, and CLI.

Run: /usr/bin/python3 -I -B nixpkgs/home-manager/ai/tests/test_hc_worker.py
"""
import copy
import importlib.util
import io
import json
import os
import subprocess
import sys
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
MOD_PATH = os.path.join(os.path.dirname(HERE), "hc-worker.py")
SPEC = importlib.util.spec_from_file_location("hc_worker", MOD_PATH)
hw = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(hw)


def blk(bid, term, weight=None):
    node = {"type": "block", "id": bid, "content": {"terminal": term}}
    if weight is not None:
        node["size"] = {"weight": weight}
    return node


def row(rid, children, weight=None):
    node = {"type": "row", "id": rid, "children": children}
    if weight is not None:
        node["size"] = {"weight": weight}
    return node


def col(cid, children, weight=None):
    node = {"type": "column", "id": cid, "children": children}
    if weight is not None:
        node["size"] = {"weight": weight}
    return node


def make_doc(root, *, space_id="sp1", tab_id="tb1", extra_tabs=None, extra_spaces=None):
    tabs = [{"id": tab_id, "name": "", "root": root}]
    if extra_tabs:
        tabs.extend(extra_tabs)
    spaces = [{"id": space_id, "name": "work", "folder": "/tmp", "tabs": tabs}]
    if extra_spaces:
        spaces.extend(extra_spaces)
    return {"spaces": spaces}


class TidyTests(unittest.TestCase):
    def test_observed_shape_1_single_worker_side_by_side(self):
        doc = make_doc(row("tb1", [blk("p1", "t2v", 0.5), blk("p2", "t8c", 0.5)]))
        before = copy.deepcopy(doc)
        res, status = hw.tidy(doc, "sp1", "tb1", "t2v", lambda a, anc: anc == "t2v" and a == "t8c")
        self.assertEqual(status, "tidied")
        self.assertIsNotNone(res)
        self.assertEqual(doc, before)

        new_root = res["spaces"][0]["tabs"][0]["root"]
        self.assertEqual(new_root["type"], "row")
        self.assertEqual(new_root["id"], "tb1")
        self.assertEqual(len(new_root["children"]), 2)
        self.assertEqual(new_root["children"][0], blk("p1", "t2v", 0.7))

        right = new_root["children"][1]
        self.assertEqual(right["type"], "column")
        self.assertRegex(right["id"], r"^s[0-9a-f]{32}$")
        self.assertEqual(right["size"], {"weight": 0.3})
        self.assertEqual(right["children"], [blk("p2", "t8c", 1.0)])

    def test_observed_shape_2_second_worker_reuses_column_id(self):
        doc = make_doc(row("tb1", [
            blk("p1", "t2v", 0.7),
            col("s_keep", [row("s_inner", [blk("p2", "t8c", 0.5), blk("p3", "t8d", 0.5)], 1.0)], 0.3),
        ]))
        res, status = hw.tidy(doc, "sp1", "tb1", "t2v", lambda a, anc: a in {"t8c", "t8d"})
        self.assertEqual(status, "tidied")
        self.assertEqual(res["spaces"][0]["tabs"][0]["root"], row("tb1", [
            blk("p1", "t2v", 0.7),
            col("s_keep", [blk("p2", "t8c", 0.5), blk("p3", "t8d", 0.5)], 0.3),
        ]))

    def test_three_workers_nested_row_and_column_flattened(self):
        doc = make_doc(row("tb1", [
            blk("p1", "t2v", 0.7),
            col("s_col", [
                blk("p2", "t8c", 0.5),
                row("s_r", [
                    blk("p3", "t8d", 0.5),
                    col("s_c", [blk("p4", "t8e", 1.0)], 0.5),
                ], 0.5),
            ], 0.3),
        ]))
        res, status = hw.tidy(doc, "sp1", "tb1", "t2v", lambda a, anc: a in {"t8c", "t8d", "t8e"})
        self.assertEqual(status, "tidied")
        right = res["spaces"][0]["tabs"][0]["root"]["children"][1]
        self.assertEqual(right["id"], "s_col")
        self.assertEqual(right["size"], {"weight": 0.3})
        self.assertEqual([b["id"] for b in right["children"]], ["p2", "p3", "p4"])
        self.assertEqual([b["content"]["terminal"] for b in right["children"]], ["t8c", "t8d", "t8e"])
        for b in right["children"]:
            self.assertAlmostEqual(b["size"]["weight"], 1.0 / 3.0)

    def test_already_tidy_returns_none_with_float_tolerance(self):
        doc = make_doc(row("tb1", [
            blk("p1", "t2v", 0.699999988),
            col("s_col", [
                blk("p2", "t8c", 0.333333343),
                blk("p3", "t8d", 0.333333313),
                blk("p4", "t8e", 0.333333343),
            ], 0.300000012),
        ]))
        self.assertEqual(hw.tidy(doc, "sp1", "tb1", "t2v", lambda a, anc: True), (None, "already_tidy"))

    def test_root_size_preserved_and_already_tidy_with_root_size_returns_none(self):
        tidy_with_size = make_doc(row("tb1", [
            blk("p1", "t2v", 0.7),
            col("s_col", [blk("p2", "t8c", 1.0)], 0.3),
        ], weight=1.0))
        self.assertEqual(hw.tidy(tidy_with_size, "sp1", "tb1", "t2v", lambda a, anc: True), (None, "already_tidy"))

        untidy_with_size = make_doc(row("tb1", [blk("p1", "t2v", 0.5), blk("p2", "t8c", 0.5)], weight=1.0))
        res, status = hw.tidy(untidy_with_size, "sp1", "tb1", "t2v", lambda a, anc: a == "t8c")
        self.assertEqual(status, "tidied")
        self.assertEqual(res["spaces"][0]["tabs"][0]["root"]["size"], {"weight": 1.0})

    def test_anchor_falls_back_to_topmost_candidate_with_one_block_in_tab(self):
        # Main session ended (no block in tab); reviewer is topmost remaining candidate in tab
        doc = make_doc(row("tb1", [blk("p_rev", "t_rev", 0.5), blk("p_w1", "t_w1", 0.5)]))
        res, status = hw.tidy(doc, "sp1", "tb1", ["t_rev", "t_main"],
                              lambda a, anc: anc == "t_rev" and a == "t_w1")
        self.assertEqual(status, "tidied")
        new_root = res["spaces"][0]["tabs"][0]["root"]
        self.assertEqual(new_root["children"][0], blk("p_rev", "t_rev", 0.7))
        self.assertEqual(new_root["children"][1]["children"], [blk("p_w1", "t_w1", 1.0)])

        # Duplicate block for topmost ancestor is not skipped into a valid layout (ancestor isn't a descendant of child)
        dup_main = make_doc(row("tb1", [blk("p1", "t_main", 0.3), blk("p2", "t_main", 0.3), blk("p3", "t_rev", 0.4)]))
        self.assertEqual(hw.tidy(dup_main, "sp1", "tb1", ["t_rev", "t_main"],
                                 lambda a, anc: False), (None, "refused"))

    def test_foreign_terminal_returns_none(self):
        doc = make_doc(row("tb1", [blk("p1", "t2v", 0.5), blk("p2", "t8c", 0.25), blk("p3", "t99", 0.25)]))
        self.assertEqual(hw.tidy(doc, "sp1", "tb1", "t2v", lambda a, anc: a == "t8c"), (None, "refused"))

    def test_duplicate_blocks_return_none(self):
        doc_dup_worker = make_doc(row("tb1", [blk("p1", "t2v", 0.4), blk("p2", "t8c", 0.3), blk("p3", "t8c", 0.3)]))
        self.assertEqual(hw.tidy(doc_dup_worker, "sp1", "tb1", "t2v", lambda a, anc: True), (None, "refused"))

        doc_dup_parent = make_doc(row("tb1", [blk("p1", "t2v", 0.4), blk("p2", "t2v", 0.3), blk("p3", "t8c", 0.3)]))
        self.assertEqual(hw.tidy(doc_dup_parent, "sp1", "tb1", "t2v", lambda a, anc: True), (None, "refused"))

    def test_duplicate_space_ids_or_tab_ids_return_none(self):
        dup_spaces = make_doc(
            row("tb1", [blk("p1", "t2v", 0.5), blk("p2", "t8c", 0.5)]),
            extra_spaces=[{"id": "sp1", "name": "dup", "folder": "/x", "tabs": []}],
        )
        self.assertEqual(hw.tidy(dup_spaces, "sp1", "tb1", "t2v", lambda a, anc: True), (None, "refused"))

        dup_tabs = make_doc(
            row("tb1", [blk("p1", "t2v", 0.5), blk("p2", "t8c", 0.5)]),
            extra_tabs=[{"id": "tb1", "name": "dup", "root": row("tb1", [blk("px", "t9", 1.0)])}],
        )
        self.assertEqual(hw.tidy(dup_tabs, "sp1", "tb1", "t2v", lambda a, anc: True), (None, "refused"))

        dup_tabs_other_space = make_doc(
            row("tb1", [blk("p1", "t2v", 0.5), blk("p2", "t8c", 0.5)]),
            extra_spaces=[{"id": "sp2", "name": "s2", "folder": "/x", "tabs": [
                {"id": "tb9", "name": "", "root": row("tb9", [blk("px", "t9a", 1.0)])},
                {"id": "tb9", "name": "", "root": row("tb9", [blk("py", "t9b", 1.0)])},
            ]}],
        )
        self.assertEqual(hw.tidy(dup_tabs_other_space, "sp1", "tb1", "t2v", lambda a, anc: True), (None, "refused"))

    def test_parent_missing_or_only_parent_returns_none(self):
        no_parent = make_doc(row("tb1", [blk("p2", "t8c", 0.5), blk("p3", "t8d", 0.5)]))
        self.assertEqual(hw.tidy(no_parent, "sp1", "tb1", "t2v", lambda a, anc: True), (None, "refused"))

        only_parent = make_doc(row("tb1", [blk("p1", "t2v", 1.0)]))
        self.assertEqual(hw.tidy(only_parent, "sp1", "tb1", "t2v", lambda a, anc: True), (None, "already_tidy"))

    def test_invalid_tree_cases_return_none(self):
        bad_roots = [
            row("tb1", [blk("p1", "t2v", 0.5), {"type": "tabs", "id": "x", "children": [blk("p2", "t8c")]}]),
            {**row("tb1", [blk("p1", "t2v", 0.5), blk("p2", "t8c", 0.5)]), "extra": 1},
            row("tb1", [blk("p1", "t2v", 0.5), {**blk("p2", "t8c", 0.5), "extra": 1}]),
            row("tb1", [blk("p1", "t2v", 0.5), {"type": "block", "id": "p2", "content": {"terminal": "t8c", "x": 1}}]),
            row("tb1", [blk("p1", "t2v", 0), blk("p2", "t8c", 0.5)]),
            row("tb1", [blk("p1", "t2v", -0.5), blk("p2", "t8c", 0.5)]),
            row("tb1", [blk("p1", "t2v", True), blk("p2", "t8c", 0.5)]),
            row("tb1", [blk("p1", "t2v", float("nan")), blk("p2", "t8c", 0.5)]),
            row("tb1", [blk("p1", "t2v", float("inf")), blk("p2", "t8c", 0.5)]),
            row("tb1", [blk("p1", "t2v", float("-inf")), blk("p2", "t8c", 0.5)]),
            row("tb1", [blk("p1", "t2v", "0.5"), blk("p2", "t8c", 0.5)]),
            row("tb1", [blk("p1", "t2v", 0.5), {"type": "block", "id": "p2", "content": {"terminal": "t8c"}, "size": {"weight": 0.5, "x": 1}}]),
            row("tb1", [blk("p1", "t2v", 0.5), col("c1", [])]),
            col("tb1", [blk("p1", "t2v", 0.5), blk("p2", "t8c", 0.5)]),
            row("tb_other", [blk("p1", "t2v", 0.5), blk("p2", "t8c", 0.5)]),
            row("tb1", [blk(123, "t2v", 0.5), blk("p2", "t8c", 0.5)]),
        ]
        for bad in bad_roots:
            with self.subTest(bad=bad):
                self.assertEqual(hw.tidy(make_doc(bad), "sp1", "tb1", "t2v", lambda a, anc: True), (None, "refused"))

    def test_invariant_failure_raises_fail_not_assertion_error(self):
        doc = make_doc(row("tb1", [blk("p1", "t2v", 0.5), blk("p2", "t8c", 0.5)]))
        orig_deepcopy = copy.deepcopy

        def corrupt_deepcopy(obj, *args, **kwargs):
            copied = orig_deepcopy(obj, *args, **kwargs)
            if isinstance(copied, dict) and "spaces" in copied:
                copied["tampered"] = True
            return copied

        with mock.patch.object(copy, "deepcopy", side_effect=corrupt_deepcopy):
            with self.assertRaises(hw.Fail):
                hw.tidy(doc, "sp1", "tb1", "t2v", lambda a, anc: a == "t8c")

    def test_missing_space_or_tab_returns_none(self):
        doc = make_doc(row("tb1", [blk("p1", "t2v", 0.5), blk("p2", "t8c", 0.5)]))
        self.assertEqual(hw.tidy(doc, "sp_missing", "tb1", "t2v", lambda a, anc: True), (None, "refused"))
        self.assertEqual(hw.tidy(doc, "sp1", "tb_missing", "t2v", lambda a, anc: True), (None, "refused"))
        self.assertEqual(hw.tidy({"bad": 1}, "sp1", "tb1", "t2v", lambda a, anc: True), (None, "refused"))

    def test_other_spaces_and_tabs_untouched(self):
        other_tab = {"id": "tb2", "name": "other", "root": row("tb2", [blk("px", "t9a", 1.0)]), "custom": [1, 2]}
        other_space = {"id": "sp2", "name": "s2", "folder": "/other", "tabs": [
            {"id": "tb3", "name": "", "root": row("tb3", [blk("py", "t9b", 1.0)])},
        ]}
        doc = make_doc(
            row("tb1", [blk("p1", "t2v", 0.5), blk("p2", "t8c", 0.5)]),
            extra_tabs=[other_tab],
            extra_spaces=[other_space],
        )
        doc["extra_top"] = {"keep": True}
        res, status = hw.tidy(doc, "sp1", "tb1", "t2v", lambda a, anc: a == "t8c")
        self.assertEqual(status, "tidied")
        self.assertEqual(res["extra_top"], {"keep": True})
        self.assertEqual(res["spaces"][0]["tabs"][1], other_tab)
        self.assertEqual(res["spaces"][1], other_space)


class AnchorAndDescendantTests(unittest.TestCase):
    def test_anchor_chain_walks_same_tab_labels_up_to_depth_4(self):
        same = {"herdr.space": "sp1", "herdr.tab": "tb1"}
        other = {"herdr.space": "sp1", "herdr.tab": "tb_other"}
        terms = {
            "other_tab": {"labels": other},
            "main": {"parent": "other_tab", "labels": same},
            "rev": {"parent": "main", "labels": same},
            "w1": {"parent": "rev", "labels": same},
            "w2": {"parent": "w1", "labels": same},
            "w3": {"parent": "w2", "labels": same},
            "w4": {"parent": "w3", "labels": same},
        }
        self.assertEqual(hw.anchor_chain("rev", "sp1", "tb1", terms.get), ["rev", "main"])
        self.assertEqual(hw.anchor_chain("w3", "sp1", "tb1", terms.get), ["w3", "w2", "w1", "rev", "main"])
        self.assertEqual(hw.anchor_chain("w4", "sp1", "tb1", terms.get), ["w4", "w3", "w2", "w1", "rev"])

    def test_is_descendant_walks_up_to_depth_4_and_handles_cycles(self):
        terms = {
            "main": {},
            "d1": {"parent": "main"},
            "d2": {"parent": "d1"},
            "d3": {"parent": "d2"},
            "d4": {"parent": "d3"},
            "d5": {"parent": "d4"},
            "cyc1": {"parent": "cyc2"},
            "cyc2": {"parent": "cyc1"},
        }
        self.assertTrue(hw.is_descendant_of("d1", "main", terms.get))
        self.assertTrue(hw.is_descendant_of("d2", "main", terms.get))
        self.assertTrue(hw.is_descendant_of("d4", "main", terms.get))
        self.assertFalse(hw.is_descendant_of("d5", "main", terms.get))
        self.assertFalse(hw.is_descendant_of("cyc1", "main", terms.get))
        self.assertFalse(hw.is_descendant_of("unknown", "main", terms.get))


class RpcAndEditLoopTests(unittest.TestCase):
    def test_doc_call_framing_and_error_suppression(self):
        seen_in = []

        def fake_connect(text):
            seen_in.append(text)
            lines = [
                json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"ok": True}}),
                json.dumps({
                    "jsonrpc": "2.0", "id": 2,
                    "error": {"code": -32000, "message": "SECRET_SERVER_TEXT_123", "data": {"kind": "weird_unlisted"}},
                }),
            ]
            return 0, "\n".join(lines) + "\n"

        with self.assertRaises(hw.Fail) as ctx:
            hw.doc_call("doc.get", {"name": "herdr-app"}, connect=fake_connect)
        self.assertEqual(str(ctx.exception), "doc.get: rpc error")
        self.assertNotIn("SECRET_SERVER_TEXT_123", str(ctx.exception))
        sent = [json.loads(line) for line in seen_in[0].splitlines()]
        self.assertEqual(sent[0]["method"], "hello")
        self.assertEqual(sent[1]["method"], "doc.get")

    def test_doc_call_known_kind_and_conflict(self):
        def make_conn(kind, msg):
            def conn(_text):
                return 0, json.dumps({
                    "jsonrpc": "2.0", "id": 2,
                    "error": {"code": -32000, "message": msg, "data": {"kind": kind}},
                }) + "\n"
            return conn

        with self.assertRaises(hw.DocConflict) as ctx:
            hw.doc_call("doc.set", {}, connect=make_conn("conflict", "SECRET_CONFLICT_MSG"))
        self.assertEqual(str(ctx.exception), "doc.set: conflict")
        self.assertNotIn("SECRET_CONFLICT_MSG", str(ctx.exception))

        with self.assertRaises(hw.Fail) as ctx2:
            hw.doc_call("doc.set", {}, connect=make_conn("unavailable", "SECRET_UNAVAIL_MSG"))
        self.assertEqual(str(ctx2.exception), "doc.set: unavailable")
        self.assertNotIn("SECRET_UNAVAIL_MSG", str(ctx2.exception))

    def test_hc_connect_and_hc_run_decode_with_errors_replace_and_strip_hc_env(self):
        captured = []

        def fake_run(cmd, **kwargs):
            captured.append((cmd, kwargs))
            return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

        with mock.patch.dict(os.environ, {"HC_TERMINAL_ID": "t2v", "HC_SOCKET": "/tmp/s", "PATH": "/usr/bin"}, clear=True):
            with mock.patch.object(subprocess, "run", side_effect=fake_run):
                self.assertEqual(hw.hc_connect("hi\n", hc="/fake/hc"), (0, "ok"))
                self.assertEqual(hw.hc_run(["--bg", "--", "echo"], hc="/fake/hc"), (0, "ok", ""))

        conn_cmd, conn_kw = captured[0]
        self.assertEqual(conn_cmd, ["/fake/hc", "connect"])
        self.assertEqual(conn_kw["timeout"], 10)
        self.assertEqual(conn_kw["errors"], "replace")
        self.assertNotIn("HC_TERMINAL_ID", conn_kw["env"])
        self.assertNotIn("HC_SOCKET", conn_kw["env"])
        self.assertIn("PATH", conn_kw["env"])

        run_cmd, run_kw = captured[1]
        self.assertEqual(run_cmd, ["/fake/hc", "run", "--bg", "--", "echo"])
        self.assertEqual(run_kw["errors"], "replace")

        p = subprocess.run([sys.executable, "-I", "-c", "import sys; sys.stdout.buffer.write(b'\\xff{\"address\":\"t8c\"}\\n')"],
                           capture_output=True, encoding="utf-8", errors="replace")
        self.assertEqual(p.returncode, 0)
        self.assertIn("\ufffd", p.stdout)

    def test_edit_doc_conflict_then_success_rereads_and_recomputes(self):
        docs = [
            {"version": 1, "value": make_doc(row("tb1", [blk("p1", "t2v", 0.5), blk("p2", "t8c", 0.5)]))},
            {"version": 2, "value": make_doc(row("tb1", [
                blk("p1", "t2v", 0.7),
                col("s_new", [row("s_r", [blk("p2", "t8c", 0.5), blk("p3", "t8d", 0.5)], 1.0)], 0.3),
            ]))},
        ]
        gets, sets = [], []

        def fake_rpc(method, params):
            if method == "doc.get":
                cur = docs[len(gets)]
                gets.append(cur["version"])
                return copy.deepcopy(cur)
            sets.append((params["version"], params["value"]))
            if len(sets) == 1:
                raise hw.DocConflict("doc.set: conflict")
            return {}

        res = hw.edit_doc(lambda v: hw.tidy(v, "sp1", "tb1", "t2v", lambda a, anc: a in {"t8c", "t8d"})[0], rpc=fake_rpc)
        self.assertEqual(gets, [1, 2])
        self.assertEqual([v for v, _ in sets], [1, 2])
        right = res["spaces"][0]["tabs"][0]["root"]["children"][1]
        self.assertEqual(right["id"], "s_new")
        self.assertEqual([b["content"]["terminal"] for b in right["children"]], ["t8c", "t8d"])

    def test_edit_doc_five_conflicts_gives_up_with_fixed_message(self):
        doc = make_doc(row("tb1", [blk("p1", "t2v", 0.5), blk("p2", "t8c", 0.5)]))
        calls = {"get": 0, "set": 0}

        def fake_rpc(method, params):
            if method == "doc.get":
                calls["get"] += 1
                return {"version": calls["get"], "value": copy.deepcopy(doc)}
            calls["set"] += 1
            raise hw.DocConflict("doc.set: conflict")

        with self.assertRaises(hw.Fail) as ctx:
            hw.edit_doc(lambda v: hw.tidy(v, "sp1", "tb1", "t2v", lambda a, anc: a == "t8c")[0], rpc=fake_rpc)
        self.assertEqual(calls, {"get": 5, "set": 5})
        self.assertIn("5 tries", str(ctx.exception))

    def test_edit_doc_stops_before_call_past_deadline(self):
        doc = make_doc(row("tb1", [blk("p1", "t2v", 0.5), blk("p2", "t8c", 0.5)]))
        t, calls = [0.0], []

        def slow_rpc(method, params):
            calls.append(method)
            t[0] += 12.0
            return {"version": 1, "value": copy.deepcopy(doc)}

        with self.assertRaises(hw.Fail) as ctx:
            hw.edit_doc(lambda v: hw.tidy(v, "sp1", "tb1", "t2v", lambda a, anc: a == "t8c")[0],
                        rpc=slow_rpc, deadline=10.0, clock=lambda: t[0])
        self.assertIn("out of time", str(ctx.exception))
        self.assertEqual(calls, ["doc.get"])


class CliTests(unittest.TestCase):
    def run_cli(self, argv, *, env=None, run_hc=None, get_term=None, rpc=None, clock=None, sleep=None):
        out, err = io.StringIO(), io.StringIO()
        t = [0.0]

        def default_clock():
            return t[0]

        def default_sleep(dt):
            t[0] += dt

        rc = hw.main(
            argv,
            env={"HC_TERMINAL_ID": "t2v"} if env is None else env,
            run_hc=run_hc or (lambda a: (0, '{"address":"t8c"}\n', "")),
            get_term=get_term or (lambda a: None),
            rpc=rpc or (lambda m, p: {}),
            clock=clock or default_clock,
            sleep=sleep or default_sleep,
            out=out,
            err=err,
        )
        return rc, out.getvalue(), err.getvalue()

    def test_missing_hc_terminal_id_exits_2(self):
        rc, out, err = self.run_cli(["--", "echo", "hi"], env={})
        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertIn("HC_TERMINAL_ID", err)

    def test_help(self):
        rc, out, err = self.run_cli(["--help"], env={})
        self.assertEqual(rc, 0)
        self.assertIn("usage: hc-worker", out)
        self.assertEqual(err, "")

    def test_option_handling_puts_added_flags_and_labels_before_caller_opts(self):
        terms = {
            "t2v": {"address": "t2v", "labels": {"herdr.space": "sp1", "herdr.tab": "tb1"}},
            "t8c": {"address": "t8c", "parent": "t2v"},
        }
        seen_run = []
        raw_out = '{"address":"t8c","name":"w1","parent":"t2v","state":"live"}\n'
        doc_state = {"version": 1, "value": make_doc(row("tb1", [blk("p1", "t2v", 1.0)]))}
        polls = [0]

        def fake_rpc(method, params):
            if method == "doc.get":
                polls[0] += 1
                if polls[0] >= 3:
                    doc_state["value"] = make_doc(row("tb1", [blk("p1", "t2v", 0.5), blk("p2", "t8c", 0.5)]))
                return copy.deepcopy(doc_state)
            doc_state["version"] += 1
            doc_state["value"] = params["value"]
            return {}

        rc, out, err = self.run_cli(
            ["--bg", "--name", "w1", "--cwd", "/tmp", "--", "codex", "--full"],
            run_hc=lambda a: (seen_run.append(a), (0, raw_out, ""))[1],
            get_term=terms.get,
            rpc=fake_rpc,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(out, raw_out)
        self.assertEqual(err, "")
        self.assertEqual(seen_run[0], [
            "--json", "--no-notify",
            "--label=herdr.space=sp1", "--label=herdr.tab=tb1",
            "--bg", "--name", "w1", "--cwd", "/tmp",
            "--", "codex", "--full",
        ])
        final_root = doc_state["value"]["spaces"][0]["tabs"][0]["root"]
        self.assertEqual(final_root["children"][0]["size"], {"weight": 0.7})
        self.assertEqual(final_root["children"][1]["type"], "column")
        self.assertEqual(final_root["children"][1]["size"], {"weight": 0.3})

    def test_reviewer_starts_stage2_worker_anchored_on_main_session_and_preserves_order(self):
        same = {"herdr.space": "sp1", "herdr.tab": "tb1"}
        terms = {
            "t_main": {"address": "t_main", "labels": same},
            "t_rev": {"address": "t_rev", "parent": "t_main", "labels": same},
            "t_w1": {"address": "t_w1", "parent": "t_rev", "labels": same},
        }
        doc_state = {"version": 2, "value": make_doc(row("tb1", [
            blk("p_main", "t_main", 0.7),
            col("s_col", [row("s_r", [blk("p_rev", "t_rev", 0.5), blk("p_w1", "t_w1", 0.5)], 1.0)], 0.3),
        ]))}

        def fake_rpc(method, params):
            if method == "doc.get":
                return copy.deepcopy(doc_state)
            doc_state["value"] = params["value"]
            return {}

        rc, out, err = self.run_cli(
            ["--name", "w1", "--", "codex"],
            env={"HC_TERMINAL_ID": "t_rev"},
            run_hc=lambda a: (0, '{"address":"t_w1"}\n', ""),
            get_term=terms.get,
            rpc=fake_rpc,
        )
        self.assertEqual((rc, err), (0, ""))
        self.assertEqual(doc_state["value"]["spaces"][0]["tabs"][0]["root"], row("tb1", [
            blk("p_main", "t_main", 0.7),
            col("s_col", [blk("p_rev", "t_rev", 0.5), blk("p_w1", "t_w1", 0.5)], 0.3),
        ]))

        rc2, out2, err2 = self.run_cli(
            ["--tidy"],
            env={"HC_TERMINAL_ID": "t_rev"},
            get_term=terms.get,
            rpc=fake_rpc,
        )
        self.assertEqual((rc2, out2, err2), (0, "", ""))

    def test_reviewer_outliving_main_session_becomes_anchor(self):
        # t_main finished (labels still on terminal record, but its pane is gone from the tab)
        same = {"herdr.space": "sp1", "herdr.tab": "tb1"}
        terms = {
            "t_main": {"address": "t_main", "state": "exited", "labels": same},
            "t_rev": {"address": "t_rev", "parent": "t_main", "labels": same},
            "t_w1": {"address": "t_w1", "parent": "t_rev", "labels": same},
        }
        doc_state = {"version": 3, "value": make_doc(row("tb1", [
            blk("p_rev", "t_rev", 0.5),
            blk("p_w1", "t_w1", 0.5),
        ]))}

        def fake_rpc(method, params):
            if method == "doc.get":
                return copy.deepcopy(doc_state)
            doc_state["value"] = params["value"]
            return {}

        rc, out, err = self.run_cli(
            ["--name", "w1", "--", "codex"],
            env={"HC_TERMINAL_ID": "t_rev"},
            run_hc=lambda a: (0, '{"address":"t_w1"}\n', ""),
            get_term=terms.get,
            rpc=fake_rpc,
        )
        self.assertEqual((rc, err), (0, ""))
        final_root = doc_state["value"]["spaces"][0]["tabs"][0]["root"]
        self.assertEqual(final_root["children"][0], blk("p_rev", "t_rev", 0.7))
        self.assertEqual(final_root["children"][1]["type"], "column")
        self.assertEqual(final_root["children"][1]["size"], {"weight": 0.3})
        self.assertEqual(final_root["children"][1]["children"], [blk("p_w1", "t_w1", 1.0)])

        # --tidy from reviewer also succeeds silently (already tidy with t_rev as anchor)
        rc2, out2, err2 = self.run_cli(["--tidy"], env={"HC_TERMINAL_ID": "t_rev"}, get_term=terms.get, rpc=fake_rpc)
        self.assertEqual((rc2, out2, err2), (0, "", ""))

    def test_hc_get_deadline_stops_ancestor_and_descendant_walks_and_caps_timeout(self):
        same = {"herdr.space": "sp1", "herdr.tab": "tb1"}
        # (a) Slow get_term during ancestor walk pushes past 20s deadline -> stops before next hc get / RPC
        t, got, rpcs = [0.0], [], []
        terms = {
            "t_rev": {"address": "t_rev", "parent": "t_main", "labels": same},
            "t_main": {"address": "t_main", "parent": "t_gp", "labels": same},
            "t_gp": {"address": "t_gp", "labels": same},
        }
        doc = make_doc(row("tb1", [blk("p1", "t_main", 0.5), blk("p2", "t_rev", 0.5)]))

        def slow_get_ancestor(addr):
            got.append((addr, t[0]))
            if addr == "t_main":
                t[0] += 21.0
            return terms.get(addr)

        err_buf = io.StringIO()
        ok = hw.tidy_tab("sp1", "tb1", "t_rev", caller_info=terms["t_rev"],
                         rpc=lambda m, p: (rpcs.append(m), {"version": 1, "value": doc})[1],
                         get_term=slow_get_ancestor, err=err_buf, deadline=20.0, clock=lambda: t[0])
        self.assertFalse(ok)
        self.assertEqual([a for a, _ in got], ["t_main"])  # t_gp never started past deadline
        self.assertEqual(rpcs, [])
        self.assertIn("out of time", err_buf.getvalue())

        # (b) Slow get_term during is_descendant_of pushes past deadline -> stops before next hc get and doc.set
        t2, got2, rpcs2 = [0.0], [], []
        terms2 = {
            "t_main": {"address": "t_main", "labels": same},
            "t_w1": {"address": "t_w1", "parent": "t_main"},
            "t_w2": {"address": "t_w2", "parent": "t_main"},
        }
        doc2 = make_doc(row("tb1", [blk("p1", "t_main", 0.4), blk("p2", "t_w1", 0.3), blk("p3", "t_w2", 0.3)]))

        def slow_get_desc(addr):
            got2.append((addr, t2[0]))
            if addr == "t_w1":
                t2[0] += 21.0
            return terms2.get(addr)

        err_buf2 = io.StringIO()
        ok2 = hw.tidy_tab("sp1", "tb1", "t_main", caller_info=terms2["t_main"],
                          rpc=lambda m, p: (rpcs2.append(m), {"version": 1, "value": copy.deepcopy(doc2)})[1],
                          get_term=slow_get_desc, err=err_buf2, deadline=20.0, clock=lambda: t2[0])
        self.assertFalse(ok2)
        self.assertEqual([a for a, _ in got2], ["t_w1"])  # t_w2 never started past deadline
        self.assertEqual(rpcs2, ["doc.get"])              # doc.set never started
        self.assertIn("out of time", err_buf2.getvalue())

        # (c) Real hc_get timeout is capped at remaining time (min 1s, max DOC_CALL_TIMEOUT)
        seen_timeouts = []
        t3 = [2.0]  # remaining 18s -> cap 10s; then advance to 16.5s (rem 3.5s); then 19.7s (rem 0.3s -> min 1.0s)
        responses = {
            "t_w1": json.dumps({"address": "t_w1", "parent": "t_main"}),
            "t_w2": json.dumps({"address": "t_w2", "parent": "t_main"}),
            "t_w3": json.dumps({"address": "t_w3", "parent": "t_main"}),
        }
        times_after = {"t_w1": 16.5, "t_w2": 19.7, "t_w3": 19.9}

        def fake_subproc(cmd, **kwargs):
            addr = cmd[2]
            seen_timeouts.append((addr, kwargs["timeout"]))
            t3[0] = times_after[addr]
            return subprocess.CompletedProcess(cmd, 0, stdout=responses[addr], stderr="")

        doc3 = make_doc(row("tb1", [
            blk("p0", "t_main", 0.25), blk("p1", "t_w1", 0.25), blk("p2", "t_w2", 0.25), blk("p3", "t_w3", 0.25),
        ]))
        with mock.patch.object(subprocess, "run", side_effect=fake_subproc):
            ok3 = hw.tidy_tab("sp1", "tb1", "t_main", caller_info={"address": "t_main", "labels": same},
                              rpc=lambda m, p: {"version": 1, "value": copy.deepcopy(doc3)} if m == "doc.get" else {},
                              get_term=hw.hc_get, err=io.StringIO(), deadline=20.0, clock=lambda: t3[0])
        self.assertTrue(ok3)
        self.assertEqual(seen_timeouts, [("t_w1", 10), ("t_w2", 3.5), ("t_w3", 1.0)])

    def test_template_before_double_dash_gets_flags_and_labels_prepended(self):
        terms = {"t2v": {"address": "t2v", "labels": {"herdr.space": "sp1", "herdr.tab": "tb1"}}}
        seen_run = []
        rc, out, err = self.run_cli(
            ["--name", "x", "reviewer", "--bg", "--parent", "foo", "--", "task"],
            run_hc=lambda a: (seen_run.append(a), (0, "no-addr\n", ""))[1],
            get_term=terms.get,
        )
        self.assertEqual((rc, out, err), (0, "no-addr\n", ""))
        self.assertEqual(seen_run[0], [
            "--bg", "--json", "--no-notify",
            "--label=herdr.space=sp1", "--label=herdr.tab=tb1",
            "--name", "x", "reviewer", "--bg", "--parent", "foo",
            "--", "task",
        ])

    def test_refuses_parent_no_parent_and_on_options(self):
        cases = [
            ["--parent", "t1", "--", "echo"],
            ["--parent=t1", "--", "echo"],
            ["--no-parent", "--", "echo"],
            ["--on", "remote", "--", "echo"],
            ["--on=remote", "--", "echo"],
        ]
        for argv in cases:
            called = []
            with self.subTest(argv=argv):
                rc, out, err = self.run_cli(argv, run_hc=lambda a: (called.append(a), (0, "", ""))[1])
                self.assertEqual(rc, 2)
                self.assertEqual(called, [])
                self.assertIn("cannot pass", err)

        seen = []
        rc, _, _ = self.run_cli(["--name", "--parent", "--", "echo"],
                                run_hc=lambda a: (seen.append(a), (0, "no-addr\n", ""))[1],
                                get_term=lambda a: {"labels": {}})
        self.assertEqual(rc, 0)
        self.assertEqual(seen[0], ["--bg", "--json", "--no-notify", "--name", "--parent", "--", "echo"])

    def test_value_opts_exact_set(self):
        self.assertEqual(hw.VALUE_OPTS, {"--name", "--cwd", "--timeout"})
        self.assertEqual(hw.parse_options(["--name", "--bg", "--cwd", "--json", "--timeout", "--no-notify"]),
                         ["--bg", "--json", "--no-notify"])

    def test_poll_timeout_is_4s(self):
        self.assertEqual(hw.POLL_TIMEOUT, 4.0)
        doc = make_doc(row("tb1", [blk("p1", "t2v", 1.0)]))
        t = [0.0]
        rc, out, err = self.run_cli(
            ["--", "echo"],
            run_hc=lambda a: (0, '{"address":"t8c"}\n', ""),
            get_term=lambda a: {"labels": {"herdr.space": "sp1", "herdr.tab": "tb1"}},
            rpc=lambda m, p: {"version": 1, "value": copy.deepcopy(doc)},
            clock=lambda: t[0],
            sleep=lambda dt: t.__setitem__(0, t[0] + dt),
        )
        self.assertEqual(rc, 0)
        self.assertAlmostEqual(t[0], 4.0)
        self.assertIn("did not appear", err)

    def test_overall_20s_budget_across_poll_and_tidy_with_slow_connect(self):
        terms = {
            "t2v": {"address": "t2v", "labels": {"herdr.space": "sp1", "herdr.tab": "tb1"}},
            "t8c": {"address": "t8c", "parent": "t2v"},
        }
        t, calls = [0.0], []
        doc_with_worker = make_doc(row("tb1", [blk("p1", "t2v", 0.5), blk("p2", "t8c", 0.5)]))

        def slow_connect(payload):
            req = json.loads(payload.splitlines()[1])
            calls.append((req["method"], t[0]))
            t[0] += 3.0 if len(calls) == 1 else (10.0 if len(calls) == 2 else 8.0)
            doc = make_doc(row("tb1", [blk("p1", "t2v", 1.0)])) if len(calls) == 1 else doc_with_worker
            return 0, json.dumps({"jsonrpc": "2.0", "id": 2, "result": {"version": 1, "value": doc}}) + "\n"

        rc, out, err = self.run_cli(
            ["--", "echo"],
            run_hc=lambda a: (0, '{"address":"t8c"}\n', ""),
            get_term=terms.get,
            rpc=lambda m, p: hw.doc_call(m, p, connect=slow_connect),
            clock=lambda: t[0],
            sleep=lambda dt: t.__setitem__(0, t[0] + dt),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(out, '{"address":"t8c"}\n')
        self.assertIn("out of time", err)
        self.assertTrue(all(start < 20.0 for _, start in calls))
        self.assertNotIn("doc.set", [m for m, _ in calls])

    def test_hc_down_stops_immediately_without_retries(self):
        terms = {"t2v": {"address": "t2v", "labels": {"herdr.space": "sp1", "herdr.tab": "tb1"}}}
        calls = []

        def down_rpc(method, params):
            calls.append(method)
            raise hw.Fail("hc connect: TimeoutExpired")

        rc, out, err = self.run_cli(
            ["--", "echo"],
            run_hc=lambda a: (0, '{"address":"t8c"}\n', ""),
            get_term=terms.get,
            rpc=down_rpc,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(calls, ["doc.get"])
        self.assertIn("hc connect: TimeoutExpired", err)

    def test_refuses_caller_herdr_labels(self):
        cases = [
            ["--label=herdr.space=sp1", "--", "echo"],
            ["--label", "herdr.tab=tb1", "--", "echo"],
            ["-l", "herdr.space=sp1", "--", "echo"],
            ["-l=herdr.tab=tb1", "--", "echo"],
            ["-lherdr.space=sp1", "--", "echo"],
        ]
        for argv in cases:
            called = []
            with self.subTest(argv=argv):
                rc, out, err = self.run_cli(argv, run_hc=lambda a: (called.append(a), (0, "", ""))[1])
                self.assertEqual(rc, 2)
                self.assertEqual(called, [])
                self.assertIn("herdr.", err)

    def test_no_labels_when_parent_has_none_or_invalid(self):
        for labels in ({}, {"herdr.space": "sp1"}, {"herdr.space": "bad space", "herdr.tab": "tb1"}):
            seen_run, rpc_calls = [], []
            with self.subTest(labels=labels):
                rc, out, err = self.run_cli(
                    ["--name", "w1", "--", "echo"],
                    run_hc=lambda a: (seen_run.append(a), (0, '{"address":"t8c"}\n', ""))[1],
                    get_term=lambda a: {"address": a, "labels": labels},
                    rpc=lambda m, p: (rpc_calls.append(m), {})[1],
                )
                self.assertEqual(rc, 0)
                self.assertEqual(out, '{"address":"t8c"}\n')
                self.assertEqual(err, "")
                self.assertEqual(seen_run[0], ["--bg", "--json", "--no-notify", "--name", "w1", "--", "echo"])
                self.assertEqual(rpc_calls, [])

    def test_parent_hc_get_failure_prints_note_and_starts_without_labels(self):
        seen_run, rpc_calls = [], []
        rc, out, err = self.run_cli(
            ["--name", "w1", "--", "echo"],
            run_hc=lambda a: (seen_run.append(a), (0, '{"address":"t8c"}\n', ""))[1],
            get_term=lambda a: None,
            rpc=lambda m, p: (rpc_calls.append(m), {})[1],
        )
        self.assertEqual(rc, 0)
        self.assertEqual(out, '{"address":"t8c"}\n')
        self.assertIn("without Herdr tab labels", err)
        self.assertEqual(seen_run[0], ["--bg", "--json", "--no-notify", "--name", "w1", "--", "echo"])
        self.assertEqual(rpc_calls, [])

    def test_exits_with_hc_run_code_on_failure_and_signal(self):
        rpc_calls = []
        rc, out, err = self.run_cli(
            ["--", "false"],
            run_hc=lambda a: (17, '{"error":"nope"}\n', "hc failed\n"),
            get_term=lambda a: {"labels": {"herdr.space": "sp1", "herdr.tab": "tb1"}},
            rpc=lambda m, p: (rpc_calls.append(m), {})[1],
        )
        self.assertEqual((rc, out, err, rpc_calls), (17, '{"error":"nope"}\n', "hc failed\n", []))

        rc2, _, _ = self.run_cli(
            ["--", "sleep"],
            run_hc=lambda a: (-15, "", ""),
            get_term=lambda a: {"labels": {"herdr.space": "sp1", "herdr.tab": "tb1"}},
            rpc=lambda m, p: (rpc_calls.append(m), {})[1],
        )
        self.assertEqual((rc2, rpc_calls), (143, []))

    def test_server_error_text_never_printed_and_exit_code_unchanged(self):
        def fake_connect(_text):
            return 0, json.dumps({
                "jsonrpc": "2.0", "id": 2,
                "error": {"code": -1, "message": "DO_NOT_PRINT_THIS_SECRET", "data": {"kind": "internal"}},
            }) + "\n"

        rc, out, err = self.run_cli(
            ["--", "echo"],
            run_hc=lambda a: (0, '{"address":"t8c"}\n', ""),
            get_term=lambda a: {"labels": {"herdr.space": "sp1", "herdr.tab": "tb1"}},
            rpc=lambda m, p: hw.doc_call(m, p, connect=fake_connect),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(out, '{"address":"t8c"}\n')
        self.assertIn("doc.get: internal", err)
        self.assertNotIn("DO_NOT_PRINT_THIS_SECRET", err)

    def test_tidy_mode_runs_without_start_or_wait(self):
        terms = {
            "t2v": {"address": "t2v", "labels": {"herdr.space": "sp1", "herdr.tab": "tb1"}},
            "t8c": {"address": "t8c", "parent": "t2v"},
        }
        doc_state = {"version": 4, "value": make_doc(row("tb1", [blk("p1", "t2v", 0.5), blk("p2", "t8c", 0.5)]))}
        run_calls, sleep_calls = [], []

        def fake_rpc(method, params):
            if method == "doc.get":
                return copy.deepcopy(doc_state)
            doc_state["value"] = params["value"]
            return {}

        rc, out, err = self.run_cli(
            ["--tidy"],
            run_hc=lambda a: (run_calls.append(a), (0, "", ""))[1],
            get_term=terms.get,
            rpc=fake_rpc,
            sleep=sleep_calls.append,
        )
        self.assertEqual((rc, out, err, run_calls, sleep_calls), (0, "", "", [], []))
        final_root = doc_state["value"]["spaces"][0]["tabs"][0]["root"]
        self.assertEqual(final_root["children"][0]["size"], {"weight": 0.7})
        self.assertEqual(final_root["children"][1]["size"], {"weight": 0.3})

    def test_tidy_mode_prints_note_on_refusal_and_nothing_when_already_tidy(self):
        terms = {
            "t2v": {"address": "t2v", "labels": {"herdr.space": "sp1", "herdr.tab": "tb1"}},
            "t8c": {"address": "t8c", "parent": "t2v"},
            "t99": {"address": "t99", "parent": "other"},
        }
        already = make_doc(row("tb1", [blk("p1", "t2v", 0.7), col("s1", [blk("p2", "t8c", 1.0)], 0.3)]))
        rc, out, err = self.run_cli(["--tidy"], get_term=terms.get, rpc=lambda m, p: {"version": 1, "value": already})
        self.assertEqual((rc, out, err), (0, "", ""))

        refused_docs = [
            make_doc(row("tb1", [blk("p1", "t2v", 0.5), blk("p2", "t99", 0.5)])),
            make_doc(col("tb1", [blk("p1", "t2v", 0.5), blk("p2", "t8c", 0.5)])),
            make_doc(row("tb_other", [blk("p1", "t2v", 0.5), blk("p2", "t8c", 0.5)]), tab_id="tb_other"),
        ]
        for doc in refused_docs:
            with self.subTest(doc=doc):
                rc, out, err = self.run_cli(["--tidy"], get_term=terms.get, rpc=lambda m, p: {"version": 1, "value": doc})
                self.assertEqual((rc, out), (0, ""))
                self.assertEqual(len(err.strip().splitlines()), 1)
                self.assertIn("tab left unchanged", err)

    def test_no_address_in_stdout_skips_tidy_and_keeps_exit_code(self):
        rpc_calls = []
        rc, out, err = self.run_cli(
            ["--", "echo"],
            run_hc=lambda a: (0, "not json\n", ""),
            get_term=lambda a: {"labels": {"herdr.space": "sp1", "herdr.tab": "tb1"}},
            rpc=lambda m, p: (rpc_calls.append(m), {})[1],
        )
        self.assertEqual((rc, out, err, rpc_calls), (0, "not json\n", "", []))

    def test_five_conflicts_in_start_mode_prints_fixed_note_and_keeps_exit_code(self):
        doc = make_doc(row("tb1", [blk("p1", "t2v", 0.5), blk("p2", "t8c", 0.5)]))
        terms = {
            "t2v": {"address": "t2v", "labels": {"herdr.space": "sp1", "herdr.tab": "tb1"}},
            "t8c": {"address": "t8c", "parent": "t2v"},
        }

        def fake_rpc(method, params):
            if method == "doc.get":
                return {"version": 1, "value": copy.deepcopy(doc)}
            raise hw.DocConflict("doc.set: conflict")

        rc, out, err = self.run_cli(
            ["--", "echo"],
            run_hc=lambda a: (0, '{"address":"t8c"}\n', ""),
            get_term=terms.get,
            rpc=fake_rpc,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(out, '{"address":"t8c"}\n')
        self.assertIn("gave up after 5 tries", err)


def nt_space(sid, name, terms, *, tabs_prefix="tb"):
    """A space for --new-tab tests: one tab per terminal address (or one empty tab if none)."""
    addrs = terms if isinstance(terms, (list, tuple)) else [terms]
    if addrs and addrs[0]:
        root = row(addrs[0], [blk(f"p_{a}", a) for a in addrs])
        tabs = [{"id": addrs[0], "name": "", "root": root}]
    else:
        tabs = [{"id": "tb_empty", "name": "", "root": row("tb_empty", [blk("p_x", "tzz")])}]
    return {"id": sid, "name": name, "folder": "/tmp", "tabs": tabs}


class NewTabTests(unittest.TestCase):
    def run_cli(self, argv, *, env=None, run_hc=None, get_term=None, rpc=None, clock=None, sleep=None,
                label_hc=None):
        out, err = io.StringIO(), io.StringIO()
        t = [0.0]
        rc = hw.main(
            argv,
            env={} if env is None else env,
            run_hc=run_hc or (lambda a: (0, '{"address":"t8c"}\n', "")),
            get_term=get_term or (lambda a: None),
            rpc=rpc or (lambda m, p: {}),
            label_hc=label_hc or (lambda a, s, tb: (0, "")),
            clock=clock or (lambda: t[0]),
            sleep=sleep or (lambda dt: t.__setitem__(0, t[0] + dt)),
            out=out,
            err=err,
        )
        return rc, out.getvalue(), err.getvalue()

    def stateful_rpc(self, doc, *, version=1, conflict_first=0, sets=None):
        state = {"version": version, "value": doc}
        conf = [conflict_first]
        def fake_rpc(method, params):
            if method == "doc.get":
                return copy.deepcopy(state)
            if sets is not None:
                sets.append((params["version"], params["value"]))
            if conf[0] > 0:
                conf[0] -= 1
                raise hw.DocConflict("doc.set: conflict")
            state["version"] += 1
            state["value"] = params["value"]
            return {}
        return fake_rpc, state

    def test_named_space_chosen_over_where_label_match(self):
        # the where match lives in an EARLIER, unnamed space; the named space comes later
        terms = {
            "tearly": {"state": "live", "labels": {"where": "work / 1"}},
            "tlate": {"state": "live", "labels": {"where": "work / 2"}},
        }
        doc = {"spaces": [
            nt_space("sp_early", "", ["tearly"]),
            {"id": "sp_named", "name": "work", "folder": "/tmp", "tabs": [
                {"id": "tb1", "name": "", "root": row("tb1", [blk("p1", "tlate")])}]},
            nt_space("sp_other", "", ["tother"]),
        ]}
        seen_run, rpc_calls = [], []
        fake, _ = self.stateful_rpc(doc)
        def rpc(method, params):
            rpc_calls.append(method)
            return fake(method, params)
        labels = []
        rc, out, err = self.run_cli(
            ["--new-tab", "work", "--", "codex"],
            run_hc=lambda a: (seen_run.append(a), (0, '{"address":"t8c"}\n', ""))[1],
            get_term=terms.get,
            rpc=rpc,
            label_hc=lambda a, s, tb: (labels.append((a, s, tb)), (0, ""))[1],
        )
        self.assertEqual((rc, err), (0, ""))
        self.assertEqual([s for _, s, _ in labels], ["sp_named"])

    def test_where_label_match_with_live_terminal_and_non_live_ignored(self):
        terms = {
            "tdead": {"state": "exited", "labels": {"where": "saas / 2"}},
            "tlive": {"state": "live", "labels": {"where": "saas / 1"}},
            "tnowhere": None,
        }
        doc = make_doc(
            row("tb1", [blk("p1", "tdead"), blk("p2", "tnowhere")]),
            space_id="sp_blank",
            extra_spaces=[nt_space("sp_live", "", ["tlive"])],
        )
        doc["spaces"][0]["name"] = ""
        labels = []
        fake, _ = self.stateful_rpc(doc)
        rc, out, err = self.run_cli(
            ["--new-tab", "saas", "--", "codex"],
            run_hc=lambda a: (0, '{"address":"t8c"}\n', ""),
            get_term=terms.get,
            rpc=fake,
            label_hc=lambda a, s, tb: (labels.append((a, s, tb)), (0, ""))[1],
        )
        self.assertEqual((rc, err), (0, ""))
        self.assertEqual([s for _, s, _ in labels], ["sp_live"])

    def test_no_space_fails_2_with_known_list_and_never_starts(self):
        terms = {
            "tlive": {"state": "live", "labels": {"where": "zeta / 1"}},
            "talpha": {"state": "live", "labels": {"where": "alpha / 3"}},
            "tdup": {"state": "live", "labels": {"where": "alpha / 4"}},
        }
        doc = make_doc(row("tb1", [blk("p1", "tlive"), blk("p2", "talpha"), blk("p3", "tdup")]))
        doc["spaces"][0]["name"] = ""
        called = []
        rc, out, err = self.run_cli(
            ["--new-tab", "nope", "--", "codex"],
            run_hc=lambda a: (called.append(a), (0, '{"address":"t8c"}\n', ""))[1],
            get_term=terms.get,
            rpc=lambda m, p: {"version": 1, "value": doc},
        )
        self.assertEqual((rc, out, called), (2, "", []))
        self.assertEqual(err, "hc-worker: no Herdr space for project nope; known: alpha,zeta\n")

    def test_run_hc_args_contain_no_herdr_labels(self):
        terms = {"told": {"state": "live", "labels": {"where": "proj / 1"}}}
        doc = make_doc(row("tb1", [blk("p1", "told")]))
        doc["spaces"][0]["name"] = ""
        seen_run, rpc_calls = [], []
        fake, state = self.stateful_rpc(doc)
        def rpc(method, params):
            rpc_calls.append(method)
            return fake(method, params)
        labels = []
        raw_out = '{"address":"t8c","state":"live"}\n'
        rc, out, err = self.run_cli(
            ["--new-tab", "proj", "--bg", "--name", "w9", "--cwd", "/tmp", "--", "codex", "--full"],
            run_hc=lambda a: (seen_run.append(a), (0, raw_out, ""))[1],
            get_term=terms.get,
            rpc=rpc,
            label_hc=lambda a, s, tb: (labels.append((a, s, tb)), (0, ""))[1],
        )
        self.assertEqual((rc, out, err), (0, raw_out, ""))
        args = seen_run[0]
        self.assertEqual(args, ["--json", "--no-notify", "--no-parent", "--bg", "--name", "w9",
                                "--cwd", "/tmp", "--", "codex", "--full"])
        self.assertFalse(any("herdr." in a for a in args))
        self.assertEqual(rpc_calls, ["doc.get", "doc.get", "doc.set", "doc.get"])  # resolve, edit, confirm
        new_tab = state["value"]["spaces"][0]["tabs"][1]["id"]
        self.assertEqual(labels, [("t8c", "sp1", new_tab)])

    def test_label_hc_runs_once_after_doc_set_with_the_new_tab_id(self):
        events = []
        terms = {"told": {"state": "live", "labels": {"where": "proj / 1"}}}
        doc = make_doc(row("tb1", [blk("p1", "told")]))
        doc["spaces"][0]["name"] = "proj"
        fake, state = self.stateful_rpc(doc)
        def rpc(method, params):
            events.append(method)
            return fake(method, params)
        def label(addr, space, tab):
            events.append(("label", addr, space, tab))
            return (0, "")
        rc, out, err = self.run_cli(
            ["--new-tab", "proj", "--", "codex"],
            run_hc=lambda a: (0, '{"address":"t8c"}\n', ""),
            get_term=terms.get,
            rpc=rpc,
            label_hc=label,
        )
        self.assertEqual((rc, err), (0, ""))
        labelled = [e for e in events if isinstance(e, tuple)]
        self.assertEqual(len(labelled), 1)
        self.assertEqual(labelled[0][1:], ("t8c", "sp1", state["value"]["spaces"][0]["tabs"][1]["id"]))
        self.assertGreater(events.index(labelled[0]), events.index("doc.set"))

    def test_doc_gets_exactly_one_new_tab_and_default_names(self):
        terms = {"told": {"state": "live", "labels": {"where": "proj / 1"}}}
        base_tab = {"id": "tb1", "name": "", "root": row("tb1", [blk("p1", "told")])}

        def run_with(argv):
            doc = make_doc(copy.deepcopy(base_tab["root"]))
            doc["spaces"][0]["name"] = ""
            seen_run = []
            fake, state = self.stateful_rpc(doc)
            rc, out, err = self.run_cli(
                argv,
                run_hc=lambda a: (seen_run.append(a), (0, '{"address":"t8c"}\n', ""))[1],
                get_term=terms.get,
                rpc=fake,
            )
            self.assertEqual((rc, err), (0, ""))
            tabs = state["value"]["spaces"][0]["tabs"]
            self.assertEqual(len(tabs), 2)
            self.assertEqual(tabs[0], base_tab)
            new = tabs[1]
            self.assertEqual(state["value"]["spaces"][0]["id"], "sp1")
            self.assertEqual(state["value"]["spaces"][0]["folder"], "/tmp")
            self.assertRegex(new["id"], r"^tb[0-9a-f]{32}$")
            self.assertEqual(new["root"], {"type": "row", "id": new["id"], "children": [
                {"type": "block", "id": new["root"]["children"][0]["id"], "content": {"terminal": "t8c"}},
            ]})
            self.assertRegex(new["root"]["children"][0]["id"], r"^pd[0-9a-f]{32}$")
            self.assertNotEqual(new["id"], new["root"]["children"][0]["id"])
            return new["name"]

        self.assertEqual(run_with(["--new-tab", "proj", "--", "codex"]), "proj")
        self.assertEqual(run_with(["--new-tab", "proj", "--name", "w9", "--", "codex"]), "w9")
        self.assertEqual(run_with(["--new-tab", "proj", "--name=w9", "--", "codex"]), "w9")
        self.assertEqual(run_with(["--new-tab", "proj", "--name", "w1", "--name", "w2",
                                   "--", "codex"]), "w2")
        self.assertEqual(run_with(["--new-tab", "proj", "--tab-name", "tab9", "--name", "w9",
                                   "--", "codex"]), "tab9")
        self.assertEqual(run_with(["--new-tab", "proj", "--tab-name=tab9", "--", "codex"]), "tab9")

    def test_default_tab_name_walks_opts_like_parse_options(self):
        terms = {"told": {"state": "live", "labels": {"where": "proj / 1"}}}
        base_tab = {"id": "tb1", "name": "", "root": row("tb1", [blk("p1", "told")])}

        def run_with(argv):
            doc = make_doc(copy.deepcopy(base_tab["root"]))
            doc["spaces"][0]["name"] = ""
            fake, state = self.stateful_rpc(doc)
            rc, out, err = self.run_cli(
                argv,
                run_hc=lambda a: (0, '{"address":"t8c"}\n', ""),
                get_term=terms.get,
                rpc=fake,
            )
            self.assertEqual((rc, err), (0, ""))
            return state["value"]["spaces"][0]["tabs"][1]["name"]

        self.assertEqual(run_with(["--new-tab", "proj", "--cwd", "/x", "--name", "w", "--", "cmd"]), "w")
        self.assertEqual(run_with(["--new-tab", "proj", "--name=a", "--name", "b", "--", "cmd"]), "b")
        # a template positional stops the walk, so a later --name is not seen
        self.assertEqual(run_with(["--new-tab", "proj", "--name", "x", "template",
                                   "--name", "y", "--", "cmd"]), "x")

    def test_tab_name_must_come_right_after_the_project(self):
        misplaced = [
            ["--new-tab", "proj", "--name", "w", "--tab-name", "z", "--", "codex"],
            ["--new-tab", "proj", "--name", "w", "--tab-name=z", "--", "codex"],
        ]
        bare = [
            ["--new-tab", "proj", "--tab-name"],
            ["--new-tab", "proj", "--tab-name", "--", "codex"],
        ]
        for argv in misplaced + bare:
            called, rpc_calls = [], []
            with self.subTest(argv=argv):
                rc, out, err = self.run_cli(
                    argv,
                    run_hc=lambda a: (called.append(a), (0, '{"address":"t8c"}\n', ""))[1],
                    rpc=lambda m, p: (rpc_calls.append(m), {})[1],
                )
                self.assertEqual((rc, out, called, rpc_calls), (2, "", [], []))
                if argv in misplaced:
                    self.assertEqual(err, "hc-worker: --tab-name must come right after the project\n")
                else:
                    self.assertTrue(err.strip())

    def test_doc_set_carries_read_version_and_conflict_retries(self):
        terms = {"told": {"state": "live", "labels": {"where": "proj / 1"}}}
        doc = make_doc(row("tb1", [blk("p1", "told")]))
        doc["spaces"][0]["name"] = ""
        gets, sets = [], []
        state = {"version": 7, "value": doc}
        def fake_rpc(method, params):
            if method == "doc.get":
                gets.append(state["version"])
                return copy.deepcopy(state)
            sets.append((params["version"], params["value"]))
            if len(sets) == 1:
                state["version"] = 8  # someone else wrote first
                raise hw.DocConflict("doc.set: conflict")
            state["version"] += 1
            state["value"] = params["value"]
            return {}
        rc, out, err = self.run_cli(
            ["--new-tab", "proj", "--", "codex"],
            run_hc=lambda a: (0, '{"address":"t8c"}\n', ""),
            get_term=terms.get,
            rpc=fake_rpc,
        )
        self.assertEqual((rc, err), (0, ""))
        self.assertEqual([v for v, _ in sets], [7, 8])  # second try used the reread version
        self.assertEqual(gets, [7, 7, 8, 9])  # resolve, edit's read, the retry's reread, the confirm read
        tabs = state["value"]["spaces"][0]["tabs"]
        self.assertEqual(len(tabs), 2)  # retry did not duplicate the tab

    def test_no_duplicate_when_address_already_in_a_tab(self):
        # the existing block for the address lives in a DIFFERENT space than the target
        terms = {"told": {"state": "live", "labels": {"where": "proj / 1"}}}
        doc = make_doc(row("tb1", [blk("p1", "told")]), space_id="sp_target")
        doc["spaces"][0]["name"] = "proj"
        doc["spaces"].append({"id": "sp_elsewhere", "name": "", "folder": "/x", "tabs": [
            {"id": "tb9", "name": "", "root": row("tb9", [blk("p9", "t8c")])}]})
        sets = []
        labels = []
        fake, state = self.stateful_rpc(doc, sets=sets)
        rc, out, err = self.run_cli(
            ["--new-tab", "proj", "--", "codex"],
            run_hc=lambda a: (0, '{"address":"t8c"}\n', ""),
            get_term=terms.get,
            rpc=fake,
            label_hc=lambda a, s, tb: (labels.append((a, s, tb)), (0, ""))[1],
        )
        self.assertEqual((rc, out), (0, '{"address":"t8c"}\n'))
        self.assertEqual(err, "hc-worker: t8c is already shown in another tab; not adding one\n")
        self.assertEqual(sets, [])
        self.assertEqual(labels, [])
        self.assertEqual(len(state["value"]["spaces"][0]["tabs"]), 1)
        self.assertEqual(state["value"]["spaces"][1]["tabs"][0]["root"]["children"][0]["content"],
                         {"terminal": "t8c"})

    def test_block_without_content_does_not_crash_and_tab_still_added(self):
        # no named space at all, so find_project_space's where walk runs over the broken block
        terms = {"tlive": {"state": "live", "labels": {"where": "proj / 1"}}}
        doc = {"spaces": [
            {"id": "sp_bad", "name": "", "folder": "/x", "tabs": [
                {"id": "tb_bad", "name": "", "root": {"type": "row", "id": "tb_bad",
                 "children": [{"type": "block", "id": "px"}]}}]},
            nt_space("sp_live", "", ["tlive"]),
        ]}
        fake, state = self.stateful_rpc(doc)
        rc, out, err = self.run_cli(
            ["--new-tab", "proj", "--", "codex"],
            run_hc=lambda a: (0, '{"address":"t8c"}\n', ""),
            get_term=terms.get,
            rpc=fake,
        )
        self.assertEqual((rc, err), (0, ""))
        self.assertEqual(len(state["value"]["spaces"][1]["tabs"]), 2)

    def test_get_term_raising_is_treated_as_not_live(self):
        terms = {
            "tboom": {"state": "live", "labels": {"where": "proj / 1"}},
            "told": {"state": "live", "labels": {"where": "proj / 1"}},
        }
        def get(addr):
            if addr == "tboom":
                raise RuntimeError("hc get exploded")
            return terms.get(addr)
        doc = make_doc(row("tb1", [blk("p1", "tboom"), blk("p2", "told")]))
        doc["spaces"][0]["name"] = ""
        fake, state = self.stateful_rpc(doc)
        rc, out, err = self.run_cli(
            ["--new-tab", "proj", "--", "codex"],
            run_hc=lambda a: (0, '{"address":"t8c"}\n', ""),
            get_term=get,
            rpc=fake,
        )
        self.assertEqual((rc, err), (0, ""))
        self.assertEqual(len(state["value"]["spaces"][0]["tabs"]), 2)

    def test_spaces_with_invalid_ids_are_skipped_entirely(self):
        asked = []
        def get(addr):
            asked.append(addr)
            return {"state": "live", "labels": {"where": "proj / 1"}}
        doc = {"spaces": [
            {"id": "bad id", "name": "proj", "folder": "/tmp", "tabs": [
                {"id": "tb1", "name": "", "root": row("tb1", [blk("p1", "tnamed")])}]},
            {"id": "also bad!", "name": "", "folder": "/x", "tabs": [
                {"id": "tb2", "name": "", "root": row("tb2", [blk("p2", "twhere")])}]},
        ]}
        called = []
        rc, out, err = self.run_cli(
            ["--new-tab", "proj", "--", "codex"],
            run_hc=lambda a: (called.append(a), (0, '{"address":"t8c"}\n', ""))[1],
            get_term=get,
            rpc=lambda m, p: {"version": 1, "value": doc},
        )
        self.assertEqual((rc, out, called, asked), (2, "", [], []))
        self.assertEqual(err, "hc-worker: no Herdr space for project proj; known: \n")

    def test_named_space_names_appear_in_known(self):
        terms = {"tlive": {"state": "live", "labels": {"where": "alpha / 3"}}}
        doc = make_doc(row("tb1", [blk("p1", "tlive")]), space_id="sp_alpha")
        doc["spaces"][0]["name"] = ""
        doc["spaces"].append({"id": "sp_named", "name": "atlas", "folder": "/x", "tabs": []})
        called = []
        rc, out, err = self.run_cli(
            ["--new-tab", "nope", "--", "codex"],
            run_hc=lambda a: (called.append(a), (0, '{"address":"t8c"}\n', ""))[1],
            get_term=terms.get,
            rpc=lambda m, p: {"version": 1, "value": doc},
        )
        self.assertEqual((rc, out, called), (2, "", []))
        self.assertEqual(err, "hc-worker: no Herdr space for project nope; known: alpha,atlas\n")

    def test_where_label_without_separator_never_matches(self):
        terms = {"tlive": {"state": "live", "labels": {"where": "standalone"}}}
        doc = make_doc(row("tb1", [blk("p1", "tlive")]))
        doc["spaces"][0]["name"] = ""
        called = []
        rc, out, err = self.run_cli(
            ["--new-tab", "standalone", "--", "codex"],
            run_hc=lambda a: (called.append(a), (0, '{"address":"t8c"}\n', ""))[1],
            get_term=terms.get,
            rpc=lambda m, p: {"version": 1, "value": doc},
        )
        self.assertEqual((rc, out, called), (2, "", []))
        self.assertEqual(err, "hc-worker: no Herdr space for project standalone; known: \n")

    def test_hc_run_stderr_is_passed_through(self):
        terms = {"told": {"state": "live", "labels": {"where": "proj / 1"}}}
        doc = make_doc(row("tb1", [blk("p1", "told")]))
        doc["spaces"][0]["name"] = "proj"
        fake, _ = self.stateful_rpc(doc)
        rc, out, err = self.run_cli(
            ["--new-tab", "proj", "--", "codex"],
            run_hc=lambda a: (0, '{"address":"t8c"}\n', "warning: noisy\n"),
            get_term=terms.get,
            rpc=fake,
        )
        self.assertEqual((rc, out, err), (0, '{"address":"t8c"}\n', "warning: noisy\n"))

    def test_hc_run_failure_or_no_address_means_no_doc_set(self):
        terms = {"told": {"state": "live", "labels": {"where": "proj / 1"}}}
        doc = make_doc(row("tb1", [blk("p1", "told")]))
        doc["spaces"][0]["name"] = "proj"
        cases = ((lambda a: (1, '{"error":"nope"}\n', "hc failed\n"), 1, "hc failed\n"),
                 (lambda a: (0, "not json\n", ""), 0,
                  "hc-worker: hc run printed no terminal address; no tab added\n"))
        for run_hc, want_rc, want_err in cases:
            sets, labels = [], []
            with self.subTest(rc=want_rc):
                fake, state = self.stateful_rpc(doc, sets=sets)
                rc, out, err = self.run_cli(
                    ["--new-tab", "proj", "--", "codex"],
                    run_hc=run_hc,
                    get_term=terms.get,
                    rpc=fake,
                    label_hc=lambda a, s, tb: (labels.append((a, s, tb)), (0, ""))[1],
                )
                self.assertEqual((rc, sets, err, labels), (want_rc, [], want_err, []))
                self.assertEqual(len(state["value"]["spaces"][0]["tabs"]), 1)
        # a signal exit still means 128+n and no doc.set
        sets = []
        fake, _ = self.stateful_rpc(doc, sets=sets)
        rc, _, _ = self.run_cli(
            ["--new-tab", "proj", "--", "codex"],
            run_hc=lambda a: (-15, "", ""),
            get_term=terms.get,
            rpc=fake,
        )
        self.assertEqual((rc, sets), (143, []))

    def test_bad_inputs_return_2(self):
        cases = [
            (["--new-tab", "bad name", "--", "codex"], "bad name has a space"),
            (["--new-tab", "x" * 81, "--", "codex"], "too long"),
            (["--new-tab", "-proj", "--", "codex"], "project starts with -"),
            (["--new-tab", "proj", "--tab-name", "-tab", "--", "codex"], "tab name starts with -"),
            (["--new-tab"], "no project"),
            (["--new-tab", "proj"], "no --"),
            (["--new-tab", "proj", "--"], "empty command"),
            (["--new-tab", "proj", "--parent", "t1", "--", "codex"], "--parent refused"),
            (["--new-tab", "proj", "--label=herdr.tab=tbx", "--", "codex"], "herdr label refused"),
            (["--new-tab", "proj", "--tab-name", "bad name", "--", "codex"], "bad tab name"),
            (["--new-tab", "proj", "--name", "bad name", "--", "codex"], "bad --name value"),
        ]
        for argv, why in cases:
            called, rpc_calls = [], []
            with self.subTest(why=why):
                rc, out, err = self.run_cli(
                    argv,
                    run_hc=lambda a: (called.append(a), (0, '{"address":"t8c"}\n', ""))[1],
                    rpc=lambda m, p: (rpc_calls.append(m), {})[1],
                )
                self.assertEqual((rc, out, called, rpc_calls), (2, "", [], []))

    def test_odd_or_missing_doc_returns_1_without_starting(self):
        called = []
        for value in (None, {"bad": 1}):
            with self.subTest(value=value):
                rc, out, err = self.run_cli(
                    ["--new-tab", "proj", "--", "codex"],
                    run_hc=lambda a: (called.append(a), (0, '{"address":"t8c"}\n', ""))[1],
                    rpc=lambda m, p: {"version": 1} if value is None else {"version": 1, "value": value},
                )
                self.assertEqual((rc, out, called), (1, "", []))
                self.assertTrue(err.startswith("hc-worker: "))

    def test_works_without_hc_terminal_id(self):
        terms = {"told": {"state": "live", "labels": {"where": "proj / 1"}}}
        doc = make_doc(row("tb1", [blk("p1", "told")]))
        doc["spaces"][0]["name"] = "proj"
        fake, state = self.stateful_rpc(doc)
        rc, out, err = self.run_cli(
            ["--new-tab", "proj", "--", "codex"],
            env={},
            run_hc=lambda a: (0, '{"address":"t8c"}\n', ""),
            get_term=terms.get,
            rpc=fake,
        )
        self.assertEqual((rc, out, err), (0, '{"address":"t8c"}\n', ""))
        self.assertEqual(len(state["value"]["spaces"][0]["tabs"]), 2)

    def test_space_disappearing_before_edit_is_reported(self):
        terms = {"told": {"state": "live", "labels": {"where": "proj / 1"}}}
        doc = make_doc(row("tb1", [blk("p1", "told")]))
        doc["spaces"][0]["name"] = "proj"
        gets, sets = [], []
        labels = []
        def fake_rpc(method, params):
            if method == "doc.get":
                gets.append(1)
                # first get resolves the space; edit_doc's re-read finds it gone
                return {"version": 1, "value": copy.deepcopy(doc if len(gets) == 1 else {"spaces": []})}
            sets.append(params)
            return {}
        rc, out, err = self.run_cli(
            ["--new-tab", "proj", "--", "codex"],
            run_hc=lambda a: (0, '{"address":"t8c"}\n', ""),
            get_term=terms.get,
            rpc=fake_rpc,
            label_hc=lambda a, s, tb: (labels.append((a, s, tb)), (0, ""))[1],
        )
        self.assertEqual((rc, out), (0, '{"address":"t8c"}\n'))
        self.assertEqual(sets, [])
        self.assertEqual(labels, [])
        self.assertEqual(err, "hc-worker: the space disappeared; t8c is running without a tab "
                              "(close it: hc kill t8c && hc rm t8c)\n")
        self.assertNotIn("retry", err)

    def test_edit_doc_failure_reports_running_without_a_tab(self):
        terms = {"told": {"state": "live", "labels": {"where": "proj / 1"}}}
        doc = make_doc(row("tb1", [blk("p1", "told")]))
        doc["spaces"][0]["name"] = "proj"
        gets = [0]
        labels = []

        def failing_rpc(method, params):
            if method == "doc.get":
                gets[0] += 1
                if gets[0] == 1:
                    return {"version": 1, "value": copy.deepcopy(doc)}  # first get resolves the space
                raise hw.Fail("doc.get: unavailable")
            raise AssertionError("no doc.set expected")

        rc, out, err = self.run_cli(
            ["--new-tab", "proj", "--", "codex"],
            run_hc=lambda a: (0, '{"address":"t8c"}\n', ""),
            get_term=terms.get,
            rpc=failing_rpc,
            label_hc=lambda a, s, tb: (labels.append((a, s, tb)), (0, ""))[1],
        )
        self.assertEqual(rc, 0)
        self.assertEqual(err, "hc-worker: doc.get: unavailable; t8c is running without a tab "
                              "(close it: hc kill t8c && hc rm t8c)\n")
        self.assertNotIn("retry", err)
        self.assertEqual(labels, [])  # the doc step failed, so nothing was labelled

        # a non-Fail bug in the tab step must not escape as a traceback either
        gets[0] = 0
        def bug_rpc(method, params):
            gets[0] += 1
            if gets[0] == 1:
                return {"version": 1, "value": copy.deepcopy(doc)}
            raise RuntimeError("boom")

        rc, out, err = self.run_cli(
            ["--new-tab", "proj", "--", "codex"],
            run_hc=lambda a: (0, '{"address":"t8c"}\n', ""),
            get_term=terms.get,
            rpc=bug_rpc,
            label_hc=lambda a, s, tb: (labels.append((a, s, tb)), (0, ""))[1],
        )
        self.assertEqual(rc, 0)
        self.assertIn("adding the tab failed (RuntimeError)", err)
        self.assertIn("t8c is running without a tab", err)
        self.assertNotIn("retry", err)
        self.assertEqual(labels, [])

    def test_tab_step_uses_tidy_budget_deadline(self):
        terms = {"told": {"state": "live", "labels": {"where": "proj / 1"}}}
        doc = make_doc(row("tb1", [blk("p1", "told")]))
        doc["spaces"][0]["name"] = "proj"
        t, sets = [0.0], []

        def clock():  # every clock() call burns 10s, so the second check lands past TIDY_BUDGET
            t[0] += 10.0
            return t[0]

        def fake_rpc(method, params):
            if method == "doc.get":
                return {"version": 1, "value": copy.deepcopy(doc)}
            sets.append(params)
            return {}

        rc, out, err = self.run_cli(
            ["--new-tab", "proj", "--", "codex"],
            run_hc=lambda a: (0, '{"address":"t8c"}\n', ""),
            get_term=terms.get,
            rpc=fake_rpc,
            clock=clock,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(sets, [])
        self.assertEqual(err, "hc-worker: out of time for the Herdr app document; t8c is running without "
                              "a tab (close it: hc kill t8c && hc rm t8c)\n")

    def test_deadline_during_term_lookups_exits_1_without_starting(self):
        t = [0.0]
        terms = {
            "t1": {"state": "live", "labels": {"where": "other / 1"}},
            "t2": {"state": "live", "labels": {"where": "other / 2"}},
        }
        doc = {"spaces": [{"id": "sp1", "name": "", "folder": "/x", "tabs": [
            {"id": "tb1", "name": "", "root": row("tb1", [blk("p1", "t1"), blk("p2", "t2")])}]}]}
        called = []
        def slow_get(addr):
            t[0] += 25.0  # one lookup blows past TIDY_BUDGET
            return terms.get(addr)
        rc, out, err = self.run_cli(
            ["--new-tab", "proj", "--", "codex"],
            run_hc=lambda a: (called.append(a), (0, '{"address":"t8c"}\n', ""))[1],
            get_term=slow_get,
            rpc=lambda m, p: {"version": 1, "value": copy.deepcopy(doc)},
            clock=lambda: t[0],
        )
        self.assertEqual((rc, out, called), (1, "", []))
        self.assertEqual(err, "hc-worker: out of time looking up the project's space; nothing started\n")

    def test_dropped_tab_after_doc_set_reports_running_without_a_tab(self):
        terms = {"told": {"state": "live", "labels": {"where": "proj / 1"}}}
        doc = make_doc(row("tb1", [blk("p1", "told")]))
        doc["spaces"][0]["name"] = "proj"
        gets, sets = [0], []
        labels = []
        def fake_rpc(method, params):
            if method == "doc.get":
                gets[0] += 1
                # resolve, edit's read, then the confirm read: the tab is gone
                return {"version": 1, "value": copy.deepcopy(doc)}
            sets.append(params)
            return {}
        rc, out, err = self.run_cli(
            ["--new-tab", "proj", "--", "codex"],
            run_hc=lambda a: (0, '{"address":"t8c"}\n', ""),
            get_term=terms.get,
            rpc=fake_rpc,
            label_hc=lambda a, s, tb: (labels.append((a, s, tb)), (0, ""))[1],
        )
        self.assertEqual((rc, sets, labels), (0, [{"name": "herdr-app", "value": sets[0]["value"],
                                                   "version": 1}], [("t8c", "sp1", sets[0]["value"]["spaces"][0]["tabs"][1]["id"])]))
        self.assertEqual(err, "hc-worker: the Herdr app dropped the new tab; t8c is running without a tab "
                              "(close it: hc kill t8c && hc rm t8c)\n")
        self.assertNotIn("retry", err)

    def test_label_failure_reports_couldnt_label(self):
        terms = {"told": {"state": "live", "labels": {"where": "proj / 1"}}}
        doc = make_doc(row("tb1", [blk("p1", "told")]))
        doc["spaces"][0]["name"] = "proj"
        fake, state = self.stateful_rpc(doc)
        rc, out, err = self.run_cli(
            ["--new-tab", "proj", "--", "codex"],
            run_hc=lambda a: (0, '{"address":"t8c"}\n', ""),
            get_term=terms.get,
            rpc=fake,
            label_hc=lambda a, s, tb: (1, "boom: no such terminal\nsecond line\n"),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(err, "hc-worker: couldn't label t8c (boom: no such terminal); its tab may stay empty "
                              "(close it: hc kill t8c && hc rm t8c)\n")
        self.assertEqual(len(state["value"]["spaces"][0]["tabs"]), 2)  # the tab was still added

    def test_conflicts_on_every_try_print_the_no_tab_note(self):
        terms = {"told": {"state": "live", "labels": {"where": "proj / 1"}}}
        doc = make_doc(row("tb1", [blk("p1", "told")]))
        doc["spaces"][0]["name"] = "proj"
        labels = []
        def fake_rpc(method, params):
            if method == "doc.get":
                return {"version": 1, "value": copy.deepcopy(doc)}
            raise hw.DocConflict("doc.set: conflict")
        rc, out, err = self.run_cli(
            ["--new-tab", "proj", "--", "codex"],
            run_hc=lambda a: (0, '{"address":"t8c"}\n', ""),
            get_term=terms.get,
            rpc=fake_rpc,
            label_hc=lambda a, s, tb: (labels.append((a, s, tb)), (0, ""))[1],
        )
        self.assertEqual(rc, 0)
        self.assertEqual(labels, [])
        self.assertEqual(err, "hc-worker: the Herdr app document kept changing; gave up after 5 tries; "
                              "t8c is running without a tab (close it: hc kill t8c && hc rm t8c)\n")
        self.assertNotIn("retry", err)

    def test_doc_get_failure_before_start_exits_1(self):
        called = []
        def boom(method, params):
            raise hw.Fail("hc connect: unavailable")
        rc, out, err = self.run_cli(
            ["--new-tab", "proj", "--", "codex"],
            run_hc=lambda a: (called.append(a), (0, '{"address":"t8c"}\n', ""))[1],
            rpc=boom,
        )
        self.assertEqual((rc, out, called), (1, "", []))
        self.assertEqual(err, "hc-worker: hc connect: unavailable\n")


if __name__ == "__main__":
    unittest.main(verbosity=1)
