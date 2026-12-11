# -*- coding: utf-8 -*-
"""`senaite-astm-send` CLI — push captured ASTM, **HL7 v2** or
**CELL-DYN Emerald** files to a SENAITE LIMS push endpoint without
running a TCP listener.

Useful for replaying messages from `astm_messages/` or
`hl7_messages/` directly into a dev / staging SENAITE instance so
the consumer-side adapter (e.g.
`cermel.lims.adapters.astm_importer.ASTMImporter`) can be
exercised end-to-end without the device on the wire.

The wire format is auto-detected from the leading bytes (files
starting with ``MSH`` are HL7; CELL-DYN Emerald result frames start
with the ``EMD22AL`` frame header and the ``RESULT`` frame ID;
everything else is ASTM).
The
`-m / --message-format` option chooses what the LIMS receives:

- `json`  (default): parse each input file into an :class:`Envelope`
  and POST the typed JSON. This is what the
  `senaite.core.lis2a.import` consumer expects today.
- `astm`  : POST the original framed ASTM (or HL7) bytes verbatim
  (legacy consumers that re-parse raw payloads).
- `lis2a` : POST the framed-free LIS2-A flat string from
  `metadata.lis2a` (other legacy paths). HL7 inputs produce an
  empty `lis2a` field and should use `json` instead.
"""

import argparse
import logging
import os
import sys

from senaite.astm import logger
from senaite.astm.core import lims
from senaite.astm.core.envelope import serialize_envelope
from senaite.astm.core.lims import post_to_senaite
from senaite.astm.transports.emerald.framing import is_result_frame
from senaite.astm.transports.emerald.parser import is_sample_result
from senaite.astm.transports.emerald.parser import parse as parse_emerald
from senaite.astm.transports.hl7.parser import parse as parse_hl7
from senaite.astm.utils import parse_capture
from senaite.astm.utils import rebuild_checksums
from senaite.astm.wrapper import Wrapper

# Allowlist of P-record keys treated as non-PHI under --scrub-phi.
#
# The ASTM P record (see senaite.astm.records.PatientRecord) has
# 30+ fields, most of which carry identifiers, dates, addresses or
# medical free-text. A redact-by-allowlist policy is the only safe
# default for a privacy-guarantee flag: a previous version of this
# module shipped a hand-picked PHI_KEYS list which missed obvious
# identifiers (practice_id, laboratory_id, admission_date,
# diagnostic_code, hospital_*) and would have leaked them through.
#
# Kept under the allowlist: record metadata (type, seq), clinical
# demographics typically retained for context (sex, race), and
# clinical observations (height, weight, diet). The ASTM-reserved
# placeholder is also kept since it never carries a value.
PHI_NON_PHI_KEYS = frozenset((
    "type",
    "seq",
    "sex",
    "race",
    "height",
    "weight",
    "diet",
    "reserved",
))
PHI_REDACTION = "<REDACTED>"

# Record buckets the envelope splits frames into. Used to validate
# --filter-records / --drop-records arguments at parse time so a
# typo (e.g. "X") fails immediately instead of silently doing
# nothing.
RECORD_TYPES = ("H", "P", "O", "R", "C", "M", "L", "Q")


