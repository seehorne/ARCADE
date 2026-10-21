"""mini-swe-agent wrapper that records per-step timing and token usage.

`step_hooks` are called before every step as hook(agent, step_index). They are the
extension point for fault injection and checkpointing.
"""

import time
from collections.abc import Callable
from pathlib import Path

import yaml
from minisweagent import package_dir
from minisweagent.agents.default import DefaultAgent
from minisweagent.environments.local import LocalEnvironment
from minisweagent.models.litellm_model import LitellmModel

from .tasks import agent_env

DEFAULT_MODEL = "anthropic/claude-opus-5-5"


def _usage(message: dict) -> dict:
    """Token counts from a litellm response stored in a mini-swe-agent message."""
    u = (message.get("extra", {}).get("response") or {}).get("usage") or {}
    details = u.get("prompt_tokens_details") or {}
    return {
        "input_tokens": u.get("prompt_tokens", 0) or 0,
        "output_tokens": u.get("completion_tokens", 0) or 0,
        "cache_read_tokens": u.get("cache_read_input_tokens") or details.get("cached_tokens") or 0,
        "cache_creation_tokens": u.get("cache_creation_input_tokens") or 0,
    }


class InstrumentedAgent(DefaultAgent):
    def __init__(self, *args, step_hooks: list[Callable] | None = None, **kwargs):
        super().__init__(*args, **kwargs)
        self.step_hooks = step_hooks or []
        self.step_log: list[dict] = []

    def step(self) -> list[dict]:
        for hook in self.step_hooks:
            hook(self, len(self.step_log))
        t0 = time.time()
        n_before = len(self.messages)
        try:
            return super().step()
        finally:
            new = self.messages[n_before:]
            assistant = next((m for m in new if m.get("role") == "assistant"), {})
            self.step_log.append({
                "step": len(self.step_log),
                "t_start": t0,
                "wall_time_s": round(time.time() - t0, 3),
                "cost_usd": assistant.get("extra", {}).get("cost", 0.0),
                "commands": [a.get("command", "") for a in assistant.get("extra", {}).get("actions", [])],
                **_usage(assistant),
            })


def build_agent(workdir: Path, *, model_name: str = DEFAULT_MODEL, model_kwargs: dict | None = None,
                step_limit: int = 50, cost_limit: float = 3.0, wall_time_limit_s: int = 900,
                trajectory_path: Path | None = None, step_hooks: list[Callable] | None = None,
                model=None) -> InstrumentedAgent:
    """`model` overrides the litellm model (e.g. a scripted model for smoke tests)."""
    cfg = yaml.safe_load((package_dir / "config" / "mini.yaml").read_text())
    agent_cfg = {k: v for k, v in cfg["agent"].items() if k != "mode"}  # mode is for the interactive agent
    agent_cfg |= {"step_limit": step_limit, "cost_limit": cost_limit,
                  "wall_time_limit_seconds": wall_time_limit_s, "output_path": trajectory_path}
    model = model or LitellmModel(
        model_name=model_name,
        model_kwargs=cfg["model"]["model_kwargs"] | (model_kwargs or {}),
        observation_template=cfg["model"]["observation_template"],
        format_error_template=cfg["model"]["format_error_template"],
        # Explicit cache markers are Anthropic-only; OpenAI caches prompts automatically.
        set_cache_control="default_end" if "anthropic/" in model_name or "claude" in model_name else None,
    )
    env = LocalEnvironment(cwd=str(workdir), env=cfg["environment"]["env"] | agent_env(workdir), timeout=120)
    return InstrumentedAgent(model, env, step_hooks=step_hooks, **agent_cfg)
