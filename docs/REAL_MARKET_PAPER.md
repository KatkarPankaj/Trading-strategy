# Actual-price paper evaluation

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

The worker listens on loopback port 8006 and the dashboard on 8506. The dashboard's System health section shows connection status, timestamps, quote age, prices, bid/ask and volume. The ledger is `outputs/india-upstox-paper/paper.db`, bound to `IN_REAL_MARKET_UPSTOX` and INR 100,000. Simulated buys use the ask and simulated sells use the bid, with the configured slippage model for market executions and Indian charges. The feed accepts the private-use Analytics Token and the app uses no Upstox order endpoint.

- [Twelve Data internal-use terms](https://twelvedata.com/terms)
- [Twelve Data US feed coverage](https://support.twelvedata.com/en/articles/9935903-us-stock-market-data)
- [Upstox private paper-trading policy](https://upstox.com/developer/api-documentation/api-usage-policy/)
- [Upstox Standard API limits](https://upstox.com/developer/api-documentation/rate-limiting/)
- [Kite Connect terms](https://kite.trade/terms/)