def _file_to_message(fh, message_format, rebuild=False,
                     substitutions=None,
                     scrub_phi=False, phi_keep=(),
                     keep_records=None, drop_records=None):
    """Read a captured ASTM or HL7 v2 file and produce one
    message for `post_to_senaite`.

    The wire format is auto-detected from the leading bytes:
    inputs that start with ``MSH`` are routed through the HL7
    parser, everything else through :func:`parse_capture` +
    :class:`Wrapper`. Both paths converge on the same typed
    :class:`Envelope`, so the downstream serialisation /
    scrubbing / record-filtering logic is shared.

    `rebuild=True` runs :func:`rebuild_checksums` over the input
    bytes first so a hand-edited capture (sample-id swap, PHI
    scrub) decodes without the codec asserting on the stale 2-byte
    trailer. Off by default so real wire captures aren't silently
    masked when the bytes were genuinely corrupt.

    `substitutions` is an optional list of `(old, new)` byte pairs
    applied to the raw bytes before any other processing. Used
    primarily to retarget the sample id of a captured message
    (`CLVB262200 -> CLVB262205`) so the same fixture can be
    replayed against successive registrations. Any substitution
    that changes a frame body invalidates the trailing checksum,
    so the typical companion flag is `--rebuild-checksums`.

    `scrub_phi=True` redacts every P-record value whose key is
    NOT in the non-PHI allowlist :data:`PHI_NON_PHI_KEYS`. The
    allowlist policy is the only safe default for a privacy
    flag — the ASTM P record has 30+ fields and a hand-picked
    blocklist will almost always miss something (an earlier
    version of this code did exactly that, missing practice_id,
    laboratory_id, admission_date, diagnostic_code and several
    hospital_* fields). Only the parsed-JSON path can be
    scrubbed safely; raw ASTM bytes and the flat LIS2-A text in
    `metadata.*` are not rewritten, so the caller should use
    `-m json`. `phi_keep` extends the allowlist with
    vendor-specific non-identifying fields.

    `keep_records` / `drop_records` (mutually exclusive; pass at
    most one) trim the parsed envelope's per-type buckets before
    serialisation. Useful for producing a stripped fixture that
    exercises one specific consumer path. Only the JSON output
    reflects the trimming — raw ASTM bytes and the flat LIS2-A
    text are vendor-specific and cannot be re-emitted from a
    pruned envelope.
    """
    raw = fh.read()
    if substitutions:
        raw = _apply_substitutions(raw, substitutions)
    wire = _detect_wire_format(raw)
    if wire == "astm" and rebuild:
        raw = rebuild_checksums(raw)
    if message_format == "astm":
        return raw

    envelope = _parse_envelope(raw, wire)
    if wire == "emerald" and not is_sample_result(envelope):
        # QC, calibration and repeatability frames are captured by
        # `senaite-emerald-server`, but not pushed: skip them here too
        return None
    if scrub_phi:
        _scrub_envelope_phi(envelope, phi_keep)
    if keep_records or drop_records:
        _filter_envelope_records(envelope, keep_records, drop_records)
    return serialize_envelope(envelope, message_format)


def _detect_wire_format(raw):
    """Return ``"hl7"`` when the input is an HL7 v2 message,
    ``"emerald"`` when it is a CELL-DYN Emerald result frame,
    ``"astm"`` otherwise.

    HL7 v2 messages start with an MSH segment (literal ``b"MSH"``).
    CELL-DYN Emerald result frames, as captured by
    `senaite-emerald-server` or exported by the instrument to a USB
    drive, start with the frame header, with the machine name and the
    serial number (``EMD22AL;1;310618-000034;<login>``), followed by
    the frame ID ``RESULT``. ASTM captures start with
    ENQ / STX or a leading newline. The sniff is deliberately cheap —
    no full parse — so a slightly weird input still flows through the
    existing ASTM path and the parser's own error becomes the failure
    mode.
    """
    if raw.lstrip().startswith(b"MSH"):
        return "hl7"
    if is_result_frame(raw):
        return "emerald"
    return "astm"


def _parse_envelope(raw, wire):
    """Parse ``raw`` into an :class:`Envelope` using the parser
    appropriate to ``wire``."""
    if wire == "hl7":
        return parse_hl7(raw)
    if wire == "emerald":
        return parse_emerald(raw)
    frames = parse_capture(raw)
    return Wrapper(frames).to_envelope()


def _apply_substitutions(raw, substitutions):
    """Apply each `(old, new)` byte pair to `raw` in order.

    Plain `bytes.replace` — global, literal, no regex. Order
    matters only when the user supplies pairs that overlap each
    other, in which case the explicit ordering is the only sane
    contract.
    """
    for old, new in substitutions:
        raw = raw.replace(old, new)
    return raw


def _parse_substitution(value):
    """Argparse type converter for `--substitute-sample-id`.

    Accepts `OLD=NEW`; rejects forms with no `=` or an empty side.
    Returns the pair as bytes (latin-1; ASTM payloads are 8-bit
    clean), so the substitution can be applied directly to the
    raw capture stream without an intermediate decode.
    """
    if "=" not in value:
        raise argparse.ArgumentTypeError(
            "expected OLD=NEW, got %r" % value)
    old, new = value.split("=", 1)
    if not old:
        raise argparse.ArgumentTypeError(
            "OLD side of substitution is empty: %r" % value)
    return (old.encode("latin-1"), new.encode("latin-1"))


