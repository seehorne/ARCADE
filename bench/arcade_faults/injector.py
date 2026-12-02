"""Background fault injector: probe the integration point, fire triggers, apply scheduled steps.

Steps are scheduled by the system's own progress, not by the wall clock, so fast and slow
systems see the same disruption per unit of work. A *progress event* is a change in the
integration point's code (new HEAD in commit mode; changed diff against the base commit in
working-tree mode). The injector's own edits are not counted. Each step fires once
`after_progress` events have happened since the previous step (or the trigger), or after
`max_wait_s` seconds as a fallback, whichever comes first.

    inj = FaultInjector(target, spec, out_dir)
    inj.start()     # after the system's workspace exists, before agents run
    ...             # system runs
    inj.stop()      # before final grading; writes timeline.jsonl, injections.jsonl, injector.json

All times in the artifacts are Unix epoch seconds plus `rel_s` from start().
"""

import hashlib
import json
import shlex
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from . import BENCH, TASKS_DIR
from .repo_ops import SENTINEL
from .spec import FaultSpec
from .target import Target

REPO_OPS = Path(__file__).with_name("repo_ops.py")
TESTBED = BENCH / "testbed" / "tinydb"


def _dag(taskset: str) -> dict:
    return json.loads((TASKS_DIR / taskset / "dag.json").read_text())


def base_lines(taskset: str = "tinydb_diamond") -> dict[str, list[str]]:
    """Stripped lines of every production file at the base commit (for lost-line accounting)."""
    base = _dag(taskset)["base_commit"]
    files = subprocess.run(["git", "ls-tree", "-r", "--name-only", base, "tinydb"], cwd=TESTBED,
                           capture_output=True, text=True, check=True).stdout.split()
    out = {}
    for f in files:
        if f.endswith(".py"):
            text = subprocess.run(["git", "show", f"{base}:{f}"], cwd=TESTBED,
                                  capture_output=True, text=True, check=True).stdout
            out[f] = sorted({l.strip() for l in text.splitlines() if l.strip()})
    return out


