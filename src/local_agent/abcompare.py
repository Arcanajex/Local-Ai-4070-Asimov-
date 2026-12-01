"""Run the same tasks on two profiles and compare the event logs.

Each profile gets a fresh branch from the same base commit. The queue runs
on that branch with merging turned off, so a passing task is not merged into
the branch the project was on, and the next task starts from the same commit.
The caller switches llama-server between profiles. One model is loaded at a
time.

The comparison is read back from ``events.jsonl``. Queue state is only used
to attach the agent branch name.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from local_agent.config import Profile, get_profile
from local_agent.overnight import _git, make_client
from local_agent.paths import repo_root, runtime_dir
from local_agent.queue import list_task_files, load_state, natural_key, run_queue

RestartServer = Callable[[str], None]
ClientFactory = Callable[[Profile], Any]

_FIX_ROUND = re.compile(r"^(?:review-fix|(?:.+-)?fix-\d+)$")
_VERDICT = re.compile(r"(?im)^[ \t>*-]*verdict\s*:\s*(.+?)\s*$")
_ATTEMPT_DIR = re.compile(r"attempt-(\d+)$")
_PROFILE_NAME = re.compile(r"^[A-Za-z0-9_-]+$")


def metrics_from_log(task_log: Path) -> dict[str, Any]:
    """Summarize one task's event logs, including ``attempt-N`` subdirectories."""

    files = _event_files(Path(task_log))
    fix_rounds = 0
    step_fail = 0
    replans = 0
    api_hits = 0
    attempts = 0
    verdicts: dict[int, str] = {}
    status = "missing"
    saw_event = False
    saw_watchdog = False
    saw_error = False
    phase = ""
    timestamps: list[datetime] = []

    for path in files:
        attempt_no = _attempt_number(path)
        for event in _read_events(path):
            saw_event = True
            stamp = _parse_ts(event.get("ts"))
            if stamp is not None:
                timestamps.append(stamp)
            kind = str(event.get("kind") or "")
            if kind == "phase_start":
                phase = str(event.get("phase") or "")
                if _FIX_ROUND.fullmatch(phase):
                    fix_rounds += 1
            elif kind == "step_fail":
                step_fail += 1
            elif kind == "replan":
                replans += 1
            elif kind == "api_autolookup":
                api_hits += _as_int(event.get("hits"))
            elif kind == "assistant" and _is_review_phase(phase):
                found = _verdict_text(str(event.get("content") or ""))
                if found:
                    verdicts[attempt_no] = found
            elif kind == "run_end":
                attempts += 1
                status = str(event.get("status") or "incomplete")
            elif kind == "watchdog_timeout":
                saw_watchdog = True
            elif kind == "run_error":
                saw_error = True
    verdict = verdicts[max(verdicts)] if verdicts else ""

    if attempts == 0 and saw_event:
        attempts = 1
        if saw_watchdog:
            status = "watchdog_timeout"
        elif saw_error:
            status = "error"
        elif status == "missing":
            status = "incomplete"
    wall = 0.0
    if len(timestamps) >= 2:
        wall = round((max(timestamps) - min(timestamps)).total_seconds(), 3)
    return {
        "passed": status == "passed",
        "status": status,
        "attempts": attempts,
        "fix_rounds": fix_rounds,
        "step_fail": step_fail,
        "replan": replans,
        "api_autolookup_hits": api_hits,
        "review_verdict": verdict,
        "wall_seconds": wall,
    }


def empty_metrics(status: str = "not_run") -> dict[str, Any]:
    row = metrics_from_log(Path("/no-such-ab-log"))
    row["status"] = status
    row["passed"] = False
    return row


def collect_profile_logs(log_root: Path) -> dict[str, dict[str, Any]]:
    """One metrics row per task directory under ``log_root``."""

    root = Path(log_root)
    if not root.is_dir():
        return {}
    found: dict[str, dict[str, Any]] = {}
    for child in root.iterdir():
        if not child.is_dir() or child.name.startswith("."):
            continue
        if not any(child.rglob("events.jsonl")):
            continue
        found[child.name] = metrics_from_log(child)
    return found


