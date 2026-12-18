"""Bounded subprocess regressions for the original durable VM receipt lock protocol."""

from __future__ import annotations

from pathlib import Path
import subprocess
import sys
import textwrap

import pytest


@pytest.mark.parametrize(
    "scenario",
    [
        "distinct-resumes",
        "claim-during-resume",
        "store-during-resume",
        "cancel-claim",
        "cancel-store",
        "timeout-claim",
        "timeout-store",
        "cancel-resume",
        "timeout-resume",
        "cancel-owner",
        "legacy-owner",
    ],
)
def test_receipt_lock_contention_keeps_event_loop_responsive(tmp_path: Path, scenario: str) -> None:
    probe = textwrap.dedent(
        r"""
        import asyncio
        from pathlib import Path
        import subprocess
        import sys
        from ouroboros.integrations.vm_agent_runtime import (
            JsonVMReceiptStore, VMPersonalAgentRuntime, VMRuntimeError, VMWorkspaceMapper,
        )

        class Transport:
            def __init__(self):
                self.started = asyncio.Event()
                self.release = asyncio.Event()
                self.fresh_started = asyncio.Event()
                self.fresh_release = asyncio.Event()
                self.calls = {}
                self.active = self.max_active = 0

            async def execute(self, request):
                key = request.dispatch_id
                self.calls[key] = self.calls.get(key, 0) + 1
                if key in ("a", "b"):
                    return {"status": "running", "execution_id": key}
                if key == "fresh":
                    self.fresh_started.set()
                    await self.fresh_release.wait()
                return {"status": "completed", "exit_code": 0}

            async def resume(self, request, execution_id):
                self.active += 1
                self.max_active = max(self.max_active, self.active)
                self.started.set()
                try:
                    await self.release.wait()
                    return {"status": "completed", "exit_code": 0}
                finally:
                    self.active -= 1

        async def main():
            root, scenario = Path(sys.argv[1]), sys.argv[2]
            transport = Transport()
            store = JsonVMReceiptStore(root / "receipts")
            runtime = VMPersonalAgentRuntime(
                transport, workspace=VMWorkspaceMapper(root, "/workspace"),
                receipt_store=store,
            )
            for key in ("a", "b"):
                await runtime.execute_command(
                    "verify", dispatch_id=key, session_id="s",
                    timeout_seconds=0.03 if key == "b" and scenario == "timeout-resume" else 1,
                )
            descriptors = Path("/proc/self/fd")
            descriptor_count = len(list(descriptors.iterdir())) if descriptors.is_dir() else None
            fresh = None
            if "store" in scenario or scenario == "legacy-owner":
                fresh = asyncio.create_task(runtime.execute_command(
                    "verify", dispatch_id="fresh", session_id="s",
                    timeout_seconds=0.1 if scenario == "timeout-store" else 1,
                ))
                await transport.fresh_started.wait()
            holder = None
            if scenario == "legacy-owner":
                legacy = (
                    "import sys\nfrom pathlib import Path\n"
                    "from ouroboros.core.file_lock import file_lock\n"
                    "with file_lock(Path(sys.argv[1]), stable_parent_authority=True):\n"
                    " print('held', flush=True)\n sys.stdin.readline()\n"
                )
                holder = subprocess.Popen(
                    [sys.executable, "-c", legacy, str(store._path("legacy"))],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                )
                assert holder.stdout.readline().strip() == "held"
            owner = asyncio.create_task(runtime.resume_dispatch("a", session_id="s"))
            if holder is None:
                await transport.started.wait()
            contender = fresh
            if scenario in ("distinct-resumes", "cancel-resume", "timeout-resume"):
                contender = asyncio.create_task(runtime.resume_dispatch("b", session_id="s"))
            elif fresh is None or scenario == "legacy-owner":
                contender = asyncio.create_task(runtime.execute_command(
                    "verify", dispatch_id="new", session_id="s",
                    timeout_seconds=0.03 if scenario == "timeout-claim" else 1,
                ))
            if fresh is not None:
                transport.fresh_release.set()
            # This heartbeat cannot run when a synchronous flock blocks the loop.
            await asyncio.sleep(0.02)
            if scenario == "cancel-owner":
                owner.cancel()
                try:
                    await owner
                    raise AssertionError("owner cancellation was swallowed")
                except asyncio.CancelledError:
                    pass
                assert store.get("s:a").status == "disconnected"
                assert store.get("s:a").execution_id == "a"
            elif scenario.startswith("cancel-"):
                contender.cancel()
                try:
                    await contender
                    raise AssertionError("cancellation was swallowed")
                except asyncio.CancelledError:
                    pass
            elif scenario.startswith("timeout-"):
                try:
                    await contender
                    raise AssertionError("lock acquisition was unbounded")
                except VMRuntimeError as exc:
                    assert "lock acquisition timed out" in str(exc)
            if scenario != "cancel-owner":
                assert not owner.done()
            if holder is not None:
                holder.stdin.write("release\n")
                holder.stdin.flush()
                holder.communicate(timeout=2)
                assert holder.returncode == 0
            transport.release.set()
            if scenario != "cancel-owner":
                assert (await asyncio.wait_for(owner, 1)).status == "completed"
            if scenario == "cancel-owner" or not scenario.startswith(("cancel-", "timeout-")):
                assert (await asyncio.wait_for(contender, 1)).status == "completed"
            if scenario == "cancel-owner":
                recovered = await runtime.resume_dispatch("a", session_id="s")
                assert recovered.status == "completed"
                assert transport.calls["a"] == 1
            if fresh is not None and fresh is not contender:
                assert (await asyncio.wait_for(fresh, 1)).status == "completed"
            if scenario == "distinct-resumes":
                assert transport.max_active == 1  # Retain original directory-wide serialization.
            if scenario in ("cancel-claim", "timeout-claim"):
                assert store.get("s:new") is None
                assert transport.calls.get("new", 0) == 0
            if scenario in ("cancel-store", "timeout-store"):
                recovered = await runtime.execute_command(
                    "verify", dispatch_id="fresh", session_id="s",
                    timeout_seconds=0.1 if scenario == "timeout-store" else 1,
                )
                assert recovered.status == "recovery_required"
                assert transport.calls["fresh"] == 1
            assert runtime.resource_snapshot.active_executions == 0
            assert runtime.resource_snapshot.queued_executions == 0
            assert not list(store.directory.glob(".receipt-*.tmp"))
            assert not (store.directory / ".resume-locks").exists()
            if descriptor_count is not None:
                assert len(list(descriptors.iterdir())) == descriptor_count

        asyncio.run(main())
        """
    )
    result = subprocess.run(
        [sys.executable, "-c", probe, str(tmp_path), scenario],
        capture_output=True,
        text=True,
        timeout=8,
        check=False,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.asyncio
async def test_legacy_receipt_store_hooks_keep_their_original_protocol(tmp_path: Path) -> None:
    from contextlib import contextmanager
    from typing import Any

    from ouroboros.integrations.vm_agent_runtime import (
        VMPersonalAgentRuntime,
        VMWorkspaceMapper,
    )

    events: list[str] = []

    class LegacyStore:
        def __init__(self):
            self.receipts: dict[str, Any] = {}

        def get(self, key):
            return self.receipts.get(key)

        def put(self, receipt):
            self.receipts[receipt.idempotency_key] = receipt

        @contextmanager
        def execution_lock(self, key):
            events.append(f"enter:{key}")
            try:
                yield
            finally:
                events.append(f"exit:{key}")

    class Transport:
        async def execute(self, request):
            events.append("execute")
            return {"status": "running", "execution_id": "accepted"}

        async def resume(self, request, execution_id):
            events.append(f"resume:{execution_id}")
            return {"status": "completed", "exit_code": 0}

    store = LegacyStore()
    runtime = VMPersonalAgentRuntime(
        Transport(), workspace=VMWorkspaceMapper(tmp_path, "/workspace"), receipt_store=store
    )
    await runtime.execute_command("verify", dispatch_id="d", session_id="s")
    completed = await runtime.execute_command("verify", dispatch_id="d", session_id="s")

    assert completed.status == "completed"
    assert store.get("s:d") == completed
    assert events == ["execute", "enter:s:d", "resume:accepted", "exit:s:d"]