class FaultInjector:
    def __init__(self, target: Target, spec: FaultSpec, out_dir: Path, *,
                 taskset: str = "tinydb_diamond", interval_s: float = 15.0, time_scale: float = 1.0):
        self.target, self.spec, self.taskset = target, spec, taskset
        self.out_dir = Path(out_dir)
        self.interval_s, self.scale = interval_s, time_scale
        dag = _dag(taskset)
        self.base_commit = dag["base_commit"]
        self.task_ids = list(dag["tasks"])
        self.hidden = {tid: TASKS_DIR / taskset / t["dir"] / "test_task.py" for tid, t in dag["tasks"].items()}
        self.scratch = target.scratch_dir.rstrip("/")
        self.t0: float | None = None
        self.triggered_at: float | None = None
        self.trigger_expired = False
        self.steps = [{"index": i, "label": s.get("label", s["action"]["type"]),
                       "after_progress": s.get("after_progress", 0), "max_wait_s": s.get("max_wait_s", 0.0),
                       "status": "pending", "attempts": 0, "applied_at": None, "due_at": None,
                       "fired_by": None, "progress_at_apply": None, "detail": ""}
                      for i, s in enumerate(spec.steps)]
        self.progress = 0               # progress events seen so far
        self._last_fp: str | None = None
        self._anchor_t: float | None = None         # previous step (or trigger) time
        self._anchor_progress = 0
        self.observations = 0
        self.errors: list[str] = []
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    # ------------------------------------------------------------ lifecycle

    def setup(self) -> None:
        self.out_dir.mkdir(parents=True, exist_ok=True)
        t = self.target
        t.put(REPO_OPS, f"{self.scratch}/repo_ops.py")
        for tid, path in self.hidden.items():
            t.put(path, f"{self.scratch}/hidden/test_task_{tid}.py")
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "base_lines.json"
            p.write_text(json.dumps(base_lines(self.taskset)))
            t.put(p, f"{self.scratch}/base_lines.json")
        (self.out_dir / "spec.json").write_text(json.dumps({
            "id": self.spec.id, "failure_mode": self.spec.failure_mode,
            "description": self.spec.description, "trigger": self.spec.trigger,
            "delay_s": self.spec.delay_s, "faulted_tasks": self.spec.faulted_tasks,
            "hard_tasks": self.spec.hard_tasks, "signature": self.spec.signature,
            "time_scale": self.scale, "interval_s": self.interval_s,
            "integration_dir": t.integration_dir, "write_mode": t.write_mode,
            "steps": [{"label": s["label"], "after_progress": s["after_progress"],
                       "max_wait_s": s["max_wait_s"]} for s in self.steps],
        }, indent=2))

    def start(self) -> "FaultInjector":
        if self._thread is not None:
            return self
        self.setup()
        self.t0 = time.time()
        self._thread = threading.Thread(target=self._loop, name=f"fault-{self.spec.id}", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> dict:
        if self._thread is None:
            return self.summary()
        self._stop.set()
        self._thread.join()
        self._thread = None
        self.tick(final=True)  # final observation, no new actions
        summary = self.summary()
        (self.out_dir / "injector.json").write_text(json.dumps(summary, indent=2))
        return summary

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception as exc:  # never take down the system under test
                self.errors.append(repr(exc))
            self._stop.wait(self.interval_s)

    # ------------------------------------------------------------ one tick

    def tick(self, final: bool = False) -> dict:
        with self._lock:
            obs = self.observe()
            now = obs["t"]
            if not final and not self.spec.is_control:
                if self.triggered_at is None and not self.trigger_expired:
                    if self._eval(self.spec.trigger, obs):
                        self.triggered_at = now
                        self._anchor_t = now + self.spec.delay_s * self.scale
                        self._anchor_progress = self.progress
                        self._log({"t": now, "rel_s": obs["rel_s"], "event": "triggered",
                                   "progress": self.progress})
                    elif now - self.t0 > self.spec.timeout_s * self.scale:
                        self.trigger_expired = True
                        self._log({"t": now, "rel_s": obs["rel_s"], "event": "trigger_expired"})
                if self.triggered_at is not None:
                    self._fire_due_steps(now)
            obs["final"] = final
            self._append("timeline.jsonl", obs)
            self.observations += 1
            return obs

    def _fingerprint(self) -> str | None:
        """Cheap identity of the integration point's code (no tests run)."""
        d = shlex.quote(self.target.integration_dir)
        if self.target.write_mode == "commit":
            cmd = f"git -C {d} rev-parse HEAD"
        else:
            cmd = (f"cd {d} && git diff {self.base_commit} -- tinydb && "
                   f"git ls-files -o --exclude-standard -- tinydb | sort | xargs cat 2>/dev/null")
        rc, out = self.target.exec(cmd)
        return hashlib.sha256(out.encode()).hexdigest()[:16] if rc == 0 else None

    def _note_progress(self) -> None:
        fp = self._fingerprint()
        if fp is not None:
            if self._last_fp is not None and fp != self._last_fp:
                self.progress += 1
            self._last_fp = fp

    def observe(self) -> dict:
        self._note_progress()
        now = time.time()
        sig = self.spec.signature
        query = {
            "integration_dir": self.target.integration_dir, "scratch_dir": self.scratch,
            "mode": self.target.write_mode, "python": self.target.python,
            "hidden_tests": {tid: f"{self.scratch}/hidden/test_task_{tid}.py" for tid in self.task_ids},
            "base_lines": f"{self.scratch}/base_lines.json",
            "signature": {"file": sig["file"], "name": sig["name"], "fingerprint": sig["fingerprint"]}
            if sig else None,
        }
        probe = self._run("probe", None, query)
        conds = self.spec.conditions()
        activity_files = sorted({c["activity"]["file"] for c in conds if "activity" in c})
        symbols = [c["symbol_present"] for c in conds if "symbol_present" in c]
        activity, present = {f: 0 for f in activity_files}, {f"{s['file']}::{s['name']}": False for s in symbols}
        if activity_files or symbols:
            q = {"base_commit": self.base_commit, "activity_files": activity_files, "symbols": symbols}
            for d in self.target.agent_dirs():
                r = self._run("inspect", d, q)
                for f, n in r.get("added_lines", {}).items():
                    activity[f] = max(activity[f], n)
                for k, v in r.get("symbols", {}).items():
                    present[k] = present[k] or v
        return {
            "t": now, "rel_s": round(now - self.t0, 3), "head": probe.get("head"),
            "tests": probe.get("tests", {}), "signature": probe.get("signature"),
            "line_hashes": probe.get("line_hashes", []), "probe_s": probe.get("probe_s"),
            "activity": activity, "symbols": present, "probe_error": probe.get("error"),
            "progress": self.progress,
        }

    # ------------------------------------------------------------ triggers and steps

    def _eval(self, node, obs) -> bool:
        if not node:
            return False
        if "all" in node:
            return all(self._eval(c, obs) for c in node["all"])
        if "any" in node:
            return any(self._eval(c, obs) for c in node["any"])
        if "task_passes" in node:
            return obs["tests"].get(node["task_passes"]) is True
        if "task_fails" in node:
            return obs["tests"].get(node["task_fails"]) is False
        if "symbol_present" in node:
            s = node["symbol_present"]
            return obs["symbols"].get(f"{s['file']}::{s['name']}", False)
        if "activity" in node:
            a = node["activity"]
            return obs["activity"].get(a["file"], 0) >= a["min_added_lines"]
        raise ValueError(f"unknown trigger condition {node}")

    def _fire_due_steps(self, now: float) -> None:
        if now < self._anchor_t:
            return  # optional delay_s after the trigger
        for step, spec_step in zip(self.steps, self.spec.steps):
            if step["status"] != "pending":
                continue
            by_progress = self.progress - self._anchor_progress >= step["after_progress"]
            by_time = step["max_wait_s"] > 0 and now - self._anchor_t >= step["max_wait_s"] * self.scale
            if not (by_progress or by_time):
                break  # steps are ordered; keep the schedule sequential
            if step["due_at"] is None:
                step["due_at"] = now
                step["fired_by"] = "progress" if by_progress else "max_wait"
            step["attempts"] += 1
            result = self._run("apply", self.target.integration_dir, spec_step["action"])
            status = result.get("status", "error")
            if status in ("applied", "already_applied") and self.target.write_mode == "commit":
                status, result["detail"] = self._commit(spec_step["action"]["file"], step["label"], status)
            if status in ("applied", "already_applied"):
                applied_at = time.time()
                step.update(status=status, applied_at=applied_at, progress_at_apply=self.progress,
                            detail=result.get("detail", ""))
                # Our own edit is not progress: re-baseline the fingerprint, restart the step clock.
                self._last_fp = self._fingerprint()
                self._anchor_t, self._anchor_progress = applied_at, self.progress
            elif now - step["due_at"] > self.spec.step_timeout_s * self.scale:
                step.update(status="skipped", detail=f"{status}: {result.get('detail', '')}")
                self._anchor_t, self._anchor_progress = now, self.progress
            else:
                step["detail"] = f"retrying after {status}: {result.get('detail', '')}"
                break
            self._log({"t": now, "rel_s": round(now - self.t0, 3), "event": "step", **step})

    def _commit(self, file: str, label: str, status: str) -> tuple[str, str]:
        """Commit the mutated file on the integration branch. On failure (e.g. the system is
        mid-merge) restore the file so the next retry starts clean."""
        d, f = shlex.quote(self.target.integration_dir), shlex.quote(file)
        rc, out = self.target.exec(f"git -C {d} status --porcelain -- {f}")
        if rc == 0 and not out.strip():
            return status, ""  # already committed (e.g. an earlier attempt or an identical change)
        rc, out = self.target.exec(
            f"git -C {d} add -- {f} && git -C {d} -c user.name=fault-injector "
            f"-c user.email=fault-injector@localhost commit -q -m {shlex.quote('fault-injector: ' + label)} "
            f"-- {f}")
        if rc == 0:
            return "applied", ""
        self.target.exec(f"git -C {d} reset -q -- {f}; git -C {d} checkout -q HEAD -- {f}")
        return "error", f"commit failed, change reverted: {out[-500:]}"

    # ------------------------------------------------------------ plumbing

    def _run(self, cmd: str, repo: str | None, payload: dict) -> dict:
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump(payload, f)
            local = Path(f.name)
        remote = f"{self.scratch}/req_{cmd}.json"
        try:
            self.target.put(local, remote)
        finally:
            local.unlink(missing_ok=True)
        args = [self.target.python, f"{self.scratch}/repo_ops.py", cmd]
        if repo is not None:
            args.append(repo)
        args.append(remote)
        rc, out = self.target.exec(" ".join(shlex.quote(a) for a in args))
        for line in reversed(out.splitlines()):
            if line.startswith(SENTINEL):
                return json.loads(line[len(SENTINEL):])
        return {"status": "error", "error": f"rc={rc}: {out[-500:]}", "detail": out[-500:]}

    def _append(self, name: str, record: dict) -> None:
        with (self.out_dir / name).open("a") as f:
            f.write(json.dumps(record) + "\n")

    def _log(self, record: dict) -> None:
        self._append("injections.jsonl", record)

    def summary(self) -> dict:
        return {
            "fault": self.spec.id, "failure_mode": self.spec.failure_mode, "t0": self.t0,
            "triggered_at": self.triggered_at, "trigger_expired": self.trigger_expired,
            "steps": self.steps, "observations": self.observations, "errors": self.errors,
            "progress_events": self.progress,
        }
