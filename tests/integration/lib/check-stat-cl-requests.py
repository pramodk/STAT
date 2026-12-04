# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: BSD-3-Clause

"""Check stat-cl option delivery without starting STATbin or a workload."""

import argparse
from configparser import ConfigParser
import contextlib
import io
import json
import os
from pathlib import Path
import shlex
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from remote.stat_cl_entry import run
from remote.stat_client_connection import StatRemoteClient


FEATURES = "dyninst, gdb, pystack, openmp, dysect"


def receive_requests(capture):
    """Record decoded requests and acknowledge them without touching an application."""
    results = {
        "health": {"hostname": "capture", "stat_version": "test-version", "scheduler": "slurm"},
        "jobs.list": {"jobs": []},
        "sessions.attach": {"session_id": "capture"},
        "sessions.resume": {"state": "running"},
        "sessions.sample_cli": {"samples": [{"dot_filename": "/server/sample.2D.dot", "dot_text": "digraph {}"}]},
        "sessions.detach": {"state": "detached"},
        "server.shutdown": {},
    }
    with capture.open("w") as log:
        for line in sys.stdin:
            request = json.loads(line)
            method = request["method"]
            log.write(json.dumps(request) + "\n")
            print(json.dumps({"id": request["id"], "ok": True, "result": results[method]}), flush=True)
            if method == "server.shutdown":
                return


def read_cases(path):
    """Read one shell-style command and its expected settings per section."""
    def settings(block):
        return dict(tuple(part.strip() for part in line.split("=", 1))
                    for line in block.splitlines() if line.strip())

    fixture = ConfigParser(interpolation=None)
    with path.open() as stream:
        fixture.read_file(stream)

    for name in fixture.sections():
        section = fixture[name]
        local = settings(section["local"])
        remote = settings(section["remote"])
        case = {
            "name": name,
            "argv": shlex.split(section["args"]),
            "native_target": local.pop("target", None),
            "remote_error": remote.pop("early_output", remote.pop("error", None)),
            "remote_exit": remote.pop("exit", "2"),
            "remote_delay": remote.pop("delay", None),
            "remote_method": remote.pop("method", None),
            "remote_output": remote.pop("stdout", None),
            "local": local,
            "remote": remote,
        }
        yield case
        for field, label in (("legacy_args", "legacy spelling"), ("short_args", "short flags")):
            if field in section:
                yield dict(case, name=f"{name} ({label})", argv=shlex.split(section[field]))


def check_expected(actual, expected):
    """Check the fields listed for this case and report the first difference."""
    comparisons = []
    for key, value in expected.items():
        if value == "<flag>":
            value = ""
        if value == "<absent>":
            if key in actual:
                raise AssertionError(f"{key}: expected no field, received {actual[key]!r}")
            comparisons.append(f"{key} is absent as expected")
            continue
        received = actual.get(key)
        received_text = shlex.join(received) if isinstance(received, list) else str(received)
        if key not in actual or received_text != value:
            raise AssertionError(f"{key}: expected {value!r}, received {received!r}")
        comparisons.append(f"{key}={received_text!r} == {value!r}")
    if comparisons:
        print("    " + ", ".join(comparisons))


def check_query_output(output, expected):
    """Compare a read-only command's response with the expected text or JSON field."""
    if expected.startswith("{"):
        assert json.loads(output) == json.loads(expected), output
    else:
        assert expected in output, output
    print(f"    output matches {expected!r}")


def invoke_cli(argv, native_binary=None):
    """Capture command output and normalize argparse exits for both CLI modes."""
    stdout, stderr = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        try:
            result = run(argv, native_binary=native_binary)
        except SystemExit as exc:
            result = exc.code
    return result, stdout.getvalue(), stderr.getvalue()


def check_local(case, capture):
    """Check the local query or command handoff without invoking STATbin."""
    local = dict(case["local"])
    build = SimpleNamespace(STAT_VERSION="test-version", VERSION_SUFFIX="")
    with patch("subprocess.check_output", return_value=FEATURES), patch("os.execvp") as execute, \
            patch.dict(os.environ), patch.dict(sys.modules, {"stat_build_info": build}), \
            patch("stat_cl_job.attach_job", return_value=0) as attach, \
            patch("stat_cl_job.list_jobs", return_value=0) as jobs:
        result, stdout, stderr = invoke_cli(case["argv"], native_binary="STATbin")
        gdb_path = os.environ.get("STAT_GDB")

    if case["native_target"] is None:
        execute.assert_not_called()
        attach.assert_not_called()
        capture.write_text(stdout + stderr)
        if "scheduler" in local:
            jobs.assert_called_once()
            scheduler, allocation = jobs.call_args.args
            check_expected({"scheduler": scheduler, "allocation": allocation}, local)
        else:
            jobs.assert_not_called()
            check_query_output(stdout + stderr, local["stdout"])
        check_expected({"exit": result}, {"exit": local.get("exit", "0")})
        return

    if result not in (None, 0):
        raise AssertionError(stderr or stdout)
    jobs.assert_not_called()
    if "gdb_path" in case["remote"]:
        check_expected({"STAT_GDB": gdb_path}, {"STAT_GDB": case["remote"]["gdb_path"]})

    if "jobid" in local:
        execute.assert_not_called()
        attach.assert_called_once()
        jobid, scheduler, allocation, command = attach.call_args.args
        check_expected({"jobid": jobid, "scheduler": scheduler, "allocation": allocation},
                       {key: local.pop(key) for key in ("jobid", "scheduler", "allocation") if key in local})
        actual_target = [jobid]
    else:
        attach.assert_not_called()
        execute.assert_called_once()
        command = execute.call_args.args[1]
        actual_target = command[command.index("--", 3) + 1:]
    end = command.index("--", 3)
    settings = {}
    log_components = []
    for key, value in zip(command[3:end:2], command[4:end:2]):
        if key == "l":
            log_components.append(value)
        else:
            settings[key] = value
    if log_components:
        settings["l"] = log_components
    capture.write_text(json.dumps({"settings": settings, "target": actual_target}, indent=2) + "\n")
    print("    STATbin input: " + shlex.join(command[:2]))
    print(f"      Original invocation: {command[2]}")
    print("      Resolved settings: " + shlex.join(command[3:end]))
    target_label = "Job ID before launcher resolution" if "jobid" in case["local"] else "Target"
    print(f"      {target_label}: " + shlex.join(actual_target))
    check_expected(settings, local)
    check_expected({"target": actual_target}, {"target": case["native_target"]})


