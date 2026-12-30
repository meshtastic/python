"""Meshtastic unit tests for ble_interface.py"""

import asyncio
import concurrent.futures
import threading
import time
from unittest.mock import MagicMock, patch

import pytest
from bleak.exc import BleakError

from ..ble_interface import BLEClient, BLEInterface
from ..mesh_interface import MeshInterface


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


@pytest.mark.unit
def test_ble_handshake_failure_cleans_up_client_and_reader():
    """A _waitConnected timeout in __init__ must not leak the BLE client"""
    client = MagicMock()
    client.has_characteristic.return_value = False
    captured = []

    def capture(iface):
        captured.append(iface)

    with patch.object(BLEInterface, "connect", return_value=client), patch.object(
        BLEInterface, "_startConfig", capture
    ), patch.object(
        BLEInterface,
        "_waitConnected",
        side_effect=MeshInterface.MeshInterfaceError("timed out"),
    ):
        with pytest.raises(MeshInterface.MeshInterfaceError, match="timed out"):
            BLEInterface("AA:BB:CC:DD:EE:FF", timeout=2)
    client.disconnect.assert_called_once()
    client.close.assert_called_once()
    # close() ran before the atexit handler was ever registered: the field
    # must have been initialized (not tripped over) and left as None, with
    # the shared cancellation signal set and no client left behind.
    assert len(captured) == 1
    iface = captured[0]
    assert iface._exit_handler is None
    assert iface.client is None
    assert iface._wantExit is True


@pytest.mark.unit
def test_ble_handshake_failure_closes_client_when_disconnect_raises():
    """Constructor cleanup must stop the client loop even if disconnect fails"""
    client = MagicMock()
    client.has_characteristic.return_value = False
    client.disconnect.side_effect = RuntimeError("disconnect failed")

    with patch.object(BLEInterface, "connect", return_value=client), patch.object(
        BLEInterface, "_startConfig", lambda iface: None
    ), patch.object(
        BLEInterface,
        "_waitConnected",
        side_effect=MeshInterface.MeshInterfaceError("timed out"),
    ):
        with pytest.raises(MeshInterface.MeshInterfaceError, match="timed out"):
            BLEInterface("AA:BB:CC:DD:EE:FF", timeout=2)
    client.disconnect.assert_called_once()
    # The caller never receives the interface, so nobody else can retry
    # close(): the fallback must close the client (and its event loop).
    client.close.assert_called_once()


@pytest.mark.unit
def test_ble_handshake_failure_cleanup_is_bounded(monkeypatch):
    """A hung cleanup must not hold the handshake error hostage"""
    client = MagicMock()
    client.has_characteristic.return_value = False
    release = threading.Event()
    captured = []
    monkeypatch.setattr(
        BLEInterface, "_FAILURE_CLEANUP_TIMEOUT", 0.1, raising=False
    )

    def hung_close(iface):  # pylint: disable=unused-argument
        release.wait(2)

    def capture(iface):
        captured.append(iface)

    started = time.monotonic()
    try:
        with patch.object(
            BLEInterface, "connect", return_value=client
        ), patch.object(BLEInterface, "_startConfig", capture), patch.object(
            BLEInterface,
            "_waitConnected",
            side_effect=MeshInterface.MeshInterfaceError("timed out"),
        ), patch.object(BLEInterface, "close", hung_close):
            with pytest.raises(MeshInterface.MeshInterfaceError, match="timed out"):
                BLEInterface("AA:BB:CC:DD:EE:FF", timeout=2)
    finally:
        elapsed = time.monotonic() - started
        release.set()
        # hung_close never stopped the reader; do it here so the test
        # does not leak the BLEReceive thread.
        if captured:
            captured[0]._want_receive = False
            if captured[0]._receiveThread is not None:
                captured[0]._receiveThread.join(timeout=2)
    assert elapsed < 1.5
    client.close.assert_called_once()


