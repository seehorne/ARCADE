# Where this copy of CAID comes from

- Upstream: https://github.com/JiayiGeng/CAID, commit `f364d9e` ("update").
- Copied into ARCADE on 2026-12-15, without its git history, `.venv`, or `outputs/`. The upstream
  history stays on GitHub; nothing was pushed back to it.
- Outputs from the original clone (proxy logs and early runs) were moved to
  `ARCADE/bench/runs/caid_outputs_pre_move/`. That folder is gitignored.
- Before a run, rebuild the Python environment with `uv sync` in this directory.
  `scripts/run_arcade.sh` uses `.venv/bin/python` for the proxy and `uv run` for CAID.

## Our changes

Added for ARCADE:
- `tasks/arcade.py`: the ARCADE taskset adapter, with the fault-injection hooks.
- `prompts/arcade.yaml`: the prompts for that taskset.
- `scripts/run_arcade.sh`: the run script that `arcade_faults/run.py` calls.
- `scripts/anthropic_param_proxy.py`: strips sampling parameters that Sonnet 5.5 and Haiku 5.5
  reject. It also drops the `"cache_control": null` that agent-server 1.11.0 sends; without that
  fix, prompt caching was off.

Modified upstream files (diff in `arcade_changes.patch`):
- `core/utils.py`
- `run_infer.py`
- `tasks/__init__.py`

Path changes made when copying (these are not in the patch): `scripts/run_arcade.sh` and
`tasks/arcade.py` now take `ARCADE/bench` to be this directory's parent. Previously they looked
for `../ARCADE/bench` next to the old clone.
