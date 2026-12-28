"""ChronoAgent DAG execution runner.

Reads a declarative ``agent.yaml``, executes each step sequentially,
interpolates prior outputs into later prompts (``{{output_key}}`` or
``{{step_<n>_output}}``), and commits a JSON trace to the
``state-ledger`` orphan branch after *every* step. If a step fails —
rate limit, network blip, runner timeout — completed steps are already
saved and the run resumes exactly where it stopped:

    python -m core.engine --config agent.yaml
    python -m core.engine --config agent.yaml --run-id my-run-1
    python -m core.engine --resume my-run-1
"""

from __future__ import annotations

import argparse
import re
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

import yaml

from core import llm_router
from core.git_ledger import GitLedger

_VARIABLE = re.compile(r"\{\{\s*([A-Za-z0-9_]+)\s*\}\}")


def log(message: str) -> None:
    stamp = datetime.now(timezone.utc).strftime("%H:%M:%S")
    print(f"[{stamp} UTC] {message}", flush=True)


def load_config(config_path: str | Path) -> dict[str, Any]:
    path = Path(config_path)
    if not path.exists():
        raise FileNotFoundError(f"Agent config not found: {path}")
    config = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(config, dict) or not config.get("steps"):
        raise ValueError(f"{path} must define a non-empty 'steps' list.")
    for index, step in enumerate(config["steps"], start=1):
        for field in ("id", "prompt"):
            if not step.get(field):
                raise ValueError(f"Step {index} in {path} is missing '{field}'.")
        step.setdefault("name", step["id"])
        step.setdefault("model", llm_router.DEFAULT_MODEL)
        step.setdefault("output_key", f"step_{index}_output")
    config.setdefault("name", path.stem)
    config.setdefault("description", "")
    return config


def interpolate(template: str, variables: dict[str, str]) -> str:
    """Replace {{variable}} placeholders with prior step outputs."""
    missing: list[str] = []

    def replace(match: re.Match[str]) -> str:
        key = match.group(1)
        if key not in variables:
            missing.append(key)
            return match.group(0)
        return variables[key]

    rendered = _VARIABLE.sub(replace, template)
    if missing:
        raise ValueError(
            "Prompt references unknown variable(s): "
            + ", ".join(sorted(set(missing)))
            + ". Available: " + (", ".join(sorted(variables)) or "none yet")
        )
    return rendered


def new_run_id(agent_name: str) -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    slug = re.sub(r"[^a-z0-9]+", "-", agent_name.lower()).strip("-") or "agent"
    return f"{slug}-{stamp}-{uuid.uuid4().hex[:6]}"


def run_agent(config: dict[str, Any], ledger: GitLedger, run_id: str,
              llm: Callable[[str, Optional[str]], str] = llm_router.complete,
              push: bool = False) -> dict[str, Any]:
    """Execute all steps of ``config`` under ``run_id``.

    Steps already marked ``success`` in the ledger are skipped (their
    stored outputs feed interpolation), which is what makes resume work.
    Returns a summary dict; raises nothing for step failures — the
    summary's ``status`` is ``"failed"`` and the failed trace is saved.
    """
    steps = config["steps"]
    variables: dict[str, str] = ledger.load_outputs(run_id)
    log(f"ChronoAgent run '{run_id}' — agent '{config['name']}', {len(steps)} step(s)")
    if variables:
        log(f"Resuming: {len([k for k in variables if not k.endswith('_output') or k in variables])} "
            "prior output(s) loaded from state-ledger")

    summary: dict[str, Any] = {"run_id": run_id, "agent": config["name"],
                               "status": "success", "steps": []}
    for number, step in enumerate(steps, start=1):
        existing = ledger.read_step(run_id, number)
        if existing and existing.get("status") == "success":
            log(f"Step {number}/{len(steps)} '{step['name']}' — already succeeded, skipping (resumed)")
            if not existing.get("resumed"):
                existing["resumed"] = True
                ledger.write_step(run_id, number, existing)
            variables[str(step["output_key"])] = str(existing.get("output", ""))
            variables[f"step_{number}_output"] = str(existing.get("output", ""))
            summary["steps"].append({"step_number": number, "id": step["id"],
                                     "status": "success", "resumed": True})
            continue

        started = datetime.now(timezone.utc)
        start_clock = time.monotonic()
        trace: dict[str, Any] = {
            "run_id": run_id,
            "agent": config["name"],
            "step_number": number,
            "step_id": step["id"],
            "name": step["name"],
            "model": step["model"],
            "output_key": step["output_key"],
            "status": "running",
            "resumed": bool(existing),
            "started_at": started.isoformat(),
            "finished_at": None,
            "duration_seconds": None,
            "input": None,
            "output": None,
            "error": None,
        }
        try:
            prompt = interpolate(str(step["prompt"]), variables)
            trace["input"] = prompt
            log(f"Step {number}/{len(steps)} '{step['name']}' — calling {step['model']} …")
            output = llm(prompt, step["model"])
            trace["output"] = output
            trace["status"] = "success"
            variables[str(step["output_key"])] = output
            variables[f"step_{number}_output"] = output
            log(f"Step {number}/{len(steps)} '{step['name']}' — success "
                f"({len(output)} chars)")
        except Exception as exc:  # recorded in the ledger, then surfaced
            trace["status"] = "failed"
            trace["error"] = f"{type(exc).__name__}: {exc}"
            log(f"Step {number}/{len(steps)} '{step['name']}' — FAILED: {exc}")
            summary["status"] = "failed"
            summary["failed_step"] = number
        finally:
            trace["finished_at"] = datetime.now(timezone.utc).isoformat()
            trace["duration_seconds"] = round(time.monotonic() - start_clock, 3)
            commit = ledger.write_step(run_id, number, trace)
            log(f"  ledger: runs/{run_id}/step_{number}.json committed ({commit[:8]})")
            if push:
                pushed = ledger.push()
                log(f"  ledger: push to {ledger.remote}/{ledger.branch} "
                    f"{'ok' if pushed else 'FAILED (state is safe locally)'}")
        summary["steps"].append({"step_number": number, "id": step["id"],
                                 "status": trace["status"],
                                 "resumed": trace["resumed"]})
        if trace["status"] == "failed":
            log(f"Run '{run_id}' paused at step {number}. "
                f"Resume with: python -m core.engine --resume {run_id}")
            break

    log(f"Run '{run_id}' finished with status: {summary['status']}")
    return summary


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="chronoagent",
        description="Run a ChronoAgent agent.yaml with Git-native state.",
    )
    parser.add_argument("--config", default="agent.yaml",
                        help="Path to agent.yaml (default: agent.yaml)")
    parser.add_argument("--run-id", default=None,
                        help="Run id to use (default: generated from agent name + time)")
    parser.add_argument("--resume", default=None, metavar="RUN_ID",
                        help="Resume an existing run; succeeded steps are skipped")
    parser.add_argument("--repo", default=".",
                        help="Git repository that holds the state-ledger branch")
    parser.add_argument("--push", action="store_true",
                        help="Push the state-ledger branch after every step")
    args = parser.parse_args(argv)

    try:
        config = load_config(args.config)
    except (FileNotFoundError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    run_id = args.resume or args.run_id or new_run_id(str(config["name"]))
    ledger = GitLedger(repo_path=args.repo)
    summary = run_agent(config, ledger, run_id, push=args.push)
    return 0 if summary["status"] == "success" else 1


if __name__ == "__main__":
    raise SystemExit(main())
