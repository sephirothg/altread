---
name: orca-altcoin-master
description: >-
  Master Orca orchestration, governance, and Linear synchronization skill for the
  altcoin_monitor workspace. Use when starting a work session in Orca, syncing project
  status with Linear issues, routing tasks to domain skills or Codex/Orca workers, or
  enforcing architecture, privacy, and verification invariants.
---

# Orca Master Coordinator (`altcoin_monitor`)

This skill is the top-level entry runbook for Orca agents operating on `altcoin_monitor`
and its companion quantitative forensics research track.

## 1. Non-Negotiable Governance Rules

1. **Strict Neutral Quantitative Naming**: Never write non-neutral or sensitive terms in
   any Git-tracked code, comments, config, docs, skills, commit messages, or Linear issues.
   Use strictly neutral quantitative terms (`cohort`, `microstructure`, `liquidity regime`,
   `holder cluster`, `concentration`). Local private reference notes live exclusively in
   git-ignored `data/` (`data/private_cohort_notes.md`, `data/codex_research_handoff/`).
2. **Layer 1 Purity**: `layer1/` must remain 100% pure Python 3.11+ stdlib with zero LLM
   or `layer2` imports.
3. **Real Provider Key Contract**: Every downstream consumer must read the exact registered
   `.name` emitted by Layer 1 providers:
   - `onchain_flow`
   - `cross_exchange_spot`
   - `microstructure`
   - `cycle_stage`
4. **Isolated Test State**: Always pass temporary directories or `None` for
   `cooldown_state_path`, `decision_log_path`, `state_path`, and `trade_log_path` in tests.
5. **No Unsolicited Git Commits/Pushes**: Only commit or push when explicitly requested.

## 2. Skill Routing Matrix

Load only the specific skill needed for the current task (progressive disclosure saves tokens):

| Task Type | Skill to Load |
| :--- | :--- |
| Live daemon checks, log/PnL audits, adding coins, restarting `main.py` | [`altcoin-live-ops`](../altcoin-live-ops/SKILL.md) |
| Token contract lookup, 2-hop tracking, Bubblemaps-style holder clusters | [`altcoin-onchain-clusters`](../altcoin-onchain-clusters/SKILL.md) |
| Modifying Layer 1/2/3 scoring rules, running contract tests & two-sided backtests | [`altcoin-backtest-verification`](../altcoin-backtest-verification/SKILL.md) |
| Historical data lake, wave forensics, washout-vs-top modeling, Codex handoff | [`altcoin-quant-research`](../altcoin-quant-research/SKILL.md) |
| Orca worktrees, terminals, browser, or multi-agent worker dispatch | Built-in `orca-cli`, `orca-linear`, `orchestration` |

## 3. Periodic Linear Sync Runbook

Team: **`Altbot` (`ALT`)** · Projects: **`Altcoin Monitor (Live 3-Layer System)`** & **`Altcoin Quantitative Forensics (Research)`**.

When syncing project status to Linear (periodically or at the end of a milestone):

1. **Collect Objective Live Evidence First (Token-Efficient)**:
   - Run unit suite: `& "C:\Users\Sephi\AppData\Local\Python\bin\python.exe" -m unittest discover -s tests -q`
   - Inspect live daemon cadence & errors from the tail of `logs/monitor.log` (never `read_file` the entire log).
   - Read summary fields from `data/paper_portfolio.json` (`total_equity_usd`, `cash_usd`, `positions` count, `open_orders`) and recent non-seed fills from `logs/paper_trades.jsonl`.
   - Check `git status -s` and `git log -n 5 --oneline`.
2. **Pull Current Linear Board State**:
   - Query active projects & `ALT-*` issues via `linear-orca` MCP (`ListProjects`, `ListIssues`) or `orca-linear`.
3. **Update Linked Issues & Post Concise Structured Comments**:
   - Move completed issues to `Done`, active work to `In Progress`, and newly discovered bugs/gaps into follow-up issues under the matching Project & Milestone.
   - Include concrete telemetry in comments: test pass count (`N/N`), commit hash (if pushed), live watchlist count, paper NAV, and any observed anomalies/warnings.
   - Keep all Linear titles, descriptions, and comments strictly neutral quantitative language.

## 4. Token-Saving Discipline

- Start by reading `docs/handoff/HANDOFF.md` and `docs/handoff/KNOWN_ISSUES.md` instead of scanning every large Python module.
- Never `read_file` raw `logs/monitor.log` or `logs/decisions.jsonl`; summarize via short Python scripts.
- Windows runtime: Python at `C:\Users\Sephi\AppData\Local\Python\bin\python.exe`; system proxy `http://127.0.0.1:7890` (use `git -c http.proxy=http://127.0.0.1:7890 push origin main` when pushing).
