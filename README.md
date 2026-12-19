# Follow-Up Agent Trace Demo

A synthetic ticket follow-up agent traced with Sentry AI agent monitoring.
Built for the Sentry Agent Tracing Challenge on DEV.

The agent runs on a fictional ticket pool (no real users, no real LLM calls:
the `synthetic-fixture-model` turns are scripted fixture data). It contains
three deliberate follow-up mistakes — wrong person, wrong moment, duplicate
nudge — plus a broken tool call that retries, so the trace shows exactly
where each bad nudge came from.

## Run

```bash
pip install "sentry-sdk>=3.1"
SENTRY_DSN=<your-dsn> python agent.py
```

Without `SENTRY_DSN` it runs in local capture mode and prints the span tree.

![Sentry trace](sentry-trace-cropped.png)
