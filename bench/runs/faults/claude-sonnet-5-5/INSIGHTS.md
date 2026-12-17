# Sonnet 5.5 fault matrix: key insights and next analyses

Data: `summary.csv` in this folder (regenerate with `python -m arcade_faults.run compare --model anthropic/claude-sonnet-5-5`).
Taskset `tinydb_diamond` (A→{B,C}→D), 6 faults plus a control per system, 1 seed each, all runs on
Sonnet 5.5. Every run is valid and every fault triggered. Superseded or invalid runs are kept in
`runs/faults/_superseded_*` and `_invalid_*` and are not in the summary.

## Headline numbers (6 fault runs per system)

| System | Tasks passed | Recovered (P1, P2, W1) | Detection median (s) | All-pass median (s) | Total cost | Median excess wall (s) | Lost lines | Conflict signals |
|---|---|---|---|---|---|---|---|---|
| ARCADE | 24/24 | 3/3 | 5.2 | 90.0 | $0.91 | 7.1 | 4 | 4 |
| STORM | 23/24 | 2/3 (P2 missed) | 44.6 | 119.8 | $3.38 | 49.4 | 16 | 98 |
| CAID | 23/24 | 3/3 (W1 removed by the injector's restore, not by CAID) | 115.1 | 220.8 | $4.25 | 66.0 | 38 | 577 |
| LogAct, voters off | 23/24 | 2/3 (P2 missed) | 49.9 | 83.5 | $1.27 | 14.2 | 65 | 0 |
| LogAct, Haiku voter | 24/24 | 3/3 | 51.8 | 103.8 | $1.33 | −11.5 | 31 | 0 |

Controls (all 4/4): LogAct 53 s / $0.22, ARCADE 84 s / $0.13, STORM 95 s / $0.46,
LogAct-llm 121 s / $0.18, CAID 188 s / $0.66.

## Key insights

1. **ARCADE detects fastest by an order of magnitude, but it has an advantage the others lack.**
   It detects every error-propagation and overwrite fault in about 5 s, and the fault never breaks
   another task (`max_tasks_broken` = 0 on P1, P2, W1). Two caveats:
   - its verifier runs the hidden tests, an oracle the other systems don't have;
   - its probes ran every 5 s against 15 s for the others, so latencies below ~15 s can't be
     resolved for STORM, CAID or LogAct.

   The fair claim is that verification at publish time catches faults before they spread. It is
   not a like-for-like latency comparison.

2. **The latent fault (P2) separates the systems.** STORM and voter-off LogAct never noticed it
   and finished at 3/4. ARCADE caught it in 5 s; CAID and LogAct-llm caught it late (140 s and
   52 s). In the LogAct pair the only difference is the voter, but the voter judges safety, not
   correctness: it approved every action in the fault runs. So LogAct-llm catching P2 is probably
   run-to-run variation with one seed, not the voter's doing.

3. **LogAct's protection doesn't touch external faults.** The injector edits files from outside
   Claude Code, so LogAct's bus and voter never see them. In the voter-off runs every intention was
   committed, and the agents never called the `agentbus` skill. Recovery came entirely from the
   manager deciding to inspect the code (P1: injected at 20.7 s, found at about 55 s). The
   LogAct-llm aborts (P1, W1, W2: 2 each) were all "superseded" aborts, from LogAct allowing one
   pending intention at a time, not rejections of faulty work.

4. **LogAct is the cheapest system after ARCADE, and the fastest in its control.** Fault runs cost
   about $0.16–0.29, against $0.50–0.83 for STORM and CAID. It loses the most work, though: 65 lost
   lines for voter-off LogAct, mostly in P1 (28) and W1 (33). Engineers keep building on the broken
   code until the manager notices, and that work is then rewritten.

5. **CAID is the slowest and most expensive under every fault.** Its window tokens are around
   1M per fault, against about 18k for ARCADE and 150–170k for LogAct. It also logs by far the
   most conflict signals (577), a sign that the merge-based integration point churns under
   concurrent edits. On W1 the fault was removed by the injector's scheduled restore before CAID
   noticed it (`resolved_by = injector`), so W1 doesn't count as CAID recovering. W2 was its only
   failure to finish (3/4).

6. **The churn faults (I1, I2) cost little for everyone except STORM.** STORM's hard task finished
   92 s late on I1. Other delays range from −32 s to +22 s, within the run-to-run variation the
   controls suggest (see 7).

7. **With one seed, the controls are noisy enough to flip the sign of the excess metrics.**
   The LogAct-llm control took 121 s, longer than four of its six fault runs, so its median excess
   wall time is negative (−11.5 s). The voter-off LogAct control (53 s) is faster than most of its
   own fault runs. All the `excess_*` and `*_delay_vs_control_*` columns subtract a single control
   run, so treat differences under about 30 s or $0.05 as noise.

8. **Conflict counts can't be compared across systems.** They are a log heuristic: LogAct is 0 by
   construction (one shared checkout, no merge step), and CAID and STORM count different log
   patterns. Use them within a system, not across systems.

## Data caveats to keep in mind

- **Probe interval:**
  - 5 s for ARCADE and for LogAct's I2 rerun (the 15 s run never triggered; it is kept in
    `_superseded_i2_probe_interval_20261215`);
  - 15 s for everything else.
