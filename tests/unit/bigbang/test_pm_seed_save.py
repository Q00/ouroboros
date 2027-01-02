"""Tests for PM Seed JSON persistence.

Verifies that PMSeed is saved as JSON at ~/.ouroboros/seeds/pm_seed_{id}.json
with correct naming, content roundtrip, and directory creation.
"""

from __future__ import annotations

import errno
import json
import os
from pathlib import Path
import stat
from typing import IO
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from ouroboros.bigbang.pm_interview import PMInterviewEngine
from ouroboros.bigbang.pm_seed import PMSeed, UserStory
from ouroboros.bigbang.question_classifier import QuestionClassifier


class _PartialWriteHandle:
    def __init__(self, handle: IO[str]) -> None:
        self._handle = handle

    def __enter__(self) -> _PartialWriteHandle:
        return self

    def __exit__(self, *args) -> None:
        self._handle.close()

    def write(self, content: str) -> int:
        _ = self._handle.write(content[:1])
        raise RuntimeError("interrupted write")

    def flush(self) -> None:
        self._handle.flush()

    def fileno(self) -> int:
        return self._handle.fileno()


def _make_engine(tmp_path: Path) -> PMInterviewEngine:
    """Create a minimal PMInterviewEngine for testing."""
    mock_adapter = MagicMock()
    mock_adapter.complete = AsyncMock()

    inner = MagicMock()
    inner.llm_adapter = mock_adapter
    inner.state_dir = tmp_path / "data"

    classifier = QuestionClassifier(llm_adapter=mock_adapter)

    return PMInterviewEngine(
        inner=inner,
        classifier=classifier,
        llm_adapter=mock_adapter,
    )


def _make_seed(pm_id: str = "pm_seed_abc123def456") -> PMSeed:
    """Create a sample PMSeed for testing."""
    return PMSeed(
        pm_id=pm_id,
        product_name="TaskFlow",
        goal="Task management for distributed teams",
        user_stories=(
            UserStory(persona="PM", action="create tasks", benefit="track progress"),
            UserStory(persona="Developer", action="update status", benefit="visibility"),
        ),
        constraints=("Must work offline", "Under 100ms latency"),
        success_criteria=("Create task in 10s", "99.9% uptime"),
        decide_later_items=(
            "What caching strategy?",
            "Which cloud provider?",
            "Database selection",
            "CI/CD pipeline",
        ),
        assumptions=("Users have internet for initial sync",),
        interview_id="interview_xyz",
        codebase_context="existing Flask app",
        brownfield_repos=({"path": "/code/app", "name": "app", "desc": "main"},),
    )


