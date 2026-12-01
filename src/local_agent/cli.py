"""Command line entry points used by the PowerShell scripts."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from local_agent import __version__
from local_agent.client import server_is_healthy
from local_agent.config import get_profile, list_profiles
from local_agent.download import DownloadError, download_file
from local_agent.archive import archive_task, maybe_archive_task
from local_agent.control import cancel_stop, request_stop
from local_agent.overnight import load_task, make_client, run_with_retries as run_overnight
from local_agent.queue import run_queue
from local_agent.paths import runtime_dir
from local_agent.releases import resolve_windows_cuda_plan
from local_agent.server_args import args_for_profile, format_args
from local_agent.smoke import run_live_smoke, run_mock_smoke


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="local-agent", description="Local coding agent for llama-server.")
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command", required=True)

    server = sub.add_parser("server-args", help="Print llama-server arguments for a profile.")
    server.add_argument("--profile", required=True)
    server.add_argument(
        "--format",
        choices=("json", "lines", "launch"),
        default="json",
        help="json or lines print the logical argv. launch moves JSON values into LLAMA_ARG_* env vars.",
    )
    server.add_argument("--allow-missing-model", action="store_true")
    server.add_argument("--host")
    server.add_argument("--port", type=int)
    server.set_defaults(func=_server_args)

    download = sub.add_parser("download", help="Resumable download of one URL.")
    download.add_argument("--url", required=True)
    download.add_argument("--dest", required=True, type=Path)
    download.add_argument("--expected-size", type=int)
    download.set_defaults(func=_download)

    releases = sub.add_parser("releases", help="Resolve the latest Windows CUDA llama.cpp zips.")
    releases.add_argument("--cuda", default="12.4", help="12.4, 13.4, or latest")
    releases.set_defaults(func=_releases)

    profiles = sub.add_parser("profiles", help="List profile names.")
    profiles.set_defaults(func=_profiles)

    health = sub.add_parser("health", help="Check llama-server /health.")
    health.add_argument("--base-url")
    health.add_argument("--profile", default="quality")
    health.set_defaults(func=_health)

    overnight = sub.add_parser("overnight", help="Plan, implement, test, review, and commit.")
    overnight.add_argument("--task", required=True, type=Path)
    overnight.add_argument("--project", required=True, type=Path)
    overnight.add_argument("--profile", default="quality")
    overnight.add_argument("--base-url")
    overnight.add_argument("--log-dir", type=Path)
    overnight.add_argument("--max-hours", type=float, default=8.0)
    overnight.add_argument("--max-iterations", type=int, default=6)
    overnight.add_argument(
        "--retries",
        type=int,
        default=0,
        help="Extra attempts from the original branch after iteration_budget, loop_detected, or review_failed. Default 0.",
    )
    overnight.add_argument(
        "--test-first",
        action="store_true",
        help="Write tests from the acceptance criteria before implementing, then lock those files.",
    )
    overnight.add_argument(
        "--no-test-first",
        action="store_true",
        help="Do not run a test-first phase, even when the task sets test_first.",
    )
    overnight.add_argument("--test-command")
    overnight.add_argument("--lint-command")
    overnight.add_argument(
        "--init-repo",
        action="store_true",
        help="If the project is not a git repository, git init and create an empty initial commit.",
    )
    overnight.add_argument(
        "--no-strict",
        action="store_true",
        help="Run a task that does not match docs/TASK_TEMPLATE.md.",
    )
    overnight.add_argument("--context-char-limit", type=int, default=14_000)
    overnight.add_argument(
        "--archive-dir",
        type=Path,
        help="Move the task file here when the run passes. Default: tasks/archive in this repo.",
    )
    overnight.add_argument(
        "--tasks-root",
        type=Path,
        help="Folder the archive path is relative to. Default: the tasks directory that contains the file.",
    )
    overnight.add_argument(
        "--no-archive",
        action="store_true",
        help="Leave the task file where it is after a passing run.",
    )
    overnight.set_defaults(func=_overnight)

    queue = sub.add_parser("queue", help="Run a folder of task files, one at a time.")
    queue.add_argument("--task-dir", required=True, type=Path)
    queue.add_argument("--project", required=True, type=Path)
    queue.add_argument("--profile", default="quality")
    queue.add_argument("--base-url")
    queue.add_argument("--log-dir", type=Path)
    queue.add_argument("--max-hours-per-task", type=float, default=8.0)
    queue.add_argument("--max-iterations", type=int, default=6)
    queue.add_argument(
        "--retries",
        type=int,
        default=1,
        help="Extra attempts per task after iteration_budget, loop_detected, or review_failed. Default 1. Use 0 to disable.",
    )
    queue.add_argument(
        "--test-first",
        action="store_true",
        help="Force a test-first phase on every task.",
    )
    queue.add_argument(
        "--no-test-first",
        action="store_true",
        help="Do not run a test-first phase, even when a task sets test_first.",
    )
    queue.add_argument(
        "--init-repo",
        action="store_true",
        help="If the project is not a git repository, git init and create an empty initial commit.",
    )
    queue.add_argument(
        "--continue-on-failure",
        action="store_true",
        help="Run later task files even when one fails. The failed branch is not merged.",
    )
    queue.add_argument(
        "--no-strict",
        action="store_true",
        help="Run task files that do not match docs/TASK_TEMPLATE.md.",
    )
    queue.add_argument(
        "--allow-main",
        action="store_true",
        help="Allow the queue to merge into main or master. Prefer an integration branch.",
    )
    queue.add_argument(
        "--archive-dir",
        type=Path,
        help="Move passing task files here. Default: tasks/archive in this repo.",
    )
    queue.add_argument(
        "--tasks-root",
        type=Path,
        help="Folder archive paths are relative to. Default: the tasks directory that contains the queue.",
    )
    queue.add_argument(
        "--no-archive",
        action="store_true",
        help="Do not archive. Passing files move to done/ and failing files to failed/.",
    )
    queue.add_argument(
        "--stop-file",
        type=Path,
        help="Checked between tasks. Default: runtime/STOP_QUEUE.",
    )
    queue.add_argument(
        "--watchdog-minutes",
        type=float,
        default=None,
        help=(
            "Kill a task that emits no events for this many minutes and continue "
            "with the next file. Default: the task, then AGENTS.md, then the profile, "
            "then 30. 0 disables the watchdog. Independent of --max-hours-per-task."
        ),
    )
    queue.set_defaults(func=_queue)

    archive = sub.add_parser("archive", help="Move one task file into the archive.")
    archive.add_argument("task_file", type=Path)
    archive.add_argument(
        "--archive-dir",
        type=Path,
        help="Archive root. Default: tasks/archive in this repo.",
    )
    archive.add_argument(
        "--tasks-root",
        type=Path,
        help="Folder the archive path is relative to.",
    )
    archive.set_defaults(func=_archive)

    stop = sub.add_parser("stop", help="Ask a running queue to stop after the current task.")
    stop.add_argument(
        "--cancel",
        action="store_true",
        help="Withdraw a stop request so the queue keeps going.",
    )
    stop.add_argument(
        "--stop-file",
        type=Path,
        help="Stop-request file. Default: runtime/STOP_QUEUE.",
    )
    stop.set_defaults(func=_stop)

    validate = sub.add_parser("validate", help="Check a task file or a task folder against the template.")
    validate.add_argument("target", type=Path)
    validate.add_argument("--project", type=Path, help="Repo the tasks apply to. Defaults to the task's folder.")
    validate.add_argument("--no-strict", action="store_true")
    validate.set_defaults(func=_validate)

    tune = sub.add_parser("tune", help="Sweep offload values and write runtime/overrides.json.")
    tune.add_argument("--profile", required=True)
    tune.add_argument("--headroom-mib", type=int, default=1024)
    tune.add_argument("--load-timeout", type=int, default=300)
    tune.add_argument(
        "--check",
        action="store_true",
        help="Load the current offload once and report whether VRAM stays under the cap. Does not write overrides.",
    )
    tune.set_defaults(func=_tune)

    evaluate = sub.add_parser("eval", help="Run the eval fixtures against llama-server, or --mock for plumbing.")
    evaluate.add_argument("--profile", default="quality")
    evaluate.add_argument("--only", default="", help="Fixture name, or a comma-separated list.")
    evaluate.add_argument("--mock", action="store_true", help="Do not call a server. Check that each checker fails on the starter and passes on the solution.")
    evaluate.add_argument("--base-url")
    evaluate.add_argument("--max-minutes", type=float, default=40.0)
    evaluate.add_argument("--retries", type=int, default=0)
    evaluate.add_argument("--output-dir", type=Path)
    evaluate.set_defaults(func=_eval)

    compare = sub.add_parser(
        "ab-compare",
        help="Run one task folder on two profiles from the same base commit and write a comparison.",
    )
    compare.add_argument("--task-dir", required=True, type=Path)
    compare.add_argument("--project", required=True, type=Path)
    compare.add_argument("--base", required=True, help="Commit both profiles start from. A branch name is resolved once.")
    compare.add_argument(
        "--profiles",
        required=True,
        help="Comma-separated profile names. Example: quality,distill",
    )
    compare.add_argument("--log-dir", type=Path, help="Report directory. Default: runtime/logs/ab-<time>.")
    compare.add_argument("--base-url")
    compare.add_argument("--max-hours-per-task", type=float, default=8.0)
    compare.add_argument("--max-iterations", type=int, default=6)
    compare.add_argument("--retries", type=int, default=1)
    compare.add_argument("--port", type=int, default=0, help="Listen port for the switched llama-server. 0 uses the profile port.")
    compare.add_argument("--install-dir", type=Path, help="Runtime directory forwarded to scripts/ab-compare.ps1.")
    compare.add_argument("--test-first", action="store_true")
    compare.add_argument("--no-test-first", action="store_true")
    compare.add_argument("--no-strict", action="store_true")
    compare.add_argument(
        "--stop-on-failure",
        action="store_true",
        help="Stop a profile's queue at the first failed task. The default runs every task.",
    )
    compare.add_argument(
        "--no-start-server",
        action="store_true",
        help="Do not restart llama-server between profiles. The Windows script restarts by default.",
    )
    compare.set_defaults(func=_ab_compare)

    smoke = sub.add_parser("smoke", help="Run the built-in sample task.")
    smoke.add_argument("--mock", action="store_true", help="Scripted client, no GPU and no server.")
    smoke.add_argument("--live", action="store_true", help="Real llama-server, throwaway git repo.")
    smoke.add_argument("--profile", default="day")
    smoke.add_argument("--base-url")
    smoke.add_argument("--max-minutes", type=float, default=45.0)
    smoke.set_defaults(func=_smoke)

    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (FileNotFoundError, KeyError, LookupError, DownloadError, RuntimeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


def _server_args(args: argparse.Namespace) -> int:
    argv = args_for_profile(
        args.profile,
        allow_missing_model=args.allow_missing_model,
        host=args.host,
        port=args.port,
    )
    print(format_args(argv, args.format))
    return 0


def _download(args: argparse.Namespace) -> int:
    path = download_file(args.url, args.dest, expected_size=args.expected_size)
    print(path)
    return 0


def _releases(args: argparse.Namespace) -> int:
    plan = resolve_windows_cuda_plan(args.cuda)
    print(json.dumps(plan.to_json()))
    return 0


def _profiles(_args: argparse.Namespace) -> int:
    for name in list_profiles():
        profile = get_profile(name)
        flag = "optional" if profile.optional else "default"
        print(f"{name}\t{flag}\t{profile.filename}")
    return 0


def _health(args: argparse.Namespace) -> int:
    if args.base_url:
        url = args.base_url
    else:
        profile = get_profile(args.profile)
        url = f"http://{profile.host}:{profile.port}"
    healthy = server_is_healthy(url)
    print("ok" if healthy else "down")
    return 0 if healthy else 1


def _reject_archive_flags(args: argparse.Namespace) -> str | None:
    if getattr(args, "no_archive", False) and getattr(args, "archive_dir", None) is not None:
        return "--no-archive and --archive-dir cannot be used together."
    return None


def _test_first_flag(args: argparse.Namespace) -> bool | None:
    enabled = bool(getattr(args, "test_first", False))
    disabled = bool(getattr(args, "no_test_first", False))
    if enabled and disabled:
        raise RuntimeError("--test-first and --no-test-first cannot be used together.")
    if enabled:
        return True
    if disabled:
        return False
    return None


def _overnight(args: argparse.Namespace) -> int:
    conflict = _reject_archive_flags(args)
    if conflict:
        print(f"error: {conflict}", file=sys.stderr)
        return 2
    try:
        test_first = _test_first_flag(args)
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    profile = get_profile(args.profile)
    task = load_task(args.task)
    log_dir = args.log_dir or (runtime_dir() / "logs" / "overnight")
    result = run_overnight(
        retries=args.retries,
        task=task,
        project=args.project,
        profile=profile,
        client=make_client(profile, args.base_url),
        log_dir=log_dir,
        max_iterations=args.max_iterations,
        max_seconds=args.max_hours * 3600,
        test_command=args.test_command,
        lint_command=args.lint_command,
        init_repo=args.init_repo,
        strict=not args.no_strict,
        context_char_limit=args.context_char_limit,
        test_first=test_first,
    )
    archived = _archive_overnight_task(args, result.status == "passed")
    print(
        json.dumps(
            {
                "status": result.status,
                "branch": result.branch,
                "commit": result.commit,
                "tests_passed": result.tests_passed,
                "smoke_passed": result.smoke_passed,
                "verify_passed": result.verify_passed,
                "review_passed": result.review_passed,
                "iterations": result.iterations,
                "attempts": result.attempts,
                "report": str(result.report_path) if result.report_path else None,
                "log_dir": str(result.log_dir),
                "archived": str(archived) if archived else None,
            }
        )
    )
    return 0 if result.tests_passed and result.smoke_passed and result.verify_passed else 1


def _archive_overnight_task(args: argparse.Namespace, succeeded: bool) -> Path | None:
    """Move a passing single-task file. A failure leaves it in place."""

    if args.no_archive or not succeeded:
        return None
    try:
        destination = maybe_archive_task(
            args.task,
            enabled=True,
            succeeded=True,
            archive_dir=args.archive_dir,
            tasks_root=args.tasks_root,
        )
    except (OSError, ValueError) as exc:
        print(f"warning: the run passed but the task file was not archived: {exc}", file=sys.stderr)
        return None
    if destination is not None:
        print(f"Archived {args.task} -> {destination}", file=sys.stderr)
    return destination


def _queue(args: argparse.Namespace) -> int:
    conflict = _reject_archive_flags(args)
    if conflict:
        print(f"error: {conflict}", file=sys.stderr)
        return 2
    try:
        test_first = _test_first_flag(args)
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    profile = get_profile(args.profile)
    log_dir = args.log_dir or (runtime_dir() / "logs" / "queue")
    result = run_queue(
        task_dir=args.task_dir,
        project=args.project,
        profile=profile,
        client=make_client(profile, args.base_url),
        log_dir=log_dir,
        max_seconds_per_task=args.max_hours_per_task * 3600,
        max_iterations=args.max_iterations,
        init_repo=args.init_repo,
        continue_on_failure=args.continue_on_failure,
        strict=not args.no_strict,
        allow_main=args.allow_main,
        archive=not args.no_archive,
        archive_dir=args.archive_dir,
        tasks_root=args.tasks_root,
        stop_file=args.stop_file,
        retries=args.retries,
        test_first=test_first,
        watchdog_minutes=args.watchdog_minutes,
    )
    if result.message:
        print(result.message, file=sys.stderr)
    print(
        json.dumps(
            {
                "status": result.status,
                "base_branch": result.base_branch,
                "passed": result.passed,
                "failed": result.failed,
                "skipped": result.skipped,
                "stopped_on": result.stopped_on,
                "summary": str(result.summary_path),
                "state": str(result.state_path),
                "pending": result.pending,
                "archived": result.archived,
                "stayed": result.stayed,
                "message": result.message,
            }
        )
    )
    # A requested stop is a clean exit even when later tasks never ran.
    if result.status in {"passed", "stopped_on_request"}:
        return 0
    return 1


def _archive(args: argparse.Namespace) -> int:
    destination = archive_task(
        args.task_file,
        archive_dir=args.archive_dir,
        tasks_root=args.tasks_root,
    )
    print(destination)
    return 0


def _stop(args: argparse.Namespace) -> int:
    if args.cancel:
        removed = cancel_stop(args.stop_file)
        if removed:
            print("Stop request withdrawn. The queue will keep going.")
        else:
            print("No stop request was waiting.")
        return 0
    path = request_stop(args.stop_file)
    print(
        "Stop requested. The queue will finish the task that is already running, "
        f"then exit. File: {path}"
    )
    return 0


def _validate(args: argparse.Namespace) -> int:
    from local_agent.taskcheck import (
        collect_task_paths,
        format_problems,
        validate_task_files,
        warning_task_files,
    )

    paths = collect_task_paths(args.target)
    project = args.project or (args.target if args.target.is_dir() else args.target.parent)
    if args.no_strict:
        print(f"ok ({len(paths)} file(s), strict checks skipped)")
        return 0
    problems = validate_task_files(paths, project)
    warnings = warning_task_files(paths, project)
    for warning in warnings:
        print(f"warning: {warning}", file=sys.stderr)
    if problems:
        print(format_problems(problems), file=sys.stderr)
        return 1
    suffix = f", {len(warnings)} warning(s)" if warnings else ""
    print(f"ok ({len(paths)} file(s){suffix})")
    return 0


def _tune(args: argparse.Namespace) -> int:
    from local_agent.tune import check_current_offload, sweep_profile

    if args.check:
        trial = check_current_offload(
            args.profile,
            headroom_mib=args.headroom_mib,
            load_timeout=args.load_timeout,
        )
        print(
            json.dumps(
                {
                    "profile": args.profile,
                    "offload": trial.offload,
                    "ok": trial.ok,
                    "failure": trial.failure,
                    "tokens_per_sec": trial.tokens_per_sec,
                    "vram_used_mib": trial.vram_used_mib,
                    "vram_total_mib": trial.vram_total_mib,
                    "detail": trial.detail,
                    "headroom_mib": args.headroom_mib,
                }
            )
        )
        return 0 if trial.ok else 1
    winner = sweep_profile(
        args.profile,
        headroom_mib=args.headroom_mib,
        load_timeout=args.load_timeout,
    )
    if winner is None:
        print("no offload value stayed inside the VRAM cap", file=sys.stderr)
        return 1
    profile = get_profile(args.profile)
    print(
        json.dumps(
            {
                "profile": args.profile,
                "flag": profile.offload_flag,
                "offload": winner.offload,
                "tokens_per_sec": winner.tokens_per_sec,
                "vram_used_mib": winner.vram_used_mib,
                "vram_total_mib": winner.vram_total_mib,
            }
        )
    )
    return 0


def _eval(args: argparse.Namespace) -> int:
    from local_agent.evalset import run_eval

    only = [part.strip() for part in args.only.split(",") if part.strip()]
    board = run_eval(
        profile_name=args.profile,
        only=only,
        mock=args.mock,
        base_url=args.base_url,
        max_minutes=args.max_minutes,
        retries=args.retries,
        output_dir=args.output_dir,
    )
    print(json.dumps(board.summary()))
    return 0 if board.ok else 1


def _ab_compare(args: argparse.Namespace) -> int:
    from local_agent.abcompare import restart_llama_server, run_ab_compare

    try:
        test_first = _test_first_flag(args)
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    names = [part.strip() for part in str(args.profiles).split(",") if part.strip()]
    port = args.port or None
    base_url = args.base_url
    if port and not base_url:
        base_url = f"http://127.0.0.1:{port}"
    restart = None
    if not args.no_start_server and len(names) >= 2:
        if port is None:
            ports = {get_profile(name).port for name in names}
            hosts = {get_profile(name).host for name in names}
            if len(ports) != 1 or len(hosts) != 1:
                print(
                    "error: profiles listen on different addresses. Pass --port so one llama-server is switched.",
                    file=sys.stderr,
                )
                return 2

        def restart(name: str) -> None:
            restart_llama_server(name, port=port, install_dir=args.install_dir)

    report = run_ab_compare(
        task_dir=args.task_dir,
        project=args.project,
        base_commit=args.base,
        profiles=names,
        log_dir=args.log_dir,
        restart_server=restart,
        base_url=base_url,
        max_seconds_per_task=args.max_hours_per_task * 3600,
        max_iterations=args.max_iterations,
        retries=args.retries,
        strict=not args.no_strict,
        test_first=test_first,
        continue_on_failure=not args.stop_on_failure,
    )
    print(
        json.dumps(
            {
                "report": report.get("markdown_path"),
                "json": report.get("json_path"),
                "base_commit": report.get("base_commit"),
                "totals": report.get("totals"),
            },
            indent=2,
        )
    )
    return 0


def _smoke(args: argparse.Namespace) -> int:
    if args.live:
        result = run_live_smoke(args.profile, args.base_url, args.max_minutes)
    else:
        result = run_mock_smoke()
    print(
        json.dumps(
            {
                "status": result.status,
                "tests_passed": result.tests_passed,
                "branch": result.branch,
                "commit": result.commit,
                "report": str(result.report_path) if result.report_path else None,
                "log_dir": str(result.log_dir),
            }
        )
    )
    return 0 if result.tests_passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
