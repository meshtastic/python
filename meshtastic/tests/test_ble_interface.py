"""Meshtastic unit tests for ble_interface.py"""

import asyncio
import subprocess
import sys
from threading import Event, Thread, current_thread
from typing import Any, AsyncIterator, Dict, Iterator, List
from unittest.mock import MagicMock, patch

import pytest
from bleak.exc import BleakError

from ..ble_interface import BLEClient, BLEInterface


@pytest.mark.unit
def test_ble_error_default_kind_unknown():
    """BLEError defaults to UNKNOWN kind."""
    error = BLEInterface.BLEError("test")
    assert error.kind == BLEInterface.BLEError.UNKNOWN


@pytest.mark.unit
def test_ble_find_device_not_found_sets_kind():
    """find_device emits DEVICE_NOT_FOUND for no scan results."""
    iface = object.__new__(BLEInterface)
    with patch("meshtastic.ble_interface.BLEInterface.scan", return_value=[]):
        with pytest.raises(BLEInterface.BLEError) as excinfo:
            iface.find_device("missing")
    assert excinfo.value.kind == BLEInterface.BLEError.DEVICE_NOT_FOUND


@pytest.mark.unit
def test_ble_find_device_multiple_sets_kind():
    """find_device emits MULTIPLE_DEVICES for ambiguous matches."""
    iface = object.__new__(BLEInterface)
    first = MagicMock()
    first.name = "dup"
    first.address = "AA:AA:AA:AA:AA:01"
    second = MagicMock()
    second.name = "dup"
    second.address = "AA:AA:AA:AA:AA:02"
    with patch(
        "meshtastic.ble_interface.BLEInterface.scan", return_value=[first, second]
    ):
        with pytest.raises(BLEInterface.BLEError) as excinfo:
            iface.find_device("dup")
    assert excinfo.value.kind == BLEInterface.BLEError.MULTIPLE_DEVICES


@pytest.mark.unit
def test_ble_send_to_radio_wraps_write_errors_with_kind():
    """_sendToRadioImpl wraps write failures with WRITE_ERROR."""
    iface = object.__new__(BLEInterface)
    iface.client = MagicMock()
    iface.client.write_gatt_char.side_effect = RuntimeError("boom")
    to_radio = MagicMock()
    to_radio.SerializeToString.return_value = b"\x01"
    with pytest.raises(BLEInterface.BLEError) as excinfo:
        iface._sendToRadioImpl(to_radio)
    assert excinfo.value.kind == BLEInterface.BLEError.WRITE_ERROR


@pytest.mark.unit
def test_ble_receive_wraps_unexpected_bleak_error_with_kind():
    """_receiveFromRadioImpl wraps unexpected BleakError with READ_ERROR."""
    iface = object.__new__(BLEInterface)
    iface.should_read = True
    iface._want_receive = True
    iface.client = MagicMock()
    iface.client.read_gatt_char.side_effect = BleakError("some other BLE failure")
    with pytest.raises(BLEInterface.BLEError) as excinfo:
        iface._receiveFromRadioImpl()
    assert excinfo.value.kind == BLEInterface.BLEError.READ_ERROR


@pytest.mark.unit
def test_ble_close_reentrant_does_not_deadlock() -> None:
    """close() must not deadlock when disconnect callback re-enters close()."""
    iface = object.__new__(BLEInterface)
    iface._closing = False
    iface._want_receive = False
    iface._receiveThread = None

    disconnect_count = 0

    def fake_disconnect():
        nonlocal disconnect_count
        disconnect_count += 1
        iface.close()  # re-entrant call — should return immediately

    mock_client = MagicMock()
    mock_client.disconnect.side_effect = fake_disconnect
    iface.client = mock_client
    iface._exit_handler = lambda: None

    with patch("meshtastic.mesh_interface.MeshInterface.close"), \
         patch.object(iface, "_disconnected"):
        iface.close()
        iface.close()  # A completed close must also remain idempotent.

    assert disconnect_count == 1, "disconnect() should be called exactly once"
    assert iface.client is None, "client should be cleaned up"


