#!/usr/bin/env python3
"""Fork-only, same-archive selected/full qualification; never a savings claim.

Run from the repository root. Only prepare runs Cargo metadata; the existing
workflow builds the archive. Consumers use nextest list/run without compiling.
JSON and JUnit contracts are pinned to nextest 0.9.152 (source 26ebeda79b9):
nexte.st/docs/ci-features/archiving and /docs/machine-readable/junit.
"""
import argparse
from datetime import date
import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
import time
import xml.etree.ElementTree as ET

OLD = "2c3566bbfe6516f539b8f2e46c21c38d4ae53787"
NEW = "e2d362b2f5d65ad6afee8a01bdcb13a0bbfe763e"
BASE_REF = "ci/qualification-base-20261207"
HEAD_REF = "ci/adaptive-full-shadow-20261207"
PR_BASE = "e00e352ee3d5eaf68ff59bbec9388af1620b167d"
REPO = "vincentkoc/lampOS"
NEXTEST = "0.9.152"
EXCLUDE = "not (binary_id(lamp-ipc::relay_signals) | binary_id(lamp-turn-end-wire::process))"
ALWAYS = {"lamp-cloud", "lamp-voice-eval", "lamp-update"}
SELECTOR = ".github/scripts/lampos-pr-crates.py"
SOURCES = ("lampOS/Cargo.lock", "lampOS/.config/nextest.toml", SELECTOR,
           ".github/scripts/lampos-adaptive-qualify.py",
           ".github/workflows/lampos-arm64.yml")
LANES = {"full-1": ("default", "1/4", "1"),
         "full-2": ("default", "2/4", "1"),
         "full-3": ("default", "3/4", "1"),
         "full-4": ("default", "4/4", "1"),
         "selected": ("pr", "1/1", "num-cpus")}
NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_-]*", re.ASCII)
SHA = re.compile(r"[0-9a-f]{40}")


class Invalid(ValueError):
    pass


class CommandFailed(Invalid):
    def __init__(self, command, code):
        super().__init__("command failed (%s): %s" % (code, command))
        self.code = code if 0 < code < 256 else 1


def require(ok, message):
    if not ok:
        raise Invalid(message)


def unique(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, "duplicate JSON key: " + key)
        result[key] = value
    return result


def decode(raw):
    return json.loads(raw, object_pairs_hook=unique,
                      parse_constant=lambda value: (_ for _ in ()).throw(Invalid(value)))


def read(path):
    return decode(Path(path).read_text())


def save(path, value):
    Path(path).write_text(json.dumps(value, sort_keys=True, indent=2) + "\n")


def digest(path):
    with Path(path).open("rb") as stream:
        h = hashlib.sha256()
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def capture(args):
    return subprocess.run(args, check=True, capture_output=True, text=True).stdout.strip()


def run(args, directory, label, commands, cwd=None, env=None):
    """Retain exact argv, exit, stdout and stderr, including failed commands."""
    start = time.monotonic()
    with (directory / (label + ".stdout")).open("wb") as out, (
            directory / (label + ".stderr")).open("wb") as err:
        try:
            result = subprocess.run(args, cwd=cwd, env=env, stdout=out, stderr=err)
            code = result.returncode
        except OSError as error:
            err.write(str(error).encode())
            code = 127
    commands.append(dict(label=label, argv=args, cwd=str(Path(cwd or ".").resolve()),
                         returncode=code, elapsed_seconds=time.monotonic() - start))
    save(directory / "commands.json", commands)
    if code:
        raise CommandFailed(label, code)
    return (directory / (label + ".stdout")).read_text()


