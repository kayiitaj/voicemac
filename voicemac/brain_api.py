"""Brain B (optional): the Claude API directly, billed per use to your own API account.

Some Claude plans include monthly API credits; check your plan and Console billing before relying
on that. Set a spend limit in the Console if you want a hard cap.

Why bother: this path skips the Claude Code engine, so each step has less overhead and a smaller
prompt. It is the fastest option here.
Sign in on your Mac with `ant auth login` (or set ANTHROPIC_API_KEY); this code reads either.
"""
from __future__ import annotations

from typing import Callable

import anthropic

from .prompt import SYSTEM_PROMPT
from .tools import TOOL_SPECS, Toolbox, describe_call

MAX_TURNS = 25
KEEP_COMMANDS = 3  # remember the last few commands as plain text, not their screen dumps


def to_api_content(blocks: list[dict]) -> list[dict]:
    out = []
    for b in blocks:
        if b["type"] == "image":
            out.append({"type": "image", "source": {"type": "base64", "media_type": b["mimeType"],
                                                    "data": b["data"]}})
        else:
            out.append({"type": "text", "text": b["text"]})
    return out


class ApiBrain:
    name = "Claude API"

    def __init__(self, toolbox: Toolbox, model: str = "claude-haiku-5-5", effort: str = "low",
                 on_event: Callable[[str], None] = print, client: anthropic.Anthropic | None = None):
        self.toolbox, self.model, self.effort, self.on_event = toolbox, model, effort, on_event
        self.client = client or anthropic.Anthropic()
        self.tools = [{k: s[k] for k in ("name", "description", "input_schema")} for s in TOOL_SPECS]
        self.history: list[tuple[str, str]] = []  # (command, reply)
        self.usage = {"input": 0, "cached": 0, "output": 0}
        self._interrupted = False

    async def start(self) -> None:
        pass

    async def interrupt(self) -> None:
        self._interrupted = True

    async def close(self) -> None:
        pass

    async def run(self, command: str) -> str:
        import asyncio
        return await asyncio.to_thread(self._run_sync, command)

    def _run_sync(self, command: str) -> str:
        self._interrupted = False
        recent = "\n".join(f"- They said: {c} | You did: {r}" for c, r in self.history[-KEEP_COMMANDS:])
        first = (f"Recent commands, for context:\n{recent}\n\nNew request: {command}"
                 if recent else command)
        messages: list[dict] = [{"role": "user", "content": first}]
        reply = "Done."
        for _ in range(MAX_TURNS):
            if self._interrupted or self.toolbox.safety.stop_event.is_set():
                reply = "Stopped."
                break
            resp = self.client.messages.create(
                model=self.model,
                max_tokens=4096,
                system=SYSTEM_PROMPT,
                tools=self.tools,
                messages=messages,
                output_config={"effort": self.effort},
                cache_control={"type": "ephemeral"},
            )
            u = resp.usage
            self.usage["input"] += u.input_tokens + (u.cache_creation_input_tokens or 0)
            self.usage["cached"] += u.cache_read_input_tokens or 0
            self.usage["output"] += u.output_tokens
            if resp.stop_reason == "refusal":
                reply = "Claude declined that request."
                break
            messages.append({"role": "assistant", "content": resp.content})
            texts = [b.text for b in resp.content if b.type == "text" and b.text.strip()]
            if texts:
                reply = texts[-1].strip()
            calls = [b for b in resp.content if b.type == "tool_use"]
            if resp.stop_reason != "tool_use" or not calls:
                break
            results = []
            for c in calls:
                self.on_event(describe_call(c.name, c.input or {}))
                content, is_err = self.toolbox.call(c.name, c.input)
                results.append({"type": "tool_result", "tool_use_id": c.id,
                                "content": to_api_content(content), "is_error": is_err})
            messages.append({"role": "user", "content": results})  # all results in one message
        else:
            reply = "I stopped after too many steps."
        self.history.append((command.split("\n\n[")[0], reply))
        return reply

    def cost_usd(self) -> float:
        # Claude Haiku 5.5, prompts up to 100K tokens: $0.10 in, $0.125 5-min cache write,
        # $0.01 cache read, $0.50 out per million tokens (platform.claude.com/docs pricing).
        # Cache writes are counted at the base input rate here, so this is a slight underestimate.
        if not self.model.startswith("claude-haiku-5-5"):
            return float("nan")
        return (self.usage["input"] * 0.10 + self.usage["cached"] * 0.01
                + self.usage["output"] * 0.50) / 1e6
