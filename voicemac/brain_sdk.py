"""Brain A (default): Claude through the Claude Agent SDK, signed in with your own Claude subscription.

No API key. The SDK runs the unmodified Claude Code engine on your Mac with your own Claude Code
sign-in, so usage counts against your plan's limits (shared with your other Claude apps).

Speed choices:
- One long-lived session, so the engine starts once, not on every command.
- A short custom system prompt instead of Claude Code's large default one.
- No built-in tools (no Bash, no file editing): only our five Mac tools, which run in this process.
- Haiku-class model at low effort by default. Say "--model sonnet" for harder tasks.
"""
from __future__ import annotations

import asyncio
from typing import Callable

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    ResultMessage,
    TextBlock,
    ToolUseBlock,
    create_sdk_mcp_server,
    tool,
)

from .prompt import SYSTEM_PROMPT
from .tools import TOOL_SPECS, Toolbox, describe_call

SERVER = "mac"


def make_tools(toolbox: Toolbox) -> list:
    def make(spec):
        @tool(spec["name"], spec["description"], spec["input_schema"])
        async def handler(args):
            # AX calls and confirmation dialogs block, so run them off the event loop.
            content, is_err = await asyncio.to_thread(toolbox.call, spec["name"], args)
            out = {"content": content}
            if is_err:
                out["is_error"] = True
            return out
        return handler

    return [make(s) for s in TOOL_SPECS]


def build_server(toolbox: Toolbox):
    return create_sdk_mcp_server(name=SERVER, version="0.1.0", tools=make_tools(toolbox))


class SdkBrain:
    name = "max-plan (Claude Agent SDK)"

    def __init__(self, toolbox: Toolbox, model: str = "claude-haiku-5-5", effort: str = "low",
                 on_event: Callable[[str], None] = print, refresh_every: int = 12) -> None:
        self.toolbox, self.model, self.effort, self.on_event = toolbox, model, effort, on_event
        self.refresh_every = refresh_every  # start a fresh session every N commands to keep it small
        self.client: ClaudeSDKClient | None = None
        self.commands = 0

    def _options(self) -> ClaudeAgentOptions:
        return ClaudeAgentOptions(
            model=self.model,
            effort=self.effort,
            system_prompt=SYSTEM_PROMPT,
            tools=[],                      # no built-in Claude Code tools at all
            mcp_servers={SERVER: build_server(self.toolbox)},
            allowed_tools=[f"mcp__{SERVER}__{s['name']}" for s in TOOL_SPECS],
            permission_mode="dontAsk",     # anything not allowed above is denied
            setting_sources=[],            # ignore your CLAUDE.md, hooks and other settings
            max_turns=25,
            max_buffer_size=16 * 1024 * 1024,  # room for screenshots (default is 1 MB)
        )

    async def start(self) -> None:
        self.client = ClaudeSDKClient(options=self._options())
        await self.client.connect()

    async def run(self, command: str) -> str:
        if self.client is None:
            await self.start()
        if self.commands and self.commands % self.refresh_every == 0:
            await self.close()
            await self.start()
        self.commands += 1
        assert self.client is not None
        try:
            return await self._run(command)
        except Exception:
            # A broken session can't be reused: start a fresh one on the next command.
            await self.close()
            raise

    async def _run(self, command: str) -> str:
        assert self.client is not None
        await self.client.query(command)
        final, spoken = "", []
        async for msg in self.client.receive_response():
            if isinstance(msg, AssistantMessage):
                for block in msg.content:
                    if isinstance(block, ToolUseBlock):
                        self.on_event(describe_call(block.name.split("__")[-1], block.input or {}))
                    elif isinstance(block, TextBlock) and block.text.strip():
                        spoken.append(block.text.strip())
            elif isinstance(msg, ResultMessage):
                if msg.is_error:
                    final = msg.result or f"That didn't finish ({msg.subtype})."
                else:
                    final = msg.result or (spoken[-1] if spoken else "Done.")
        return final or (spoken[-1] if spoken else "Done.")

    async def interrupt(self) -> None:
        if self.client is not None:
            try:
                await self.client.interrupt()
            except Exception:
                pass

    async def close(self) -> None:
        if self.client is not None:
            try:
                await self.client.disconnect()
            except Exception:
                pass
            finally:
                self.client = None


def short(obj, n: int = 120) -> str:
    s = str(obj)
    return s if len(s) <= n else s[: n - 1] + "…"
