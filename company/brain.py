"""The Claude tool-use loop every agent runs on, tuned to spend as few tokens as possible."""

import json
import time

import anthropic

from . import config

_client = None
CACHE = {"type": "ephemeral"}


def client():
    global _client
    if _client is None:
        _client = anthropic.Anthropic(api_key=config.ANTHROPIC_API_KEY, max_retries=4)
    return _client


class Stop(Exception):
    """Raised by a tool to end the agent's turn (finish/submit/request_approval/verdict)."""


def _mark_last(messages):
    """Prompt caching: keep exactly one moving cache breakpoint on the newest user block.

    Each loop step resends the whole conversation. With a breakpoint on the newest block,
    everything before it is read from cache at a fraction of the normal input price.
    """
    for m in messages:
        if m["role"] == "user" and isinstance(m["content"], list):
            for b in m["content"]:
                if isinstance(b, dict):
                    b.pop("cache_control", None)
    last = messages[-1]
    if last["role"] == "user" and isinstance(last["content"], list) and last["content"]:
        last["content"][-1]["cache_control"] = CACHE


def billable(usage):
    """Tokens weighted by price: cache reads ~0.1x, cache writes ~1.25x, output ~5x input."""
    u = usage
    return int((u.input_tokens or 0)
               + 1.25 * (getattr(u, "cache_creation_input_tokens", 0) or 0)
               + 0.1 * (getattr(u, "cache_read_input_tokens", 0) or 0)
               + 5 * (u.output_tokens or 0))


def run(model, system, prompt, tools, handlers, on_step=lambda *a: None, max_iters=10, max_tokens=3000):
    """Run one agent turn. Returns (final_text, stats)."""
    messages = [{"role": "user", "content": [{"type": "text", "text": prompt}]}]
    sys_blocks = [{"type": "text", "text": system, "cache_control": CACHE}]
    tools = [dict(t) for t in tools]
    if tools:
        tools[-1]["cache_control"] = CACHE
    stats = {"billable": 0, "input": 0, "output": 0, "cache_read": 0, "tool_calls": 0, "steps": 0}
    final_text = ""
    for i in range(max_iters):
        on_step("thinking", None, i)
        _mark_last(messages)
        resp = client().messages.create(model=model, max_tokens=max_tokens, system=sys_blocks, tools=tools, messages=messages)
        u = resp.usage
        stats["billable"] += billable(u)
        stats["input"] += u.input_tokens or 0
        stats["output"] += u.output_tokens or 0
        stats["cache_read"] += getattr(u, "cache_read_input_tokens", 0) or 0
        stats["steps"] += 1
        messages.append({"role": "assistant", "content": resp.content})
        text = "".join(b.text for b in resp.content if b.type == "text").strip()
        if text:
            final_text = text
        if resp.stop_reason == "pause_turn":
            continue
        if resp.stop_reason != "tool_use":
            break
        results, stop = [], False
        for block in resp.content:
            if block.type != "tool_use":
                continue
            stats["tool_calls"] += 1
            on_step("working", f"{block.name} {_args(block.input)}", i)
            try:
                fn = handlers.get(block.name)
                if fn is None:
                    raise ValueError(f"Tool {block.name} is not available to you")
                results.append({"type": "tool_result", "tool_use_id": block.id, "content": _text(fn(**(block.input or {})), getattr(fn, "max_chars", None))})
            except Stop as s:
                results.append({"type": "tool_result", "tool_use_id": block.id, "content": str(s) or "ok"})
                stop = True
            except Exception as e:
                results.append({"type": "tool_result", "tool_use_id": block.id, "content": f"ERROR: {e}", "is_error": True})
        messages.append({"role": "user", "content": results})
        if stop:
            break
        if i == max_iters - 2:
            messages[-1]["content"].append({"type": "text", "text": "Step limit almost reached. Hand in your result now."})
        time.sleep(0.2)
    return final_text, stats


def _text(out, lim=None):
    s = out if isinstance(out, str) else json.dumps(out, separators=(",", ":"), default=str)
    lim = lim or config.TOOL_RESULT_CHARS
    return s if len(s) <= lim else s[:lim] + "\n…[clipped]"


def _args(inp):
    if not inp:
        return ""
    s = str(next(iter(inp.values()))).replace("\n", " ")
    return s[:60] + ("…" if len(s) > 60 else "")