def _scrub_envelope_phi(envelope, keep_keys=()):
    """Redact every P-record value whose key is not in the
    non-PHI allowlist, in place. The allowlist defaults to
    :data:`PHI_NON_PHI_KEYS`; `keep_keys` extends it for
    vendor-specific non-identifying fields.

    Also drops the verbatim payloads in `metadata.astm`,
    `metadata.lis2a`, `metadata.hl7` and `metadata.emerald` (the raw
    CELL-DYN Emerald frame, an extra field of the metadata, that holds
    the patient's name and ID) so a JSON-scrubbed message can't be
    pulled back to its un-scrubbed raw form by a downstream
    consumer that only looks at metadata.
    """
    allowed = PHI_NON_PHI_KEYS | frozenset(keep_keys)
    for patient in envelope.P:
        for key in list(patient.keys()):
            if key not in allowed and patient[key]:
                patient[key] = PHI_REDACTION
    if envelope.metadata.astm:
        envelope.metadata.astm = ""
    if envelope.metadata.lis2a:
        envelope.metadata.lis2a = ""
    if envelope.metadata.hl7:
        envelope.metadata.hl7 = ""
    if getattr(envelope.metadata, "emerald", None):
        envelope.metadata.emerald = ""


def _filter_envelope_records(envelope, keep, drop):
    """Trim per-type buckets on `envelope` in place.

    Exactly one of `keep` / `drop` is honoured; the caller has
    already validated they are not both set.
    """
    if keep:
        for rt in RECORD_TYPES:
            if rt not in keep:
                getattr(envelope, rt)[:] = []
    elif drop:
        for rt in drop:
            getattr(envelope, rt)[:] = []


def _parse_record_list(value):
    """Argparse type converter for `--filter-records` / `--drop-records`.

    Accepts a comma-separated list of record-type letters. Each
    letter is normalised to upper-case; unknown letters fail
    parsing so a typo can't silently no-op.
    """
    parts = [p.strip().upper() for p in value.split(",") if p.strip()]
    if not parts:
        raise argparse.ArgumentTypeError(
            "expected a comma-separated list of record types, "
            "got %r" % value)
    bad = [p for p in parts if p not in RECORD_TYPES]
    if bad:
        raise argparse.ArgumentTypeError(
            "unknown record type(s) %s; known: %s"
            % (",".join(bad), ",".join(RECORD_TYPES)))
    return tuple(parts)


