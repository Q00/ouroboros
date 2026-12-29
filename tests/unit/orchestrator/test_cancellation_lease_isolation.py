"""Exercise the cancellation fixtures together in a single pytest worker."""

from pathlib import Path

import pytest

pytest_plugins = ["pytester"]


def test_cancellation_tests_release_leases_between_modules(pytester: pytest.Pytester) -> None:
    """Run the two real tests in order, independently of the outer xdist scheduler."""
    here = Path(__file__).resolve().parent
    pytester.makepyfile(
        lease_probe="""
        import pytest

        @pytest.hookimpl(wrapper=True)
        def pytest_runtest_call(item):
            from ouroboros.orchestrator import heartbeat

            leases = heartbeat._HELD_LEASE_FDS
            assert "sess_1" not in leases
            yield
            assert "sess_1" in leases
            path = heartbeat.lock_path("sess_1")
            assert path.exists()

            # Inspect the original table after function fixtures restore the worker's
            # state, before the session-wide fallback can close leaked descriptors.
            def check_released():
                assert "sess_1" not in leases
                assert not path.exists()

            item.getparent(pytest.Module).addfinalizer(check_released)
        """
    )
    result = pytester.runpytest_subprocess(
        "-n",
        "0",
        "-p",
        "lease_probe",
        "-p",
        "no:cacheprovider",
        "-c",
        str(here.parents[2] / "pyproject.toml"),
        f"{here / 'test_inflight_cancellation.py'}::TestCancellationSignalHandling"
        "::test_cancel_execution_signals_in_memory_registry",
        f"{here / 'test_runner_cancellation.py'}::TestSessionRegistration::test_register_session",
        "-q",
    )
    result.assert_outcomes(passed=2, errors=0)
    assert result.ret == pytest.ExitCode.OK
