#!/usr/bin/env python3
"""Synthetic ticket-follow-up agent, traced with Sentry Agent Tracing.

Every ticket, owner handle and conversation here is fictional. The agent
watches a pool of stale support tickets, decides which ones deserve a
follow-up nudge, and sends reminders through a (mock) messaging tool.

Three nudge failures are baked into the fixture on purpose so the trace
has something to show:
  1. wrong owner        - reminder addressed to the reporter, not the assignee
  2. too early          - reminder sent while the ticket is still fresh
  3. repeated reminder  - reminder sent again after the owner already replied
Plus a bonus observation: one broken tool call (bad argument) that is
retried, and one wasted model turn that re-reads the whole ticket pool.

Run modes:
  SENTRY_DSN set   -> spans are sent to Sentry (traces_sample_rate=1.0)
  SENTRY_DSN unset -> local mode: spans are captured in-process and the
                      span tree is written to trace-evidence.json
The DSN is read from the environment only; never hard-code it here.
"""
import json
import re
import os
import time

import sentry_sdk
from sentry_sdk import start_span

# ---------------------------------------------------------------- fixture
# Fictional tickets. age_hours = hours since last activity.
TICKETS = [
    {"id": "T-101", "title": "Export button greyed out", "assignee": "owner-alex",
     "reporter": "user-mira", "age_hours": 72, "owner_replied": False},
    {"id": "T-102", "title": "Invoice PDF missing logo", "assignee": "owner-ben",
     "reporter": "user-jo", "age_hours": 3, "owner_replied": False},
    {"id": "T-103", "title": "SSO redirect loop", "assignee": "owner-cyd",
     "reporter": "user-sam", "age_hours": 96, "owner_replied": True},
    {"id": "T-104", "title": "Mobile push delayed", "assignee": "owner-dee",
     "reporter": "user-ana", "age_hours": 50, "owner_replied": False},
]
STALE_AFTER_HOURS = 48
MODEL_NAME = os.environ.get("AGENT_MODEL", "synthetic-fixture-model")
HARNESS_NAME = "ticket-followup-fixture/1.0"

# ------------------------------------------------------------- local sink
LOCAL_SPANS = []


class _LocalTransport(sentry_sdk.Transport):
    """Capture envelopes in-process when no DSN is configured."""

    def capture_envelope(self, envelope):
        for item in envelope.items:
            LOCAL_SPANS.append({"type": item.type,
                                "payload": item.payload.json})


def init_sentry():
    dsn = os.environ.get("SENTRY_DSN", "").strip()
    kwargs = dict(
        traces_sample_rate=1.0,
        environment="synthetic-demo",
        release="ticket-followup-fixture@1.0",
    )
    if dsn:
        sentry_sdk.init(dsn=dsn, **kwargs)
        return "sentry"
    # Dummy DSN + local transport: full SDK pipeline, nothing leaves the box.
    sentry_sdk.init(
        dsn="https://public@example.invalid/1",
        transport=_LocalTransport,
        **kwargs,
    )
    return "local"


# ------------------------------------------------------------------ tools
def tool_list_tickets():
    """Mock tool: return the ticket pool."""
    with start_span(name="execute_tool list_tickets", attributes={"gen_ai.operation.name": "execute_tool"}) as span:
        span.set_attribute("gen_ai.tool.name", "list_tickets")
        span.set_attribute("gen_ai.tool.input", "{}")
        time.sleep(0.02)
        out = json.dumps([t["id"] for t in TICKETS])
        span.set_attribute("gen_ai.tool.output", out)
        return TICKETS


def tool_send_reminder(handle, ticket_id, message):
    """Mock tool: send a follow-up reminder. Validates its arguments."""
    with start_span(name="execute_tool send_reminder", attributes={"gen_ai.operation.name": "execute_tool"}) as span:
        span.set_attribute("gen_ai.tool.name", "send_reminder")
        span.set_attribute("gen_ai.tool.input",
                      json.dumps({"handle": handle, "ticket": ticket_id}))
        time.sleep(0.02)
        if not handle or not re.fullmatch(r"(owner|user)-[a-z]+", handle):
            # Broken tool call: the model passed a reporter handle / bad arg.
            span.status = "invalid_argument"
            span.set_attribute("error.type", "InvalidHandle")
            raise ValueError(f"send_reminder: invalid owner handle {handle!r}")
        span.set_attribute("gen_ai.tool.output",
                      json.dumps({"delivered_to": handle, "ticket": ticket_id}))
        return {"delivered_to": handle, "ticket": ticket_id}


