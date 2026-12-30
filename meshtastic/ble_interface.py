"""Bluetooth interface
"""
import asyncio
import concurrent.futures
import atexit
import contextlib
import logging
import struct
import sys
import time
import io
from threading import Thread, Event, Lock, current_thread
from typing import Any, List, Optional

import google.protobuf
from bleak import BleakClient, BleakScanner, BLEDevice
from bleak.exc import BleakDBusError, BleakError

from meshtastic.mesh_interface import MeshInterface

from .protobuf import mesh_pb2

SERVICE_UUID = "6ba1b218-15a8-461f-9fa8-5dcae273eafd"
TORADIO_UUID = "f75c76d2-129e-4dad-a1dd-7866124401e7"
FROMRADIO_UUID = "2c55e69e-4993-11ed-b878-0242ac120002"
FROMNUM_UUID = "ed9da18c-a800-4f66-a670-aa7547e34453"
LEGACY_LOGRADIO_UUID = "6c6fd238-78fa-436b-aacf-15c5be1ef2e2"
LOGRADIO_UUID = "5a3d6e49-06e6-4423-9944-e9de8cdf9547"
logger = logging.getLogger(__name__)


class BLEInterface(MeshInterface):
    """MeshInterface using BLE to connect to devices."""

    # How long constructor-failure cleanup may take before giving up on
    # close() and just stopping the client. The GATT write and disconnect
    # inside close() wait on futures with no timeout, so suppressing
    # exceptions alone does not bound them.
    _FAILURE_CLEANUP_TIMEOUT = 5.0

    class BLEError(Exception):
        """An exception class for BLE errors."""

        DEVICE_NOT_FOUND = "device_not_found"
        MULTIPLE_DEVICES = "multiple_devices"
        READ_ERROR = "read_error"
        WRITE_ERROR = "write_error"
        UNKNOWN = "unknown"

        def __init__(self, message: str, kind: str = UNKNOWN):
            super().__init__(message)
            self.kind = kind

    def __init__( # pylint: disable=R0917
        self,
        address: Optional[str],
        noProto: bool = False,
        debugOut: Optional[io.TextIOWrapper]=None,
        noNodes: bool = False,
        timeout: int = 300,
    ) -> None:
        MeshInterface.__init__(
            self, debugOut=debugOut, noProto=noProto, noNodes=noNodes, timeout=timeout
        )

        self.should_read = False
        self._closing = False
        # Cleanup fields first: close() may run from the failure path below
        # before the client connects or the atexit handler is registered,
        # and it must find these initialized rather than trip over them.
        self.client: Optional[BLEClient] = None
        self._exit_handler: Optional[Any] = None
        self._want_receive = False
        self._receiveThread: Optional[Thread] = None

        try:
            logger.debug("Threads starting")
            self._want_receive = True
            self._receiveThread = Thread(
                target=self._receiveFromRadioImpl, name="BLEReceive", daemon=True
            )
            self._receiveThread.start()
            logger.debug("Threads running")

            logger.debug(f"BLE connecting to: {address if address else 'any'}")
            self.client = self.connect(address)
            logger.debug("BLE connected")

            if self.client.has_characteristic(LEGACY_LOGRADIO_UUID):
                self.client.start_notify(
                    LEGACY_LOGRADIO_UUID, self.legacy_log_radio_handler
                )

            if self.client.has_characteristic(LOGRADIO_UUID):
                self.client.start_notify(LOGRADIO_UUID, self.log_radio_handler)

            logger.debug("Mesh configure starting")
            self._startConfig()
            if not self.noProto:
                self._waitConnected(timeout=60.0)
                self.waitForConfig()

            logger.debug("Register FROMNUM notify callback")
            self.client.start_notify(FROMNUM_UUID, self.from_num_handler)

            # We MUST run atexit (if we can) because otherwise (at least on linux) the BLE device is not disconnected
            # and future connection attempts will fail.  (BlueZ kinda sucks)
            # Note: the on disconnected callback will call our self.close which will make us nicely wait for threads to exit
            self._exit_handler = atexit.register(self.client.disconnect)
        except Exception:
            # If connecting or the handshake raises, the caller never
            # receives a reference to this instance and cannot call close()
            # themselves. Clean up the reader thread + client here (as
            # StreamInterface does) so retries don't leak a connected BLE
            # client; a cleanup failure must not mask the original error.
            self._cleanup_after_failed_init()
            raise

    def _cleanup_after_failed_init(self) -> None:
        """Best-effort, bounded cleanup when __init__ raises.

        close() can hang (its disconnect GATT write waits on a future with
        no timeout) or raise part-way (a failing client.disconnect() skips
        client.close(), leaving the client's event-loop thread alive).
        Nobody else can retry, so run close() on a daemon thread with a
        deadline, then close whatever client is still assigned -- also
        bounded, because client.close() joins the event-loop thread and
        that thread may itself be blocked (e.g. a disconnect callback
        waiting on a write future), so an unbounded fallback would keep
        the original error from ever propagating.

        A stalled want_config resend is blocked in future.result(None)
        on its write; stopping the event loop without cancelling that
        future first would leave the retry worker alive forever, so
        cancel pending client work before close() stops the loop, then
        join the worker with a deadline.
        """
        client = self.client
        self._want_receive = False
        if client is not None:
            with contextlib.suppress(Exception):
                client.cancel_pending()

        def _close() -> None:
            with contextlib.suppress(Exception):
                self.close()

        cleanup = Thread(target=_close, name="BLECleanup", daemon=True)
        cleanup.start()
        cleanup.join(timeout=self._FAILURE_CLEANUP_TIMEOUT)
        if client is not None:
            # close() may have started new pending work (its disconnect
            # write) and then hung on it; cancel again so no worker is
            # left blocked once the loop is stopped below.
            with contextlib.suppress(Exception):
                client.cancel_pending()
        resend = getattr(self, "_wantConfigResendThread", None)
        if resend is not None and resend is not current_thread() and resend.is_alive():
            resend.join(timeout=self._FAILURE_CLEANUP_TIMEOUT)
        if self.client is not None:
            self._close_client_bounded(self.client)

    def _close_client_bounded(self, client: "BLEClient") -> None:
        """Close a client without letting a blocked event loop hang us.

        BLEClient.close() joins its event-loop thread with no timeout;
        if that thread is blocked, the join never returns. Run it on a
        daemon thread and give up after the cleanup deadline -- the
        caller is already failing and must surface its original error.
        """

        def _close_client() -> None:
            with contextlib.suppress(Exception):
                client.close()

        closer = Thread(
            target=_close_client, name="BLEClientCleanup", daemon=True
        )
        closer.start()
        closer.join(timeout=self._FAILURE_CLEANUP_TIMEOUT)

    def __repr__(self):
        rep = f"BLEInterface(address={self.client.address if self.client else None!r}"
        if self.debugOut is not None:
            rep += f", debugOut={self.debugOut!r}"
        if self.noProto:
            rep += ", noProto=True"
        if self.noNodes:
            rep += ", noNodes=True"
        rep += ")"
        return rep

    def from_num_handler(self, _, b: bytes) -> None:  # pylint: disable=C0116
        """Handle callbacks for fromnum notify.
        Note: this method does not need to be async because it is just setting a bool.
        """
        from_num = struct.unpack("<I", bytes(b))[0]
        logger.debug(f"FROMNUM notify: {from_num}")
        self.should_read = True

    async def log_radio_handler(self, _, b):  # pylint: disable=C0116
        log_record = mesh_pb2.LogRecord()
        try:
            log_record.ParseFromString(bytes(b))

            message = (
                f"[{log_record.source}] {log_record.message}"
                if log_record.source
                else log_record.message
            )
            self._handleLogLine(message)
        except google.protobuf.message.DecodeError:
            logger.warning("Malformed LogRecord received. Skipping.")

    async def legacy_log_radio_handler(self, _, b):  # pylint: disable=C0116
        log_radio = b.decode("utf-8").replace("\n", "")
        self._handleLogLine(log_radio)

    @staticmethod
    def scan() -> List[BLEDevice]:
        """Scan for available BLE devices."""
        with BLEClient() as client:
            logger.info("Scanning for BLE devices (takes 10 seconds)...")
            response = client.discover(
                timeout=10, return_adv=True, service_uuids=[SERVICE_UUID]
            )

            devices = response.values()

            # bleak sometimes returns devices we didn't ask for, so filter the response
            # to only return true meshtastic devices
            # d[0] is the device. d[1] is the advertisement data
            devices = list(
                filter(lambda d: SERVICE_UUID in d[1].service_uuids, devices)
            )
            return list(map(lambda d: d[0], devices))

    def find_device(self, address: Optional[str]) -> BLEDevice:
        """Find a device by address."""

        addressed_devices = BLEInterface.scan()

        if address:
            addressed_devices = list(
                filter(
                    lambda x: address in (x.name, x.address),
                    addressed_devices,
                )
            )

        if len(addressed_devices) == 0:
            raise BLEInterface.BLEError(
                f"No Meshtastic BLE peripheral with identifier or address '{address}' found. Try --ble-scan to find it.",
                BLEInterface.BLEError.DEVICE_NOT_FOUND,
            )
        if len(addressed_devices) > 1:
            raise BLEInterface.BLEError(
                f"More than one Meshtastic BLE peripheral with identifier or address '{address}' found.",
                BLEInterface.BLEError.MULTIPLE_DEVICES,
            )
        return addressed_devices[0]

    def _sanitize_address(self, address: Optional[str]) -> Optional[str]:  # pylint: disable=E0213
        "Standardize BLE address by removing extraneous characters and lowercasing."
        if address is None:
            return None
        else:
            return address.replace("-", "").replace("_", "").replace(":", "").lower()

    def connect(self, address: Optional[str] = None) -> "BLEClient":
        "Connect to a device by address."

        # Bleak docs recommend always doing a scan before connecting (even if we know addr)
        device = self.find_device(address)
        client = BLEClient(device.address, disconnected_callback=lambda _: self.close())
        try:
            client.connect()
            client.discover()
        except Exception:
            # Not yet assigned to self.client, so __init__'s cleanup cannot
            # reach it: close the half-open client (and its event-loop
            # thread) here rather than leak it on every retry. The
            # disconnect waits on a future with no timeout, so bound it
            # the same way constructor cleanup is bounded: a hung
            # disconnect must not keep the original error from propagating
            # or stop client.close() from running.
            self._disconnect_bounded(client)
            self._close_client_bounded(client)
            raise
        return client

    def _disconnect_bounded(self, client: "BLEClient") -> None:
        """Disconnect a client, cancelling it after the cleanup deadline.

        Starting the disconnect without waiting on it keeps a handle on
        its future: on timeout the pending disconnect is cancelled while
        the client's event loop still runs. A worker thread blocked in
        disconnect() could not be cancelled, and once client.close()
        stops the loop its future would never resolve, leaking the
        thread on every failed attempt. Any failure here must not mask
        the connect error or skip the client.close() that follows.
        """
        disconnect = None
        try:
            disconnect = client.bleak_client.disconnect()
            future = client.async_run(disconnect)
        except Exception:  # pylint: disable=W0718
            if disconnect is not None:
                disconnect.close()
            return
        try:
            future.result(self._FAILURE_CLEANUP_TIMEOUT)
        except concurrent.futures.TimeoutError:
            with contextlib.suppress(Exception):
                future.cancel()
        except Exception:  # pylint: disable=W0718
            pass

    def _receiveFromRadioImpl(self) -> None:
        while self._want_receive:
            if self.should_read:
                self.should_read = False
                retries: int = 0
                while self._want_receive:
                    if self.client is None:
                        logger.debug(f"BLE client is None, shutting down")
                        self._want_receive = False
                        continue
                    try:
                        b = bytes(self.client.read_gatt_char(FROMRADIO_UUID))
                    except concurrent.futures.CancelledError:
                        # Constructor-failure cleanup cancels pending
                        # client work before stopping the loop; a read
                        # cancelled that way is shutdown, not an error.
                        self._want_receive = False
                        return
                    except BleakDBusError as e:
                        # Device disconnected probably, so end our read loop immediately
                        logger.debug(f"Device disconnected, shutting down {e}")
                        self._want_receive = False
                    except BleakError as e:
                        # We were definitely disconnected
                        if "Not connected" in str(e):
                            logger.debug(f"Device disconnected, shutting down {e}")
                            self._want_receive = False
                        else:
                            raise BLEInterface.BLEError(
                                "Error reading BLE",
                                BLEInterface.BLEError.READ_ERROR,
                            ) from e
                    if not b:
                        if retries < 5:
                            time.sleep(0.1)
                            retries += 1
                            continue
                        break
                    logger.debug(f"FROMRADIO read: {b.hex()}")
                    self._handleFromRadio(b)
            else:
                time.sleep(0.01)

    def _sendToRadioImpl(self, toRadio) -> None:
        b: bytes = toRadio.SerializeToString()
        if b and self.client:  # we silently ignore writes while we are shutting down
            logger.debug(f"TORADIO write: {b.hex()}")
            try:
                self.client.write_gatt_char(
                    TORADIO_UUID, b, response=True
                )  # FIXME: or False?
                # search Bleak src for org.bluez.Error.InProgress
            except Exception as e:
                raise BLEInterface.BLEError(
                    "Error writing BLE (are you in the 'bluetooth' user group? did you enter the pairing PIN on your computer?)",
                    BLEInterface.BLEError.WRITE_ERROR,
                ) from e
            # Allow to propagate and then make sure we read
            time.sleep(0.01)
            self.should_read = True

    def close(self) -> None:
        if self._closing:
            return
        self._closing = True

        try:
            try:
                MeshInterface.close(self)
            except Exception as e:
                logger.error(f"Error closing mesh interface: {e}")

            self._want_receive = False  # Tell the thread we want it to stop
            if self._receiveThread:
                self._receiveThread.join(
                    timeout=2
                )  # If bleak is hung, don't wait for the thread to exit (it is critical we disconnect)
                self._receiveThread = None

            if self.client:
                self.client.disconnect()
                self.client.close()
                if self._exit_handler is not None:
                    atexit.unregister(self._exit_handler)
                self.client = None
            self._disconnected()
        except BaseException:
            # Keep successful closes idempotent, but allow failed cleanup to retry.
            self._closing = False
            raise