@pytest.mark.unit
def test_ble_connect_failure_closes_half_open_client():
    """A client that fails connect()/discover() must not leak its event loop"""
    iface = object.__new__(BLEInterface)
    device = MagicMock()
    device.address = "AA:BB:CC:DD:EE:FF"
    client = MagicMock()
    client.discover.side_effect = RuntimeError("discover failed")
    with patch.object(BLEInterface, "find_device", return_value=device), patch(
        "meshtastic.ble_interface.BLEClient", return_value=client
    ):
        with pytest.raises(RuntimeError, match="discover failed"):
            iface.connect("AA:BB:CC:DD:EE:FF")
    client.bleak_client.disconnect.assert_called_once()
    client.async_run.assert_called_once()
    client.close.assert_called_once()


@pytest.mark.unit
def test_ble_connect_failure_cleanup_is_bounded(monkeypatch):
    """A hung disconnect must not hold the connect error hostage"""
    iface = object.__new__(BLEInterface)
    device = MagicMock()
    device.address = "AA:BB:CC:DD:EE:FF"
    client = MagicMock()
    client.discover.side_effect = RuntimeError("discover failed")
    future = MagicMock()
    future.result.side_effect = concurrent.futures.TimeoutError()
    client.async_run.return_value = future
    monkeypatch.setattr(
        BLEInterface, "_FAILURE_CLEANUP_TIMEOUT", 0.1, raising=False
    )
    started = time.monotonic()
    with patch.object(
        BLEInterface, "find_device", return_value=device
    ), patch("meshtastic.ble_interface.BLEClient", return_value=client):
        with pytest.raises(RuntimeError, match="discover failed"):
            iface.connect("AA:BB:CC:DD:EE:FF")
    elapsed = time.monotonic() - started
    assert elapsed < 1.5
    # The pending disconnect is cancelled while the client loop still
    # runs, rather than left blocked on a future nobody can resolve
    # once client.close() stops that loop.
    future.result.assert_called_once_with(0.1)
    future.cancel.assert_called_once()
    client.close.assert_called_once()


@pytest.mark.unit
def test_ble_handshake_failure_fallback_client_close_is_bounded(monkeypatch):
    """A hung fallback client.close() must not hold the handshake error"""
    client = MagicMock()
    client.has_characteristic.return_value = False
    client.disconnect.side_effect = RuntimeError("disconnect failed")
    release = threading.Event()
    client.close.side_effect = lambda: release.wait(2)
    monkeypatch.setattr(
        BLEInterface, "_FAILURE_CLEANUP_TIMEOUT", 0.1, raising=False
    )
    started = time.monotonic()
    try:
        with patch.object(
            BLEInterface, "connect", return_value=client
        ), patch.object(
            BLEInterface, "_startConfig", lambda iface: None
        ), patch.object(
            BLEInterface,
            "_waitConnected",
            side_effect=MeshInterface.MeshInterfaceError("timed out"),
        ):
            with pytest.raises(MeshInterface.MeshInterfaceError, match="timed out"):
                BLEInterface("AA:BB:CC:DD:EE:FF", timeout=2)
    finally:
        elapsed = time.monotonic() - started
        release.set()
    assert elapsed < 1.5
    client.close.assert_called_once()


@pytest.mark.unit
def test_ble_failed_init_cancels_stalled_want_config_resend(monkeypatch):
    """Cleanup must cancel a stalled resend write, not leak its thread"""
    monkeypatch.setattr(
        BLEInterface, "_FAILURE_CLEANUP_TIMEOUT", 0.5, raising=False
    )
    iface = object.__new__(BLEInterface)
    client = BLEClient()  # event loop only; no bleak client needed
    iface.client = client
    iface._want_receive = True
    resend_started = threading.Event()

    async def hang():
        await asyncio.sleep(30)

    def stalled_resend():
        resend_started.set()
        with pytest.raises(concurrent.futures.CancelledError):
            client.async_await(hang())

    resend = threading.Thread(
        target=stalled_resend, name="WantConfigRetry", daemon=True
    )
    iface._wantConfigResendThread = resend
    resend.start()
    assert resend_started.wait(2)
    time.sleep(0.1)  # let the write future register as pending

    def fake_close():
        # Simulate close() stopping the loop and clearing the client
        # while the resend worker is still blocked on its write.
        client.close()
        iface.client = None

    iface.close = fake_close  # type: ignore[method-assign]
    started = time.monotonic()
    iface._cleanup_after_failed_init()
    elapsed = time.monotonic() - started
    assert elapsed < 2
    assert not resend.is_alive()