@pytest.mark.unit
@pytest.mark.parametrize("failure", ["join", "disconnect", "close", "notification"])
def test_ble_close_can_retry_after_cleanup_failure(failure) -> None:
    """A failed cleanup must not permanently disable close()."""
    iface = object.__new__(BLEInterface)
    iface._closing = False
    iface._want_receive = True
    receive_thread = MagicMock()
    iface._receiveThread = receive_thread
    client = MagicMock()
    iface.client = client
    iface._exit_handler = lambda: None
    notification = MagicMock()
    iface._disconnected = notification # type: ignore[method-assign]
    failing_step = {
        "join": receive_thread.join,
        "disconnect": client.disconnect,
        "close": client.close,
        "notification": notification,
    }[failure]
    failing_step.side_effect = RuntimeError("cleanup failed")

    with patch("meshtastic.mesh_interface.MeshInterface.close"), \
         patch("meshtastic.ble_interface.atexit.unregister") as unregister:
        with pytest.raises(RuntimeError, match="cleanup failed"):
            iface.close()

        assert iface._closing is False
        if failure != "notification":
            assert iface.client is client
            unregister.assert_not_called()

        failing_step.side_effect = None
        iface.close()
        iface.close()

    assert iface._closing is True
    assert iface.client is None
    assert iface._receiveThread is None
    assert iface._want_receive is False
    assert failing_step.call_count == 2
    unregister.assert_called_once_with(iface._exit_handler)
    client.close.assert_called()
    notification.assert_called()


@pytest.fixture(name="ble_client_loop")
def _ble_client_loop() -> Iterator[BLEClient]:
    """Run a private BLE event loop without opening a Bluetooth connection."""
    client = BLEClient()
    try:
        yield client
    finally:
        if not client._eventLoop.is_closed():
            client.close()


@pytest.mark.unit
def test_ble_client_close_drains_cancelled_tasks(ble_client_loop: BLEClient) -> None:
    """Pending tasks must finish their async cancellation handlers before close."""
    started = Event()
    finalized = Event()

    async def monitor() -> None:
        started.set()
        try:
            await asyncio.Future()
        finally:
            await asyncio.sleep(0)
            finalized.set()

    future = ble_client_loop.async_run(monitor())
    assert started.wait(timeout=5)
    ble_client_loop.close()

    assert finalized.is_set()
    assert future.cancelled()
    assert ble_client_loop._eventLoop.is_closed()
    assert not ble_client_loop._eventThread.is_alive()


@pytest.mark.unit
def test_ble_client_close_finalizes_async_generators(ble_client_loop: BLEClient) -> None:
    """Partially consumed async generators must close while their loop still runs."""
    finalized = Event()

    async def values() -> AsyncIterator[int]:
        try:
            yield 1
        finally:
            await asyncio.sleep(0)
            finalized.set()

    generator = values()

    async def consume_one() -> int:
        # Prime it on its owning loop so asyncio tracks the generator.
        return await generator.__anext__()

    assert ble_client_loop.async_await(consume_one()) == 1
    ble_client_loop.close()

    assert finalized.is_set()


@pytest.mark.unit
def test_ble_client_close_reports_cancellation_errors(ble_client_loop: BLEClient) -> None:
    """An exception during task cancellation must reach the loop error handler."""
    started = Event()
    errors: List[Dict[str, Any]] = []

    def report_error(_loop: asyncio.AbstractEventLoop, context: Dict[str, Any]) -> None:
        errors.append(context)

    async def monitor() -> None:
        started.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError as error:
            raise RuntimeError("monitor cleanup failed") from error

    ble_client_loop._eventLoop.call_soon_threadsafe(
        ble_client_loop._eventLoop.set_exception_handler, report_error
    )
    future = ble_client_loop.async_run(monitor())
    assert started.wait(timeout=5)
    ble_client_loop.close()

    assert future.done()
    assert len(errors) == 1
    assert isinstance(errors[0]["exception"], RuntimeError)
    assert str(errors[0]["exception"]) == "monitor cleanup failed"


