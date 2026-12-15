---
name: strategy-validation
description: Validate India entry, exit and cost hypotheses with chronological replay, independent shadow portfolios and holdout data.
---

Use completed inputs known at the decision timestamp and a common candidate stream when comparing selectors. Freeze the rule before forward measurement. Retain unsuccessful setups and distinguish untouched validation from retrospective development.

Use the existing CNC fee functions, with slippage applied to the entry and exit prices and fees computed on resulting turnover. Never deduct reported slippage again from fill-based net P&L. OHLC bars and synthetic fill logs alone cannot validate live execution costs. Report results with unchanged assumptions, coverage, unresolved exposure and sample size.

Use existing correlation inputs and fail closed when required daily returns are missing. Do not turn exploratory shadow statistics into execution changes.

For the AI-led discovery experiment, compare it with the strategy-led control in scripts/india_trade_shadow_replay.py. Keep the cost model and prior risk-approval requirement identical. Treat proposed AI levels and expected profit as hypotheses. Use the deterministic bracket and timestamped approval for simulated fills. The 8–10 December 2026 data have been inspected and are development evidence. Freeze the entry cohorts before the next permitted untouched session.