def build_report(
    *,
    profiles: list[str],
    logs: dict[str, Path],
    project: Path,
    base_commit: str,
    original_branch: str,
    original_commit: str,
    sides: dict[str, dict[str, Any]] | None = None,
    task_extras: dict[str, dict[str, dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Align per-task metrics from each profile's log root."""

    per_profile = {name: collect_profile_logs(logs[name]) for name in profiles if name in logs}
    names: set[str] = set()
    for rows in per_profile.values():
        names.update(rows)
    ordered = sorted(names, key=natural_key)
    extras = task_extras or {}
    tasks: list[dict[str, Any]] = []
    for name in ordered:
        cells: dict[str, Any] = {}
        for profile_name in profiles:
            row = dict(per_profile.get(profile_name, {}).get(name) or empty_metrics())
            extra = (extras.get(profile_name) or {}).get(name) or {}
            if extra.get("branch"):
                row["branch"] = extra["branch"]
            if extra.get("commit"):
                row["commit"] = extra["commit"]
            cells[profile_name] = row
        tasks.append({"name": name, "profiles": cells})
    return {
        "project": str(project),
        "base_commit": base_commit,
        "original_branch": original_branch,
        "original_commit": original_commit,
        "profiles": list(profiles),
        "sides": sides or {},
        "tasks": tasks,
        "totals": {name: _totals(tasks, name) for name in profiles},
    }


def render_report(report: dict[str, Any]) -> str:
    profiles = list(report.get("profiles") or [])
    lines = [
        "# A/B comparison",
        "",
        f"- Project: {report.get('project', '')}",
        f"- Base commit: {report.get('base_commit', '')}",
        f"- Original branch: {report.get('original_branch', '')} ({report.get('original_commit', '')})",
        f"- Profiles: {', '.join(profiles)}",
        "- Passing tasks were not merged. Each task started from the base commit.",
        "",
    ]
    sides = report.get("sides") or {}
    if sides:
        lines.append("## Branches")
        lines.append("")
        for name in profiles:
            side = sides.get(name) or {}
            branch = side.get("branch") or ""
            status = side.get("queue_status") or ""
            lines.append(f"- {name}: branch `{branch}` (queue {status})")
        lines.append("")
    for task in report.get("tasks") or []:
        lines.append(f"## {task.get('name', '')}")
        lines.append("")
        lines.extend(_metric_table(profiles, task.get("profiles") or {}))
        lines.append("")
    lines.append("## Totals")
    lines.append("")
    lines.extend(_totals_table(profiles, report.get("totals") or {}))
    lines.append("")
    return "\n".join(lines)


def write_report(report: dict[str, Any], directory: Path) -> tuple[Path, Path]:
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    markdown_path = directory / "ab-compare.md"
    json_path = directory / "ab-compare.json"
    markdown_path.write_text(render_report(report), encoding="utf-8", newline="\n")
    json_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8", newline="\n")
    report["markdown_path"] = str(markdown_path)
    report["json_path"] = str(json_path)
    return markdown_path, json_path


def run_ab_compare(
    *,
    task_dir: Path,
    project: Path,
    base_commit: str,
    profiles: list[str],
    log_dir: Path | None = None,
    restart_server: RestartServer | None = None,
    client_factory: ClientFactory | None = None,
    run_task: Callable[..., Any] | None = None,
    max_seconds_per_task: float = 8 * 3600,
    max_iterations: int = 6,
    retries: int = 1,
    strict: bool = True,
    test_first: bool | None = None,
    continue_on_failure: bool = True,
    base_url: str | None = None,
) -> dict[str, Any]:
    """Run ``profiles`` one after another from ``base_commit``.

    The project's checked-out branch is restored afterwards. Agent branches
    created by the runner are left in the repository and are not merged.
    """

    names = _validate_profiles(profiles)
    loaded = [get_profile(name) for name in names]
    project = Path(project).resolve()
    task_dir = Path(task_dir).resolve()
    _require_clean(project)
    if not list_task_files(task_dir):
        raise RuntimeError(f"No task markdown files in {task_dir}.")
    base_sha = _git(project, "rev-parse", "--verify", f"{base_commit}^{{commit}}").strip()
    original_branch, original_sha = _capture(project)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    root = Path(log_dir) if log_dir is not None else runtime_dir() / "logs" / f"ab-{stamp}"
    root.mkdir(parents=True, exist_ok=True)
    if client_factory is None:
        def client_factory(profile: Profile, _url: str | None = base_url) -> Any:
            return make_client(profile, _url)

    sides: dict[str, dict[str, Any]] = {}
    logs: dict[str, Path] = {}
    extras: dict[str, dict[str, dict[str, Any]]] = {}
    errors: list[BaseException] = []
    try:
        for profile in loaded:
            if restart_server is not None:
                restart_server(profile.name)
            side_branch = f"ab/{profile.name}-{stamp}"
            side_log = root / profile.name
            scratch = root / "scratch" / profile.name
            logs[profile.name] = side_log
            try:
                _git(project, "checkout", "-B", side_branch, base_sha)
                _copy_tasks(task_dir, scratch)
                result = run_queue(
                    task_dir=scratch,
                    project=project,
                    profile=profile,
                    client=client_factory(profile),
                    log_dir=side_log,
                    max_seconds_per_task=max_seconds_per_task,
                    max_iterations=max_iterations,
                    init_repo=False,
                    continue_on_failure=continue_on_failure,
                    strict=strict,
                    allow_main=False,
                    archive=False,
                    merge=False,
                    retries=retries,
                    test_first=test_first,
                    run_task=run_task,
                )
                sides[profile.name] = {
                    "branch": side_branch,
                    "queue_status": result.status,
                    "log_dir": str(side_log),
                    "passed": result.passed,
                    "failed": result.failed,
                }
                extras[profile.name] = _branch_extras(scratch / "queue-state.json")
            except Exception as exc:
                sides[profile.name] = {
                    "branch": side_branch,
                    "queue_status": "error",
                    "log_dir": str(side_log),
                    "error": str(exc),
                }
                errors.append(exc)
                break
            finally:
                _restore(project, original_branch, original_sha)
    finally:
        _restore(project, original_branch, original_sha)

    report = build_report(
        profiles=names,
        logs=logs,
        project=project,
        base_commit=base_sha,
        original_branch=original_branch,
        original_commit=original_sha,
        sides=sides,
        task_extras=extras,
    )
    write_report(report, root)
    _assert_unmoved(project, original_branch, original_sha)
    if errors:
        raise RuntimeError(str(errors[0])) from errors[0]
    return report


def restart_llama_server(
    profile_name: str,
    *,
    port: int | None = None,
    install_dir: Path | None = None,
    script: Path | None = None,
) -> None:
    """Stop llama-server and start ``profile_name`` via ``scripts/ab-compare.ps1``.

    The PowerShell script calls ``start-server.ps1``. This is the Windows
    path. Tests pass their own ``restart_server`` and do not call this.
    """

    if os.name != "nt":
        raise RuntimeError(
            "Switching llama-server is done by scripts/ab-compare.ps1 on Windows. "
            "Re-run there, or pass --no-start-server if the server is already on this profile."
        )
    launcher = Path(script) if script is not None else repo_root() / "scripts" / "ab-compare.ps1"
    if not launcher.is_file():
        raise RuntimeError(f"restart script not found: {launcher}")
    if not _PROFILE_NAME.fullmatch(profile_name):
        raise RuntimeError(f"Invalid profile name: {profile_name}")
    command = [
        "powershell.exe",
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(launcher),
        "-RestartOnly",
        "-Profile",
        profile_name,
    ]
    if port:
        command.extend(["-Port", str(port)])
    if install_dir:
        command.extend(["-InstallDir", str(install_dir)])
    completed = subprocess.run(command, check=False)
    if completed.returncode != 0:
        raise RuntimeError(
            f"llama-server restart failed for {profile_name} (exit {completed.returncode})."
        )


def _validate_profiles(profiles: list[str]) -> list[str]:
    names = [name.strip() for name in profiles if name.strip()]
    if len(names) < 2:
        raise RuntimeError("A/B comparison needs two profiles, for example quality and distill.")
    if len(set(names)) != len(names):
        raise RuntimeError("A/B profiles must be different.")
    for name in names:
        if not _PROFILE_NAME.fullmatch(name):
            raise RuntimeError(f"Invalid profile name: {name}")
        get_profile(name)
    return names


def _require_clean(project: Path) -> None:
    if not (project / ".git").exists():
        raise RuntimeError(f"{project} is not a git repository.")
    status = _git(project, "status", "--porcelain")
    if status.strip():
        raise RuntimeError(
            f"{project} has uncommitted changes. Commit or stash them before an A/B comparison.\n{status}"
        )


def _capture(project: Path) -> tuple[str, str]:
    name = _git(project, "rev-parse", "--abbrev-ref", "HEAD").strip()
    sha = _git(project, "rev-parse", "HEAD").strip()
    return name, sha


def _restore(project: Path, name: str, sha: str) -> None:
    if name and name != "HEAD":
        _git(project, "checkout", "-f", name)
    else:
        _git(project, "checkout", "-f", "--detach", sha)


def _assert_unmoved(project: Path, name: str, sha: str) -> None:
    if name and name != "HEAD":
        tip = _git(project, "rev-parse", name).strip()
    else:
        tip = _git(project, "rev-parse", "HEAD").strip()
    if tip != sha:
        raise RuntimeError(
            f"A/B comparison moved the project from {sha} to {tip}. "
            "The branch that was checked out at the start must not move."
        )


def _copy_tasks(source: Path, dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    for path in list_task_files(source):
        relative = path.resolve().relative_to(source.resolve())
        target = dest / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)


def _branch_extras(state_path: Path) -> dict[str, dict[str, Any]]:
    if not state_path.is_file():
        return {}
    state = load_state(state_path)
    extras: dict[str, dict[str, Any]] = {}
    for key, record in (state.get("tasks") or {}).items():
        if not isinstance(record, dict):
            continue
        extras[str(key).replace("/", "-")] = {
            "branch": record.get("branch") or "",
            "commit": record.get("commit") or "",
        }
    return extras


def _totals(tasks: list[dict[str, Any]], profile_name: str) -> dict[str, Any]:
    passed = 0
    failed = 0
    not_run = 0
    attempts = 0
    fix_rounds = 0
    step_fail = 0
    replans = 0
    api_hits = 0
    wall = 0.0
    for task in tasks:
        row = (task.get("profiles") or {}).get(profile_name) or {}
        status = row.get("status")
        if status == "passed":
            passed += 1
        elif status == "not_run":
            not_run += 1
        else:
            failed += 1
        attempts += int(row.get("attempts") or 0)
        fix_rounds += int(row.get("fix_rounds") or 0)
        step_fail += int(row.get("step_fail") or 0)
        replans += int(row.get("replan") or 0)
        api_hits += int(row.get("api_autolookup_hits") or 0)
        wall += float(row.get("wall_seconds") or 0)
    return {
        "passed": passed,
        "failed": failed,
        "not_run": not_run,
        "attempts": attempts,
        "fix_rounds": fix_rounds,
        "step_fail": step_fail,
        "replan": replans,
        "api_autolookup_hits": api_hits,
        "wall_seconds": round(wall, 3),
    }


def _metric_table(profiles: list[str], cells: dict[str, Any]) -> list[str]:
    header = "| | " + " | ".join(profiles) + " |"
    rule = "| --- | " + " | ".join("---" for _ in profiles) + " |"
    rows = [
        ("pass", lambda row: "yes" if row.get("passed") else "no"),
        ("status", lambda row: row.get("status") or ""),
        ("attempts", lambda row: row.get("attempts", 0)),
        ("fix rounds", lambda row: row.get("fix_rounds", 0)),
        ("step_fail", lambda row: row.get("step_fail", 0)),
        ("replan", lambda row: row.get("replan", 0)),
        ("api_autolookup hits", lambda row: row.get("api_autolookup_hits", 0)),
        ("review verdict", lambda row: row.get("review_verdict") or "(none)"),
        ("wall time", lambda row: _format_seconds(row.get("wall_seconds") or 0)),
        ("branch", lambda row: row.get("branch") or ""),
    ]
    lines = [header, rule]
    for label, getter in rows:
        if label == "branch" and not any(getter(cells.get(name) or {}) for name in profiles):
            continue
        values = [str(getter(cells.get(name) or {})) for name in profiles]
        lines.append("| " + label + " | " + " | ".join(values) + " |")
    return lines


def _totals_table(profiles: list[str], totals: dict[str, Any]) -> list[str]:
    header = "| | " + " | ".join(profiles) + " |"
    rule = "| --- | " + " | ".join("---" for _ in profiles) + " |"
    labels = [
        ("passed", "passed"),
        ("failed", "failed"),
        ("not run", "not_run"),
        ("attempts", "attempts"),
        ("fix rounds", "fix_rounds"),
        ("step_fail", "step_fail"),
        ("replan", "replan"),
        ("api_autolookup hits", "api_autolookup_hits"),
        ("wall time", "wall_seconds"),
    ]
    lines = [header, rule]
    for label, key in labels:
        values = []
        for name in profiles:
            row = totals.get(name) or {}
            if key == "wall_seconds":
                values.append(_format_seconds(row.get(key) or 0))
            else:
                values.append(str(row.get(key, 0)))
        lines.append("| " + label + " | " + " | ".join(values) + " |")
    return lines


def _format_seconds(value: float) -> str:
    value = float(value)
    if value >= 3600:
        return f"{value / 3600:.2f}h"
    if value >= 90:
        return f"{value / 60:.1f}m"
    return f"{value:.1f}s"


def _event_files(task_log: Path) -> list[Path]:
    if not task_log.exists():
        return []
    files = [path for path in task_log.rglob("events.jsonl") if path.is_file()]
    return sorted(files, key=lambda path: (_attempt_number(path), path.as_posix()))


def _attempt_number(path: Path) -> int:
    for parent in path.parents:
        match = _ATTEMPT_DIR.fullmatch(parent.name)
        if match:
            return int(match.group(1))
    return 1


def _read_events(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    text = path.read_text(encoding="utf-8")
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict):
            rows.append(event)
    return rows


def _parse_ts(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    text = value.replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _as_int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _is_review_phase(phase: str) -> bool:
    if phase == "review":
        return True
    if phase.startswith("review-again"):
        return True
    if phase.startswith("review-reprompt"):
        return True
    return False


def _verdict_text(content: str) -> str:
    match = None
    for match in _VERDICT.finditer(content or ""):
        pass
    if match is None:
        return ""
    text = re.sub(r"\s+", " ", match.group(1)).strip().lower()
    return text[:40]
