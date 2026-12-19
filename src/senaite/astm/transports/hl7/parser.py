# -*- coding: utf-8 -*-
"""HL7 v2 → :class:`Envelope` parser.

Turns a raw HL7 message (bytes, as captured by
:mod:`senaite.astm.transports.hl7.protocol`) into the same
:class:`Envelope` shape the ASTM transport produces, so downstream
consumers depend on one schema regardless of which transport the
device speaks.

Segment-to-bucket mapping:

================== ==============================
HL7 segment         Envelope bucket
================== ==============================
``MSH``             :attr:`Envelope.H`
``PID``             :attr:`Envelope.P`
``OBR``             :attr:`Envelope.O`
``OBX``             :attr:`Envelope.R`
``NTE``             :attr:`Envelope.C`
================== ==============================

The MSH also gains a ``sender`` key, derived from MSH-3, so a LIMS
consumer finds the analyzer's identity where an ASTM (H)eader record
would have put it. See :func:`_sender_from_msh`.

The raw HL7 text lands in :attr:`Metadata.hl7` so disk capture and
"send the original bytes" flows still work without re-encoding.

This module is intentionally lean: it does not interpret OBX values,
units, or flags. The HemoScreen-specific keyword mapping and
``OBR-4`` routing live in the instrument adapter (PR-8).
"""

import hl7

from senaite.astm.core.envelope import Envelope, Metadata

DEFAULT_ENCODING = "utf-8"

# Fallback when MSH-2 is missing or empty. HL7 fixes the encoding
# characters at `^~\&`, the first of which separates components
COMPONENT_SEPARATOR = "^"

# Bucket names mirror the ASTM record types the Envelope already
# carries. Mapping HL7 segments onto them keeps the public envelope
# schema transport-agnostic.
SEGMENT_BUCKETS = {
    "MSH": "H",
    "PID": "P",
    "OBR": "O",
    "OBX": "R",
    "NTE": "C",
}


def _decode(raw):
    """Return ``raw`` as a string regardless of input type."""
    if isinstance(raw, bytes):
        return raw.decode(DEFAULT_ENCODING, errors="replace")
    return raw


def _normalise_segments(text):
    """Ensure inter-segment terminators are ``\\r``.

    Captured files may end up with mixed line endings depending on
    how they were stored on disk. HL7 itself uses ``\\r``.
    """
    return text.replace("\r\n", "\r").replace("\n", "\r")


def _sender_from_msh(msh):
    """Build the ``sender`` an ASTM (H)eader record would carry.

    Consumers identify the analyzer by `H[0]["sender"]["name"]`, which
    the ASTM header gives them. HL7 has no such field: the sending
    application travels in MSH-3, and nothing in the MSH carries a
    serial or a software version. Deriving `sender` from MSH-3 lets one
    consumer serve both transports, which is the whole point of mapping
    HL7 segments onto the ASTM buckets in the first place.

    MSH-3 is an HD, so only its first component is the name. The
    component separator is the first of the encoding characters in
    MSH-2, not assumed to be `^`.

    :param msh: the MSH segment, as :func:`_segment_to_dict` renders it
    :returns: ``{"name": ..., "serial": "", "version": ""}``. The two
        empty values are kept so the shape matches the ASTM envelope;
        an analyzer that sends neither is simply matched on its name
    """
    encoding = msh.get("2") or COMPONENT_SEPARATOR
    separator = encoding[0]
    name = (msh.get("3") or "").split(separator)[0].strip()
    return {"name": name, "serial": "", "version": ""}


def _segment_to_dict(segment):
    """Convert one :class:`hl7.Segment` into ``{ "1": ..., "2": ... }``.

    Keys are stringified sequence numbers; fields with subcomponents
    are rendered as plain strings (joined by the original delimiter
    characters preserved by the ``hl7`` package).

    HL7's MSH numbering is irregular (MSH-1 is the field separator,
    MSH-2 is the encoding characters), but the ``hl7`` package
    transparently aligns indices so segment[3] is MSH-3, segment[1]
    is PID-1 etc. We mirror those indices.
    """
    out = {}
    # Skip index 0 — that's the segment name itself.
    for idx in range(1, len(segment)):
        out[str(idx)] = str(segment[idx])
    return out


def parse(raw):
    """Parse a raw HL7 v2 message into an :class:`Envelope`.

    :param raw: HL7 bytes (or string). MLLP framing must already be
        stripped by the transport layer — this function expects only
        the inner payload (segments separated by ``\\r`` or ``\\n``).
    :returns: A fully-populated :class:`Envelope`. The raw payload
        is stored verbatim in :attr:`Metadata.hl7`.
    :raises ValueError: when the input cannot be parsed as HL7 at
        all (no MSH segment, etc.).
    """
    text = _normalise_segments(_decode(raw))
    if not text.endswith("\r"):
        text = text + "\r"

    try:
        message = hl7.parse(text)
    except Exception as exc:
        raise ValueError(
            "Failed to parse HL7 message: {}".format(exc)) from exc

    buckets = {bucket: [] for bucket in SEGMENT_BUCKETS.values()}
    unmapped = {}
    for segment in message:
        name = str(segment[0])
        bucket = SEGMENT_BUCKETS.get(name)
        if bucket is None:
            unmapped.setdefault(name, []).append(
                _segment_to_dict(segment))
            continue
        buckets[bucket].append(_segment_to_dict(segment))

    if buckets["H"]:
        # Give consumers the identity they look for on an ASTM header
        buckets["H"][0]["sender"] = _sender_from_msh(buckets["H"][0])

    metadata_kwargs = {"hl7": text.rstrip("\r")}
    if unmapped:
        # Metadata accepts extras (extra="allow"). Surface segments
        # the bucket map doesn't know about so consumers can decide
        # what to do with them instead of us silently dropping them.
        metadata_kwargs["unmapped_segments"] = unmapped
    metadata = Metadata(**metadata_kwargs)
    return Envelope(metadata=metadata, **buckets)
