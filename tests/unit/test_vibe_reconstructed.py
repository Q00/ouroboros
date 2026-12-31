"""Vibe resume across independently constructed runtimes."""

import json
import re
import sys

import pytest

from ouroboros.orchestrator.adapter import RuntimeHandle
from ouroboros.orchestrator.runtime_drift import DRIFT_EPOCH_METADATA_KEY
from ouroboros.orchestrator.runtime_factory import create_agent_runtime

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX executable fixture")


def _install(path, version):
    path.with_suffix(".version").write_text(f"vibe {version}")
    path.write_text(f"""#!{sys.executable}
import json, sys
from pathlib import Path
if sys.argv[1:] == ["--version"]:
    print(Path(__file__).with_suffix(".version").read_text())
    sys.exit(0)
prompt = sys.stdin.read()
if prompt == "delayed":
    print(json.dumps(dict(type="message", role="assistant",
                          content=[dict(type="text", text="started")])))
args = [arg for arg in sys.argv if arg.startswith(("--model", "--resume"))]
if prompt == "context":
    args += [str(Path.cwd()), sys.argv[sys.argv.index("--approval-policy") + 1]]
print(json.dumps(dict(type="message", role="assistant", sessionId="session-{version}",
                      content=[dict(type="text", text=json.dumps(args))])))
""")
    path.chmod(0o700)


def _runtime(path):
    return create_agent_runtime(backend="vibe", cli_path=path, cwd=path.parent, model="fixture")


async def _turn(runtime, **kwargs):
    messages = [m async for m in runtime.execute_task("task", **kwargs)]
    result = messages[-1]
    assert result.is_final and not result.is_error, result.content
    assert result.resume_handle.native_session_id == result.data["session_id"]
    return json.loads(result.content), result.resume_handle


@pytest.mark.parametrize("persist", [False, True], ids=["live", "serialized"])
@pytest.mark.parametrize("changed", [True, False], ids=["changed", "unchanged"])
async def test_vibe_resume_across_runtimes(tmp_path, changed, persist):
    exe = tmp_path / "vibe"
    _install(exe, 1)
    first = _runtime(exe)
    args, handle = await _turn(first)
    assert args == ["--model=fixture"]
    assert handle.backend == "vibe_cli" and handle.native_session_id == "session-1"
    if persist:
        restored = RuntimeHandle.from_dict(json.loads(json.dumps(handle.to_session_state_dict())))
        assert restored == handle
        handle = restored
    if changed:
        _install(exe, 2)

    second = _runtime(exe)
    assert second is not first
    args, next_handle = await _turn(second, resume_handle=handle)
    assert args == (["--model=fixture"] if changed else ["--resume=session-1"])
    expected_id = "session-2" if changed else "session-1"
    assert next_handle.native_session_id == expected_id
    assert handle.native_session_id == "session-1"
    args, _ = await _turn(second, resume_handle=next_handle)
    assert args == [f"--resume={expected_id}"]


async def test_vibe_version_change_with_reused_session_id(tmp_path):
    exe = tmp_path / "vibe"
    _install(exe, 1)
    _, original = await _turn(_runtime(exe))
    # A launcher can report a new version without changing its own bytes.
    exe.with_suffix(".version").write_text("vibe 2")
    restarted = _runtime(exe)
    args, fresh = await _turn(restarted, resume_handle=original)
    assert args == ["--model=fixture"]
    assert fresh.native_session_id == original.native_session_id
    assert re.fullmatch(r"[0-9a-f]{64}", fresh.metadata["vibe_cli_executable_fingerprint"])
    args, _ = await _turn(restarted, resume_handle=fresh)
    assert args == ["--resume=session-1"]


