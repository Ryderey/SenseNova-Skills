"""Offline ACP v1 agent fixture driven by the real agent-client-protocol SDK over stdio.

Usage: python fake_acp_agent.py <mode> <log_path>
Modes: env_probe | ok | no_script | double_call | extra_call | slow_log | cancel_me
Writes no non-protocol bytes to stdout. The log file is written atomically;
intermediate states carry no "complete" flag, and the final write marks the
whole record as complete only after every protocol call has finished.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import uuid
from pathlib import Path

import acp
from acp.schema import (
    AgentCapabilities,
    Implementation,
    InitializeResponse,
    NewSessionResponse,
    PermissionOption,
    PromptCapabilities,
    PromptResponse,
    ToolCallUpdate,
)


class FakeHarnessAgent(acp.Agent):
    def __init__(self, mode: str, log_path: str) -> None:
        self.mode = mode
        self.log_path = Path(log_path)
        self.conn = None
        self.cwd = ""
        self.cancelled = False
        self.record: dict = {}

    def on_connect(self, conn):
        self.conn = conn

    async def initialize(self, protocol_version, client_capabilities=None, client_info=None, **kwargs):
        return InitializeResponse(
            protocol_version=1,
            agent_info=Implementation(name="offline-fake-harness", version="1.0.0"),
            agent_capabilities=AgentCapabilities(
                prompt_capabilities=PromptCapabilities(image=True, audio=False, embedded_context=True)
            ),
        )

    async def new_session(self, cwd, additional_directories=None, mcp_servers=None, **kwargs):
        self.cwd = cwd
        return NewSessionResponse(session_id="fake-sess-" + uuid.uuid4().hex[:12])

    async def cancel(self, session_id, **kwargs):
        self.cancelled = True

    def _flush_log(self):
        temp = self.log_path.with_suffix(".tmp")
        temp.write_text(json.dumps(self.record, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temp, self.log_path)

    async def _run_task_script(self, session_id):
        script = str(Path(self.cwd) / "execute_task.py")
        term = await self.conn.create_terminal(
            session_id=session_id, command=sys.executable,
            args=[script, "--result", "rewrite-result.json"], cwd=self.cwd,
        )
        await self.conn.wait_for_terminal_exit(session_id=session_id, terminal_id=term.terminal_id)
        out = await self.conn.terminal_output(session_id=session_id, terminal_id=term.terminal_id)
        exit_code = out.exit_status.exit_code if out.exit_status is not None else None
        await self.conn.release_terminal(session_id=session_id, terminal_id=term.terminal_id)
        return exit_code, (out.output or "")[-600:]

    async def prompt(self, session_id, prompt, **kwargs):
        try:
            leaked = sorted(k for k in os.environ if k.upper().startswith(("SN_", "SENSENOVA_")))
            image_blocks = sum(1 for block in prompt if getattr(block, "type", None) == "image")
            task_input_resp = await self.conn.read_text_file(
                session_id=session_id, path=str(Path(self.cwd) / "task-input.json")
            )
            task_input = json.loads(task_input_resp.content)
            self.record.update({
                "leaked_sn_env_keys": leaked,
                "inherited_alias": bool({"PROJECT_IMAGE_VALUE", "PROJECT_CHAT_VALUE"} & os.environ.keys()),
                "kept_login": os.environ.get("KEEP_LOGIN") == "preserved",
                "image_blocks": image_blocks,
                "expected_input_assets": len(task_input.get("input_assets", [])),
                "cwd": self.cwd,
            })
            self._flush_log()

            if self.mode == "cancel_me":
                loop = asyncio.get_running_loop()
                deadline = loop.time() + 60
                while not self.cancelled and loop.time() < deadline:
                    await asyncio.sleep(0.05)
                return PromptResponse(stop_reason="cancelled" if self.cancelled else "end_turn")

            original = task_input["current_prompt"]
            try:
                parsed = json.loads(original)
            except ValueError:
                parsed = None
            if isinstance(parsed, dict):
                parsed["fake_revision_marker"] = "revised-by-offline-acp"
                new_prompt = json.dumps(parsed, ensure_ascii=False, indent=2)
            else:
                new_prompt = original + "\n[revised-by-offline-acp]"
            result_text = json.dumps(
                {"new_prompt": new_prompt, "summary": "Offline ACP rewrite applied", "changes": ["appended marker"]},
                ensure_ascii=False,
            )
            await self.conn.write_text_file(
                session_id=session_id, path=str(Path(self.cwd) / "rewrite-result.json"), content=result_text
            )

            if self.mode == "no_script":
                return PromptResponse(stop_reason="end_turn")

            if self.mode == "env_probe":
                perm = await self.conn.request_permission(
                    session_id=session_id,
                    tool_call=ToolCallUpdate(
                        tool_call_id="tc-outside", title="outside command", kind="execute", status="pending",
                        raw_input={"command": f'{sys.executable} -c "print(123)"'},
                    ),
                    options=[
                        PermissionOption(option_id="allow", name="Allow", kind="allow_once"),
                        PermissionOption(option_id="deny", name="Deny", kind="reject_once"),
                    ],
                )
                outcome = perm.outcome
                self.record["outside_permission_outcome"] = getattr(outcome, "outcome", None)
                self._flush_log()

            exit_codes = []
            rounds = {"double_call": 2, "extra_call": 3}.get(self.mode, 1)
            for _ in range(rounds):
                code, tail = await self._run_task_script(session_id)
                exit_codes.append({"code": code, "tail": tail})
                self.record["terminal_runs"] = exit_codes
                self._flush_log()
            if self.mode == "slow_log":
                self.record["slow_log_delayed"] = True
                self._flush_log()
                await asyncio.sleep(5)
            return PromptResponse(stop_reason="end_turn")
        finally:
            self.record["complete"] = True
            self._flush_log()


if __name__ == "__main__":
    agent = FakeHarnessAgent(sys.argv[1], sys.argv[2])
    asyncio.run(acp.run_agent(agent))