class TestPMSeedSaveJSON:
    """PM Seed saved as JSON at ~/.ouroboros/seeds/pm_seed_{id}.json."""

    @pytest.mark.parametrize("goal", ["A\x85B", "A\x85... B"])
    async def test_next_line_survives_dev_interview_handoff(
        self, tmp_path: Path, goal: str
    ) -> None:
        import yaml

        from ouroboros.bigbang.interview import InterviewEngine
        from ouroboros.core.initial_context import resolve_initial_context_input

        seed = PMSeed(product_name="Search", goal=goal, constraints=("Save\x85space",))
        path = _make_engine(tmp_path).save_pm_seed(seed, output_dir=tmp_path)

        context = resolve_initial_context_input(path.name, cwd=tmp_path)
        assert context.is_ok
        dev = InterviewEngine(state_dir=tmp_path / "dev")
        started = await dev.start_interview(context.value)
        assert started.is_ok
        assert yaml.safe_load(started.value.initial_context) == seed.to_dict()

    def test_filename_matches_pm_id(self, tmp_path: Path) -> None:
        """Saved file is named {pm_id}.json."""
        engine = _make_engine(tmp_path)
        seed = _make_seed(pm_id="pm_seed_abc123def456")

        filepath = engine.save_pm_seed(seed, output_dir=tmp_path / "seeds")

        assert filepath.name == "pm_seed_abc123def456.json"

    def test_file_saved_in_seeds_directory(self, tmp_path: Path) -> None:
        """File is saved inside the specified seeds directory."""
        engine = _make_engine(tmp_path)
        seed = _make_seed()
        seeds_dir = tmp_path / "seeds"

        filepath = engine.save_pm_seed(seed, output_dir=seeds_dir)

        assert filepath.parent == seeds_dir
        assert filepath.exists()

    def test_creates_directory_if_missing(self, tmp_path: Path) -> None:
        """Seeds directory is created automatically if it doesn't exist."""
        engine = _make_engine(tmp_path)
        seed = _make_seed()
        seeds_dir = tmp_path / "nonexistent" / "seeds"

        assert not seeds_dir.exists()

        filepath = engine.save_pm_seed(seed, output_dir=seeds_dir)

        assert seeds_dir.exists()
        assert filepath.exists()

    def test_preserves_existing_file_on_replace_failure(self, tmp_path: Path) -> None:
        engine = _make_engine(tmp_path)
        seed = _make_seed()
        seeds_dir = tmp_path / "seeds"
        seeds_dir.mkdir()
        saved_path = seeds_dir / f"{seed.pm_id}.json"
        saved_path.write_text("original\n", encoding="utf-8")

        with (
            patch("os.open", wraps=os.open) as mock_open,
            patch("os.fsync") as mock_fsync,
            patch("os.replace", side_effect=OSError("boom")),
        ):
            with pytest.raises(OSError):
                engine.save_pm_seed(seed, output_dir=seeds_dir)

        assert saved_path.read_text(encoding="utf-8") == "original\n"
        temp_creations = [call for call in mock_open.call_args_list if call.args[1] & os.O_EXCL]
        assert len(temp_creations) == 1
        assert Path(temp_creations[0].args[0]).parent == seeds_dir
        mock_fsync.assert_called_once()
        assert {path.name for path in seeds_dir.iterdir()} == {saved_path.name}

    def test_closes_raw_fd_when_fdopen_fails(self, tmp_path: Path) -> None:
        engine = _make_engine(tmp_path)
        seed = _make_seed()
        seeds_dir = tmp_path / "seeds"
        created_fds: list[int] = []
        created_paths: list[Path] = []
        real_open = os.open

        def _recording_open(path, flags, *args, **kwargs):
            fd = real_open(path, flags, *args, **kwargs)
            if flags & os.O_EXCL:
                created_fds.append(fd)
                created_paths.append(Path(path))
            return fd

        with (
            patch("os.open", side_effect=_recording_open),
            patch("os.fdopen", side_effect=RuntimeError("fdopen failed")),
            pytest.raises(RuntimeError, match="fdopen failed"),
        ):
            engine.save_pm_seed(seed, output_dir=seeds_dir)

        with pytest.raises(OSError):
            os.fstat(created_fds[0])
        assert not created_paths[0].exists()

    def test_removes_partial_temp_on_non_oserror_write(self, tmp_path: Path) -> None:
        engine = _make_engine(tmp_path)
        seed = _make_seed()
        seeds_dir = tmp_path / "seeds"
        seeds_dir.mkdir()
        saved_path = seeds_dir / f"{seed.pm_id}.json"
        saved_path.write_text("original\n", encoding="utf-8")
        real_fdopen = os.fdopen

        def _interrupting_fdopen(fd, *args, **kwargs):
            return _PartialWriteHandle(real_fdopen(fd, *args, **kwargs))

        with (
            patch("os.fdopen", side_effect=_interrupting_fdopen),
            pytest.raises(RuntimeError, match="interrupted write"),
        ):
            engine.save_pm_seed(seed, output_dir=seeds_dir)

        assert saved_path.read_text(encoding="utf-8") == "original\n"
        assert {path.name for path in seeds_dir.iterdir()} == {saved_path.name}

    def test_narrows_an_existing_readable_file_mode(self, tmp_path: Path) -> None:
        """A PM Seed left readable by an older version is narrowed, not kept.

        The mode is deliberately NOT preserved: the Seed carries whatever the
        PM confirmed during the interview, and preserving the previous mode
        would keep an older version's group-readable file readable forever.
        """
        engine = _make_engine(tmp_path)
        seed = _make_seed()
        seeds_dir = tmp_path / "seeds"
        seeds_dir.mkdir()
        saved_path = seeds_dir / f"{seed.pm_id}.json"
        saved_path.write_text("original\n", encoding="utf-8")
        saved_path.chmod(0o640)

        result = engine.save_pm_seed(seed, output_dir=seeds_dir)

        assert result == saved_path
        assert stat.S_IMODE(saved_path.stat().st_mode) == 0o600

    @pytest.mark.skipif(os.name != "posix", reason="directory fsync is POSIX-only")
    def test_fsyncs_file_and_parent_directory(self, tmp_path: Path) -> None:
        engine = _make_engine(tmp_path)
        seed = _make_seed()

        with patch("os.fsync", wraps=os.fsync) as mock_fsync:
            result = engine.save_pm_seed(seed, output_dir=tmp_path / "seeds")

        assert result.exists()
        assert mock_fsync.call_count == 2

    @pytest.mark.skipif(os.name != "posix", reason="directory fsync is POSIX-only")
    def test_allows_unsupported_directory_fsync(self, tmp_path: Path) -> None:
        engine = _make_engine(tmp_path)
        seed = _make_seed()

        with patch(
            "os.fsync",
            side_effect=(None, OSError(errno.ENOTSUP, "directory fsync unsupported")),
        ) as mock_fsync:
            result = engine.save_pm_seed(seed, output_dir=tmp_path / "seeds")

        assert result.exists()
        assert mock_fsync.call_count == 2

    @pytest.mark.skipif(os.name != "posix", reason="directory fsync is POSIX-only")
    def test_reports_success_when_post_replace_fsync_fails(self, tmp_path: Path) -> None:
        engine = _make_engine(tmp_path)
        seed = _make_seed()
        seeds_dir = tmp_path / "seeds"

        with patch(
            "os.fsync",
            side_effect=(None, OSError(errno.EIO, "directory fsync failed")),
        ) as mock_fsync:
            result = engine.save_pm_seed(seed, output_dir=seeds_dir)

        assert result.exists()
        assert json.loads(result.read_text(encoding="utf-8"))["pm_id"] == seed.pm_id
        assert mock_fsync.call_count == 2

    def test_default_output_dir_is_ouroboros_seeds(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Default output directory is ~/.ouroboros/seeds/."""
        fake_home = tmp_path / "fakehome"
        fake_home.mkdir()
        monkeypatch.setattr(Path, "home", staticmethod(lambda: fake_home))

        # Re-import to pick up patched home
        import ouroboros.bigbang.pm_interview as mod

        monkeypatch.setattr(mod, "_SEED_DIR", fake_home / ".ouroboros" / "seeds")

        engine = _make_engine(tmp_path)
        seed = _make_seed()

        filepath = engine.save_pm_seed(seed)

        expected_dir = fake_home / ".ouroboros" / "seeds"
        assert filepath.parent == expected_dir
        assert filepath.exists()

    def test_json_content_is_valid(self, tmp_path: Path) -> None:
        """Saved file contains valid JSON."""
        engine = _make_engine(tmp_path)
        seed = _make_seed()

        filepath = engine.save_pm_seed(seed, output_dir=tmp_path / "seeds")

        loaded = json.loads(filepath.read_text(encoding="utf-8"))
        assert isinstance(loaded, dict)

    def test_json_contains_all_fields(self, tmp_path: Path) -> None:
        """Saved JSON contains all PMSeed fields."""
        engine = _make_engine(tmp_path)
        seed = _make_seed()

        filepath = engine.save_pm_seed(seed, output_dir=tmp_path / "seeds")
        loaded = json.loads(filepath.read_text(encoding="utf-8"))

        assert loaded["pm_id"] == "pm_seed_abc123def456"
        assert loaded["product_name"] == "TaskFlow"
        assert loaded["goal"] == "Task management for distributed teams"
        assert len(loaded["user_stories"]) == 2
        assert loaded["user_stories"][0]["persona"] == "PM"
        assert loaded["constraints"] == ["Must work offline", "Under 100ms latency"]
        assert loaded["success_criteria"] == ["Create task in 10s", "99.9% uptime"]
        assert loaded["decide_later_items"] == [
            "What caching strategy?",
            "Which cloud provider?",
            "Database selection",
            "CI/CD pipeline",
        ]
        assert loaded["assumptions"] == ["Users have internet for initial sync"]
        assert loaded["interview_id"] == "interview_xyz"
        assert loaded["codebase_context"] == "existing Flask app"
        assert loaded["brownfield_repos"] == [{"path": "/code/app", "name": "app", "desc": "main"}]
        assert "created_at" in loaded
        # Removed fields must not appear
        assert "deferred_items" not in loaded
        assert "deferred_decisions" not in loaded
        assert "referenced_repos" not in loaded
        assert "seed" not in loaded

    def test_json_roundtrip_produces_equal_seed(self, tmp_path: Path) -> None:
        """PMSeed survives JSON save -> load roundtrip."""
        engine = _make_engine(tmp_path)
        seed = _make_seed()

        filepath = engine.save_pm_seed(seed, output_dir=tmp_path / "seeds")
        loaded_data = json.loads(filepath.read_text(encoding="utf-8"))
        restored = PMSeed.from_dict(loaded_data)

        assert restored.pm_id == seed.pm_id
        assert restored.product_name == seed.product_name
        assert restored.goal == seed.goal
        assert len(restored.user_stories) == len(seed.user_stories)
        assert restored.constraints == seed.constraints
        assert restored.success_criteria == seed.success_criteria
        assert restored.decide_later_items == seed.decide_later_items
        assert restored.assumptions == seed.assumptions
        assert restored.interview_id == seed.interview_id

    def test_pm_id_default_format(self) -> None:
        """Default pm_id starts with 'pm_seed_'."""
        seed = PMSeed()
        assert seed.pm_id.startswith("pm_seed_")
        # 12 hex chars after prefix
        suffix = seed.pm_id[len("pm_seed_") :]
        assert len(suffix) == 12
        # Verify it's valid hex
        int(suffix, 16)

    def test_pm_id_unique_across_instances(self) -> None:
        """Each PMSeed gets a unique pm_id by default."""
        seeds = [PMSeed() for _ in range(10)]
        ids = {s.pm_id for s in seeds}
        assert len(ids) == 10

    def test_saved_filename_uses_pm_id_as_stem(self, tmp_path: Path) -> None:
        """The JSON filename stem matches pm_id exactly."""
        engine = _make_engine(tmp_path)
        custom_id = "pm_seed_custom12345"
        seed = _make_seed(pm_id=custom_id)

        filepath = engine.save_pm_seed(seed, output_dir=tmp_path / "seeds")

        assert filepath.stem == custom_id
        assert filepath.suffix == ".json"

    def test_overwrite_existing_file(self, tmp_path: Path) -> None:
        """Saving with same pm_id overwrites the existing file."""
        engine = _make_engine(tmp_path)
        seeds_dir = tmp_path / "seeds"

        seed_v1 = PMSeed(pm_id="pm_seed_overwrite", product_name="V1")
        seed_v2 = PMSeed(pm_id="pm_seed_overwrite", product_name="V2")

        engine.save_pm_seed(seed_v1, output_dir=seeds_dir)
        filepath = engine.save_pm_seed(seed_v2, output_dir=seeds_dir)

        loaded = json.loads(filepath.read_text(encoding="utf-8"))
        assert loaded["product_name"] == "V2"

    def test_multiple_seeds_coexist(self, tmp_path: Path) -> None:
        """Multiple PM seeds can be saved in the same directory."""
        engine = _make_engine(tmp_path)
        seeds_dir = tmp_path / "seeds"

        seed_a = _make_seed(pm_id="pm_seed_aaa111")
        seed_b = _make_seed(pm_id="pm_seed_bbb222")

        path_a = engine.save_pm_seed(seed_a, output_dir=seeds_dir)
        path_b = engine.save_pm_seed(seed_b, output_dir=seeds_dir)

        assert path_a.exists()
        assert path_b.exists()
        assert path_a != path_b

        # Both can be loaded independently
        data_a = json.loads(path_a.read_text())
        data_b = json.loads(path_b.read_text())
        assert data_a["pm_id"] == "pm_seed_aaa111"
        assert data_b["pm_id"] == "pm_seed_bbb222"

    def test_returns_path_object(self, tmp_path: Path) -> None:
        """save_pm_seed returns a Path object."""
        engine = _make_engine(tmp_path)
        seed = _make_seed()

        result = engine.save_pm_seed(seed, output_dir=tmp_path / "seeds")

        assert isinstance(result, Path)

    def test_utf8_encoding(self, tmp_path: Path) -> None:
        """JSON file is saved with UTF-8 encoding, supporting unicode."""
        engine = _make_engine(tmp_path)
        seed = PMSeed(
            pm_id="pm_seed_unicode",
            product_name="Unicod\u00e9 Pr\u00f6d\u00fcct",
            goal="Support f\u00fcr internationale M\u00e4rkte",
        )

        filepath = engine.save_pm_seed(seed, output_dir=tmp_path / "seeds")
        content = filepath.read_text(encoding="utf-8")
        loaded = json.loads(content)

        assert loaded["product_name"] == "Unicod\u00e9 Pr\u00f6d\u00fcct"
        assert loaded["goal"] == "Support f\u00fcr internationale M\u00e4rkte"
