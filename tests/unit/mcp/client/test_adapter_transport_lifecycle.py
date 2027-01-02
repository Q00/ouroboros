"""Lifecycle and HTTP ownership tests for the SDK v2 client boundary."""

from __future__ import annotations

import asyncio
from contextlib import suppress
import traceback
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from ouroboros.mcp.client.adapter import MCPClientAdapter
from ouroboros.mcp.client.sdk_factory import SDKClientResources, build_sdk_client
from ouroboros.mcp.types import MCPServerConfig, TransportType


@pytest.fixture(autouse=True)
def _allow_local_transport(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OUROBOROS_ALLOW_LOCAL_TRANSPORT", "1")


def _config(transport: TransportType = TransportType.STDIO) -> MCPServerConfig:
    if transport == TransportType.STDIO:
        return MCPServerConfig(name="test", transport=transport, command="echo")
    return MCPServerConfig(
        name="test",
        transport=transport,
        url="http://localhost:3000",
        headers={"Authorization": "Bearer token"},
        timeout=15,
    )


def _entered_client(*, enter_error: Exception | None = None, exit_error: Exception | None = None):
    client = MagicMock()
    client.__aenter__ = (
        AsyncMock(side_effect=enter_error) if enter_error else AsyncMock(return_value=client)
    )
    client.__aexit__ = (
        AsyncMock(side_effect=exit_error) if exit_error else AsyncMock(return_value=None)
    )
    client.protocol_version = "2026-07-28"
    client.server_info = None
    client.server_capabilities = MagicMock(
        tools=None, resources=None, prompts=None, logging=None, extensions=None
    )
    client.instructions = None
    client.session = MagicMock(discover_result=None)
    return client


@pytest.mark.parametrize("connection_succeeds", [False, True])
async def test_default_adapter_preserves_cleanup_cancellation_cause(connection_succeeds):
    cancellation = asyncio.CancelledError("cleanup cancelled")

    async def cancel_cleanup(*_args):
        try:
            raise RuntimeError("cleanup diagnostic")
        except RuntimeError as error:
            raise cancellation from error

    client = _entered_client(
        enter_error=None if connection_succeeds else RuntimeError("connection failed")
    )
    client.__aexit__.side_effect = cancel_cleanup
    with patch(
        "ouroboros.mcp.client.adapter.build_sdk_client",
        return_value=SDKClientResources(client),
    ):
        adapter = MCPClientAdapter(max_retries=1)
        if connection_succeeds:
            assert (await adapter.connect(_config())).is_ok
        with pytest.raises(asyncio.CancelledError) as caught:
            if connection_succeeds:
                await adapter.disconnect()
            else:
                await adapter.connect(_config())
    assert caught.value is cancellation
    assert "cleanup diagnostic" in "".join(traceback.format_exception(caught.value))
    client.__aexit__.assert_awaited_once()


class TestLifecycle:
    async def test_missing_stdio_command_fails_once_without_caching_failure(self) -> None:
        config = MCPServerConfig(
            name="local", transport=TransportType.STDIO, command="/private/venv/bin/python"
        )
        missing = FileNotFoundError(2, "No such file or directory", config.command)
        client = _entered_client(enter_error=missing)
        adapter = MCPClientAdapter()
        with (
            patch(
                "ouroboros.mcp.client.adapter.build_sdk_client",
                return_value=SDKClientResources(client),
            ) as factory,
            patch("ouroboros.core.retry.asyncio.sleep") as sleep,
        ):
            result = await adapter.connect(config)
            factory.assert_called_once_with(config)
            sleep.assert_not_awaited()
            client.__aexit__.assert_awaited_once_with(None, None, None)
            assert not adapter.is_connected
            assert result.is_err
            assert not result.error.is_retriable
            assert result.error.__cause__ is missing
            assert result.error.server_name == "local"
            assert "command" in str(result.error)
            assert "/private/" not in str(result.error)
            factory.return_value = SDKClientResources(_entered_client())
            assert (await adapter.connect(config)).is_ok

    @pytest.mark.parametrize(
        ("transport", "entered", "error"),
        [
            (TransportType.STDIO, False, OSError("temporarily unavailable")),
            (TransportType.STDIO, False, FileNotFoundError("unspecified file")),
            (TransportType.STDIO, False, FileNotFoundError(2, "missing", "other-file")),
            (TransportType.STDIO, True, FileNotFoundError("during discovery")),
            (TransportType.HTTP, False, FileNotFoundError("HTTP setup")),
        ],
    )
    async def test_other_connection_errors_still_retry(
        self, transport: TransportType, entered: bool, error: OSError
    ) -> None:
        first = SDKClientResources(_entered_client(enter_error=error))
        first.transport_lifecycle.entered = entered
        adapter = MCPClientAdapter()
        with (
            patch(
                "ouroboros.mcp.client.adapter.build_sdk_client",
                side_effect=[first, SDKClientResources(_entered_client())],
            ) as factory,
            patch("ouroboros.core.retry.asyncio.sleep") as sleep,
        ):
            result = await adapter.connect(_config(transport))
        assert result.is_ok
        assert factory.call_count == 2
        sleep.assert_awaited_once()

    @pytest.mark.parametrize(
        ("owns_http_client", "exit_fails", "http_close_fails"),
        [
            pytest.param(False, False, False, id="stdio"),
            pytest.param(False, True, False, id="stdio-exit-error"),
            pytest.param(True, False, False, id="http"),
            pytest.param(True, True, False, id="http-exit-error"),
            pytest.param(True, False, True, id="http-close-error"),
            pytest.param(True, True, True, id="http-both-close-errors"),
        ],
    )
    async def test_cancelled_enter_cleans_resources_and_preserves_cancellation(
        self, owns_http_client: bool, exit_fails: bool, http_close_fails: bool
    ) -> None:
        entered = asyncio.Event()
        client = _entered_client(
            exit_error=RuntimeError("client exit boom") if exit_fails else None
        )

        async def suspended_enter() -> None:
            entered.set()
            await asyncio.Event().wait()

        client.__aenter__.side_effect = suspended_enter
        http_client = AsyncMock() if owns_http_client else None
        if http_client is not None and http_close_fails:
            http_client.aclose.side_effect = OSError("socket close boom")
        adapter = MCPClientAdapter(max_retries=3)
        transport = TransportType.HTTP if owns_http_client else TransportType.STDIO
        with patch(
            "ouroboros.mcp.client.adapter.build_sdk_client",
            return_value=SDKClientResources(client, http_client),
        ) as factory:
            task = asyncio.create_task(adapter.connect(_config(transport)))
            try:
                await asyncio.wait_for(entered.wait(), timeout=2)
                task.cancel("connection cancelled")
                with pytest.raises(asyncio.CancelledError, match="connection cancelled"):
                    await asyncio.wait_for(task, timeout=2)
            finally:
                if not task.done():
                    task.cancel()
                    with suppress(asyncio.CancelledError):
                        await task

        factory.assert_called_once()
        client.__aenter__.assert_awaited_once()
        client.__aexit__.assert_awaited_once_with(None, None, None)
        if http_client is not None:
            http_client.aclose.assert_awaited_once()
        assert not adapter.is_connected
        assert adapter._http_client is None
        assert adapter.server_info is None
        assert adapter.server_snapshot is None
        assert adapter.protocol_version is None

    async def test_failed_enter_closes_client_and_owned_http_client(self) -> None:
        client = _entered_client(enter_error=ConnectionError("discover failed"))
        http_client = AsyncMock()
        adapter = MCPClientAdapter(max_retries=1)
        with patch(
            "ouroboros.mcp.client.adapter.build_sdk_client",
            return_value=SDKClientResources(client, http_client),
        ):
            result = await adapter.connect(_config())

        assert result.is_err
        client.__aexit__.assert_awaited_once_with(None, None, None)
        http_client.aclose.assert_awaited_once()
        assert not adapter.is_connected

    async def test_disconnect_attempts_http_close_when_client_exit_fails(self) -> None:
        client = _entered_client(exit_error=RuntimeError("client exit boom"))
        http_client = AsyncMock()
        adapter = MCPClientAdapter()
        adapter._config = _config()
        adapter._client = client
        adapter._http_client = http_client

        result = await adapter.disconnect()

        assert result.is_err
        assert "client exit boom" in str(result.error)
        http_client.aclose.assert_awaited_once()
        assert adapter._client is None and adapter._http_client is None

    async def test_disconnect_reports_http_error_and_clears_state(self) -> None:
        adapter = MCPClientAdapter()
        adapter._http_client = AsyncMock()
        adapter._http_client.aclose.side_effect = OSError("socket close boom")
        result = await adapter.disconnect()
        assert result.is_err and "socket close boom" in str(result.error)
        assert adapter._http_client is None

    async def test_disconnect_is_idempotent(self) -> None:
        result = await MCPClientAdapter().disconnect()
        assert result.is_ok


class TestFactory:
    def test_http_factory_preserves_security_headers_timeouts_and_auto_mode(self) -> None:
        http_client = MagicMock()
        sdk_client = MagicMock()
        transport = MagicMock()
        with (
            patch("httpx2.AsyncClient", return_value=http_client) as async_client,
            patch("httpx2.Timeout", return_value="timeout") as timeout,
            patch(
                "mcp.client.streamable_http.streamable_http_client", return_value=transport
            ) as stream,
            patch("mcp.client.Client", return_value=sdk_client) as client_class,
        ):
            resources = build_sdk_client(_config(TransportType.HTTP))

        timeout.assert_called_once_with(15, read=300.0)
        kwargs = async_client.call_args.kwargs
        assert kwargs["follow_redirects"] is False
        assert kwargs["headers"]["Authorization"] == "Bearer token"
        assert kwargs["headers"]["User-Agent"].startswith("ouroboros-mcp-client/")
        stream.assert_called_once_with("http://localhost:3000", http_client=http_client)
        assert client_class.call_args.kwargs["mode"] == "auto"
        assert resources.client is sdk_client and resources.http_client is http_client

    async def test_stdio_factory_delegates_transport_lifecycle_to_high_level_client(self) -> None:
        transport = MagicMock()
        sdk_client = MagicMock()
        with (
            patch("mcp.client.stdio.stdio_client", return_value=transport),
            patch("mcp.client.Client", return_value=sdk_client) as client_class,
        ):
            resources = build_sdk_client(_config())
        observed = client_class.call_args.args[0]
        assert resources.transport_lifecycle.entered is False
        async with observed:
            assert resources.transport_lifecycle.entered is True
        transport.__aenter__.assert_awaited_once()
        transport.__aexit__.assert_awaited_once()
        assert client_class.call_args.kwargs["mode"] == "auto"
        assert resources.http_client is None


async def test_context_exit_propagates_real_adapter_disconnect_error():
    adapter = MCPClientAdapter()
    adapter._client = _entered_client(exit_error=RuntimeError("child reap failed"))
    with pytest.raises(Exception, match="child reap failed"):
        async with adapter:
            pass


async def test_failed_discovery_preserves_cleanup_error_for_probe():
    adapter = MCPClientAdapter(max_retries=1)
    client = _entered_client(
        enter_error=RuntimeError("discovery rejected"), exit_error=RuntimeError("child reap failed")
    )
    with patch(
        "ouroboros.mcp.client.adapter.build_sdk_client", return_value=SDKClientResources(client)
    ):
        result = await adapter.connect(_config())
    assert result.is_err and "discovery rejected" in str(result.error)
    cleanup = await adapter.disconnect()
    assert cleanup.is_err and "child reap failed" in str(cleanup.error)


async def test_failed_discovery_preserves_primary_when_cleanup_raises_baseexception():
    adapter = MCPClientAdapter(max_retries=1)
    client = _entered_client(enter_error=RuntimeError("discovery rejected"))
    client.__aexit__.side_effect = SystemExit(73)
    with patch(
        "ouroboros.mcp.client.adapter.build_sdk_client", return_value=SDKClientResources(client)
    ):
        result = await adapter.connect(_config())

    assert result.is_err and "discovery rejected" in str(result.error)
    assert any("SystemExit): 73" in note for note in result.error.__cause__.__notes__)
    cleanup = await adapter.disconnect()
    assert cleanup.is_err and "73" in str(cleanup.error)


@pytest.mark.parametrize("cancel_during", ["client_exit", "http_close"])
async def test_failed_discovery_propagates_cancellation_during_cleanup(cancel_during):
    adapter = MCPClientAdapter(max_retries=1)
    client = _entered_client(enter_error=RuntimeError("discovery rejected"))
    http_client = AsyncMock()
    cancellation = asyncio.CancelledError(f"cancelled during {cancel_during}")
    if cancel_during == "client_exit":
        client.__aexit__.side_effect = cancellation
    else:
        client.__aexit__.side_effect = RuntimeError("client exit failed")
        http_client.aclose.side_effect = cancellation

    with patch(
        "ouroboros.mcp.client.adapter.build_sdk_client",
        return_value=SDKClientResources(client, http_client),
    ):
        with pytest.raises(asyncio.CancelledError) as caught:
            await adapter.connect(_config(TransportType.HTTP))

    assert caught.value is cancellation
    client.__aexit__.assert_awaited_once_with(None, None, None)
    http_client.aclose.assert_awaited_once()
    assert not adapter.is_connected
    assert adapter._http_client is None
    if cancel_during == "http_close":
        assert any("client exit failed" in note for note in cancellation.__notes__)


@pytest.mark.parametrize("body_error", [asyncio.CancelledError, KeyboardInterrupt, ValueError])
async def test_context_exit_preserves_body_exception_when_cleanup_fails(body_error):
    adapter = MCPClientAdapter()
    adapter._client = _entered_client(exit_error=RuntimeError("child reap failed"))
    original = body_error("body failed")
    with pytest.raises(body_error) as caught:
        async with adapter:
            raise original
    assert caught.value is original
    assert any("child reap failed" in note for note in original.__notes__)


@pytest.mark.parametrize("warning_fails", [False, True])
async def test_context_exit_preserves_body_error_when_baseexception_cleanup_fails(warning_fails):
    adapter = MCPClientAdapter()
    client = _entered_client()
    client.__aexit__.side_effect = SystemExit(73)
    adapter._client = client
    original = ValueError("body failed")
    warning = patch(
        "ouroboros.mcp.client.adapter.log.warning",
        side_effect=SystemExit(74) if warning_fails else None,
    )
    with warning, pytest.raises(ValueError) as caught:
        async with adapter:
            raise original

    assert caught.value is original
    assert any("SystemExit): 73" in note for note in original.__notes__)


def test_cleanup_note_details_remain_enabled_by_default():
    from ouroboros.mcp.client.adapter import _record_cleanup_failure

    original = RuntimeError("primary")
    cleanup = RuntimeError("synthetic cleanup detail")
    with patch("ouroboros.mcp.client.adapter.log.warning") as warning:
        _record_cleanup_failure(original, cleanup)
    assert "synthetic cleanup detail" in str(original.__notes__)
    assert warning.call_args.kwargs["error"] is cleanup