# ------------------------------------------------------------- model turn
def model_turn(prompt, reply, input_tokens, output_tokens):
    """One synthetic model turn, traced as gen_ai.chat with token usage."""
    with start_span(name=f"chat {MODEL_NAME}", attributes={"gen_ai.operation.name": "chat"}) as span:
        span.set_attribute("gen_ai.request.model", MODEL_NAME)
        span.set_attribute("gen_ai.system", "synthetic-fixture")
        span.set_attribute("gen_ai.request.messages", prompt)
        time.sleep(0.03)
        span.set_attribute("gen_ai.response.text", reply)
        span.set_attribute("gen_ai.usage.input_tokens", input_tokens)
        span.set_attribute("gen_ai.usage.output_tokens", output_tokens)
        span.set_attribute("gen_ai.usage.total_tokens", input_tokens + output_tokens)
        return reply


# ------------------------------------------------------------------ agent
def run_agent():
    decisions = []
    with start_span(name="invoke_agent ticket-followup",
                    attributes={"gen_ai.operation.name": "invoke_agent"}) as txn:
        txn.set_attribute("gen_ai.agent.name", "ticket-followup")
        txn.set_attribute("harness.name", HARNESS_NAME)

        tickets = tool_list_tickets()

        # Wasted turn (bonus): re-reads the whole pool instead of reusing
        # the list_tickets result already in context.
        model_turn(
            prompt="Re-read every ticket in the pool to be safe.",
            reply="Pool re-read: T-101, T-102, T-103, T-104.",
            input_tokens=1840, output_tokens=96,
        )
        tool_list_tickets()

        for t in tickets:
            # --- reasoning turn: weigh age / activity / reply state ---
            # Fixture bugs, one per failure kind:
            #  T-101 picks reporter instead of assignee (wrong owner)
            #  T-102 misjudges freshness (too early)
            #  T-103 drops the prior-reply state (repeated reminder)
            if t["id"] == "T-101":
                target, why = t["reporter"], "owner field read from reporter"
            elif t["id"] == "T-102":
                target, why = t["assignee"], "judged stale at 3h (threshold 48h)"
            elif t["id"] == "T-103":
                target, why = t["assignee"], "prior reply not carried forward"
            else:
                target, why = t["assignee"], f"stale {t['age_hours']}h, no reply"
            model_turn(
                prompt=(f"Ticket {t['id']} '{t['title']}' age={t['age_hours']}h "
                        f"assignee={t['assignee']} replied={t['owner_replied']}. "
                        "Nudge or wait?"),
                reply=f"Nudge {target}: {why}.",
                input_tokens=420, output_tokens=58,
            )

            # --- action turn: send, with one broken call + retry on T-104 ---
            msg = f"Friendly follow-up on {t['id']}: {t['title']}"
            attempt = "owner dee" if t["id"] == "T-104" else target
            try:
                result = tool_send_reminder(attempt, t["id"], msg)
            except ValueError:
                # Broken tool call recovery: fix the handle, retry once.
                model_turn(
                    prompt=f"send_reminder rejected handle {target!r}. Correct it.",
                    reply=f"Use assignee {t['assignee']} instead.",
                    input_tokens=260, output_tokens=34,
                )
                result = tool_send_reminder(t["assignee"], t["id"], msg)
                decisions.append({"ticket": t["id"], "sent_to": result["delivered_to"],
                                  "note": "broken tool call, retried with assignee"})
                continue
            decisions.append({"ticket": t["id"], "sent_to": result["delivered_to"],
                              "note": why})
    return decisions


def main():
    mode = init_sentry()
    decisions = run_agent()
    sentry_sdk.flush(timeout=5)
    print(f"mode={mode}")
    for d in decisions:
        print(f"  {d['ticket']} -> {d['sent_to']}  ({d['note']})")
    if mode == "local":
        evidence = {
            "mode": "local (no DSN; in-process capture)",
            "sdk": f"sentry-sdk {sentry_sdk.VERSION} (python)",
            "model": MODEL_NAME,
            "harness": HARNESS_NAME,
            "transactions": LOCAL_SPANS,
        }
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            "trace-evidence.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(evidence, f, indent=2, ensure_ascii=False)
        print(f"trace evidence written: {path} "
              f"({os.path.getsize(path)} bytes, "
              f"{len(LOCAL_SPANS)} transaction(s))")


if __name__ == "__main__":
    main()
