"""Git-native state ledger for ChronoAgent.

Step traces are stored as structured JSON on an orphan branch named
``state-ledger`` so run history never pollutes ``main``:

    runs/<run_id>/step_<n>.json

All reads and writes use git plumbing commands (``hash-object``,
``update-index``, ``write-tree``, ``commit-tree``) against a temporary
index file. That means the working tree and the currently checked-out
branch are never touched: the engine can commit state after every step
while ``main`` stays exactly as it was.

No database, no server, no cost — git is the ledger.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Optional

LEDGER_BRANCH = "state-ledger"


class LedgerError(RuntimeError):
    """Raised when a git ledger operation fails."""


class GitLedger:
    """Read/write ChronoAgent run traces on the ``state-ledger`` branch."""

    def __init__(self, repo_path: str | Path = ".", branch: str = LEDGER_BRANCH,
                 remote: str = "origin") -> None:
        self.repo_path = Path(repo_path).resolve()
        self.branch = branch
        self.remote = remote

    # -- low-level git helpers -------------------------------------------------
    def _git(self, *args: str, input_text: Optional[str] = None,
             env_extra: Optional[dict[str, str]] = None,
             check: bool = True) -> subprocess.CompletedProcess[str]:
        env = dict(os.environ)
        if env_extra:
            env.update(env_extra)
        result = subprocess.run(
            ["git", "-C", str(self.repo_path), *args],
            input=input_text, capture_output=True, text=True, env=env,
        )
        if check and result.returncode != 0:
            raise LedgerError(
                f"git {' '.join(args)} failed: {result.stderr.strip() or result.stdout.strip()}"
            )
        return result

    def _ref_exists(self, ref: str) -> bool:
        return self._git("rev-parse", "--verify", "--quiet", ref,
                         check=False).returncode == 0

    def _branch_tip(self) -> Optional[str]:
        result = self._git("rev-parse", "--verify", "--quiet",
                           f"refs/heads/{self.branch}", check=False)
        tip = result.stdout.strip()
        return tip or None

    def _ensure_identity(self) -> None:
        """commit-tree needs an identity; set a local one if none exists."""
        name = self._git("config", "user.name", check=False).stdout.strip()
        email = self._git("config", "user.email", check=False).stdout.strip()
        if not name:
            self._git("config", "user.name", "ChronoAgent")
        if not email:
            self._git("config", "user.email", "chronoagent@users.noreply.github.com")

    # -- branch lifecycle ------------------------------------------------------
    def ensure_branch(self) -> str:
        """Make sure the orphan ledger branch exists; return its tip SHA.

        Resolution order: local branch -> remote branch (fetched) ->
        brand-new orphan branch containing only a README marker.
        """
        self._ensure_identity()
        tip = self._branch_tip()
        if tip:
            return tip
        if self._ref_exists(f"refs/remotes/{self.remote}/{self.branch}"):
            self._git("branch", self.branch, f"{self.remote}/{self.branch}")
            return self._branch_tip()  # type: ignore[return-value]
        fetched = self._git("fetch", self.remote, self.branch, check=False)
        if fetched.returncode == 0 and self._ref_exists("FETCH_HEAD"):
            self._git("branch", self.branch, "FETCH_HEAD")
            return self._branch_tip()  # type: ignore[return-value]
        # Create a fresh orphan branch with git plumbing (no checkout).
        marker = (
            "# ChronoAgent state ledger\n\n"
            "This orphan branch stores agent run traces as JSON under "
            "`runs/<run_id>/step_<n>.json`.\n"
            "It is written automatically by ChronoAgent. Do not merge it into `main`.\n"
        )
        blob = self._git("hash-object", "-w", "--stdin", input_text=marker).stdout.strip()
        with tempfile.TemporaryDirectory() as tmp:
            index = str(Path(tmp) / "index")
            env = {"GIT_INDEX_FILE": index}
            self._git("update-index", "--add", "--cacheinfo", f"100644,{blob},README.md",
                      env_extra=env)
            tree = self._git("write-tree", env_extra=env).stdout.strip()
        commit = self._git("commit-tree", tree, "-m",
                           "chore(ledger): initialise state-ledger branch").stdout.strip()
        self._git("update-ref", f"refs/heads/{self.branch}", commit)
        return commit

    # -- trace paths -----------------------------------------------------------
    @staticmethod
    def step_path(run_id: str, step_number: int) -> str:
        return f"runs/{run_id}/step_{step_number}.json"

    # -- reads -----------------------------------------------------------------
    def read_step(self, run_id: str, step_number: int) -> Optional[dict[str, Any]]:
        """Return one step trace, or None if it does not exist."""
        self.ensure_branch()
        result = self._git("show", f"{self.branch}:{self.step_path(run_id, step_number)}",
                           check=False)
        if result.returncode != 0:
            return None
        try:
            return json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise LedgerError(
                f"Corrupt trace JSON for run {run_id} step {step_number}: {exc}"
            ) from exc

    def step_succeeded(self, run_id: str, step_number: int) -> bool:
        trace = self.read_step(run_id, step_number)
        return bool(trace and trace.get("status") == "success")

    def load_run(self, run_id: str) -> list[dict[str, Any]]:
        """Return every step trace of a run, ordered by step number."""
        self.ensure_branch()
        listing = self._git("ls-tree", "-r", "--name-only", self.branch,
                            f"runs/{run_id}/", check=False)
        traces: list[dict[str, Any]] = []
        for path in listing.stdout.splitlines():
            name = Path(path).name
            if not (name.startswith("step_") and name.endswith(".json")):
                continue
            try:
                number = int(name[len("step_"):-len(".json")])
            except ValueError:
                continue
            trace = self.read_step(run_id, number)
            if trace is not None:
                traces.append(trace)
        return sorted(traces, key=lambda t: t.get("step_number", 0))

    def load_outputs(self, run_id: str) -> dict[str, str]:
        """Return {output_key: output} for every succeeded step of a run.

        This is what powers ``--resume <run_id>``: prior outputs are fed
        back into variable interpolation and succeeded steps are skipped.
        """
        outputs: dict[str, str] = {}
        for trace in self.load_run(run_id):
            if trace.get("status") == "success" and trace.get("output_key"):
                outputs[str(trace["output_key"])] = str(trace.get("output", ""))
                # Also expose {{step_<n>_output}} as an alias.
                outputs[f"step_{trace.get('step_number')}_output"] = str(trace.get("output", ""))
        return outputs

    def list_runs(self) -> list[str]:
        self.ensure_branch()
        listing = self._git("ls-tree", "--name-only", self.branch, "runs/", check=False)
        runs = []
        for path in listing.stdout.splitlines():
            name = Path(path).name
            if name:
                runs.append(name)
        return sorted(runs, reverse=True)

    # -- writes ----------------------------------------------------------------
    def write_step(self, run_id: str, step_number: int, trace: dict[str, Any]) -> str:
        """Commit one step trace to the ledger branch; return the commit SHA.

        The previous ledger tree is loaded into a temporary index, the new
        JSON blob is added, and a new commit is created on top of the old
        tip. The checked-out branch and working tree are never modified.
        """
        tip = self.ensure_branch()
        payload = json.dumps(trace, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        blob = self._git("hash-object", "-w", "--stdin", input_text=payload).stdout.strip()
        path = self.step_path(run_id, step_number)
        with tempfile.TemporaryDirectory() as tmp:
            index = str(Path(tmp) / "index")
            env = {"GIT_INDEX_FILE": index}
            self._git("read-tree", tip, env_extra=env)
            self._git("update-index", "--add", "--cacheinfo", f"100644,{blob},{path}",
                      env_extra=env)
            tree = self._git("write-tree", env_extra=env).stdout.strip()
        status = trace.get("status", "unknown")
        commit = self._git(
            "commit-tree", tree, "-p", tip, "-m",
            f"ledger({run_id}): step {step_number} {status}",
        ).stdout.strip()
        self._git("update-ref", f"refs/heads/{self.branch}", commit, tip)
        return commit

    def push(self) -> bool:
        """Push the ledger branch to the remote. Returns True on success."""
        self.ensure_branch()
        result = self._git("push", self.remote, f"{self.branch}:{self.branch}",
                           check=False)
        return result.returncode == 0