def main():
    parser = argparse.ArgumentParser(
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
        description=__doc__.splitlines()[0])

    astm_group = parser.add_argument_group("ASTM")
    lims_group = parser.add_argument_group("SENAITE LIMS")

    astm_group.add_argument(
        "-i", "--infile",
        type=argparse.FileType("rb"), nargs="+",
        help="ASTM or HL7 v2 file(s) to send to SENAITE. The "
             "wire format is auto-detected from the leading "
             "bytes (files starting with 'MSH' are HL7).")

    astm_group.add_argument(
        "--substitute-sample-id", dest="substitutions",
        action="append", default=[], metavar="OLD=NEW",
        type=_parse_substitution,
        help="Replace every occurrence of OLD with NEW in the raw "
             "capture before parsing. Repeatable. Primary use: "
             "retarget a captured ASTM file to a different sample "
             "id so the same fixture can be replayed against a "
             "fresh registration without editing the file. The "
             "substitution invalidates the affected frame's "
             "checksum, so combine with --rebuild-checksums.")

    astm_group.add_argument(
        "--validate-only", action="store_true",
        help="Parse each input file into the typed envelope and "
             "report success or failure per file. Does not push to "
             "a LIMS and does not write any output. Exits with a "
             "non-zero status equal to the number of files that "
             "failed to parse. Useful as a CI check that a captured "
             "fixture still rounds through the codec + envelope "
             "schema after changes to either.")

    astm_group.add_argument(
        "--scrub-phi", action="store_true",
        help="Redact patient-identifying fields in every P record "
             "(name, birthdate, address, phone, IDs, diagnosis, "
             "medication) with '<REDACTED>' before serialising. "
             "Also clears the verbatim metadata.astm / "
             "metadata.lis2a payloads so the un-scrubbed bytes "
             "do not leak through. Requires --message-format json; "
             "the raw / flat formats cannot be rewritten safely.")

    astm_group.add_argument(
        "--scrub-phi-keep-field", dest="phi_keep",
        action="append", default=[], metavar="KEY",
        help="Additional P-record key to KEEP unredacted under "
             "--scrub-phi (vendor-specific non-identifying field "
             "that isn't part of the default allowlist). "
             "Repeatable. The default allowlist is "
             "type/seq/sex/race/height/weight/diet/reserved; "
             "everything else in the P record is redacted.")

    astm_group.add_argument(
        "--filter-records", type=_parse_record_list, default=None,
        metavar="TYPES",
        help="Keep only the listed record-type buckets in the "
             "parsed envelope; drop the rest. Example: "
             "--filter-records H,O,R keeps headers, orders, "
             "results. Mutually exclusive with --drop-records. "
             "Requires --message-format json (raw and flat "
             "outputs cannot be re-emitted from a pruned "
             "envelope).")

    astm_group.add_argument(
        "--drop-records", type=_parse_record_list, default=None,
        metavar="TYPES",
        help="Drop the listed record-type buckets from the parsed "
             "envelope; keep the rest. Example: --drop-records C,M "
             "drops comments and manufacturer rows. Mutually "
             "exclusive with --filter-records. Requires "
             "--message-format json.")

    astm_group.add_argument(
        "--rebuild-checksums", action="store_true",
        help="Recompute the 2-byte trailer of every ASTM frame "
             "before parsing. Use this when replaying a capture "
             "that has been hand-edited (sample-id swap, PHI "
             "scrub, etc.) — the edit invalidates the original "
             "checksum and the codec asserts at parse time. Off "
             "by default so genuine wire corruption is not "
             "silently masked.")

    astm_group.add_argument(
        "-o", "--output", type=str, default=None,
        help="Write the converted message(s) instead of pushing "
             "to a LIMS. Use `-` for stdout (single input only); "
             "a directory path to write one file per input "
             "(named <input-stem>.<ext> for the chosen "
             "--message-format); or a regular file path (single "
             "input only). When set, --url is ignored.")

    lims_group.add_argument(
        "-u", "--url", type=str,
        help="SENAITE URL with credentials in the format "
             "http(s)://<user>:<password>@<senaite_url>")

    lims_group.add_argument(
        "-c", "--consumer", type=str,
        default="senaite.core.lis2a.import",
        help="SENAITE push consumer interface")

    lims_group.add_argument(
        "-m", "--message-format", type=str, default="json",
        choices=("json", "astm", "lis2a"),
        help="Format of the messages sent to SENAITE. `json` parses "
             "each input file into a typed envelope and POSTs it as "
             "JSON (matches the default of `senaite-astm-server`); "
             "`astm` and `lis2a` send the raw payload variants.")

    lims_group.add_argument(
        "-r", "--retries", type=int, default=3,
        help="Number of push attempts on transient failures")

    lims_group.add_argument(
        "-d", "--delay", type=int, default=5,
        help="Seconds between push retries")

    lims_group.add_argument(
        "--dry-run", action="store_true",
        help="Log the URL, consumer, message count and per-message "
             "format + byte size that would be pushed to the LIMS, "
             "then exit without opening a connection. The URL "
             "password is masked. Useful for confirming the right "
             "target and payload before committing.")

    parser.add_argument(
        "-v", "--verbose", action="store_true",
        help="Verbose logging")

    args = parser.parse_args()

    logger.setLevel(
        logging.DEBUG if args.verbose else logging.INFO)
    # Idempotent: avoid stacking duplicate StreamHandlers when the
    # CLI is invoked repeatedly under one Python process (test
    # suites, supervisord short-restart cycles).
    if not any(isinstance(h, logging.StreamHandler)
               and not isinstance(h, logging.FileHandler)
               for h in logger.handlers):
        logger.addHandler(logging.StreamHandler())

    if not args.infile:
        return

    if args.validate_only:
        failures = _validate_only(args.infile, args.rebuild_checksums)
        # Cap exit code at 1 so it never overflows the 8-bit POSIX
        # exit-code range. 300 failed fixtures would otherwise wrap
        # to 44 and a CI step might mis-classify that as success.
        sys.exit(1 if failures else 0)

    if args.scrub_phi and args.message_format != "json":
        logger.error(
            "--scrub-phi requires --message-format json; "
            "raw ASTM bytes and the flat LIS2-A text cannot be "
            "rewritten safely.")
        return
    if args.filter_records and args.drop_records:
        logger.error(
            "--filter-records and --drop-records are mutually "
            "exclusive; pass at most one.")
        return
    if (args.filter_records or args.drop_records) \
            and args.message_format != "json":
        logger.error(
            "--filter-records / --drop-records require "
            "--message-format json; raw ASTM and flat LIS2-A "
            "cannot be re-emitted from a pruned envelope.")
        return
    if not args.output and not args.url:
        logger.error("No --url or --output provided; nothing to do.")
        return

    messages = []
    for fh in args.infile:
        name = getattr(fh, "name", "<stream>")
        try:
            message = _file_to_message(
                fh, args.message_format,
                rebuild=args.rebuild_checksums,
                substitutions=args.substitutions,
                scrub_phi=args.scrub_phi,
                phi_keep=args.phi_keep,
                keep_records=args.filter_records,
                drop_records=args.drop_records)
        except Exception as exc:
            logger.error(
                "Failed to prepare %s as %s: %s",
                name, args.message_format, exc)
            continue
        if message is None:
            logger.info("Skipping %s: not the result of a sample", name)
            continue
        messages.append((name, message))

    if not messages:
        return

    if args.output:
        _write_outputs(messages, args.output, args.message_format)
        return

    if args.dry_run:
        _print_dry_run(
            messages, args.url, args.consumer,
            args.message_format)
        return

    session = lims.Session(args.url)
    post_to_senaite(
        [m for _, m in messages], session,
        retries=args.retries, delay=args.delay,
        consumer=args.consumer)


