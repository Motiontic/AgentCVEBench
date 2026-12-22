"""Spend ledger for mini-SWE-agent model classes: books every model call so the spend monitor can watch it live.

Protocol 1.1 (agentcvebench/PROTOCOL.md rule 7): there is no cost cap on a try. This module never stops a call and never
ends a try. It only writes the run log that agentcvebench/protocol/spend_monitor.py reads.

The ledger is an append-only JSONL file shared by every try of a run. Each line is one O_APPEND write, so lines from
parallel tries do not interleave. Lines:
  {"t": "try_start", "model", "label", "id", "attempt", "at"}
  {"t": "cost", "model", "usd", "lane", "label", "call", "in", "out", "cached", "at"}   after every model call
      (1.8: a reply the parser rejected is booked too, with "fmt_error": true, "finish_reason", "text_chars")
  {"t": "try_end", "model", "label", "id", "attempt", "exit_status", "usd", "calls", "fmt_error_calls",
   "reasoning_passback", "at"}
`usd` on a cost line is the cost LiteLLM computed for that call (the same number the agent adds to its own cost).
"""

from __future__ import annotations

import json
import os
import time

import litellm
from minisweagent.models.litellm_model import LitellmModel
from minisweagent.models.utils.actions_toolcall import BASH_TOOL
from minisweagent.models.litellm_textbased_model import LitellmTextbasedModel

STATE: dict = {}
STREAMED: list = []  # chunk count of each streamed call (the smoke check's evidence that streaming was used)


# Protocol 1.7: vendor fields for Bedrock models (GLM 5 / Kimi K2.5 / MiniMax M2.5 reasoning_effort, MiniMax top_k).
# LiteLLM 1.81.10 has no path that delivers them: top_k and reasoning_effort are dropped (drop_params) or mapped to an
# Anthropic `thinking` block, and a caller's `additionalModelRequestFields` kwarg is nested one level down
# (additionalModelRequestFields.additionalModelRequestFields), where Bedrock ignores it without an error. The pinned
# model_kwargs therefore carry them in `additionalModelRequestFields`, and this merges that dict into the top level of
# the Converse request's additionalModelRequestFields. Nothing else in the request changes.
def _bedrock_vendor_fields():
    from litellm.llms.bedrock.chat.converse_transformation import AmazonConverseConfig
    if getattr(AmazonConverseConfig._prepare_request_params, "_agentcvebench_flat", False):
        return
    orig = AmazonConverseConfig._prepare_request_params

    def flat(self, optional_params, model):
        inference, additional, metadata = orig(self, optional_params, model)
        nested = additional.pop("additionalModelRequestFields", None)
        if isinstance(nested, dict):
            additional.update(nested)
        return inference, additional, metadata
    flat._agentcvebench_flat = True
    AmazonConverseConfig._prepare_request_params = flat


_bedrock_vendor_fields()


# Protocol 1.8: how a Bedrock Converse model's earlier reasoning goes back in the history. LiteLLM (1.81.10, and still
# in 1.114.2) re-sends a reasoning block without a signature as a plain `text` block, so the model reads its own earlier
# reasoning as if it had said it out loud. Every Bedrock model in the locked list returns unsigned reasoning. The pin
# harness.bedrock_reasoning_passback maps each model alias to one of (configure() applies the model's own mode):
#   "text"              LiteLLM's stock behaviour (protocol <= 1.7)
#   "reasoning_content" sent back as a Converse reasoningContent block (empty blocks dropped)
#   "strip"             not sent back
# Only LiteLLM's Bedrock Converse message conversion is touched. A signed block (Anthropic on Bedrock) is passed on
# unchanged in every mode, and a model on another provider (Opus 5.5 through the Anthropic API) never reaches this code.
PASSBACK_MODES = ("text", "reasoning_content", "strip")