def check_remote(case, capture):
    """Send the real client's JSON protocol to a disposable local receiver."""
    command = [sys.executable, str(Path(__file__).resolve()), "--receiver", str(capture)]
    client = StatRemoteClient(command)
    client.request_timeout = 5
    argv = [
        "--remote-login", "capture", "--remote-prefix", "/opt/stat", "--remote-server-host", "compute",
        "--ssh-option=-p", "--ssh-option=2222", *case["argv"],
    ]
    if case["remote_method"] is None and "--response-detail" not in argv:
        argv = ["--response-detail", "full", *argv]

    with TemporaryDirectory() as temp, patch.object(StatRemoteClient, "ssh", return_value=client) as connect, \
            patch("remote.stat_client_cli.time") as timer, patch.object(client, "check_remote_prefix_architecture"):
        download_dir = None
        if case["remote_method"] is None and case["remote_error"] is None:
            download_dir = Path(temp) / "downloads"
            argv = ["--output-dir", str(download_dir), *argv]

        print("  CLI (Remote Connect): " + shlex.join(["stat-cl", *argv]))
        result, stdout, stderr = invoke_cli(argv)
        if case["remote_error"] is not None:
            connect.assert_not_called()
            check_expected({"exit": result}, {"exit": case["remote_exit"]})
            check_query_output(stdout + stderr, case["remote_error"])
            return
        if result != 0:
            raise AssertionError(stderr or stdout)

        connect.assert_called_once_with(
            "capture", "/opt/stat/bin/stat-gui-server", ssh_options=["-p", "2222"],
            remote_prefix="/opt/stat", remote_server_host="compute", flux_allocation=case["remote"].get("allocation"),
        )
        if download_dir is not None:
            response = download_dir / "response.json"
            assert response.is_file(), response
            print(f"    response.json saved under the requested output directory {download_dir}")
            if "--response-detail" in case["argv"]:
                graph = json.loads(stdout)["samples"][0]
                assert "dot_text" not in graph
                assert graph["dot_filename"] == "/server/sample.2D.dot"
                assert Path(graph["local_dot"]).parent == download_dir
                assert json.loads(response.read_text())["samples"][0]["dot_text"] == "digraph {}"
                print("    paths response includes graph paths and omits embedded DOT text")

    if case["remote_output"] is not None:
        check_query_output(stdout, case["remote_output"])

    if case["remote_delay"] is not None:
        timer.sleep.assert_called_once_with(int(case["remote_delay"]))

    requests = {request["method"]: request["params"]
                for request in map(json.loads, capture.read_text().splitlines())}
    expected = {key: value for key, value in case["remote"].items() if key != "allocation"}
    method = case["remote_method"] or "sessions.sample_cli"
    print("    Server request (" + method + "): " + json.dumps(requests[method], sort_keys=True))
    check_expected(requests[method], expected)
    if case["remote_method"] is None:
        attach_fields = {"mode", "argv", "pid", "remote_host", "processes", "jobid", "scheduler"}
        check_expected(requests["sessions.attach"],
                       {key: value for key, value in expected.items() if key in attach_fields})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("results", type=Path, help="directory for captured settings and requests")
    parser.add_argument("--requests", type=Path, default=Path(__file__).with_name("stat-cl-requests.txt"))
    args = parser.parse_args()

    args.results.mkdir(parents=True, exist_ok=True)
    passed = True
    for index, case in enumerate(read_cases(args.requests), start=1):
        print(f"TEST: {case['name']}", flush=True)
        print("  CLI: " + shlex.join(["stat-cl", *case["argv"]]), flush=True)
        for mode, check in (("local", check_local), ("remote", check_remote)):
            capture = args.results.resolve() / f"{index:02d}-{mode}.jsonl"
            if mode == "local" and not case["local"]:
                continue
            if mode == "remote" and case["local"]:
                print()
            try:
                check(case, capture)
            except (AssertionError, KeyError, OSError, RuntimeError, SystemExit) as exc:
                print(f"  Result: FAIL: {case['name']} ({mode}): {exc}", file=sys.stderr)
                passed = False
            else:
                print(f"  Result: PASS: {case['name']} ({mode})")
        print("\n")
    return 0 if passed else 1


if __name__ == "__main__":
    if sys.argv[1:2] == ["--receiver"]:
        receive_requests(Path(sys.argv[2]))
    else:
        raise SystemExit(main())
