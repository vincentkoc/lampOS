#!/usr/bin/env python3
"""Dependency-free synthetic evidence tests. No Cargo, archive build or network."""
import copy
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

SPEC = importlib.util.spec_from_file_location("qualify", Path(__file__).with_name("lampos-adaptive-qualify.py"))
q = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(q)
ROOT = Path(__file__).resolve().parents[2]
HOSTED_VERSION = (
    "cargo-nextest 0.9.152 (26ebeda79 2026-11-13)\n"
    "release: 0.9.152\n"
    "commit-hash: 26ebeda79b9ae1d008cf64ddb01984bcaa6e1239\n"
    "commit-date: 2026-11-13\n"
    "host: aarch64-unknown-linux-gnu\n"
)


def metadata():
    members = sorted(q.ALWAYS | {"lamp-voice", "voice-user", "unrelated"})
    return dict(workspace_root="/build/lampOS", workspace_members=members,
                packages=[dict(id=n, name=n, manifest_path="/build/lampOS/crates/"
                               + ("voice" if n == "lamp-voice" else n) + "/Cargo.toml",
                               dependencies=[dict(name="lamp-voice", kind="dev", rename="alias")]
                               if n == "voice-user" else []) for n in members])


def plan(meta):
    names, picked = q.workspace(meta)
    return dict(mode="selected", args=" ".join("-p " + p for p in picked),
                filter=" | ".join("package(=" + p + ")" for p in picked),
                members=" ".join(sorted(names.values())))


def listing(identities):
    suites = {}
    for (binary, name), package in identities.items():
        suite = suites.setdefault(binary, {"binary-id": binary, "package-id": package,
                                           "package-name": package, "status": "listed", "testcases": {}})
        suite["testcases"][name] = {"ignored": False, "filter-match": {"status": "matches"}}
    return {"test-count": 99999, "rust-suites": suites}


def xml_report(path, identities, child=None):
    root = ET.Element("testsuites")
    suite = ET.SubElement(root, "testsuite", name="fixture")
    for binary, name in identities:
        node = ET.SubElement(suite, "testcase", classname=binary, name=name)
        if child:
            ET.SubElement(node, child)
    ET.ElementTree(root).write(path)


def fixture_sets():
    full = {(name, "test-" + str(i)): name for i, name in enumerate(sorted(metadata()["workspace_members"]))}
    picked = q.workspace(metadata())[1]
    selected = {k: v for k, v in full.items() if v in picked}
    realtime = {k: v for k, v in selected.items() if v == "lamp-voice"}
    records = {}
    items = list(full.items())
    for i in range(4):
        inv = dict(items[i::4])
        records["full-" + str(i + 1)] = (inv, {k: [] for k in inv})
    records["selected"] = (selected, {k: [] for k in selected})
    return records, full, realtime, picked


