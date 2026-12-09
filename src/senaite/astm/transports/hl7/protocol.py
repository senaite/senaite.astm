# -*- coding: utf-8 -*-
"""HL7-over-MLLP transport.

A slim :class:`asyncio.Protocol` that buffers incoming TCP bytes,
extracts complete MLLP-framed HL7 messages, dispatches each via a
caller-supplied ``frame_callback``, and writes back a communication-
level HL7 acknowledgement for every message it received.

The HL7 spec (HemoScreen HL7 Connectivity Protocol §3.2) mandates an
ACK before the device will send the next message, so even a
passthrough listener must respond. Parsing the inbound message
beyond the MSH header is intentionally out of scope here — the
parser layer (PR-7) takes the raw bytes and turns them into the
typed envelope.
"""

import asyncio
from datetime import datetime

from senaite.astm import logger
from senaite.astm.transports.hl7.framing import extract_messages
from senaite.astm.transports.hl7.framing import wrap

#: Used only when the message being acknowledged declares no version
#: of its own in MSH-12
DEFAULT_HL7_VERSION = b"2.4"
DEFAULT_ENCODING = b"^~\\&"
SEGMENT_SEPARATOR = b"\r"
FIELD_SEPARATOR = b"|"


def _now_hl7():
    return datetime.now().strftime("%Y%m%d%H%M%S")


def _parse_msh(message):
    """Return a minimal MSH summary used to build the ACK.

    Only the fields the ACK depends on are extracted: the encoding
    characters (MSH-2), the trigger event (MSH-9.2), the message
    control ID (MSH-10) and the version (MSH-12). Any parse failure
    returns the defaults so the protocol can still respond.

    :returns: ``(encoding, trigger, control_id, version)``
    """
    default = (DEFAULT_ENCODING, b"", b"", DEFAULT_HL7_VERSION)
    segments = message.split(SEGMENT_SEPARATOR)
    if not segments or not segments[0].startswith(b"MSH"):
        return default
    msh = segments[0]
    fields = msh.split(FIELD_SEPARATOR)

    def field(number, fallback=b""):
        # MSH-1 is the field separator itself, consumed when splitting,
        # so MSH-N lands at index N-1 for every N from 2 on
        index = number - 1
        if len(fields) <= index:
            return fallback
        return fields[index] or fallback

    encoding = field(2, DEFAULT_ENCODING)
    # MSH-9 is `<code>^<trigger>^<structure>`; the ACK repeats the
    # trigger and nothing else of it
    components = field(9).split(encoding[:1] or b"^")
    trigger = components[1] if len(components) > 1 else b""
    return encoding, trigger, field(10), field(12, DEFAULT_HL7_VERSION)


def build_ack(message, code="AA"):
    """Build an application-level ACK for ``message``.

    The acknowledgement repeats the trigger event of the message it
    answers: HL7 types it `ACK^<trigger>^ACK`, so an `OUL^R22` is
    answered with `ACK^R22^ACK` and an `ORU^R01` with `ACK^R01^ACK`.
    Analyzers do check it — the cobas pure rejects an acknowledgement
    with `AR` when MSH-9, MSH-11 or MSH-12 carry the wrong values — so
    the version is echoed from MSH-12 rather than asserted, and the
    processing ID is sent rather than left empty.

    :param message: The HL7 payload that just arrived (bytes,
        unwrapped from MLLP).
    :param code: ``"AA"`` for application accept, ``"AE"`` for
        application error. The HemoScreen spec also defines
        ``"CA"`` / ``"CE"`` for comm-level ACK/NAK but the device
        accepts AA/AE in practice.
    :returns: HL7 bytes (no MLLP framing — :func:`framing.wrap`
        is the caller's job).
    """
    encoding, trigger, control_id, version = _parse_msh(message)
    if isinstance(code, str):
        code = code.encode("ascii")
    timestamp = _now_hl7().encode("ascii")
    component = encoding[:1] or b"^"
    # A message that declares no trigger event leaves the ACK with the
    # bare message code, which is what HL7 asks for in its absence
    message_type = b"ACK"
    if trigger:
        message_type = component.join([b"ACK", trigger, b"ACK"])
    msh = b"|".join([
        b"MSH",
        encoding,
        b"",            # MSH-3 sending application (optional in ACK)
        b"",            # MSH-4 sending facility
        b"",            # MSH-5 receiving application
        b"",            # MSH-6 receiving facility
        timestamp,
        b"",            # MSH-8 security
        message_type,
        control_id,
        b"P",           # MSH-11 processing ID
        version,
    ])
    msa = b"|".join([b"MSA", code, control_id])
    return msh + b"\r" + msa + b"\r"


class HL7Protocol(asyncio.Protocol):
    """HL7-over-MLLP listener.

    Each TCP connection gets its own instance. Bytes are buffered
    across ``data_received`` calls and parsed greedily into MLLP
    blocks. For every complete block the protocol:

    1. invokes ``frame_callback(client, hl7_bytes)`` (must not raise);
    2. responds with an MLLP-wrapped ACK repeating the trigger event.
    """

    def __init__(self, frame_callback=None):
        logger.debug("HL7Protocol:constructor")
        self.frame_callback = frame_callback
        self.transport = None
        self.client = None
        self.buffer = b""

    def connection_made(self, transport):
        self.transport = transport
        self.client = self._client_key(transport)
        logger.debug("HL7 connection from %s", self.client)

    def connection_lost(self, ex):
        # Empty-buffer disconnect = TCP probe (Zabbix, load balancer,
        # etc.). Log at DEBUG so the routine churn doesn't drown out
        # the operationally-interesting case of a real client
        # dropping mid-message.
        if not self.buffer:
            logger.debug(
                "HL7 connection closed without data from %s", self.client)
        else:
            logger.warning(
                "Lost HL7 connection for %s with %d byte(s) buffered",
                self.client, len(self.buffer))
        self.buffer = b""

    def data_received(self, data):
        logger.debug("-> HL7 data from %s: %d bytes", self.client, len(data))
        self.buffer += data

        messages, self.buffer = extract_messages(self.buffer)
        for message in messages:
            self._dispatch(message)
            self._respond_ack(message)

    @staticmethod
    def _client_key(transport):
        peername = transport.get_extra_info("peername")
        return "{:s}:{:d}".format(*peername)

    def _dispatch(self, message):
        if self.frame_callback is None:
            logger.debug(
                "No frame_callback registered; dropping %d-byte HL7 "
                "message", len(message))
            return
        try:
            self.frame_callback(self.client, message)
        except Exception as exc:
            logger.error(
                "HL7 frame_callback raised %r; message dropped", exc)

    def _respond_ack(self, message):
        try:
            ack = build_ack(message, code="AA")
        except Exception as exc:
            logger.error(
                "Failed to build ACK for %s: %r — closing connection",
                self.client, exc)
            self.transport.close()
            return
        framed = wrap(ack)
        logger.debug("<- HL7 ACK to %s: %d bytes", self.client, len(framed))
        self.transport.write(framed)