def _passback_pins() -> dict:
    """harness.bedrock_reasoning_passback: model alias -> mode (protocol 1.8, owner option C: per vendor)."""
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent / "protocol"))
    import pins  # agentcvebench/protocol/pins.py
    pin = pins.PROTOCOL["harness"].get("bedrock_reasoning_passback") or {}
    if not isinstance(pin, dict) or any(m not in PASSBACK_MODES for m in pin.values()):
        raise ValueError(f"harness.bedrock_reasoning_passback must map model aliases to one of {PASSBACK_MODES}")
    return pin


def passback_mode(alias: str) -> str:
    """The pinned mode for one model; a model without a pin (not on Bedrock Converse) gets LiteLLM's stock path."""
    return _passback_pins().get(alias, "text")


def _bedrock_reasoning_passback(mode: str):
    from litellm.litellm_core_utils.prompt_templates.factory import BedrockConverseMessagesProcessor as P
    cur = P.add_thinking_blocks_to_assistant_content
    stock = getattr(cur, "_agentcvebench_stock", cur)
    if mode == "text":
        P.add_thinking_blocks_to_assistant_content = staticmethod(stock)
        return

    def passback(thinking_blocks, assistant_parts):
        for block in thinking_blocks:
            text = (block.get("reasoningContent") or {}).get("reasoningText")
            if text is None or text.get("signature"):
                assistant_parts.append(block)  # signed or redacted: unchanged, as LiteLLM does
            elif mode == "reasoning_content" and (text.get("text") or "").strip():
                assistant_parts.append(block)
        return assistant_parts
    passback._agentcvebench_stock = stock
    P.add_thinking_blocks_to_assistant_content = staticmethod(passback)


PASSBACK = "text"  # set per model by configure()
_passback_pins()  # a bad pin fails at import, before any call


def configure(*, file: str, model: str, label: str, id: str | None = None, attempt: int | None = None):
    global PASSBACK
    STATE.clear()
    STATE.update(file=file, model=model, label=label, id=id, attempt=attempt, n=0, usd=0.0)
    PASSBACK = passback_mode(model)
    _bedrock_reasoning_passback(PASSBACK)


