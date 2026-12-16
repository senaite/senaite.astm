# -*- coding: utf-8 -*-

import re

from senaite.astm import records
from senaite.astm.core.instrument import Instrument
from senaite.astm.core.instrument import register_instrument
from senaite.astm.fields import ComponentField
from senaite.astm.fields import ConstantField
from senaite.astm.fields import DateTimeField
from senaite.astm.fields import NotUsedField
from senaite.astm.fields import TextField
from senaite.astm.fields import TimeField
from senaite.astm.mapping import Component

VERSION = "1.0.0"
HEADER_RX = re.compile(rb".*i-Smart 30 PRO\^")


class DrawTimeField(TimeField):
    """Mapping field for the time a sample was drawn

    The analyzer sends this one as `hhmm`, without the seconds the canonical
    format carries (*i-SENS, i-Smart 30 PRO Service Manual, 10. Interface
    Protocols, PN 7950 Rev.1*, section 10.4, Test Order Record, field 8).

    `hhmm` has to be the format the field is read with, not merely one it
    also accepts, because `strptime` matches one or two digits per
    directive: read with the canonical `%H%M%S`, a draw time of `0830`
    parses as 08:03:00, quietly moving the sample 27 minutes earlier
    """
    format = "%H%M"


class HeaderRecord(records.HeaderRecord):
    """Message Header Record (H)

    Example:
    H|\\^&|||i-Smart 30 PRO^iSmart30000001^i-smart30^2.1.0.1||||||||1394-97|20210114091816
    """  # noqa: E501
    sender = ComponentField(
        Component.build(
            # H.5.1 Model name (always "i-Smart 30 PRO")
            TextField(name="name"),
            # H.5.2 Serial number of the analyzer
            TextField(name="serial"),
            # H.5.3 Name the operator gave the analyzer, "-" when unnamed
            TextField(name="label"),
            # H.5.4 Software version
            TextField(name="version"),
        ))

    # H.13.1 ASTM version used, always "1394-97"
    version = TextField()


class PatientRecord(records.PatientRecord):
    """Patient Information Record (P)

    Null in every field but the type and the sequence number when the
    message carries a quality control or a calibration result.

    Example:
    P|1||PID002||Park^Ryu|||||||||||||||||||||||||||||
    """
    # P.4.1 Patient ID
    laboratory_id = TextField()


class OrderRecord(records.OrderRecord):
    """Order Record (O)

    Example:
    O|1|SID002|A200625999-S5||||||||||||Blood|||||||||||||||
    """
    # O.3.1 The sample number the operator keyed in. Empty on a quality
    # control or calibration run, which the laboratory does not order
    sample_id = TextField()

    # O.4.1 The identifier the analyzer assigns itself, as
    # `<cartridge serial>-<kind><n>`, where kind is S for a sample, Q for a
    # quality control and C for a calibration. It is not the sample
    instrument = TextField()

    # O.8.1 Time the sample was drawn
    sampled_at = DrawTimeField()

    # O.16 Specimen descriptor. "Blood" or "Urine" for a patient sample,
    # otherwise what the run was: "QC", "1PCal" or "2PCal". A quality
    # control names its lot in the components that follow
    biomaterial = ComponentField(
        Component.build(
            TextField(name="descriptor"),
            TextField(name="lot"),
            NotUsedField(name="_"),
            TextField(name="lot_description"),
        ))


class CommentRecord(records.CommentRecord):
    """Comment Record (C)

    Example:
    C|1|I||G
    """


class ResultRecord(records.ResultRecord):
    """Record to transmit analytical data

    Examples:
    R|1|^^^Na+^M|136|mmol/L|135^145^Ref. Range|^N^||F||OID002||20210114091759|
    R|2|^^^K+^M|3.4|mmol/L|3.5^5.1^Ref. Range|^L^||F|||||
    R|4|^^^Ca2+^M|-|mmol/L||PD^^||F|||||
    R|1|^^^Na+^Measured1^M|145|mmol/L||^N^||F||||20210114093336|
    """

    test = ComponentField(
        Component.build(
            NotUsedField(name="_"),
            NotUsedField(name="__"),
            NotUsedField(name="___"),
            # R.3.4 Parameter: Na+, K+, Cl- or Ca2+
            TextField(name="name"),
            # R.3.5 "M", the measured parameter, on a patient or quality
            # control result. A calibration result carries the function it
            # reports here instead -- Measured1, Slope, Drift2 and so on --
            # and moves the "M" one component along, into R.3.6
            TextField(name="parameter_type"),
            # R.3.6 Filled on a calibration result only
            TextField(name="calibration_type"),
        ))

    # R.4.1 Measurement value. A parameter the analyzer could not report
    # arrives as "-", with the reason in the abnormal flag
    value = TextField()

    # R.5.1 Units
    units = TextField()

    # R.6 Range the value is read against, as `low^high^kind`, where kind
    # says which range it is: "Ref. Range", "QC Range" or "Reportable"
    references = ComponentField(
        Component.build(
            TextField(name="low"),
            TextField(name="high"),
            TextField(name="kind"),
        ))

    # R.7 Status of the result, as `error^range^qc_status`
    abnormal_flag = ComponentField(
        Component.build(
            # R.7.1 Why the analyzer could not report a value: SE slope
            # error, IE insufficient sample, CE incalculable, DE drift
            # error, "<" or ">" out of measuring range. Read as text rather
            # than a closed set, because the manual's own examples carry a
            # code its table does not list (`PD^^`, on a parameter the
            # cartridge does not measure in urine)
            TextField(name="error"),
            # R.7.2 Where the value falls: N normal, L or H outside the
            # reference range, LL or HH outside the critical range, F a
            # calibration error, "-" no range configured
            TextField(name="range"),
            # R.7.3 Verdict on a quality control run, ACCEPTED or
            # DISCARDED. Never sent for a patient or calibration result
            TextField(name="qc_status"),
        ))

    # R.9.1 Whether the analyzer had sent this result before: "F" the first
    # time, "R" on a retransmission
    status = TextField()

    # R.11.1 Operator ID
    operator = TextField()

    # R.13.1 Time the test was completed. The analyzer sends it on the
    # first result record of a message and leaves it empty on the rest
    completed_at = DateTimeField()


class TerminatorRecord(records.TerminatorRecord):
    """Message Termination Record (L)

    Example:
    L|1|N
    """
    # L.3.1 Termination code, always "N" for a normal termination
    code = ConstantField(default="N")


@register_instrument
class ISmart30(Instrument):
    """i-SENS i-Smart 30 PRO

    An electrolyte analyzer that measures sodium, potassium, chloride and
    ionised calcium from whole blood, serum, plasma or urine.

    It transmits LIS1-A/LIS2-A2 and never receives: the analyzer sends its
    results and takes no orders back, so no host query is answered.

    Two departures from E1381 framing are intrinsic to this analyzer and
    both need the codec to accept them: it sends one record per frame and
    closes each with a bare `<ETX>` rather than `<CR><ETX>`, and it ends
    every record but the terminator with a trailing field delimiter.

    Reference: *i-SENS, i-Smart 30 PRO Service Manual, 10. Interface
    Protocols, PN 7950 Rev.1, September 2023*
    """
    name = "i_smart_30"
    header_regex = HEADER_RX
    version = VERSION
    record_map = {
        "H": HeaderRecord,
        "P": PatientRecord,
        "O": OrderRecord,
        "C": CommentRecord,
        "R": ResultRecord,
        "L": TerminatorRecord,
    }


INSTRUMENT = ISmart30()