class BLEClient:
    """Client for managing connection to a BLE device"""

    def __init__(self, address=None, **kwargs) -> None:
        self._pending_futures: set = set()
        self._pending_lock = Lock()
        self._loop_ready = Event()
        self._eventLoop = asyncio.new_event_loop()
        self._eventThread = Thread(
            target=self._run_event_loop, name="BLEClient", daemon=True
        )
        self._eventThread.start()
        self._loop_ready.wait()  # Wait for event loop to be running

        if not address:
            logger.debug("No address provided - only discover method will work.")
            return

        self.bleak_client = BleakClient(address, **kwargs)

    def discover(self, **kwargs):  # pylint: disable=C0116
        return self.async_await(BleakScanner.discover(**kwargs))

    def pair(self, **kwargs):  # pylint: disable=C0116
        return self.async_await(self.bleak_client.pair(**kwargs))

    def connect(self, **kwargs):  # pylint: disable=C0116
        return self.async_await(self.bleak_client.connect(**kwargs))

    def disconnect(self, **kwargs):  # pylint: disable=C0116
        self.async_await(self.bleak_client.disconnect(**kwargs))

    def read_gatt_char(self, *args, **kwargs):  # pylint: disable=C0116
        return self.async_await(self.bleak_client.read_gatt_char(*args, **kwargs))

    def write_gatt_char(self, *args, **kwargs):  # pylint: disable=C0116
        self.async_await(self.bleak_client.write_gatt_char(*args, **kwargs))

    def has_characteristic(self, specifier):
        """Check if the connected node supports a specified characteristic."""
        return bool(self.bleak_client.services.get_characteristic(specifier))

    def start_notify(self, *args, **kwargs):  # pylint: disable=C0116
        self.async_await(self.bleak_client.start_notify(*args, **kwargs))

    def close(self):  # pylint: disable=C0116
        # Bypass async_run's pending tracking: cancel_pending() must
        # never cancel the stop request itself.
        asyncio.run_coroutine_threadsafe(self._stop_event_loop(), self._eventLoop)
        self._eventThread.join()

    def cancel_pending(self) -> None:
        """Cancel every in-flight operation waiting on this client.

        Workers blocked in async_await() wait on future.result(None);
        if the event loop is stopped without cancelling those futures,
        they never resolve and the workers leak. Cancelling first lets
        each waiter raise CancelledError and exit.
        """
        with self._pending_lock:
            pending = list(self._pending_futures)
        for future in pending:
            with contextlib.suppress(Exception):
                future.cancel()

    def __enter__(self):
        return self

    def __exit__(self, _type, _value, _traceback):
        self.close()

    def async_await(self, coro, timeout=None):  # pylint: disable=C0116
        """Wait for async operation to complete.

        On macOS, CoreBluetooth requires occasional I/O operations for
        callbacks to be properly delivered. The debug logging provides this
        I/O when enabled, allowing the system to process pending callbacks.
        """
        logger.debug(f"async_await: waiting for {coro}")
        future = self.async_run(coro)
        # On macOS without debug logging, callbacks may not be delivered
        # unless we trigger some I/O. This is a known quirk of CoreBluetooth.
        sys.stdout.flush()
        result = future.result(timeout)
        logger.debug("async_await: complete")
        return result

    def async_run(self, coro):  # pylint: disable=C0116
        future = asyncio.run_coroutine_threadsafe(coro, self._eventLoop)
        with self._pending_lock:
            self._pending_futures.add(future)
        future.add_done_callback(self._forget_pending)
        return future

    def _forget_pending(self, future) -> None:
        with self._pending_lock:
            self._pending_futures.discard(future)

    def _run_event_loop(self):
        try:
            # Signal ready from WITHIN the loop to guarantee it's actually running
            self._eventLoop.call_soon(self._loop_ready.set)
            self._eventLoop.run_forever()
        finally:
            self._eventLoop.close()

    async def _stop_event_loop(self):
        self._eventLoop.stop()
