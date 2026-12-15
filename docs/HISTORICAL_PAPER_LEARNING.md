# Historical paper learning

Historical initialization is a manual job. Worker startup, shortlist dispatch, and market-close collection never invoke it.

Run the local India archive pilot from the project directory with the workspace virtual environment.

~~~powershell
$env:PYTHONPATH = 'src;.'
.\.venv-dev\Scripts\python.exe -m scripts.initialize_historical_learning --version india-archive-20261214
~~~

Use the same version to resume or read the completed result. The first invocation freezes the source paths and checksums. Each completed window has an atomic checkpoint. Choose a new version for an intentional repeat against a different archive.

The pilot produces shadow findings from existing audit windows. Its independent outcomes overlap in time and across strategies. Closed-sample drawdown describes the cumulative sample sequence. Portfolio drawdown requires concurrent capital, exposure, and execution constraints.

For a future licensed study, retain documented point-in-time membership and feature timestamps, including news availability, and freeze the replay protocol before testing. Review chronological development, validation, and untouched test results independently. The reviewed import requires at least 30 covered sessions, timestamp and membership safeguards, minimum validation and test samples, and positive after-cost validation and test results. An import also needs explicit external AI permission to enter the shortlist prompt.

Reviewed quantitative patterns must declare `price_evidence` as `REAL_MARKET_HISTORICAL` or `REAL_MARKET_PAPER` and retain supporting source references. Synthetic and unlabeled patterns are ineligible for quantitative promotion. Synthetic closing learning provides procedural checks only.

~~~powershell
.\.venv-dev\Scripts\python.exe -m scripts.initialize_historical_learning --market IN --version india-reviewed-001 --reviewed-report <reviewed-json>
.\.venv-dev\Scripts\python.exe -m scripts.initialize_historical_learning --market IN --version india-reviewed-002 --downgrade <pattern-id> --evidence-ref <review-reference>
~~~

The shortlist reads at most four eligible patterns for the market and configured strategies. Approved text comes from the existing guidance allowlist. Batch records distinguish guidance sent from pattern IDs cited by candidates. Completed versions and supporting evidence remain available after downgrade. Daily closing reviews continue to use the existing session-specific learning reports. Synthetic paper outcomes stay separate from historical validation evidence.
### Subscription research and matched shadow comparison

The subscription shortlist loads a bounded, market-specific index of the completed public study from `config/public-historical-learning.json`. The index version is a content fingerprint. Public observations are advisory and have their own IDs. Quantitatively validated patterns still use the separate reviewed import. Each shortlist records the historical versions retrieved, the request status and the batch ID. Existing after-close learning continues to supply fresh versioned guidance on the same request.

For a one-off comparison, prepare a reviewed public-only JSON file with `symbols`, `strategies`, and `evidence`. Each evidence item contains `url`, `observed_at` with timezone, and a concise public observation. The comparison sends the same frozen evidence to two independent subscription requests with web search disabled. Only the historical-context arm receives qualitative history. Both arms retain the same existing daily guidance.

```powershell
$env:PYTHONPATH = 'src'
.\.venv-dev\Scripts\python.exe -m scripts.compare_subscription_history IN reviewed-public-evidence.json comparison.json
.\.venv-dev\Scripts\python.exe -m scripts.india_trade_shadow_replay paper.db reviews.jsonl replay.json --session YYYY-MM-DD --market IN --historical-comparison comparison.json
```

Use the market-matched paper ledger and review archive. Run a forward comparison during an eligible session so common later marks exist. Both arms become observable at the later response time. Direction accuracy requires marks near both ends of the observation window. Strategy qualification and after-cost results use the shared synthetic replay and remain software evidence. Production histories, risk and execution settings are outside this comparison.
