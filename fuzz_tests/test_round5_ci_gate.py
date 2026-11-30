from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import tarfile

import pytest

import ouroboros.cloud.bundle as bundle_module
from ouroboros.cloud.bundle import export_bundle
from ouroboros.cloud.driver import CloudDriver
from ouroboros.events.base import BaseEvent
from ouroboros.runtime.child_env import OUROBOROS_DEPTH_ENV_KEY, build_child_env
from ouroboros.runtime.controls import RuntimeControls
from ouroboros.runtime.watchdog import Watchdog


def test_export_rejects_final_symlink_without_touching_target(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    CloudDriver(source).init()
    target = tmp_path / "outside.tar.gz"
    target.write_bytes(b"keep")
    destination = tmp_path / "bundle.tar.gz"
    destination.symlink_to(target)

    with pytest.raises(ValueError, match="destination must be a regular file"):
        export_bundle(source, destination)

    assert destination.is_symlink()
    assert target.read_bytes() == b"keep"


def test_manifest_rejects_numeric_coercion_in_size_metadata() -> None:
    payload = b"x"
    manifest = {
        "format": 2,
        "files": {
            "payload": {
                "sha256": bundle_module._checksum(payload),
                "size": 1.0,
            }
        },
    }

    with pytest.raises(ValueError, match="manifest is corrupted"):
        bundle_module._verify_manifest(manifest, {"payload": payload})


def test_bundle_rejects_negative_member_size_before_reading(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    info = tarfile.TarInfo("bootstrap.sh")
    info.size = -1

    class _Archive:
        def __enter__(self) -> _Archive:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def next(self) -> tarfile.TarInfo | None:
            if hasattr(self, "seen"):
                return None
            self.seen = True
            return info

        def extractfile(self, _member: tarfile.TarInfo) -> None:
            raise AssertionError("negative member must be rejected before extraction")

    monkeypatch.setattr(bundle_module.tarfile, "open", lambda *_args, **_kwargs: _Archive())

    with pytest.raises(ValueError, match="unsupported or unsafe"):
        bundle_module._read_and_validate_bundle(Path("ignored.tar.gz"))


def test_plan_rejects_string_as_sequence_of_commands(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="plan steps"):
        CloudDriver(tmp_path).plan("true")  # type: ignore[arg-type]


def test_post_build_hook_cannot_reset_recursion_guard() -> None:
    def reset_guard(child: dict[str, str]) -> None:
        child[OUROBOROS_DEPTH_ENV_KEY] = "-100"

    child = build_child_env(
        base_env={OUROBOROS_DEPTH_ENV_KEY: "4"},
        max_depth=5,
        depth_error_factory=RuntimeError,
        post_build=reset_guard,
    )

    assert child[OUROBOROS_DEPTH_ENV_KEY] == "5"


class _SlowAppender:
    def __init__(self) -> None:
        self.events: list[BaseEvent] = []
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def append(self, event: BaseEvent) -> None:
        self.started.set()
        await self.release.wait()
        self.events.append(event)

    async def query_events(
        self,
        aggregate_id: str | None = None,
        event_type: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[BaseEvent]:
        del offset
        return [
            event
            for event in self.events
            if (aggregate_id is None or event.aggregate_id == aggregate_id)
            and (event_type is None or event.type == event_type)
        ][:limit]


@pytest.mark.asyncio
async def test_watchdog_concurrent_checks_append_one_event() -> None:
    started = datetime(2026, 11, 30, 0, 0, tzinfo=UTC)
    appender = _SlowAppender()
    watchdog = Watchdog(
        RuntimeControls(session_wall_clock_seconds=1),
        appender,
        now=lambda: started + timedelta(seconds=2),
    )

    first = asyncio.create_task(watchdog.check(session_id="race", session_started_at=started))
    await appender.started.wait()
    second = asyncio.create_task(watchdog.check(session_id="race", session_started_at=started))
    await asyncio.sleep(0)
    assert not second.done()
    appender.release.set()

    results = await asyncio.gather(first, second)

    assert sum(result is not None for result in results) == 1
    assert len(appender.events) == 1


def test_round5_state_is_json_serializable(tmp_path: Path) -> None:
    driver = CloudDriver(tmp_path)
    driver.plan(["true"])
    driver.next()
    driver.record_evidence("round5", {"status": "ok"})
    json.loads(driver.store.path.read_text(encoding="utf-8"))
