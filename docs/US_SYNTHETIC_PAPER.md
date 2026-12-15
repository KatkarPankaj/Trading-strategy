# US synthetic paper workflow

The existing US synthetic-bound ledger is separate from outputs/paper_auto_us.db, which holds the original account history. The launcher reads the existing checked-in US risk settings and keeps both histories separate.

The simulator applies a 2 bps half-spread and 3 bps of extra adverse execution per leg. The 5 bps total is a modeling assumption for liquid listings. It has not been calibrated against executable spreads or observed fills. Friction is embedded in the fill price and fees are booked separately. Entry revalidation and both shadow arms share this model.

The model assumes zero retail commission and rounds combined sell-side fees up to the next cent. The 2026 modeled rates are $20.60 per $1 million of sell turnover and $0.000195 per share, capped at $9.79 per trade. [Retail commission example](https://www.interactivebrokers.com/support/faq/content/28238472) · [SEC advisory](https://www.sec.gov/rules-regulations/fee-rate-advisories/2026-2) · [FINRA fee schedule](https://www.finra.org/sites/default/files/2024-11/NOF-IMM-EFF-FINRA-2024-019.pdf#page=6)

The API serves port 8000 and the dedicated dashboard serves port 8503. The read-only observer writes synthetic audits, reviews and learning to separate files. AI-led simulated fills require timely independent review, a fresh quote and an exact prior deterministic risk approval. Both shadow arms are independent of the active paper worker.

Twelve Data usage and timestamp checks are read-only. Account-specific permission and enough fresh data capacity are required before using that feed for simulation. Synthetic results are software evidence.