def _write_outputs(messages, output, message_format):
    """Write converted `messages` to `output` instead of pushing.

    `output` resolves to:

    - `-` — write to stdout. Single input only.
    - existing directory — one file per input named
      `<input-stem>.<ext>` where `<ext>` is derived from the
      message format.
    - any other path — write to that file. Single input only.
    """
    if output == "-":
        if len(messages) > 1:
            logger.error(
                "--output - (stdout) requires a single input; "
                "got %d.", len(messages))
            return
        _write_one(sys.stdout.buffer, messages[0][1])
        return

    if os.path.isdir(output):
        ext = _format_extension(message_format)
        for path, msg in messages:
            stem = os.path.splitext(os.path.basename(path))[0]
            target = os.path.join(output, "{}.{}".format(stem, ext))
            with open(target, "wb") as fh:
                _write_one(fh, msg)
        return

    if len(messages) > 1:
        logger.error(
            "--output %s must be a directory for multi-input "
            "runs; got %d inputs.", output, len(messages))
        return
    with open(output, "wb") as fh:
        _write_one(fh, messages[0][1])


def _print_dry_run(messages, url, consumer, message_format):
    """Log what would be sent to the LIMS without opening a
    connection. The URL's password component is masked so the
    output is safe to paste into a bug report."""
    logger.info("DRY RUN — no request will be sent")
    logger.info("  url:      %s", _mask_url_password(url))
    logger.info("  consumer: %s", consumer)
    logger.info("  format:   %s", message_format)
    logger.info("  messages: %d", len(messages))
    for path, msg in messages:
        size = len(msg) if msg is not None else 0
        logger.info("    - %s (%d bytes)", path, size)


def _mask_url_password(url):
    """Return `url` with the password component replaced by ***.

    Accepts the project's standard form
    `http(s)://user:password@host[:port]/path`. Returns the URL
    unchanged when no credentials are embedded."""
    if not url or "@" not in url:
        return url or ""
    scheme, _, rest = url.partition("://")
    if "@" not in rest:
        return url
    creds, _, tail = rest.partition("@")
    if ":" not in creds:
        return url
    user, _, _ = creds.partition(":")
    return "{}://{}:***@{}".format(scheme, user, tail)


def _validate_only(infiles, rebuild):
    """Parse each capture into the typed envelope and report
    success or failure per file. Returns the number of failures
    (so the CLI exit code is `failure-count`)."""
    failures = 0
    for fh in infiles:
        name = getattr(fh, "name", "<stream>")
        try:
            _file_to_message(fh, "json", rebuild=rebuild)
        except Exception as exc:
            failures += 1
            logger.error("INVALID %s: %s", name, exc)
            continue
        logger.info("OK      %s", name)
    return failures


def _write_one(fh, msg):
    if isinstance(msg, str):
        msg = msg.encode("utf-8")
    fh.write(msg)


def _format_extension(message_format):
    return {"json": "json", "astm": "astm", "lis2a": "txt"}.get(
        message_format, "txt")


if __name__ == "__main__":
    main()
