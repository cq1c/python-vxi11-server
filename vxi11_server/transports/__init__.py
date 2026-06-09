"""Direct (passthrough) VISA transport layer for the relay tool.

This build keeps only same-protocol *direct* relaying: each accepted client
connection is paired one-to-one with a TCP connection to the upstream target
and bytes are pumped both ways verbatim. No protocol decoding/re-encoding.

Public surface:

* :func:`parse_address` — turn a VISA resource string into an
  :class:`AddressInfo` describing transport kind + endpoint params.
* :func:`make_passthrough_source` — build a same-protocol passthrough source.

Three transports are supported: VXI-11 (``...::INSTR`` with named device,
resolved through the portmapper), HiSLIP (``...::hislipN::INSTR``) and raw TCP
socket (``...::PORT::SOCKET``).
"""

from .base import (
    AddressInfo,
    Transport,
    parse_address,
)
from .passthrough import make_passthrough_source

__all__ = [
    'AddressInfo',
    'Transport',
    'parse_address',
    'make_passthrough_source',
]