def event_context():
    require(os.environ.get("GITHUB_EVENT_NAME") == "pull_request", "not a pull request")
    event = read(os.environ["GITHUB_EVENT_PATH"])
    pr = event["pull_request"]
    require(os.environ.get("GITHUB_REPOSITORY") == REPO
            and event["repository"]["full_name"] == REPO
            and pr["base"]["ref"] == BASE_REF
            and pr["head"]["repo"]["full_name"] == REPO
            and pr["head"]["ref"] == HEAD_REF
            and pr["draft"] is False, "not the exact fork qualification PR")
    head = capture(["git", "rev-parse", "HEAD"])
    tree = capture(["git", "rev-parse", "HEAD^{tree}"])
    require(head == os.environ["GITHUB_SHA"], "checkout is not this event's merge SHA")
    base, candidate = pr["base"]["sha"], pr["head"]["sha"]
    require(base == PR_BASE, "qualification base drifted from the reviewed upstream")
    require(all(SHA.fullmatch(s) for s in (head, tree, base, candidate)), "invalid SHA")
    require(capture(["git", "show", "-s", "--format=%P", "HEAD"]).split()
            == [base, candidate], "checkout does not merge the exact event parents")
    require(capture(["git", "rev-parse", candidate + "^{tree}"]) == tree,
            "merge tree differs from the candidate tree")
    require(not capture(["git", "diff", "--name-only", "HEAD", "--"]), "tracked source changed")
    for key in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT"):
        require(re.fullmatch(r"[1-9][0-9]*", os.environ[key]), "invalid run identity")
    return dict(run_id=os.environ["GITHUB_RUN_ID"], attempt=os.environ["GITHUB_RUN_ATTEMPT"],
                checkout=head, tree=tree, candidate=candidate, base=base,
                repository=REPO, base_ref=BASE_REF, head_ref=HEAD_REF,
                sources={path: digest(path) for path in SOURCES})


def workspace(meta):
    """Validate real Cargo membership and reverse users without name guessing."""
    root = PurePosixPath(meta["workspace_root"])
    require(root.is_absolute(), "metadata workspace root must be absolute")
    packages, members = meta["packages"], meta["workspace_members"]
    require(isinstance(packages, list) and isinstance(members, list) and members,
            "invalid metadata membership")
    require(len(members) == len(set(members)), "duplicate member IDs")
    ids = {}
    for p in packages:
        require(p["id"] not in ids, "duplicate package ID")
        ids[p["id"]] = p
    dirs, deps, names = {}, {}, {}
    for mid in members:
        p = ids[mid]
        name = p["name"]
        require(isinstance(name, str) and NAME.fullmatch(name) and name not in deps,
                "invalid or duplicate member name")
        manifest = PurePosixPath(p["manifest_path"])
        require(manifest.is_absolute() and manifest.name == "Cargo.toml"
                and ".." not in manifest.parts, "invalid manifest")
        directory = manifest.parent.relative_to(root).as_posix()
        require(directory not in dirs, "duplicate manifest directory")
        dirs[directory] = name
        require(isinstance(p["dependencies"], list), "invalid dependencies")
        ds = set()
        for dep in p["dependencies"]:
            require(isinstance(dep["name"], str) and NAME.fullmatch(dep["name"])
                    and dep.get("kind") in (None, "normal", "dev", "build"),
                    "invalid dependency")
            ds.add(dep["name"])
        deps[name], names[mid] = ds, name
    require(ALWAYS <= deps.keys() and dirs.get("crates/voice") == "lamp-voice",
            "missing mandatory members or changed package")
    picked = {"lamp-voice"}
    while True:
        expanded = picked | {n for n, ds in deps.items() if ds & picked}
        if expanded == picked:
            break
        picked = expanded
    picked |= ALWAYS
    return names, sorted(picked)


def plan_check(meta, plan):
    names, picked = workspace(meta)
    members = sorted(names.values())
    expected = dict(mode="selected", args=" ".join("-p " + n for n in picked),
                    filter=" | ".join("package(=" + n + ")" for n in picked),
                    members=" ".join(members))
    require(plan == expected, "plan is not the canonical metadata closure (full is not qualified)")
    require(set(picked) < set(members), "selected packages are not genuinely narrower")
    return names, picked


