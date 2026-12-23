"""Meshtastic unit tests for writes that race with TCPInterface.close()."""

from unittest.mock import MagicMock, patch

import pytest

from ..tcp_interface import TCPInterface


@pytest.mark.unit
def test_TCPInterface_writeBytes_ignores_send_error_while_closing():
    """A heartbeat write that races with close() stays quiet."""
    iface = TCPInterface(hostname="localhost", noProto=True, connectNow=False)
    iface.socket = MagicMock()
    iface.socket.sendall.side_effect = BrokenPipeError(32, "Broken pipe")
    iface._wantExit = True

    with patch.object(iface, "_reconnect") as mock_reconnect, patch(
        "meshtastic.tcp_interface.logger"
    ) as mock_logger:
        iface._writeBytes(b"some data")

    mock_reconnect.assert_not_called()
    mock_logger.error.assert_not_called()


@pytest.mark.unit
def test_TCPInterface_writeBytes_uses_single_socket_snapshot():
    """A close() between the None check and sendall() cannot raise AttributeError."""
    iface = TCPInterface(hostname="localhost", noProto=True, connectNow=False)
    sock = MagicMock()

    # First read returns the socket, the next one returns None like close() does.
    reads = {"n": 0}

    class SocketDescriptor:
        def __get__(self, obj, objtype=None):
            reads["n"] += 1
            return sock if reads["n"] == 1 else None

        def __set__(self, obj, value):
            pass

    iface.__class__ = type(
        "RacingTCPInterface", (TCPInterface,), {"socket": SocketDescriptor()}
    )
    reads["n"] = 0

    with patch("meshtastic.tcp_interface.logger"):
        iface._writeBytes(b"some data")

    sock.sendall.assert_called_once_with(b"some data")
    assert reads["n"] == 1


@pytest.mark.unit
def test_sendToRadio_exits_when_closing_with_full_queue():
    """A closing interface must not wait forever for TX queue space."""
    from ..protobuf import mesh_pb2

    iface = TCPInterface(hostname="localhost", noProto=True, connectNow=False)
    iface.noProto = False
    iface._wantExit = True
    iface.queueStatus = MagicMock(free=0)
    msg = mesh_pb2.ToRadio()
    msg.packet.id = 42
    iface.queue[42] = msg

    with patch.object(iface, "_sendToRadioImpl") as mock_send:
        iface._sendToRadio(msg)

    mock_send.assert_not_called()
    assert iface.queue[42] is msg
