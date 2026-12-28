"""ChronoAgent tests — ledger + engine with a mocked LLM (no API key).

Run: python -m pytest tests/ -q   (or: python tests/test_chronoagent.py)
"""

from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.engine import interpolate, load_config, run_agent
from core.git_ledger import GitLedger


def make_repo() -> Path:
    tmp = Path(tempfile.mkdtemp(prefix="chronoagent-test-"))
    subprocess.run(["git", "init", "-b", "main", str(tmp)], check=True,
                   capture_output=True)
    (tmp / "README.md").write_text("# test\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp), "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(tmp), "-c", "user.name=T", "-c",
                    "user.email=t@example.com", "commit", "-m", "init"],
                   check=True, capture_output=True)
    return tmp


def sample_config() -> dict:
    return {
        "name": "test-agent",
        "description": "two steps",
        "steps": [
            {"id": "one", "name": "One", "model": "gemini-2.0-flash",
             "output_key": "first", "prompt": "Say hello"},
            {"id": "two", "name": "Two", "model": "gemini-2.0-flash",
             "output_key": "second", "prompt": "Repeat this: {{first}} / {{step_1_output}}"},
        ],
    }


def test_orphan_branch_created_without_touching_main():
    repo = make_repo()
    ledger = GitLedger(repo)
    tip = ledger.ensure_branch()
    assert tip
    branches = subprocess.run(["git", "-C", str(repo), "branch", "--list"],
                              capture_output=True, text=True).stdout
    assert "state-ledger" in branches and "main" in branches
    # Orphan: ledger history shares no commit with main.
    merge_base = subprocess.run(
        ["git", "-C", str(repo), "merge-base", "main", "state-ledger"],
        capture_output=True, text=True)
    assert merge_base.returncode != 0
    # Working tree untouched.
    status = subprocess.run(["git", "-C", str(repo), "status", "--porcelain"],
                            capture_output=True, text=True).stdout
    assert status.strip() == ""


def test_write_read_and_succeeded_check():
    repo = make_repo()
    ledger = GitLedger(repo)
    ledger.write_step("run-1", 1, {"run_id": "run-1", "step_number": 1,
                                   "status": "success", "output_key": "a",
                                   "output": "hello"})
    trace = ledger.read_step("run-1", 1)
    assert trace["output"] == "hello"
    assert ledger.step_succeeded("run-1", 1) is True
    assert ledger.step_succeeded("run-1", 2) is False
    assert ledger.load_outputs("run-1") == {"a": "hello", "step_1_output": "hello"}
    assert ledger.list_runs() == ["run-1"]


def test_interpolation_and_missing_variable():
    assert interpolate("Hi {{name}}", {"name": "Moinul"}) == "Hi Moinul"
    try:
        interpolate("Hi {{nope}}", {})
        raise AssertionError("expected ValueError")
    except ValueError as exc:
        assert "nope" in str(exc)


def test_engine_run_and_resume_skips_succeeded():
    repo = make_repo()
    ledger = GitLedger(repo)
    calls: list[str] = []

    def fake_llm(prompt, model=None):
        calls.append(prompt)
        return f"answer-{len(calls)}"

    summary = run_agent(sample_config(), ledger, "run-x", llm=fake_llm)
    assert summary["status"] == "success"
    assert len(calls) == 2
    assert "answer-1" in calls[1]  # interpolation fed step 1 into step 2
    traces = ledger.load_run("run-x")
    assert [t["status"] for t in traces] == ["success", "success"]

    calls.clear()
    summary2 = run_agent(sample_config(), ledger, "run-x", llm=fake_llm)
    assert summary2["status"] == "success"
    assert calls == []  # resume: nothing re-executed
    assert all(s["resumed"] for s in summary2["steps"])
    assert all(t["resumed"] for t in ledger.load_run("run-x"))


def test_engine_failure_pauses_and_resume_completes():
    repo = make_repo()
    ledger = GitLedger(repo)
    attempts = {"n": 0}

    def flaky_llm(prompt, model=None):
        attempts["n"] += 1
        if attempts["n"] == 2:
            raise RuntimeError("HTTP 429 simulated")
        return f"ok-{attempts['n']}"

    summary = run_agent(sample_config(), ledger, "run-y", llm=flaky_llm)
    assert summary["status"] == "failed" and summary["failed_step"] == 2
    assert ledger.step_succeeded("run-y", 1) is True
    assert ledger.read_step("run-y", 2)["status"] == "failed"

    summary2 = run_agent(sample_config(), ledger, "run-y", llm=flaky_llm)
    assert summary2["status"] == "success"
    assert attempts["n"] == 3  # only the failed step re-ran


def test_shipped_yaml_configs_parse():
    root = Path(__file__).resolve().parent.parent
    for rel in ("agent.yaml", "templates/01-daily-briefing/agent.yaml",
                "templates/02-lead-researcher/agent.yaml"):
        config = load_config(root / rel)
        assert config["steps"], rel


if __name__ == "__main__":
    failures = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"PASS {name}")
            except Exception as exc:  # noqa: BLE001
                failures += 1
                print(f"FAIL {name}: {exc}")
    raise SystemExit(1 if failures else 0)