def transport(plan, directory, commands):
    env = {**os.environ, **{"PICKED_" + k.upper(): v for k, v in plan.items()}}
    output = run([sys.executable, "-B", "-I", SELECTOR, "--filter"],
                 directory, "transport", commands, env=env)
    require(output == plan["filter"] + "\n" and output != "all()\n",
            "transport failed closed to the full sentinel")


def nextest_version(raw):
    """Validate nextest's short/long formats without normalizing raw evidence."""
    lines = raw.removesuffix("\n").split("\n")
    header = re.fullmatch(
        r"cargo-nextest ([0-9]+\.[0-9]+\.[0-9]+)"
        r"(?: \(([0-9a-f]{9,40}) ([0-9]{4}-[0-9]{2}-[0-9]{2})\))?", lines[0])
    require(header and header[1] == NEXTEST,
            "unreviewed nextest version; expected " + NEXTEST)
    short_hash, commit_date = header[2], header[3]
    if commit_date is not None:
        try:
            date.fromisoformat(commit_date)
        except ValueError as error:
            raise Invalid("invalid nextest commit date") from error
    if len(lines) == 1:
        return header[1]
    fields = {}
    for line in lines[1:]:
        field = re.fullmatch(r"(release|host|commit-hash|commit-date): (\S+)", line)
        require(field is not None, "unknown or malformed nextest version field")
        require(field[1] not in fields, "duplicate nextest version field")
        fields[field[1]] = field[2]
    required = {"release", "host"}
    if short_hash is not None:
        required |= {"commit-hash", "commit-date"}
    require(set(fields) == required, "missing or unexpected nextest version fields")
    require(fields["release"] == header[1], "conflicting nextest release")
    require(re.fullmatch(r"[A-Za-z0-9_]+(?:-[A-Za-z0-9_]+)+", fields["host"]),
            "invalid nextest host")
    if short_hash is not None:
        require(SHA.fullmatch(fields["commit-hash"])
                and fields["commit-hash"].startswith(short_hash)
                and fields["commit-date"] == commit_date, "conflicting nextest commit")
    return header[1]


