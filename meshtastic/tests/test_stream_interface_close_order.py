"""Meshtastic unit tests for the order of writes and stream close in StreamInterface.close()."""

import threading
import time
from unittest.mock import patch

import pytest

from ..stream_interface import StreamInterface


class _FakeStream:
    """A stream whose read returns once shutdown has been requested."""

    def __init__(self, iface):
        self.iface = iface
        self.events = []
        self.closed = False

    def read(self, length):
        deadline = time.monotonic() + 2.0
        while not self.iface._wantExit and time.monotonic() < deadline:
            time.sleep(0.005)
        return None

    def write(self, data):
        # The reader must still be running so the disconnect write lands.
        assert not self.iface._wantExit
        assert self.iface._stopQueue
        assert not self.closed
        self.events.append("write")

    def flush(self):
        assert not self.closed
        self.events.append("flush")

    def close(self):
        self.closed = True
        self.events.append("close")


class _TestStream(StreamInterface):
    pass


@pytest.mark.unit
def test_StreamInterface_close_writes_disconnect_before_reader_stops():
    """The disconnect write and flush finish before the reader closes the stream."""
    iface = _TestStream(noProto=False, connectNow=False)
    fake = _FakeStream(iface)
    iface.stream = fake
    iface._rxThread = threading.Thread(
        target=iface._StreamInterface__reader, daemon=True
    )
    iface._rxThread.start()

    iface.close()

    assert fake.events[:2] == ["write", "flush"]
    assert fake.events[-1] == "close"
    assert iface.stream is None


@pytest.mark.unit
def test_StreamInterface_close_unblocks_tx_queue_wait_without_stopping_reader():
    """_stopQueue stops a full-queue wait during close while _wantExit stays clear."""
    from ..protobuf import mesh_pb2

    iface = _TestStream(noProto=False, connectNow=False)
    iface.queueStatus = type("QueueStatus", (), {"free": 0})()
    msg = mesh_pb2.ToRadio()
    msg.packet.id = 42
    iface.queue[42] = msg
    iface._stopQueue = True

    with patch.object(iface, "_sendToRadioImpl") as mock_send:
        iface._sendToRadio(msg)
    mock_send.assert_not_called()
    assert iface._wantExit is False
    assert iface.queue[42] is msg