@pytest.mark.unit
def test_ble_client_close_joins_default_executor(ble_client_loop: BLEClient) -> None:
    """Executor work released by task cancellation must finish before close returns."""
    started = Event()
    release = Event()
    finished = Event()
    workers: List[Thread] = []

    def work() -> None:
        workers.append(current_thread())
        started.set()
        release.wait(timeout=5)
        finished.set()

    async def monitor() -> None:
        try:
            await asyncio.get_running_loop().run_in_executor(None, work)
        finally:
            release.set()

    ble_client_loop.async_run(monitor())
    try:
        assert started.wait(timeout=5)
        ble_client_loop.close()
        assert finished.is_set()
        assert all(not worker.is_alive() for worker in workers)
    finally:
        release.set()


@pytest.mark.unit
@pytest.mark.parametrize("await_worker", [False, True])
def test_ble_client_close_bounds_real_executor(
    ble_client_loop: BLEClient, monkeypatch: pytest.MonkeyPatch, await_worker: bool
) -> None:
    """Closing must return before an independently released executor job finishes."""
    monkeypatch.setattr("meshtastic.ble_interface.BLE_SHUTDOWN_TIMEOUT", 0.05)
    started = Event()
    release = Event()
    finished = Event()
    closed = Event()
    workers: List[Thread] = []
    errors: List[BaseException] = []

    def work() -> None:
        workers.append(current_thread())
        started.set()
        release.wait()
        finished.set()

    async def submit() -> None:
        future = asyncio.get_running_loop().run_in_executor(None, work)
        if await_worker:
            await future

    def close_client() -> None:
        try:
            ble_client_loop.close()
        except BaseException as error:
            errors.append(error)
        finally:
            closed.set()

    closer = Thread(target=close_client, daemon=True)
    ble_client_loop.async_run(submit())
    try:
        assert started.wait(timeout=5)
        closer.start()
        assert closed.wait(timeout=2), "close() waited for blocked executor work"
        assert not errors
        assert not finished.is_set()
        assert ble_client_loop._eventLoop.is_closed()
        assert not ble_client_loop._eventThread.is_alive()
    finally:
        # Release only after testing close(), including when the regression fails.
        release.set()
        if closer.ident is not None:
            closer.join(timeout=5)
        for worker in workers:
            worker.join(timeout=5)
    assert finished.is_set()
    assert all(not worker.is_alive() for worker in workers)


@pytest.mark.unit
@pytest.mark.parametrize("resource", ["task", "generator"])
def test_ble_client_close_bounds_unresponsive_cleanup(resource: str) -> None:
    """Shutdown must return even when async cleanup ignores cancellation.

    Isolate deliberately unfinishable work so it cannot hang pytest or leave
    tasks attached to the test process after the client closes its loop.
    """
    script = r'''
import asyncio
import sys
from threading import Event
import meshtastic.ble_interface as ble

ble.BLE_SHUTDOWN_TIMEOUT = 0.05
client = ble.BLEClient()
started = Event()
generators = []

async def unresponsive():
    started.set()
    while True:
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            continue

async def values():
    try:
        yield 1
    finally:
        await unresponsive()

async def prime_generator():
    generator = values()
    generators.append(generator)
    await generator.__anext__()

resource = sys.argv[1]
if resource == "task":
    client.async_run(unresponsive())
    assert started.wait(timeout=2)
else:
    client.async_await(prime_generator())

client.close()
assert started.is_set()
assert client._eventLoop.is_closed()
assert not client._eventThread.is_alive()
print("BLE_CLOSE_RETURNED")
'''
    completed = subprocess.run(
        [sys.executable, "-c", script, resource],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    assert "BLE_CLOSE_RETURNED" in completed.stdout
    assert "Timed out" in completed.stderr
