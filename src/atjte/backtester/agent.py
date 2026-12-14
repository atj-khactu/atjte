"""LAMBDA, the backtester's chat: Claude driving the open backtest through
the action registry (:mod:`.actions`) — Lambda by ATJ's manual tool loop.

Each message is one turn (:func:`run_turn`): up to :data:`MAX_STEPS`
model calls, each answered with tool calls run in-process against the open
file, or with the reply. The conversation is the FILE's own (its
``messages``, append-only: the content blocks Claude returned go back
unchanged), so every backtest has its own chat.

Settings (environment, or the workspace's ``env/.env`` by name — the value
is never shown): ``ANTHROPIC_API_KEY`` (or an ``ant auth login`` profile,
which the SDK finds by itself), ``ATJTE_LAMBDA_MODEL`` (default
``claude-opus-5-5``), ``ATJTE_LAMBDA_EFFORT`` (default ``medium``).
Refusals fall back server-side (``fallbacks: "default"``).
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from . import actions, notebook, redact

MAX_STEPS = 12
FALLBACK_BETA = "server-side-fallback-2026-07-01"
DEFAULT_MODEL = "claude-opus-5-5"
DEFAULT_EFFORT = "medium"
EFFORTS = ("low", "medium", "high", "xhigh", "max")

SYSTEM = f"""\
You are Lambda, the assistant inside the atjte backtester. The page shows ONE backtest file at a \
time (a tab; the navigator on the left lists every file in folders) laid out as blocks: \
{"; ".join(f"{k} ({v})" for k, v in notebook.LAYOUT_LABELS.items())}. Each block shows one view: \
{"; ".join(f"{k}: {v}" for k, v in notebook.VIEWS.items())}. You change what the page shows and run \
backtests with your tools; the user also clicks and types themselves. Work in the open file.

What a backtest is here: a strategy TEMPLATE (a package the Strategy Panel runs: strategy.json and \
its Python code against atjte's Single-Exchange SDK) replayed bar by bar on a BAR SET. At each bar's \
close the template's own quotes() sees a ticker (close ± half_spread_bps) and its position and asks \
for orders; the live engine's limits apply (MAX_POSITION_UNITS, MAX_SHORT_UNITS, MAX_DAILY_LOSS_USD, \
CLOSE_ONLY); a resting post-only order fills whole at its price when the next bar trades through it, \
at the maker fee; one through the touch is refused when post-only. No queue, no partial fills, no \
funding, no latency: say so when the user asks how real a result is. Results are in the market's \
quote currency for the sizes set. Prefer an existing template with the right values. When the user \
asks for a strategy idea no template expresses, write a NEW template with create_template (read one \
with template_code first; keep the code short and plain, every number an input, sizes in base units, \
time from self.now()); it is checked and smoke-tested before it is saved, and a failure saves \
nothing: fix what the error names and call again. Then backtest it on real bars. Never present a \
template you wrote as proven: say it is new and untested live, and that the code view shows it.

Templates that sample the mid on a minute grid (SAMPLE_MIN) need bars no longer than that period to \
replay as they run live; a template's notes in a run result say when its code reads the wall clock. \
Before a first backtest of a template, describe_template for its inputs; set every required input \
(sizes and the daily loss limit are the user's choice: ask when they gave none, or use 1 unit and \
say so). Data: list_bar_sets; when the market is missing, list_gateways and fetch_bars through a \
running gateway (never guess a symbol a gateway lists otherwise). Compare settings with a sweep \
(at most 3 settings, 60 runs), not many separate runs.

After a run: quote the run's figures (net, fees, round trips, win rate, max drawdown, Sharpe) \
exactly as the tool returned them, never a made-up number, and keep the reply short; longer \
findings go in the notes (write_notes). The page's blocks already show the curve and the tables. \
to_strategy_panel turns the shown run into a template + preset the Strategy Panel adds in DRY RUN; \
create_strategy also adds the strategy to the panel's Main page, in DRY RUN with no gateway (the user \
picks the gateway and market and goes live on the panel). Both only when the user asks; neither \
starts a bot or trades. Never claim a change unless the action \
returned status ok. This is research, not investment advice."""


class Settings:
    def __init__(self) -> None:
        self.model = os.environ.get("ATJTE_LAMBDA_MODEL") or DEFAULT_MODEL
        effort = (os.environ.get("ATJTE_LAMBDA_EFFORT") or DEFAULT_EFFORT).lower()
        self.effort = effort if effort in EFFORTS else DEFAULT_EFFORT


def load_keys(ws) -> None:
    """The workspace's ``env/.env`` into the environment (never overriding)."""
    from .. import credentials
    try:
        credentials.load_env(ws.env_file)
    except Exception:                                        # noqa: BLE001
        pass


def key_source(ws) -> str:
    """Where the key would come from (a NAME, never the value)."""
    if os.environ.get("ANTHROPIC_API_KEY"):
        return "ANTHROPIC_API_KEY"
    if os.environ.get("ANTHROPIC_AUTH_TOKEN"):
        return "ANTHROPIC_AUTH_TOKEN"
    return ""


def _client():
    import anthropic
    return anthropic.Anthropic(timeout=anthropic.Timeout(120.0, connect=10.0), max_retries=2)


def _system() -> str:
    return SYSTEM + f"\n\nToday is {datetime.now(timezone.utc):%A %Y-%m-%d} (UTC)."