class Contracts(unittest.TestCase):
    def test_metadata_closure_uses_real_members_and_all_dependency_kinds(self):
        meta = metadata()
        for kind in (None, "normal", "dev", "build"):
            meta["packages"][-1]["dependencies"][0]["kind"] = kind
            names, picked = q.plan_check(meta, plan(meta))
            self.assertIn("voice-user", picked)
            self.assertEqual(set(names), set(meta["workspace_members"]))
            self.assertNotIn("unrelated", picked)

    def test_invalid_and_duplicate_metadata(self):
        for mutate in (
                lambda m: m["packages"].append(m["packages"][0]),
                lambda m: m["workspace_members"].append(m["workspace_members"][0]),
                lambda m: m["packages"][0].update(name="bad name"),
                lambda m: m["packages"][0].update(manifest_path="/elsewhere/Cargo.toml"),
                lambda m: m["packages"][0].update(dependencies="no"),
                lambda m: m["workspace_members"].remove("lamp-update")):
            meta = metadata()
            mutate(meta)
            with self.assertRaises((q.Invalid, ValueError, KeyError, TypeError)):
                q.workspace(meta)

    def test_canonical_transport_and_full_sentinel(self):
        meta = metadata()
        good = plan(meta)
        q.plan_check(meta, good)
        for change in ({"mode": "full"}, {"filter": "all()"}, {"args": good["args"] + " -p unrelated"},
                       {"members": good["members"] + " lamp-voice"}, {"filter": good["filter"] + " | all()"}):
            with self.assertRaises(q.Invalid):
                q.plan_check(meta, dict(good, **change))

    def test_full_workspace_selection_is_not_narrow(self):
        meta = metadata()
        for p in meta["packages"]:
            if p["name"] == "unrelated":
                p["dependencies"] = [dict(name="lamp-voice", kind=None)]
        with self.assertRaises(q.Invalid):
            q.plan_check(meta, plan(meta))

    def test_duplicate_and_malformed_json(self):
        for raw in ('{"a":1,"a":2}', '{"x":{"a":1,"a":2}}', "{", "NaN"):
            with self.assertRaises((q.Invalid, ValueError)):
                q.decode(raw)

    def test_event_requires_all_six_conditions_and_pinned_merge(self):
        event = {"repository": {"full_name": q.REPO}, "pull_request": {
            "base": {"ref": q.BASE_REF, "sha": q.PR_BASE},
            "head": {"ref": q.HEAD_REF, "sha": "b" * 40, "repo": {"full_name": q.REPO}},
            "draft": False}}
        env = dict(GITHUB_EVENT_NAME="pull_request", GITHUB_EVENT_PATH="/fixture/event.json",
                   GITHUB_REPOSITORY=q.REPO, GITHUB_SHA="c" * 40, GITHUB_RUN_ID="123", GITHUB_RUN_ATTEMPT="1")
        def git(args):
            if args == ["git", "rev-parse", "HEAD"]:
                return "c" * 40
            if args[1] == "rev-parse":
                return "d" * 40
            if args[1] == "show":
                return q.PR_BASE + " " + "b" * 40
            return ""
        with patch.dict(os.environ, env, clear=True), patch.object(q, "read", return_value=event), patch.object(q, "capture", side_effect=git), patch.object(q, "digest", return_value="e" * 64):
            self.assertEqual(q.event_context()["base"], q.PR_BASE)
            for key, value in (("GITHUB_EVENT_NAME", "workflow_dispatch"), ("GITHUB_REPOSITORY", "upstream/lampOS")):
                with patch.dict(os.environ, {key: value}), self.assertRaises(q.Invalid):
                    q.event_context()
            for mutate in (
                    lambda p: p["base"].update(ref="lamp-voice"),
                    lambda p: p["base"].update(sha="a" * 40),
                    lambda p: p["head"].update(ref="unreviewed"),
                    lambda p: p["head"]["repo"].update(full_name="another/lampOS"),
                    lambda p: p.update(draft=True)):
                bad = copy.deepcopy(event)
                mutate(bad["pull_request"])
                with patch.object(q, "read", return_value=bad), self.assertRaises(q.Invalid):
                    q.event_context()

    def test_version_accepts_actual_five_line_hosted_output(self):
        for raw in (HOSTED_VERSION, HOSTED_VERSION.removesuffix("\n")):
            self.assertEqual(q.nextest_version(raw), q.NEXTEST)

    def test_version_accepts_supported_short_forms(self):
        for header in ("cargo-nextest 0.9.152", HOSTED_VERSION.splitlines()[0],
                       "cargo-nextest 0.9.152 (26ebeda79b9ae1d008cf64ddb01984bcaa6e1239 2026-11-13)"):
            for suffix in ("", "\n"):
                self.assertEqual(q.nextest_version(header + suffix), q.NEXTEST)

    def test_version_accepts_long_form_without_commit_info(self):
        raw = "cargo-nextest 0.9.152\nrelease: 0.9.152\nhost: x86_64-apple-darwin\n"
        self.assertEqual(q.nextest_version(raw), q.NEXTEST)

    def test_version_is_exact_and_not_shell_input(self):
        for version in ("0.9.151", "0.9.153", "0.9.152-beta.1", "0.9.152+custom", "$(false)"):
            with self.subTest(version=version), self.assertRaises(q.Invalid):
                q.nextest_version(HOSTED_VERSION.replace("0.9.152", version, 1))

    def test_version_rejects_malformed_prefix_and_header(self):
        for raw in ("0.9.152", "nextest 0.9.152", "cargo nextest 0.9.152",
                    " cargo-nextest 0.9.152", "cargo-nextest 0.9.152 junk",
                    "cargo-nextest 0.9.152 (abc 2026-11-13)",
                    "cargo-nextest 0.9.152 (26ebeda7z 2026-11-13)",
                    "cargo-nextest 0.9.152 (26ebeda79 2026-02-30)",
                    "cargo-nextest 0.9.152 (26ebeda79 2026-11-13",
                    "cargo-nextest 0.9.152 (26ebeda79 2026-1-3)", ""):
            with self.subTest(raw=raw), self.assertRaises(q.Invalid):
                q.nextest_version(raw)

    def test_version_rejects_conflicting_release(self):
        for version in ("0.9.151", "0.9.152-beta.1"):
            with self.subTest(version=version), self.assertRaises(q.Invalid):
                q.nextest_version(HOSTED_VERSION.replace("release: 0.9.152", "release: " + version))

    def test_version_rejects_duplicate_fields_including_identical(self):
        for field in HOSTED_VERSION.splitlines()[1:]:
            for duplicate in (field, field.split(":")[0] + ": conflicting"):
                with self.subTest(duplicate=duplicate), self.assertRaises(q.Invalid):
                    q.nextest_version(HOSTED_VERSION + duplicate + "\n")

    def test_version_rejects_conflicting_commit_fields(self):
        for before, after in (
                ("commit-hash: 26e", "commit-hash: 36e"),
                ("26ebeda79b9ae1d008cf64ddb01984bcaa6e1239", "26ebeda79"),
                ("commit-date: 2026-11-13", "commit-date: 2026-11-14"),
                ("commit-date: 2026-11-13", "commit-date: 2026-02-30")):
            with self.subTest(after=after), self.assertRaises(q.Invalid):
                q.nextest_version(HOSTED_VERSION.replace(before, after))

    def test_version_rejects_missing_and_unexpected_commit_fields(self):
        for field in HOSTED_VERSION.splitlines()[1:]:
            with self.subTest(field=field), self.assertRaises(q.Invalid):
                q.nextest_version(HOSTED_VERSION.replace(field + "\n", ""))
        with self.assertRaises(q.Invalid):
            q.nextest_version(HOSTED_VERSION.replace(" (26ebeda79 2026-11-13)", ""))

    def test_version_rejects_unknown_fields_trailing_junk_and_extra_header(self):
        for extra in ("anything", "features: all", "cargo-nextest 0.9.152", ""):
            with self.subTest(extra=extra), self.assertRaises(q.Invalid):
                q.nextest_version(HOSTED_VERSION + extra + "\n")
        for raw in (HOSTED_VERSION.replace("host:", "host :"),
                    HOSTED_VERSION.replace("release: ", "release:\t"),
                    HOSTED_VERSION.replace("aarch64-unknown-linux-gnu", "host with spaces"),
                    HOSTED_VERSION.replace("aarch64-unknown-linux-gnu", ""),
                    HOSTED_VERSION.replace("aarch64-unknown-linux-gnu", "not-a-host!")):
            with self.subTest(raw=raw), self.assertRaises(q.Invalid):
                q.nextest_version(raw)

    def test_version_capture_retains_exact_raw_output(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            raw = HOSTED_VERSION.encode()
            output = q.run([sys.executable, "-c", "import sys; sys.stdout.buffer.write(" + repr(raw) + ")"],
                           directory, "nextest-version", [])
            self.assertEqual(q.nextest_version(output), q.NEXTEST)
            self.assertEqual(output.encode(), raw)
            self.assertEqual((directory / "nextest-version.stdout").read_bytes(), raw)

    def test_inventory_filter_match_not_ignored_or_test_count(self):
        value = listing({("lamp-voice", "included"): "lamp-voice"})
        tests = value["rust-suites"]["lamp-voice"]["testcases"]
        tests["included"]["ignored"] = True
        tests["ignored"] = {"ignored": True, "filter-match": {"status": "mismatch", "reason": "ignored"}}
        tests["other-shard"] = {"ignored": False, "filter-match": {"status": "mismatch", "reason": "partition"}}
        self.assertEqual(q.inventory(value, q.workspace(metadata())[0]), {("lamp-voice", "included"): "lamp-voice"})

    def test_inventory_rejects_identity_status_and_package_damage(self):
        good = listing({("lamp-voice", "test"): "lamp-voice"})
        for mutate in (
                lambda s: s.update(**{"binary-id": "other"}),
                lambda s: s.update(**{"package-name": "unrelated"}),
                lambda s: s.update(status="skipped"),
                lambda s: s["testcases"]["test"].update(ignored="false"),
                lambda s: s["testcases"]["test"].update(**{"filter-match": {"status": "unknown"}}),
                lambda s: s["testcases"]["test"].update(**{"filter-match": {"status": "mismatch"}})):
            value = copy.deepcopy(good)
            mutate(value["rust-suites"]["lamp-voice"])
            with self.assertRaises(q.Invalid):
                q.inventory(value, q.workspace(metadata())[0])

    def test_same_test_name_in_different_binaries_is_distinct(self):
        pairs = {("lamp-voice::a", "same"): "lamp-voice", ("lamp-voice::b", "same"): "lamp-voice"}
        self.assertEqual(q.inventory(listing(pairs), q.workspace(metadata())[0]), pairs)

    def test_supported_archive_tool_config_and_policies(self):
        for lane, (profile, partition, jobs) in q.LANES.items():
            args = q.nextest_args("run", Path("/tmp/archive"), Path("/tmp/report.toml"),
                                  profile, q.EXCLUDE + " & (all())", partition, jobs)
            self.assertEqual(args[args.index("--tool-config-file") + 1], "lampos:/tmp/report.toml")
            self.assertEqual(args[args.index("--partition") + 1], "hash:" + partition)
            self.assertEqual(args[args.index("-j") + 1], jobs)
            self.assertIn("--no-tests=pass", args)
            self.assertNotIn("--no-fail-fast", args)
            self.assertNotIn("--retries", args)
            self.assertNotIn("--config-file", args)

    def test_junit_failure_error_skip_duplicate_missing_and_malformed(self):
        expected = {("lamp-voice", "test"): "lamp-voice"}
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "junit.xml"
            xml_report(path, expected)
            self.assertEqual(q.junit(path, expected), {("lamp-voice", "test"): []})
            for child in ("failure", "error", "skipped"):
                xml_report(path, expected, child)
                with self.assertRaises(q.Invalid):
                    q.junit(path, expected)
            xml_report(path, list(expected) * 2)
            with self.assertRaises(q.Invalid):
                q.junit(path, expected)
            xml_report(path, [])
            with self.assertRaises(q.Invalid):
                q.junit(path, expected)
            path.write_text("<broken")
            with self.assertRaises(ET.ParseError):
                q.junit(path, expected)
            path.unlink()
            with self.assertRaises(OSError):
                q.junit(path, expected)

    def test_junit_summary_failure_is_not_silently_accepted(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "junit.xml"
            path.write_text('<testsuites><testsuite failures="1"/></testsuites>')
            with self.assertRaises(q.Invalid):
                q.junit(path, {})

    def test_junit_flaky_success_is_retained_not_silent(self):
        expected = {("lamp-voice", "test"): "lamp-voice"}
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "junit.xml"
            for tag in ("flakyFailure", "flakyError", "rerunFailure", "rerunError"):
                xml_report(path, expected, tag)
                self.assertEqual(q.junit(path, expected)[("lamp-voice", "test")], [tag])

    def test_setup_failure_cannot_hide_outside_rust_inventory(self):
        expected = {("lamp-voice", "test"): "lamp-voice"}
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "junit.xml"
            xml_report(path, list(expected) + [("@setup-script:setup", "setup")])
            self.assertEqual(set(q.junit(path, expected)), set(expected))
            xml_report(path, [("@setup-script:setup", "setup")], "error")
            with self.assertRaises(q.Invalid):
                q.junit(path, {})

    def test_complete_partition_and_selected_realtime_coverage(self):
        records, full, realtime, picked = fixture_sets()
        result = q.reconcile(records, full, realtime, picked)
        self.assertEqual(result["status"], "passed")
        self.assertFalse(result["savings_claim"])
        self.assertGreater(result["full"], result["selected"])
        self.assertGreater(result["realtime"], 0)

    def test_partition_overlap_missing_coverage_or_lane_fails(self):
        records, full, realtime, picked = fixture_sets()
        for change in ("overlap", "missing", "lane"):
            bad = copy.deepcopy(records)
            if change == "overlap":
                bad["full-2"][0].update(bad["full-1"][0])
            elif change == "missing":
                bad["full-1"][0].pop(next(iter(bad["full-1"][0])))
            else:
                del bad["full-4"]
            with self.assertRaises(q.Invalid):
                q.reconcile(bad, full, realtime, picked)

    def test_empty_full_selected_not_narrow_and_realtime_omission_fail(self):
        records, full, realtime, picked = fixture_sets()
        for variant in ("emptyfull", "emptyselected", "notnarrow", "realtime", "missingresult"):
            bad = copy.deepcopy(records)
            if variant == "emptyselected":
                bad["selected"] = ({}, {})
            if variant == "notnarrow":
                bad["selected"] = (full, {k: [] for k in full})
            if variant == "missingresult":
                bad["selected"][1].pop(next(iter(bad["selected"][1])))
            with self.assertRaises(q.Invalid):
                q.reconcile(bad, {} if variant == "emptyfull" else full,
                            {} if variant == "realtime" else realtime, picked)

    def test_retry_differences_explicit(self):
        records, full, realtime, picked = fixture_sets()
        identity = next(iter(records["selected"][1]))
        records["selected"][1][identity] = ["flakyFailure"]
        result = q.reconcile(records, full, realtime, picked)
        self.assertEqual(len(result["flaky"]), 1)
        self.assertEqual(len(result["retry_differences"]), 1)

    def test_command_failure_propagates_and_retains_both_streams(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            commands = []
            with self.assertRaises(q.CommandFailed) as caught:
                q.run([sys.executable, "-c", "import sys; print('out'); print('err',file=sys.stderr); sys.exit(7)"],
                      directory, "fail", commands)
            self.assertEqual(caught.exception.code, 7)
            self.assertEqual(commands[0]["returncode"], 7)
            self.assertEqual((directory / "fail.stdout").read_text(), "out\n")
            self.assertEqual((directory / "fail.stderr").read_text(), "err\n")
            self.assertEqual(q.read(directory / "commands.json"), commands)

    def test_missing_executable_records_failure(self):
        with tempfile.TemporaryDirectory() as temp:
            commands = []
            with self.assertRaises(q.CommandFailed) as caught:
                q.run(["/does-not-exist/nextest"], Path(temp), "missing", commands)
            self.assertEqual(caught.exception.code, 127)
            self.assertEqual(commands[0]["returncode"], 127)

    def test_transport_validator_rejects_full_and_command_failure(self):
        with tempfile.TemporaryDirectory() as temp:
            for raw in ("all()\n", "", "package(=partial)\n"):
                with patch.object(q, "run", return_value=raw), self.assertRaises(q.Invalid):
                    q.transport(plan(metadata()), Path(temp), [])
            with patch.object(q, "run", side_effect=q.CommandFailed("transport", 9)), self.assertRaises(q.CommandFailed):
                q.transport(plan(metadata()), Path(temp), [])


class EndToEndEvidence(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.producer = self.root / "producer"
        self.producer.mkdir()
        self.results = self.root / "results"
        self.results.mkdir()
        self.context = {"fixture": "same-event-source"}
        self.records, self.full, self.realtime, self.picked = fixture_sets()
        prepared = dict(context=self.context, plan=plan(metadata()), historical=[q.OLD, q.NEW],
                        nextest=q.NEXTEST, nextest_raw="cargo-nextest " + q.NEXTEST + "\n", rust="fixture")
        q.save(self.producer / "prepared.json", prepared)
        q.save(self.producer / "metadata.stdout", metadata())
        (self.producer / "historical-diff.stdout").write_bytes(b"M\0lampOS/crates/voice/src/remember.rs\0")
        self.archive = self.root / "archive"
        self.archive.write_bytes(b"fixture archive - never executed")
        manifest = dict(schema=1, prepared=prepared, archive_sha256=q.digest(self.archive),
                        files={p.name: q.digest(p) for p in self.producer.iterdir()})
        q.save(self.producer / "provenance.json", manifest)
        self.digest = q.digest(self.producer / "provenance.json")
        for lane, (inv, _) in self.records.items():
            directory = self.results / lane
            directory.mkdir()
            q.save(directory / "inventory.stdout", listing(inv))
            xml_report(directory / "junit.xml", inv)
            if lane == "full-1":
                q.save(directory / "full-inventory.stdout", listing(self.full))
            if lane == "selected":
                q.save(directory / "realtime-inventory.stdout", listing(self.realtime))
            (directory / "nextest-version.stdout").write_text(prepared["nextest_raw"])
            execution = dict(archive="/runner/lampos-tests.tar.zst", output="/runner/evidence-" + lane,
                             workspace="/work/repo/lampOS", python=sys.executable)
            contract = q.command_contract(execution, prepared["plan"], lane)
            commands = [dict(label=label, argv=argv, cwd=cwd, returncode=0, elapsed_seconds=0.1)
                        for label, argv, cwd in contract]
            for label, _, _ in contract:
                for suffix in (".stdout", ".stderr"):
                    file = directory / (label + suffix)
                    if not file.exists():
                        file.write_text("")
            (directory / "transport.stdout").write_text(prepared["plan"]["filter"] + "\n")
            (directory / "report.toml").write_text(q.report_config(Path(execution["output"]) / "junit.xml"))
            q.save(directory / "commands.json", commands)
            profile, partition, jobs = q.LANES[lane]
            q.save(directory / "result.json", dict(schema=1, lane=lane, producer=self.digest,
                   status="passed", profile=profile, partition=partition, jobs=jobs, count=len(inv),
                   execution=execution, commands=commands, files={p.name: q.digest(p) for p in directory.iterdir()}))

    def check(self, release="success", matrix="success"):
        with patch.object(q, "event_context", return_value=self.context):
            return q.check(self.producer, self.digest, self.results, release, matrix)

    def test_complete_provenance_inventory_junit_reconciliation(self):
        self.assertEqual(self.check()["status"], "passed")

    def test_source_archive_and_producer_hash_fences(self):
        with patch.object(q, "event_context", return_value=self.context):
            q.verify(self.producer, self.digest, self.archive)
            self.archive.write_bytes(b"changed")
            with self.assertRaises(q.Invalid):
                q.verify(self.producer, self.digest, self.archive)
            with self.assertRaises(q.Invalid):
                q.verify(self.producer, "f" * 64)
        with patch.object(q, "event_context", return_value={"fixture": "different-run"}):
            with self.assertRaises(q.Invalid):
                q.verify(self.producer, self.digest)

    def test_tampered_raw_evidence(self):
        (self.results / "selected/inventory.stdout").write_text("{}")
        with self.assertRaises(q.Invalid):
            self.check()

    def test_failed_or_cancelled_matrix_and_release(self):
        for release, matrix in (("failure", "success"), ("success", "failure"),
                                ("success", "cancelled"), ("skipped", "success")):
            with self.assertRaises(q.Invalid):
                self.check(release, matrix)

    def test_missing_entry(self):
        (self.results / "full-4/result.json").unlink()
        with self.assertRaises(q.Invalid):
            self.check()

    def test_duplicate_entry(self):
        duplicate = self.results / "duplicate"
        duplicate.mkdir()
        (duplicate / "result.json").write_bytes((self.results / "selected/result.json").read_bytes())
        with self.assertRaises((q.Invalid, OSError)):
            self.check()

    def test_failed_lane_or_wrong_execution_policy(self):
        path = self.results / "selected/result.json"
        original = q.read(path)
        for field, value in (("status", "failed"), ("profile", "default"),
                             ("jobs", "1"), ("producer", "a" * 64)):
            q.save(path, dict(original, **{field: value}))
            with self.assertRaises(q.Invalid):
                self.check()

    def test_missing_raw_stream_or_argument_evidence_fails(self):
        path = self.results / "selected/result.json"
        original = q.read(path)
        for kind in ("test.stderr", "transport.stdout", "report.toml", "argv"):
            value = copy.deepcopy(original)
            if kind == "argv":
                del value["commands"][-1]["argv"]
                q.save(path.parent / "commands.json", value["commands"])
                value["files"]["commands.json"] = q.digest(path.parent / "commands.json")
            else:
                del value["files"][kind]
            q.save(path, value)
            with self.assertRaises(q.Invalid):
                self.check()
            q.save(path.parent / "commands.json", original["commands"])

    def test_rehashed_wrong_filter_partition_cwd_and_config_fail(self):
        path = self.results / "selected/result.json"
        original = q.read(path)
        config = (path.parent / "report.toml").read_text()
        for kind in ("filter", "partition", "cwd", "config"):
            value = copy.deepcopy(original)
            if kind in ("filter", "partition"):
                args = value["commands"][-1]["argv"]
                args[args.index("-E" if kind == "filter" else "--partition") + 1] = "all()" if kind == "filter" else "hash:1/4"
            elif kind == "cwd":
                value["commands"][-1]["cwd"] = "/wrong/workspace"
            else:
                (path.parent / "report.toml").write_text(config + "\n[profile.pr]\nretries = 0\n")
                value["files"]["report.toml"] = q.digest(path.parent / "report.toml")
            q.save(path.parent / "commands.json", value["commands"])
            value["files"]["commands.json"] = q.digest(path.parent / "commands.json")
            q.save(path, value)
            with self.assertRaises(q.Invalid):
                self.check()
            (path.parent / "report.toml").write_text(config)

    def test_consumer_records_preflight_failure_and_does_not_run(self):
        output = self.root / "run"
        with patch.object(q, "verify", side_effect=q.Invalid("bad archive")), patch.object(q, "run") as run:
            with self.assertRaises(q.Invalid):
                q.consume(self.producer, self.digest, self.archive, output, "selected")
            run.assert_not_called()
        self.assertEqual(q.read(output / "result.json")["status"], "failed")

    def test_consumer_rejects_semantically_equal_but_different_raw_version(self):
        prepared = q.read(self.producer / "prepared.json")
        self.assertEqual(q.nextest_version(prepared["nextest_raw"]), q.nextest_version(HOSTED_VERSION))
        with patch.object(q, "verify", return_value=({"prepared": prepared}, {}, self.picked)), \
                patch.object(q, "transport"), patch.object(q, "run", return_value=HOSTED_VERSION) as run:
            with self.assertRaisesRegex(q.Invalid, "consumer nextest differs from producer"):
                q.consume(self.producer, self.digest, self.archive, self.root / "run", "selected")
            run.assert_called_once()
        self.assertEqual(q.read(self.root / "run/result.json")["status"], "failed")

    def test_rehashed_semantically_equal_version_evidence_still_fails(self):
        directory = self.results / "selected"
        (directory / "nextest-version.stdout").write_text(HOSTED_VERSION)
        value = q.read(directory / "result.json")
        value["files"]["nextest-version.stdout"] = q.digest(directory / "nextest-version.stdout")
        q.save(directory / "result.json", value)
        with self.assertRaisesRegex(q.Invalid, "version evidence mismatch"):
            self.check()

    def test_cli_failure_emits_failed_aggregate_and_nonzero(self):
        env = {**os.environ, "RELEASE_RESULT": "failure", "MATRIX_RESULT": "success"}
        result = subprocess.run([sys.executable, "-B", "-I", str(ROOT / ".github/scripts/lampos-adaptive-qualify.py"),
                                 "check", "--directory", str(self.producer), "--output", str(self.results)],
                                env=env, capture_output=True)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(q.read(self.results / "aggregate.json")["status"], "failed")


if __name__ == "__main__":
    unittest.main()
