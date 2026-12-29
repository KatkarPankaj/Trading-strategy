# Actual-price paper evaluation

The default evaluation dashboards are [India Upstox](http://127.0.0.1:8504/)
and [US Twelve Data](http://127.0.0.1:8505/). Use only these actual-market ledgers
for prospective profitability evaluation. The synthetic dashboards and ledgers
are retained for technical testing and audit history.

## US pilot

The Twelve Data worker uses the existing paper broker, US risk limits, four strategies and ChatGPT subscription shortlist. It starts with AAPL to fit the shared Twelve Data allowance and protective reserve. Its ledger is `outputs/us-real-market-paper/twelvedata-paper.db`, bound to `US_REAL_MARKET_TWELVEDATA` and USD 100,000. The US synthetic ledger and its closing-learning files are separate. The actual-price shortlist retains public historical findings and eligible real-market patterns.

```powershell
& .\scripts\run_us_synthetic_paper.ps1 -Service RealApi -Check
& .\scripts\run_us_synthetic_paper.ps1 -Service RealApi
# In a separate PowerShell window
& .\scripts\run_us_synthetic_paper.ps1 -Service RealDashboard
```

The API listens on loopback port 8005 and the dashboard on 8505. System health shows the provider, latest source timestamp and observed age as soon as a valid source observation arrives. The first regular session must establish advancing quotes and sufficient quota before automatic entries become eligible. The REST execution mark comes from the latest one-minute bar. Strategy candles use Twelve Data OHLCV. The real-time feed samples US venues, so its volume and execution assumptions are specific to that feed.

## India Upstox pilot

The local India paper worker uses an Upstox Analytics Token file and the reviewed 50-symbol NSE-to-Upstox mapping. It uses WebSocket V3 full mode for executable bid and ask, last trade, traded volume and streamed candle snapshots. Historical and intraday REST candles supply the strategy windows. Missing or stale WebSocket quotes fail closed.

```powershell
$env:PYTHONPATH = 'src;.'
.\.venv-dev\Scripts\python.exe -m scripts.run_india_upstox_paper check
.\.venv-dev\Scripts\python.exe -m scripts.run_india_upstox_paper api
# In a separate PowerShell window
.\.venv-dev\Scripts\python.exe -m scripts.run_india_upstox_paper dashboard
```

The worker listens on loopback port 8006 and the primary dashboard on 8504. The same dashboard can also be launched with `--dashboard-port 8506`. System health shows connection status, timestamps, quote age, prices, bid/ask and volume. The ledger is `outputs/india-upstox-paper/paper.db`, bound to `IN_REAL_MARKET_UPSTOX` and INR 100,000. Simulated buys use the ask and simulated sells use the bid, with the configured slippage model for market executions and Indian charges. The feed accepts the private-use Analytics Token and the app uses no Upstox order endpoint.

- [Twelve Data internal-use terms](https://twelvedata.com/terms)
- [Twelve Data US feed coverage](https://support.twelvedata.com/en/articles/9935903-us-stock-market-data)
- [Upstox private paper-trading policy](https://upstox.com/developer/api-documentation/api-usage-policy/)
- [Upstox Standard API limits](https://upstox.com/developer/api-documentation/rate-limiting/)
- [Kite Connect terms](https://kite.trade/terms/)
# India direct AI decision experiment

The opt-in `--ai-led --research-assistant --direct-decisions` launcher profile
uses `outputs/india-ai-direct-paper/paper.db`. The existing relative-price
2:1 baseline uses its original ledger. Neither profile enables real orders.
The direct launcher starts with simulated order submission locked pending
acceptance. Do not move the API or dashboard to this profile while another
account still owns either port or has unresolved execution.

Codex receives only public evidence and the symbol universe. It never receives
Upstox data or the open-position inventory. A fresh SELL opinion is matched
locally to a managed position with the same symbol and direction. HOLD and
WAIT cannot create entries or exits. Independent stop and session-close
monitoring still runs if the research service is unavailable.

Local quotes determine executable prices. Python sets the protective stop from
the fresh local quote using the existing 0.4% intraday stop-distance policy and
tick-size rules.
The direct account does not apply target-based 2:1 admission. It limits
size by modeled stressed stop loss, charges, remaining daily risk, and existing
exposure and funding controls. The baseline retains its 2:1 admission rule.

After acceptance, freeze rules for 20 exchange sessions. Include no-trade
sessions and provider or research failures in coverage totals. Compare
realized after-cost expectancy, profit factor, drawdown, trade count and
exit reasons against the baseline with separate ledgers. Start the evaluation
count with the first regular session running the accepted profile.

## Conditional-watch experiment v2

Add `--conditional-watch` to the direct profile to use the isolated ledger
`outputs/india-ai-watch-paper-v2/paper.db`. The original direct and 2:1 accounts
retain their original ledgers. The broker-derived inputs remain local.

The public shortlist can return up to 25 candidates. WATCH supports completed-bar
breakout, momentum, or VWAP pullback with the existing volume-confirmation policy.
Unsupported conditions remain advisory. Each watch has an expiry and can survive
an empty research round. A newer SELL invalidates the prior watch for that symbol.
A verified condition proceeds through the same local price, protection, cash and
risk gates as a direct entry. The exit rules remain the local protective stop,
an eligible AI SELL for the managed position, and mandatory session closure.