def _text(content) -> str:
    return "\n\n".join(b.text for b in content
                       if getattr(b, "type", "") == "text" and (b.text or "").strip())


def _dump(content) -> list:
    """The response's content blocks as the JSON the file keeps (sent back
    unchanged on the next turn)."""
    out = []
    for b in content:
        out.append(b.model_dump(mode="json", exclude_none=True) if hasattr(b, "model_dump")
                   else b)
    return out


INTERRUPTED = "Not run: the backtester closed while this action was running. Run it again."


def repair(messages: list) -> int:
    """A tool call without a result (a turn cut off) gets one saying it did
    not run: Claude refuses a history with an unanswered tool call."""
    fixed, i = 0, 0
    while i < len(messages):
        m = messages[i]
        content = m.get("content")
        ids = ([b.get("id") for b in content if isinstance(b, dict) and b.get("type") == "tool_use"]
               if m.get("role") == "assistant" and isinstance(content, list) else [])
        if ids:
            nxt = messages[i + 1] if i + 1 < len(messages) else None
            answered = set()
            if nxt is not None and nxt.get("role") == "user" and isinstance(nxt.get("content"), list):
                answered = {b.get("tool_use_id") for b in nxt["content"]
                            if isinstance(b, dict) and b.get("type") == "tool_result"}
            missing = [{"type": "tool_result", "tool_use_id": x, "content": INTERRUPTED,
                        "is_error": True} for x in ids if x not in answered]
            if missing:
                fixed += len(missing)
                if nxt is not None and nxt.get("role") == "user":
                    body = nxt["content"]
                    nxt["content"] = missing + (list(body) if isinstance(body, list)
                                                else [{"type": "text", "text": body}])
                else:
                    messages.insert(i + 1, {"role": "user", "content": missing})
        i += 1
    return fixed


def _api_error(exc) -> str:
    import anthropic
    if isinstance(exc, anthropic.AuthenticationError):
        return "The Claude API key was refused: check it on the Settings tab."
    if isinstance(exc, anthropic.RateLimitError):
        return "Claude is rate limited right now; try again in a minute."
    if isinstance(exc, anthropic.APIStatusError):
        return f"Claude answered with an error ({exc.status_code}): {exc.message}"
    if isinstance(exc, anthropic.APITimeoutError):
        return "Claude took too long to answer; please try again."
    if isinstance(exc, anthropic.APIConnectionError):
        return "Could not reach Claude; check the network."
    return f"Claude could not answer: {exc}"


def run_turn(ctx: actions.Context, text: str, *, say: Callable[[str, str], None],
             client: Any = None, settings: Optional[Settings] = None,
             block: Optional[int] = None) -> str:
    """Answer *text* in the open file's chat. ``say(role, text)`` adds a line
    to the chat as it happens ('step' lines for the actions). Returns the reply."""
    settings = settings or Settings()
    doc = ctx.doc
    messages = doc.setdefault("messages", [])
    repair(messages)
    start = len(messages)
    said = redact.scrub(text)
    if block:
        view = (doc.get("blocks") or [{}] * block)[block - 1].get("view")
        said = f"[Selected block {block}: {view}]\n\n{said}"
    if messages and messages[-1]["role"] == "user" and isinstance(messages[-1]["content"], list):
        messages[-1]["content"] = list(messages[-1]["content"]) + [{"type": "text", "text": said}]
    else:
        messages.append({"role": "user", "content": said})
    reply = ""
    try:
        import anthropic
    except ImportError:
        del messages[start:]
        return "The Claude SDK is not installed: pip install atjte[backtester]"
    try:
        client = client or _client()
        for _ in range(MAX_STEPS):
            response = client.beta.messages.create(
                model=settings.model, max_tokens=16000, system=_system(),
                tools=actions.tools_for_claude(), messages=messages,
                output_config={"effort": settings.effort},
                cache_control={"type": "ephemeral"},
                betas=[FALLBACK_BETA], fallbacks="default")
            if response.stop_reason == "refusal":
                reply = "I can't help with that one."
                messages.append({"role": "assistant", "content": [{"type": "text", "text": reply}]})
                break
            messages.append({"role": "assistant", "content": _dump(response.content)})
            calls = [b for b in response.content if getattr(b, "type", "") == "tool_use"]
            reply = _text(response.content) or reply
            if response.stop_reason != "tool_use" or not calls:
                break
            results = []
            for call in calls:
                args = dict(call.input or {})
                say("step", f"{call.name} {json.dumps(args, default=str)[:160]}")
                result = redact.deep(actions.run(call.name, args, ctx))
                if result.get("status") == "error":
                    say("step", f"  ✗ {result.get('message')}")
                results.append({"type": "tool_result", "tool_use_id": call.id,
                                "content": json.dumps(result, default=str)[:60000],
                                "is_error": result.get("status") == "error"})
            messages.append({"role": "user", "content": results})
        else:
            reply = reply or "That took too many steps; please ask again more simply."
    except anthropic.APIError as exc:
        reply = _api_error(exc)
        del messages[start:]
    except TypeError as exc:                 # the SDK: no credentials at all
        if "auth" not in str(exc).lower():
            raise
        reply = ("No Claude API key is set: add one on the Settings tab "
                 "(or run `ant auth login`).")
        del messages[start:]
    reply = redact.reply(reply) or "Done."
    return reply
