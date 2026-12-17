"""Where faults land: the system's integration point, reached locally or through Docker.

A Target is the only system-specific piece of fault injection. It says
- how to run a command where the repo lives (`exec`) and how to put a file there (`put`);
- which directory is the integration point (`integration_dir`) and how it integrates:
  `working_tree` (agents share live edits: STORM, ARCADE shared mode) or `commit`
  (work arrives by commits/merges on the checked-out branch: CAID's main repo). LogAct is
  `working_tree`: Claude Code's subagents share one checkout;
- which directories agents can see (`agent_dirs`), for activity triggers.
"""

import shlex
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

WRITE_MODES = ("working_tree", "commit")


@dataclass
class Target:
    integration_dir: str
    write_mode: str
    scratch_dir: str
    python: str = "python"

    def __post_init__(self):
        if self.write_mode not in WRITE_MODES:
            raise ValueError(f"write_mode must be one of {WRITE_MODES}")

    def exec(self, cmd: str, timeout: int = 180) -> tuple[int, str]:
        raise NotImplementedError

    def put(self, local: Path, remote: str) -> None:
        raise NotImplementedError

    def agent_dirs(self) -> list[str]:
        """Integration dir plus any extra git worktrees (CAID's engineers)."""
        rc, out = self.exec(f"git -C {shlex.quote(self.integration_dir)} worktree list --porcelain")
        dirs = [line[len("worktree "):] for line in out.splitlines() if line.startswith("worktree ")]
        if rc != 0 or not dirs:
            return [self.integration_dir]
        # The bench's own testbed repo owns ARCADE's worktrees; only report the one we target
        # plus siblings that live next to it (CAID puts engineer worktrees beside the main repo).
        root = str(Path(self.integration_dir).parent)
        return [d for d in dirs if d == self.integration_dir or str(Path(d).parent) == root]


@dataclass
class LocalTarget(Target):
    """ARCADE: subprocesses on this machine."""
    only_integration_dir: bool = True

    def exec(self, cmd: str, timeout: int = 180) -> tuple[int, str]:
        try:
            p = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, timeout=timeout)
            return p.returncode, p.stdout + p.stderr
        except subprocess.TimeoutExpired as exc:
            return -1, f"TIMEOUT: {exc}"

    def put(self, local: Path, remote: str) -> None:
        Path(remote).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(local, remote)

    def agent_dirs(self) -> list[str]:
        # ARCADE shared mode: one directory. Other worktrees of the testbed belong to other runs.
        return [self.integration_dir] if self.only_integration_dir else super().agent_dirs()


def docker_bin() -> str:
    found = shutil.which("docker") or next(
        (p for p in ("/usr/local/bin/docker", "/opt/homebrew/bin/docker") if Path(p).exists()), None)
    if not found:
        raise FileNotFoundError("docker CLI not found on PATH, /usr/local/bin, or /opt/homebrew/bin")
    return found


@dataclass
class DockerTarget(Target):
    """STORM/CAID: `docker exec` into the run's agent-server container.

    Talks to the container directly, not through the OpenHands client the run is using.
    """
    container: str = ""
    docker: str = field(default_factory=docker_bin)
    # Run as this container user (LogAct's agent is uid 1001 `agent`, and files root wrote into its
    # repo or .git would lock it out). Empty = the image's default user (STORM, CAID: unchanged).
    user: str = ""

    def _as_user(self) -> list[str]:
        if not self.user:
            return []
        return ["-u", self.user, "-e", f"HOME=/home/{self.user}", "-e", f"USER={self.user}"]

    def exec(self, cmd: str, timeout: int = 180) -> tuple[int, str]:
        try:
            p = subprocess.run([self.docker, "exec", *self._as_user(), self.container, "bash", "-lc", cmd],
                               capture_output=True, text=True, timeout=timeout)
            return p.returncode, p.stdout + p.stderr
        except subprocess.TimeoutExpired as exc:
            return -1, f"TIMEOUT: {exc}"

    def put(self, local: Path, remote: str) -> None:
        # Stream through the container's own user instead of `docker cp`, which keeps the host
        # file's owner and mode (e.g. 0600 temp files) and leaves it unreadable in the container.
        dest = shlex.quote(remote)
        cmd = f"mkdir -p {shlex.quote(str(Path(remote).parent))} && cat > {dest}"
        with open(local, "rb") as f:
            p = subprocess.run([self.docker, "exec", "-i", *self._as_user(), self.container, "bash", "-c", cmd],
                               stdin=f, capture_output=True)
        if p.returncode != 0:
            raise RuntimeError(f"put {remote} failed: {p.stderr.decode(errors='replace')[-300:]}")
