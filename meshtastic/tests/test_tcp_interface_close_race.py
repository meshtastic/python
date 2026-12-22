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
