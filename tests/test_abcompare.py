"""A/B profile runs stay off the project's branches, and the report reads event logs."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from local_agent.abcompare import build_report, metrics_from_log, render_report, run_ab_compare, write_report
from local_agent.overnight import OvernightResult


def test_metrics_from_mock_event_logs_count_attempts_fixes_and_verdict(tmp_path):
    task = tmp_path / "01-runner.md"
    _write_jsonl(
        task / "attempt-1" / "events.jsonl",
        [
            {"ts": "2026-12-01T00:00:00+00:00", "kind": "phase_start", "phase": "fix-1"},
            {"ts": "2026-12-01T00:00:01+00:00", "kind": "phase_end", "phase": "fix-1", "status": "completed"},
            {"ts": "2026-12-01T00:00:02+00:00", "kind": "phase_start", "phase": "step-2-fix-1"},
            {"ts": "2026-12-01T00:00:03+00:00", "kind": "step_fail", "index": 2},
            {"ts": "2026-12-01T00:00:04+00:00", "kind": "step_fail", "index": 2},
            {"ts": "2026-12-01T00:00:05+00:00", "kind": "replan", "index": 2},
            {"ts": "2026-12-01T00:00:06+00:00", "kind": "api_autolookup", "hits": 2, "query": "Foo"},
            {"ts": "2026-12-01T00:00:07+00:00", "kind": "api_autolookup", "hits": 1, "query": "Bar"},
            {"ts": "2026-12-01T00:00:08+00:00", "kind": "phase_start", "phase": "review"},
            {"ts": "2026-12-01T00:00:09+00:00", "kind": "assistant", "content": "Verdict: fix\n"},
            {"ts": "2026-12-01T00:00:10+00:00", "kind": "phase_start", "phase": "review-fix"},
            {"ts": "2026-12-01T00:00:20+00:00", "kind": "run_end", "status": "tests_failed"},
        ],
    )
    _write_jsonl(
        task / "attempt-2" / "events.jsonl",
        [
            {"ts": "2026-12-01T00:01:00+00:00", "kind": "phase_start", "phase": "review-again"},
            {
                "ts": "2026-12-01T00:01:10+00:00",
                "kind": "assistant",
                "content": "Acceptance criteria\n\nVerdict: accept\n",
            },
            {"ts": "2026-12-01T00:01:20+00:00", "kind": "run_end", "status": "passed"},
        ],
    )
    # A phase_end and a reprompt must not inflate the fix-round count.
    row = metrics_from_log(task)
    assert row["passed"] is True
    assert row["status"] == "passed"
    assert row["attempts"] == 2
    assert row["fix_rounds"] == 3
    assert row["step_fail"] == 2
    assert row["replan"] == 1
    assert row["api_autolookup_hits"] == 3
    assert row["review_verdict"] == "accept"
    assert row["wall_seconds"] == 80.0


def test_report_aggregates_two_profiles_from_mock_logs(tmp_path):
    quality = tmp_path / "quality" / "01-runner.md"
    distill = tmp_path / "distill" / "01-runner.md"
    other = tmp_path / "distill" / "02-status.md"
    _write_jsonl(
        quality / "events.jsonl",
        [
            {"ts": "2026-12-01T00:00:00+00:00", "kind": "phase_start", "phase": "review"},
            {"ts": "2026-12-01T00:00:05+00:00", "kind": "assistant", "content": "Verdict: accept\n"},
            {"ts": "2026-12-01T00:00:10+00:00", "kind": "run_end", "status": "passed"},
        ],
    )
    _write_jsonl(
        distill / "events.jsonl",
        [
            {"ts": "2026-12-01T00:00:00+00:00", "kind": "phase_start", "phase": "fix-1"},
            {"ts": "2026-12-01T00:00:04+00:00", "kind": "step_fail"},
            {"ts": "2026-12-01T00:00:05+00:00", "kind": "replan"},
            {"ts": "2026-12-01T00:00:06+00:00", "kind": "api_autolookup", "hits": 4},
            {"ts": "2026-12-01T00:00:08+00:00", "kind": "phase_start", "phase": "review"},
            {"ts": "2026-12-01T00:00:09+00:00", "kind": "assistant", "content": "Verdict: fix\n"},
            {"ts": "2026-12-01T00:00:30+00:00", "kind": "run_end", "status": "tests_failed"},
        ],
    )
    _write_jsonl(
        other / "events.jsonl",
        [
            {"ts": "2026-12-01T01:00:00+00:00", "kind": "run_end", "status": "passed"},
            {"ts": "2026-12-01T01:00:12+00:00", "kind": "phase_start", "phase": "review"},
            {"ts": "2026-12-01T01:00:12+00:00", "kind": "assistant", "content": "verdict: accept\n"},
        ],
    )
    report = build_report(
        profiles=["quality", "distill"],
        logs={"quality": tmp_path / "quality", "distill": tmp_path / "distill"},
        project=Path("/work/app"),
        base_commit="abc123",
        original_branch="main",
        original_commit="abc123",
    )
    assert [task["name"] for task in report["tasks"]] == ["01-runner.md", "02-status.md"]
    first = report["tasks"][0]["profiles"]
    assert first["quality"]["passed"] is True
    assert first["quality"]["review_verdict"] == "accept"
    assert first["quality"]["wall_seconds"] == 10.0
    assert first["distill"]["passed"] is False
    assert first["distill"]["fix_rounds"] == 1
    assert first["distill"]["step_fail"] == 1
    assert first["distill"]["replan"] == 1
    assert first["distill"]["api_autolookup_hits"] == 4
    assert first["distill"]["review_verdict"] == "fix"
    assert report["tasks"][1]["profiles"]["quality"]["status"] == "not_run"
    assert report["totals"]["quality"]["passed"] == 1
    assert report["totals"]["quality"]["not_run"] == 1
    assert report["totals"]["quality"]["failed"] == 0
    assert report["totals"]["distill"]["passed"] == 1
    assert report["totals"]["distill"]["failed"] == 1
    assert report["totals"]["distill"]["api_autolookup_hits"] == 4
    assert report["totals"]["distill"]["wall_seconds"] == 42.0
    text = render_report(report)
    assert "api_autolookup hits" in text
    assert "review verdict" in text
    assert "step_fail" in text
    assert "not merged" in text
    markdown, payload = write_report(report, tmp_path / "out")
    saved = json.loads(payload.read_text(encoding="utf-8"))
    assert saved["tasks"][0]["profiles"]["distill"]["attempts"] == 1
    assert "01-runner.md" in markdown.read_text(encoding="utf-8")


def test_ab_compare_starts_each_profile_from_the_base_and_does_not_merge(tmp_path):
    project = _project(tmp_path / "repo")
    original = _rev(project)
    task_dir = tmp_path / "tasks"
    task_dir.mkdir()
    _write_task(task_dir / "01-runner.md")
    _write_task(task_dir / "02-status.md")
    order: list[tuple[str, str, str]] = []
    starts: list[str] = []

    def restart(name: str) -> None:
        order.append(("restart", name, ""))

    def run_task(*, task, project, profile, log_dir, **_extra):
        starts.append(_rev(project))
        order.append(("task", profile.name, task.path.name))
        branch = f"agent/{profile.name}-{task.path.stem}"
        subprocess.run(["git", "checkout", "-b", branch], cwd=project, check=True)
        (project / f"{profile.name}-{task.path.stem}.marker").write_text("x\n", encoding="utf-8")
        subprocess.run(["git", "add", "-A"], cwd=project, check=True)
        subprocess.run(
            ["git", "-c", "user.name=Queue Test", "-c", "user.email=queue@example.com", "commit", "-m", branch],
            cwd=project,
            check=True,
        )
        log_dir = Path(log_dir)
        log_dir.mkdir(parents=True, exist_ok=True)
        _write_jsonl(
            log_dir / "events.jsonl",
            [
                {"ts": "2026-12-01T00:00:00+00:00", "kind": "run_end", "status": "passed"},
                {"ts": "2026-12-01T00:00:02+00:00", "kind": "phase_start", "phase": "review"},
                {"ts": "2026-12-01T00:00:02+00:00", "kind": "assistant", "content": "Verdict: accept\n"},
            ],
        )
        sha = _rev(project, short=True)
        return OvernightResult(
            status="passed",
            branch=branch,
            report_path=None,
            commit=sha,
            iterations=1,
            tests_passed=True,
            log_dir=log_dir,
            review_passed=True,
        )

    report = run_ab_compare(
        task_dir=task_dir,
        project=project,
        base_commit=original,
        profiles=["quality", "distill"],
        log_dir=tmp_path / "logs",
        restart_server=restart,
        client_factory=lambda _profile: None,
        run_task=run_task,
        strict=True,
    )
    assert _rev(project) == original
    assert _branch(project) == "main"
    assert starts and len(set(starts)) == 1
    assert starts[0] == original
    assert order[0] == ("restart", "quality", "")
    assert ("restart", "distill", "") in order
    assert order.index(("restart", "distill", "")) > order.index(("task", "quality", "01-runner.md"))
    assert (task_dir / "01-runner.md").is_file()
    assert (task_dir / "02-status.md").is_file()
    assert not (task_dir / "queue-state.json").exists()
    assert "not merged" in Path(report["markdown_path"]).read_text(encoding="utf-8")
    quality_branch = report["sides"]["quality"]["branch"]
    distill_branch = report["sides"]["distill"]["branch"]
    assert quality_branch.startswith("ab/quality-")
    assert distill_branch.startswith("ab/distill-")
    assert _rev(project, quality_branch) == original
    assert _rev(project, distill_branch) == original
    agent = report["tasks"][0]["profiles"]["quality"]["branch"]
    assert agent.startswith("agent/quality-")
    assert _is_ancestor(project, agent, "main") is False
    saved = json.loads(Path(report["json_path"]).read_text(encoding="utf-8"))
    assert saved["original_commit"] == original
    assert saved["totals"]["quality"]["passed"] == 2
    assert saved["totals"]["distill"]["passed"] == 2


def _write_jsonl(path: Path, events: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps(event) for event in events]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _write_task(path: Path) -> None:
    path.write_text(
        f"# {path.name}\n\n"
        "## Goal\n\nDo the work.\n\n"
        "## Acceptance criteria\n\n- [ ] marker file exists\n\n"
        "## Out of scope\n\n- Do not edit unrelated files.\n",
        encoding="utf-8",
    )


def _project(path: Path) -> Path:
    path.mkdir(parents=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=path, check=True, stdout=subprocess.DEVNULL)
    subprocess.run(
        ["git", "-c", "user.name=Queue Test", "-c", "user.email=queue@example.com", "commit", "--allow-empty", "-m", "init"],
        cwd=path,
        check=True,
        stdout=subprocess.DEVNULL,
    )
    return path


def _rev(project: Path, ref: str = "HEAD", short: bool = False) -> str:
    command = ["git", "rev-parse"]
    if short:
        command.append("--short")
    command.append(ref)
    return subprocess.check_output(command, cwd=project, text=True).strip()


def _branch(project: Path) -> str:
    return subprocess.check_output(["git", "branch", "--show-current"], cwd=project, text=True).strip()


def _is_ancestor(project: Path, ancestor: str, descendant: str) -> bool:
    result = subprocess.run(
        ["git", "merge-base", "--is-ancestor", ancestor, descendant],
        cwd=project,
        check=False,
    )
    return result.returncode == 0