def prepare(directory):
    directory.mkdir(parents=True, exist_ok=False)
    commands = []
    context = event_context()
    for revision in (OLD, NEW):
        present = subprocess.run(["git", "cat-file", "-e", revision + "^{commit}"],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if present.returncode:
            run(["git", "fetch", "--no-tags", "--no-write-fetch-head",
                 "--negotiation-tip=HEAD", "origin", revision], directory,
                "fetch-" + revision, commands)
        require(capture(["git", "rev-parse", revision + "^{commit}"]) == revision,
                "historical revision mismatch")
    diff = run(["git", "diff", "--no-ext-diff", "--no-textconv", "--name-status", "-z",
                OLD, NEW, "--"], directory, "historical-diff", commands)
    require(diff == "M\0lampOS/crates/voice/src/remember.rs\0", "historical diff changed")
    raw = run(["cargo", "metadata", "--format-version", "1", "--no-deps", "--locked"],
              directory, "metadata", commands, cwd="lampOS")
    meta = decode(raw)
    plan_file = directory / "plan.env"
    env = {**os.environ, "GITHUB_OUTPUT": str(plan_file)}
    run([sys.executable, "-B", "-I", SELECTOR, "--diff", OLD, NEW],
        directory, "selector", commands, env=env)
    pairs = [line.split("=", 1) for line in plan_file.read_text().splitlines()]
    require(all(len(p) == 2 for p in pairs), "invalid plan line")
    plan = unique(pairs)
    plan_check(meta, plan)
    transport(plan, directory, commands)
    version_raw = run(["cargo-nextest", "--version"], directory, "nextest-version", commands)
    version = nextest_version(version_raw)
    rust = run(["rustc", "--version", "--verbose"], directory, "rust-version", commands)
    save(directory / "prepared.json", dict(context=context, plan=plan,
         historical=[OLD, NEW], nextest=version, nextest_raw=version_raw, rust=rust))


def seal(directory, archive):
    prepared = read(directory / "prepared.json")
    require(prepared["context"] == event_context(), "source/event changed during build")
    require(capture(["cargo-nextest", "--version"]) == prepared["nextest_raw"].strip(),
            "nextest changed during build")
    require(capture(["rustc", "--version", "--verbose"]) == prepared["rust"].strip(),
            "Rust changed during build")
    require(not (directory / "provenance.json").exists(), "already sealed")
    manifest = dict(schema=1, prepared=prepared, archive_sha256=digest(archive),
                    files={p.name: digest(p) for p in directory.iterdir() if p.is_file()})
    save(directory / "provenance.json", manifest)
    with open(os.environ["GITHUB_OUTPUT"], "a") as out:
        out.write("manifest=" + digest(directory / "provenance.json") + "\n")


def verify(directory, expected, archive=None):
    require(re.fullmatch(r"[0-9a-f]{64}", expected or ""), "missing producer digest")
    require(digest(directory / "provenance.json") == expected, "producer digest mismatch")
    manifest = read(directory / "provenance.json")
    require(manifest["schema"] == 1, "unknown provenance schema")
    prepared = manifest["prepared"]
    require(prepared["context"] == event_context(), "stale/wrong source or run provenance")
    require(prepared["historical"] == [OLD, NEW], "wrong historical revisions")
    require(prepared["nextest"] == NEXTEST, "unreviewed producer version")
    nextest_version(prepared["nextest_raw"])
    for name, h in manifest["files"].items():
        require(Path(name).name == name, "unsafe evidence path")
        require(digest(directory / name) == h, "producer file mismatch: " + name)
    require(read(directory / "prepared.json") == prepared, "prepared payload mismatch")
    require((directory / "historical-diff.stdout").read_bytes()
            == b"M\0lampOS/crates/voice/src/remember.rs\0", "historical diff mismatch")
    names, picked = plan_check(read(directory / "metadata.stdout"), prepared["plan"])
    if archive is not None:
        require(digest(archive) == manifest["archive_sha256"], "archive mismatch")
    return manifest, names, picked


def inventory(data, names):
    """Use emitted matches, never test-count or a reimplementation of partitioning."""
    require(isinstance(data["rust-suites"], dict), "invalid rust-suites")
    selected = {}
    for binary, suite in data["rust-suites"].items():
        require(binary == suite["binary-id"] and binary, "binary ID mismatch")
        package = names[suite["package-id"]]
        require(package == suite["package-name"], "package identity mismatch")
        require(suite["status"] in ("listed", "skipped", "skipped-default-filter"),
                "unknown listing status")
        require(isinstance(suite["testcases"], dict), "invalid testcases")
        require(suite["status"] == "listed" or not suite["testcases"],
                "skipped binary has testcases")
        for name, case in suite["testcases"].items():
            require(isinstance(name, str) and name and type(case["ignored"]) is bool,
                    "invalid testcase")
            match = case["filter-match"]
            require(match["status"] in ("matches", "mismatch"), "unknown filter status")
            if match["status"] == "matches":
                require(set(match) == {"status"}, "invalid matching filter")
                selected[(binary, name)] = package
            else:
                require(isinstance(match.get("reason"), str) and match["reason"],
                        "missing filter mismatch reason")
    return selected


def junit(path, expected):
    root = ET.parse(path).getroot()
    require(root.tag == "testsuites", "unexpected JUnit root")
    require(root.find(".//failure") is None and root.find(".//error") is None,
            "JUnit test or setup failure")
    for suite in [root, *root.iter("testsuite")]:
        for key in ("failures", "errors", "skipped"):
            if key in suite.attrib:
                require(suite.get(key) == "0", "JUnit aggregate reports " + key)
    outcomes = {}
    for case in root.iter("testcase"):
        identity = (case.get("classname"), case.get("name"))
        require(all(identity) and identity not in outcomes, "missing/duplicate JUnit identity")
        require(case.find("skipped") is None, "unexpected skipped JUnit outcome")
        retries = [node.tag for node in case if node.tag in
                   ("flakyFailure", "flakyError", "rerunFailure", "rerunError")]
        outcomes[identity] = retries
    scripts = {i for i in outcomes if i[0].startswith("@setup-script:")}
    require(set(outcomes) - scripts == set(expected), "JUnit execution/inventory mismatch")
    return {i: retries for i, retries in outcomes.items() if i not in scripts}


def nextest_args(kind, archive, config, profile, expression, partition=None, jobs=None):
    args = ["cargo-nextest", "nextest", kind, "--archive-file", str(archive),
            "--workspace-remap", ".", "--extract-to", ".", "--extract-overwrite",
            "--profile", profile, "-E", expression,
            "--tool-config-file", "lampos:" + str(config)]
    if partition:
        args += ["--partition", "hash:" + partition]
    if kind == "list":
        args += ["--message-format", "json"]
    else:
        args += ["--no-tests=pass", "-j", jobs]
    return args


def report_config(report):
    return ('[profile.default.junit]\npath = ' + json.dumps(str(report))
            + '\nreport-skipped = "none"\n[profile.pr.junit]\npath = '
            + json.dumps(str(report)) + '\nreport-skipped = "none"\n')


def command_contract(execution, plan, lane):
    """The aggregate independently checks the argv and working directory."""
    require(set(execution) == {"archive", "output", "workspace", "python"}, "invalid execution identity")
    paths = {key: Path(value) for key, value in execution.items()}
    require(all(p.is_absolute() and ".." not in p.parts for p in paths.values()), "invalid execution path")
    output, archive, workspace = paths["output"], paths["archive"], paths["workspace"]
    require(output.name == "evidence-" + lane and workspace.name == "lampOS"
            and archive == output.parent / "lampos-tests.tar.zst"
            and re.fullmatch(r"python3(?:\.[0-9]+)?", paths["python"].name),
            "invalid execution layout")
    config = output / "report.toml"
    profile, partition, jobs = LANES[lane]
    full = EXCLUDE + " & (all())"
    expression = full if lane.startswith("full-") else EXCLUDE + " & (" + plan["filter"] + ")"
    result = [("transport", [execution["python"], "-B", "-I", SELECTOR, "--filter"], str(workspace.parent)),
              ("nextest-version", ["cargo-nextest", "--version"], str(workspace.parent))]
    if lane == "full-1":
        result.append(("full-inventory", nextest_args("list", archive, config, "default", full), str(workspace)))
    if lane == "selected":
        result.append(("realtime-inventory", nextest_args("list", archive, config, "realtime",
                                                         expression + " & default()"), str(workspace)))
    result += [("inventory", nextest_args("list", archive, config, profile, expression, partition), str(workspace)),
               ("test", nextest_args("run", archive, config, profile, expression, partition, jobs), str(workspace))]
    return result


def validate_commands(directory, value, prepared):
    contract = command_contract(value["execution"], prepared["plan"], value["lane"])
    required = {"commands.json", "report.toml", "junit.xml"}
    required |= {label + suffix for label, _, _ in contract for suffix in (".stdout", ".stderr")}
    require(set(value["files"]) == required, "missing/extra command evidence")
    commands = read(directory / "commands.json")
    require(commands == value["commands"] and len(commands) == len(contract), "command receipt mismatch")
    for command, (label, argv, cwd) in zip(commands, contract):
        require(set(command) == {"label", "argv", "cwd", "returncode", "elapsed_seconds"},
                "incomplete command receipt")
        require((command["label"], command["argv"], command["cwd"]) == (label, argv, cwd),
                "wrong command arguments or working directory")
        require(type(command["returncode"]) is int and command["returncode"] == 0, "failed command")
        elapsed = command["elapsed_seconds"]
        require(type(elapsed) in (int, float) and math.isfinite(elapsed) and elapsed >= 0,
                "invalid elapsed time")
    require((directory / "report.toml").read_text()
            == report_config(Path(value["execution"]["output"]) / "junit.xml"), "changed reporting policy")
    require((directory / "transport.stdout").read_text() == prepared["plan"]["filter"] + "\n",
            "transport evidence mismatch")
    require((directory / "nextest-version.stdout").read_text() == prepared["nextest_raw"],
            "version evidence mismatch")


def consume(directory, expected, archive, output, lane):
    output.mkdir(parents=True, exist_ok=False)
    commands = []
    result = dict(schema=1, lane=lane, producer=expected, status="failed")
    try:
        manifest, names, picked = verify(directory, expected, archive)
        prepared = manifest["prepared"]
        transport(prepared["plan"], output, commands)
        raw = run(["cargo-nextest", "--version"], output, "nextest-version", commands)
        require(raw == prepared["nextest_raw"], "consumer nextest differs from producer")
        profile, partition, jobs = LANES[lane]
        report = output / "junit.xml"
        config = output / "report.toml"
        # Tool defaults are below repository settings. Refuse competing JUnit
        # configuration instead of replacing the repository's test policy.
        require("junit" not in Path("lampOS/.config/nextest.toml").read_text(),
                "repository JUnit settings need a new review")
        config.write_text(report_config(report))
        result["execution"] = dict(archive=str(archive), output=str(output),
                                   workspace=str(Path("lampOS").resolve()), python=sys.executable)
        full = EXCLUDE + " & (all())"
        expression = full if lane.startswith("full-") else EXCLUDE + " & (" + prepared["plan"]["filter"] + ")"
        if lane == "full-1":
            run(nextest_args("list", archive, config, "default", full),
                output, "full-inventory", commands, cwd="lampOS")
        if lane == "selected":
            # Explicit default() uses the tracked realtime profile's filter.
            run(nextest_args("list", archive, config, "realtime", expression + " & default()"),
                output, "realtime-inventory", commands, cwd="lampOS")
        raw = run(nextest_args("list", archive, config, profile, expression, partition),
                  output, "inventory", commands, cwd="lampOS")
        expected_tests = inventory(decode(raw), names)
        run(nextest_args("run", archive, config, profile, expression, partition, jobs),
            output, "test", commands, cwd="lampOS")
        junit(report, expected_tests)
        require(prepared["context"] == event_context(), "checkout changed during test")
        require(digest(archive) == manifest["archive_sha256"], "archive changed during test")
        result.update(status="passed", count=len(expected_tests), profile=profile,
                      partition=partition, jobs=jobs)
    finally:
        result["commands"] = commands
        result["files"] = {p.name: digest(p) for p in output.iterdir() if p.is_file()}
        save(output / "result.json", result)


def reconcile(records, full, realtime, picked):
    require(set(records) == set(LANES), "missing/extra lanes")
    require(full, "empty full inventory")
    union, full_outcomes = {}, {}
    for lane in ("full-1", "full-2", "full-3", "full-4"):
        inv, outcomes = records[lane]
        require(not set(union) & set(inv), "overlapping full partitions")
        union.update(inv)
        full_outcomes.update(outcomes)
    require(union == full, "full partition coverage mismatch")
    inv, selected_outcomes = records["selected"]
    expected = {key: package for key, package in full.items() if package in picked}
    require(inv == expected and inv and set(inv) < set(full), "selected inventory not a genuine subset")
    require(realtime and set(realtime) <= set(inv)
            and all(inv[k] == v for k, v in realtime.items()), "realtime coverage missing")
    for inventory_map, outcomes in records.values():
        require(set(inventory_map) == set(outcomes), "incomplete outcomes")
    flaky = [{"lane": lane, "binary": key[0], "test": key[1], "retries": retry}
             for lane, (_, outcomes) in records.items() for key, retry in sorted(outcomes.items()) if retry]
    differences = [{"binary": key[0], "test": key[1],
                    "full": full_outcomes[key], "selected": selected_outcomes[key]}
                   for key in sorted(inv) if full_outcomes[key] != selected_outcomes[key]]
    return dict(status="passed", full=len(full), selected=len(inv), realtime=len(realtime),
                flaky=flaky, retry_differences=differences, savings_claim=False)


def check(directory, expected, results, release, matrix):
    require(release == "success" and matrix == "success", "release or qualification jobs did not succeed")
    manifest, names, picked = verify(directory, expected)
    paths = list(results.rglob("result.json"))
    records = {}
    dirs = {}
    for path in paths:
        value = read(path)
        lane = value["lane"]
        require(lane in LANES and lane not in records, "unknown/duplicate lane")
        require(value["schema"] == 1 and value["producer"] == expected
                and value["status"] == "passed", "failed/stale lane")
        profile, partition, jobs = LANES[lane]
        require((value["profile"], value["partition"], value["jobs"]) == (profile, partition, jobs),
                "changed execution policy")
        for name, h in value["files"].items():
            require(Path(name).name == name and digest(path.parent / name) == h,
                    "consumer evidence hash mismatch")
        validate_commands(path.parent, value, manifest["prepared"])
        inv = inventory(read(path.parent / "inventory.stdout"), names)
        require(value["count"] == len(inv), "invalid count")
        records[lane] = (inv, junit(path.parent / "junit.xml", inv))
        dirs[lane] = path.parent
    require(set(records) == set(LANES), "missing lanes")
    full = inventory(read(dirs["full-1"] / "full-inventory.stdout"), names)
    realtime = inventory(read(dirs["selected"] / "realtime-inventory.stdout"), names)
    return reconcile(records, full, realtime, picked)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "seal", "verify", "run", "check"))
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--archive", type=Path)
    parser.add_argument("--expected", default=os.environ.get("PRODUCER_MANIFEST", ""))
    parser.add_argument("--output", type=Path)
    parser.add_argument("--lane", choices=LANES)
    parser.add_argument("--release", default=os.environ.get("RELEASE_RESULT", ""))
    parser.add_argument("--matrix", default=os.environ.get("MATRIX_RESULT", ""))
    args = parser.parse_args()
    for key in ("directory", "archive", "output"):
        if getattr(args, key) is not None:
            setattr(args, key, getattr(args, key).resolve())
    if args.action == "prepare":
        prepare(args.directory)
    elif args.action == "seal":
        seal(args.directory, args.archive)
    elif args.action == "verify":
        manifest, _, _ = verify(args.directory, args.expected, args.archive)
        with open(os.environ["GITHUB_OUTPUT"], "a") as out:
            out.write("nextest=" + manifest["prepared"]["nextest"] + "\n")
    elif args.action == "run":
        require(args.lane and args.archive and args.output, "run needs lane/archive/output")
        consume(args.directory, args.expected, args.archive, args.output, args.lane)
    else:
        args.output.mkdir(parents=True, exist_ok=True)
        result = dict(status="failed", savings_claim=False)
        try:
            result = check(args.directory, args.expected, args.output, args.release, args.matrix)
        except (Invalid, OSError, KeyError, TypeError, ValueError, ET.ParseError) as error:
            result["error"] = str(error)
            raise
        finally:
            save(args.output / "aggregate.json", result)
        print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    try:
        main()
    except (Invalid, OSError, KeyError, TypeError, ValueError, subprocess.SubprocessError, ET.ParseError) as error:
        print("qualification failed: " + str(error), file=sys.stderr)
        sys.exit(error.code if isinstance(error, CommandFailed) else 1)