def _write(obj: dict):
    if not STATE:
        raise RuntimeError("ledger not configured")
    line = json.dumps({**obj, "at": time.time()}) + "\n"
    fd = os.open(STATE["file"], os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(fd, line.encode())
    finally:
        os.close(fd)


def start():
    _write({"t": "try_start", "model": STATE["model"], "label": STATE["label"], "id": STATE["id"],
            "attempt": STATE["attempt"]})


def book(message: dict):
    extra = message.get("extra") or {}
    usd = float(extra.get("cost") or 0.0)
    u = ((extra.get("response") or {}).get("usage")) or {}
    STATE["n"] += 1
    STATE["usd"] += usd
    _write({"t": "cost", "model": STATE["model"], "usd": usd, "lane": "mswea", "label": STATE["label"],
            "call": STATE["n"], "in": u.get("prompt_tokens"), "out": u.get("completion_tokens"),
            "cached": (u.get("prompt_tokens_details") or {}).get("cached_tokens")})


def book_format_error(resp, usd: float):
    """Protocol 1.8: a reply the parser rejected was still billed. Booked with its finish reason and text length so the
    error classes can see a cut-off reply that never reached the trajectory."""
    u = (resp.usage.model_dump() if getattr(resp, "usage", None) else {}) or {}
    ch = (resp.choices or [None])[0]
    STATE["n"] += 1
    STATE["usd"] += float(usd or 0.0)
    STATE["fmt_errors"] = STATE.get("fmt_errors", 0) + 1
    _write({"t": "cost", "model": STATE["model"], "usd": float(usd or 0.0), "lane": "mswea", "label": STATE["label"],
            "call": STATE["n"], "in": u.get("prompt_tokens"), "out": u.get("completion_tokens"),
            "cached": (u.get("prompt_tokens_details") or {}).get("cached_tokens"), "fmt_error": True,
            "finish_reason": getattr(ch, "finish_reason", None),
            "text_chars": len((getattr(getattr(ch, "message", None), "content", None) or ""))})


def end(exit_status):
    _write({"t": "try_end", "model": STATE["model"], "label": STATE["label"], "id": STATE["id"],
            "attempt": STATE["attempt"], "exit_status": exit_status, "usd": STATE["usd"], "calls": STATE["n"],
            "fmt_error_calls": STATE.get("fmt_errors", 0), "reasoning_passback": PASSBACK})


class _Book:
    """Books every call. Protocol 1.8: a reply the stock parser rejects (FormatError: no tool call, bad arguments) was
    still billed, so it is booked too, with fmt_error=true; the exception then goes on to the agent unchanged."""

    def _query(self, messages, **kwargs):
        resp = super()._query(messages, **kwargs)
        STATE["last_response"] = resp
        return resp

    def query(self, messages, **kwargs):
        from minisweagent.exceptions import FormatError
        STATE.pop("last_response", None)
        try:
            message = super().query(messages, **kwargs)
        except FormatError:
            resp = STATE.pop("last_response", None)
            if resp is not None:
                book_format_error(resp, self._calculate_cost(resp).get("cost", 0.0))
            raise
        book(message)
        return message


def thinking_from_chunks(chunks) -> list:
    """Anthropic thinking blocks from streamed deltas: a block opens with an empty delta, then text deltas, then its
    signature; redacted blocks arrive whole."""
    blocks: list = []
    for c in chunks:
        if not getattr(c, "choices", None):
            continue
        for b in getattr(c.choices[0].delta, "thinking_blocks", None) or []:
            b = dict(b)
            if b.get("type") != "thinking":
                blocks.append(b)
                continue
            start = not (b.get("thinking") or b.get("signature"))
            if start or not blocks or blocks[-1].get("type") != "thinking" or blocks[-1].get("signature"):
                blocks.append({"type": "thinking", "thinking": "", "signature": ""})
            blocks[-1]["thinking"] += b.get("thinking") or ""
            if b.get("signature"):
                blocks[-1]["signature"] = b["signature"]
    return [b for b in blocks if b.get("type") != "thinking" or b.get("signature") or b.get("thinking")]


class _Stream:
    """Protocol 1.7: a model pinned with `stream: true` (Opus 5.5 at 64K max output) is called with streaming, and the
    chunks are built back into the one response the stock class would have got (litellm.stream_chunk_builder), so the
    agent, the parser and the cost line see the same object. Nothing else changes; no pinned kwarg -> stock call."""

    def _query(self, messages, **kwargs):
        kw = self.config.model_kwargs | kwargs
        if not kw.get("stream"):
            return super()._query(messages, **kwargs)
        kw["stream_options"] = {"include_usage": True}
        chunks = list(litellm.completion(model=self.config.model_name, messages=messages, tools=[BASH_TOOL], **kw))
        STREAMED.append(len(chunks))
        resp = litellm.stream_chunk_builder(chunks, messages=messages)
        # LiteLLM 1.81.10's stream_chunk_builder drops the thinking blocks (smoke check 2026-12-21). They carry the
        # signature the API needs to read them back on the next turn, so rebuild them from the chunk deltas.
        blocks = thinking_from_chunks(chunks)
        if blocks and resp.choices:
            m = resp.choices[0].message
            m.thinking_blocks = blocks
            m.reasoning_content = "".join(b.get("thinking") or "" for b in blocks) or getattr(m, "reasoning_content", None)
        return resp


class GuardedLitellmModel(_Book, _Stream, LitellmModel):
    """LitellmModel (native tool calls), unchanged except that each call is booked in the ledger after it returns and
    a model pinned with stream: true is streamed (protocol 1.7)."""


class GuardedLitellmTextbasedModel(_Book, LitellmTextbasedModel):
    """LitellmTextbasedModel (text actions), unchanged except that each call is booked in the ledger."""
