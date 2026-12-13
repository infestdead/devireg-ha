"""Async Python client for the SecureDeviceGrid (SDG) protocol.

A port of the client side of OpenSDG by Pavel Fedin (Sonic-Amiga):
https://github.com/Sonic-Amiga/opensdg (GPL-3.0). This code is licensed under
GPL-3.0. SecureDeviceGrid is proprietary technology of Trifork; this project is
not affiliated with or endorsed by Danfoss or Trifork.
"""

from .errors import (
    ConnectionClosed,
    ConnectionRefused,
    PairingFailed,
    PeerSilent,
    PeerTimeout,
    ProtocolError,
    SDGError,
)
from .grid import GRID_HOSTNAME, Grid, generate_private_key, public_key
from .tunnel import Tunnel

__all__ = [
    "GRID_HOSTNAME",
    "ConnectionClosed",
    "ConnectionRefused",
    "Grid",
    "PairingFailed",
    "PeerSilent",
    "PeerTimeout",
    "ProtocolError",
    "SDGError",
    "Tunnel",
    "generate_private_key",
    "public_key",
]
