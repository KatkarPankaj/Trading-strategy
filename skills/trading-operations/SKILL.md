---
name: trading-operations
description: Verify or operate the existing market-specific paper workers, profiles and scheduled audit jobs without mixing accounts.
---

Verify port, executable, launcher profile, database and read-only portfolio identity before attributing results. As verified on 10 December 2026, India port 8002 served the original isolated paper-experimental.db and port 8004 served india-multi-strategy-evaluation.db. Both reported INR 100,000 starting allocation and INR 5,000 reserve. Recheck these facts when diagnosing another session.

Keep credentials out of output. Check read-only ledgers and worker health before considering an authorized restart. Existing task definitions handle the 30-minute audit and market-close report. Production and other market services stay outside an India paper task.

On 10 December 2026 the dated reviewer task returned Windows status 267011 (task has not yet run), with no review archive. Check both scheduler history and the dated archive before measuring latency. The 11 December shadow task uses the same launcher with missed-start catch-up and an interactive Windows session. Its reviews do not gate the running paper workers.