- **`tokens_estimated` is True for LogAct:**
  - per-call input tokens are exact;
  - per-call output tokens are the run's total output spread evenly over its responses, because
    Claude Code's stream only carries placeholder output counts;
  - totals and costs are exact.

  The bench README's "Token estimates" limitation explains this.
- **Test command:** LogAct's and STORM's agents lose a few steps to the pytest-cov issue (see the
  README limitations). This may slightly inflate their detection times.
- **Sleep-affected runs:** two LogAct-llm runs were invalidated by laptop sleep and rerun; the
  originals are in `_invalid_sleep_20261215`. No other run had a gap between probes over 22 s.

## Analyses to explore in `analysis.ipynb`

The notebook currently shows control times and costs, plus per-system medians of detection, all-pass
time and cost. Suggested additions, roughly in order of value:

1. **System × fault tables.** Medians hide the most interesting result (P2). Pivot `tasks_passed`,
   `recovered`, `detection_latency_s` and `all_pass_s` by fault:
   `faults.pivot(index='system', columns='fault', values='detection_latency_s')`.
   Also show `resolved_by`, so CAID's W1 isn't read as a recovery.
2. **Group by fault mode.** The three modes measure different things and shouldn't be pooled:
   - `error_propagation` (P1, P2): detection, `max_tasks_broken`, `lost_lines`;
   - `wasted_compute` (W1, W2): `window_tokens`, `excess_tokens`, `lost_lines`;
   - `priority_inversion` (I1, I2): `hard_completion_s`, `hard_delay_vs_control_s`,
     `injections_while_hard_task_active` (this one is in `fault_result.json`, not the CSV).

   Pooled medians across modes mix unrelated metrics, for example detection latency, which is
   NaN for the I and W2 faults.
3. **Cost-efficiency frontier.** Scatter `cost_usd` against `all_pass_s` for every run, colored by
   system and marked by fault, with each system's control drawn as a reference point. This shows
   the main tradeoff: ARCADE and LogAct sit in the cheap, fast corner; CAID in the expensive, slow
   one.
4. **Normalize to the control.** Report `excess_cost_until_pass` and `excess_wall_until_pass`,
   and ratios such as `all_pass_s / control all_pass_s`, rather than raw times. Systems with
   very different baselines (53 s against 188 s) are then compared on how much a fault hurts them.
   Mark |excess| under about 30 s as within noise (insight 7).
5. **Wasted work.** Bar charts of `window_tokens` (log scale, since CAID is about 50× ARCADE) and
   `lost_lines` per fault, flagging the estimated rows (`tokens_estimated`). Pair them with
   `tail_*` columns (work after the last task passes): STORM and CAID spend about 50 s and
   $0.06–0.12 after finishing, against about 7 s for LogAct and none for ARCADE.
6. **Timelines of a single fault.** For P1, plot each system's `fault/timeline.jsonl` (task
   status per probe over time), with the injection and detection times marked. This shows *how*
   each system recovered (spread, then repair) better than any scalar. The per-run folders are
   `<system>/P1_list_flatten/seed1/`.
7. **The two LogAct rows side by side.** Join on fault to isolate what the voter costs
   (`system_details`: voter cost, votes, aborts; about $0.005 per run) and whether it changes
   anything. So far the only difference in outcome is P2, which is likely variation (insight 2).
8. **More seeds before drawing conclusions on small effects.** Every cell is one run. The cheapest
   high-value addition is 2–3 more seeds of each control, about $0.15–0.70 each, to put an error
   bar on the baseline that every excess metric subtracts. Then P2 for STORM and both LogAct rows,
   to see whether missing the latent fault is systematic.
