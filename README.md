# API-Latency-SLA-Monitor
Command-line tool that reads daily API latency and error-rate telemetry plus JSON alert rules, and prints which SLA alerts fired each day. Four rules: sla_breach, pct_spike, error_budget_burn, p95_volatility. Handles unsorted rows, missing days, duplicates and bad data. Exact Decimal math. Python 3, no dependencies, 70 tests.