async def test_vibe_resume_after_local_retirement(tmp_path):
    exe = tmp_path / "vibe"
    _install(exe, 1)
    runtime = _runtime(exe)
    _, original = await _turn(runtime)
    exe.with_suffix(".version").write_text("vibe 2")
    args, _ = await _turn(runtime, resume_handle=original)
    assert args == ["--model=fixture"]
    exe.with_suffix(".version").write_text("vibe 1")
    args, fresh = await _turn(runtime, resume_handle=original)
    assert args == ["--model=fixture"]
    args, _ = await _turn(runtime, resume_handle=original)
    assert args == ["--model=fixture"]
    args, _ = await _turn(runtime, resume_session_id="session-1")
    assert args == ["--model=fixture"]
    args, _ = await _turn(runtime, resume_handle=fresh)
    assert args == ["--resume=session-1"]
    args, _ = await _turn(_runtime(exe), resume_handle=fresh)
    assert args == ["--resume=session-1"]


@pytest.mark.parametrize("source", ["explicit-id", "legacy-handle"])
async def test_vibe_explicit_resume(tmp_path, source):
    exe = tmp_path / "vibe"
    _install(exe, 1)
    runtime = _runtime(exe)
    if source == "explicit-id":
        args, handle = await _turn(runtime, resume_session_id="session-1")
    else:
        legacy = RuntimeHandle(
            backend="vibe",
            native_session_id="session-1",
            metadata={DRIFT_EPOCH_METADATA_KEY: 0},
        )
        args, handle = await _turn(runtime, resume_handle=legacy)
        assert legacy.metadata == {DRIFT_EPOCH_METADATA_KEY: 0}
    assert args == ["--resume=session-1"]
    _install(exe, 2)
    # The executable changed even though the reported version stayed the same.
    exe.with_suffix(".version").write_text("vibe 1")
    args, _ = await _turn(_runtime(exe), resume_handle=handle)
    assert args == ["--model=fixture"]


async def test_vibe_delayed_session_after_executable_change(tmp_path):
    exe = tmp_path / "vibe"
    _install(exe, 1)
    runtime = _runtime(exe)
    stream = runtime.execute_task("delayed")
    assert (await anext(stream)).resume_handle is None
    _install(exe, 2)
    await _turn(runtime)
    result = [m async for m in stream][-1]
    assert not result.is_error and result.data["session_id"] == "session-1"
    args, _ = await _turn(_runtime(exe), resume_handle=result.resume_handle)
    assert args == ["--model=fixture"]


@pytest.mark.parametrize("source", ["live", "serialized", "local"])
@pytest.mark.parametrize("changed", [True, False])
async def test_worker_reports_current_workspace_and_policy(tmp_path, source, changed):
    exe = tmp_path / "vibe"
    _install(exe, 1)
    first = create_agent_runtime(
        backend="vibe", cli_path=exe, cwd=tmp_path, permission_mode="default"
    )
    if source == "local":
        previous = (
            (await first.execute_task_to_result("ooo idk Explain retries")).unwrap().resume_handle
        )
        assert previous.native_session_id is None
    else:
        _, previous = await _turn(first)
    saved = previous.to_session_state_dict()
    handle = RuntimeHandle.from_dict(saved) if source == "serialized" else previous
    before = await handle.observe()
    if changed:
        _install(exe, 2)
    cwd = tmp_path / "other"
    cwd.mkdir()
    worker = create_agent_runtime(
        backend="vibe", cli_path=exe, cwd=cwd, permission_mode="acceptEdits", model="fixture"
    )
    selection = "--model=fixture" if changed or source == "local" else "--resume=session-1"
    async for message in worker.execute_task("context", resume_handle=handle):
        current = message.resume_handle
        for state in (current.snapshot(), await current.observe(), current.to_session_state_dict()):
            assert (state["cwd"], state["approval_mode"]) == (str(cwd.resolve()), "acceptEdits")
        if message.is_final:
            assert not message.is_error
            assert json.loads(message.content) == [selection, str(cwd.resolve()), "accept-edits"]
    assert message.is_final
    assert handle.to_session_state_dict() == saved
    assert await handle.observe() == before
