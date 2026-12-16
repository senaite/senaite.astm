# -*- coding: utf-8 -*-

from unittest.mock import MagicMock
from unittest.mock import Mock

from senaite.astm import codec
from senaite.astm.constants import ACK
from senaite.astm.constants import ENQ
from senaite.astm.instruments import i_smart_30
from senaite.astm.tests.base import ASTMTestBase
from senaite.astm.transports.astm.protocol import ASTMProtocol
from senaite.astm.wrapper import Wrapper


def wrap(record):
    """Returns the given record wrapped by the schema of this instrument
    """
    decoded = codec.decode_record(record.encode(), codec.ENCODING)
    return i_smart_30.INSTRUMENT.record_map[decoded[0]](*decoded)


class ISmart30(ASTMTestBase):
    """Test ASTM communication protocol for the i-SENS i-Smart 30 PRO, an
    electrolyte analyzer that measures sodium, potassium, chloride and
    ionised calcium from whole blood, serum, plasma or urine.
    """

    async def asyncSetUp(self):
        self.protocol = ASTMProtocol()

        # read instrument file
        path = self.get_instrument_file_path("i_smart_30.txt")
        self.lines = self.read_file_lines(path)

        # Mock transport and protocol objects
        self.transport = self.get_mock_transport()
        self.protocol.transport = self.transport
        self.mapping = i_smart_30.INSTRUMENT.record_map

    def get_mock_transport(self, ip="127.0.0.1", port=12345):
        transport = MagicMock()
        transport.get_extra_info = Mock(return_value=(ip, port))
        transport.write = MagicMock()
        return transport

    def test_communication(self):
        """Test common instrument communication
        """
        self.protocol.connection_made(self.transport)
        self.protocol.data_received(ENQ)

        for line in self.lines:
            self.protocol.data_received(line)
            self.transport.write.assert_called_with(ACK)

    def test_decode_messages(self):
        self.test_communication()

        data = {}
        keys = []

        for line in self.protocol.messages:
            records = codec.decode(line)

            self.assertTrue(isinstance(records, list), True)
            self.assertTrue(len(records) > 0, True)

            record = records[0]
            rtype = record[0]
            wrapper = self.mapping[rtype](*record)
            data[rtype] = wrapper.to_dict()
            keys.append(rtype)

        for key in keys:
            self.assertTrue(key in data)

    def test_i_smart_30_header_record(self):
        """Test the Header Record wrapper
        """
        record = Wrapper(self.lines).to_dict()["H"][0]

        self.assertEqual(record["sender"]["name"], "i-Smart 30 PRO")
        self.assertEqual(record["sender"]["serial"], "iSmart30000001")
        # the name the operator gave the analyzer, "-" when unnamed
        self.assertEqual(record["sender"]["label"], "i-smart30")
        self.assertEqual(record["sender"]["version"], "2.1.0.1")

        self.assertEqual(record["version"], "1394-97")

    def test_i_smart_30_patient_record(self):
        """Test the Patient Record wrapper
        """
        record = Wrapper(self.lines).to_dict()["P"][0]

        self.assertEqual(record["laboratory_id"], "PID002")

    def test_i_smart_30_order_record(self):
        """Test the Order Record wrapper
        """
        record = Wrapper(self.lines).to_dict()["O"][0]

        # the number the operator keyed in, which the laboratory knows
        self.assertEqual(record["sample_id"], "SID002")
        # the identifier the analyzer assigns itself, which it does not
        self.assertEqual(record["instrument"], "A200625999-S5")

        self.assertEqual(record["biomaterial"]["descriptor"], "Blood")

    def test_i_smart_30_result_records(self):
        """Test the Result Record wrapper
        """
        records = Wrapper(self.lines).to_dict()["R"]

        # one cartridge reports the four parameters it measures
        self.assertEqual(len(records), 4)
        self.assertEqual([r["test"]["name"] for r in records],
                         ["Na+", "K+", "Cl-", "Ca2+"])

        self.assertEqual(records[0]["value"], "136")
        self.assertEqual(records[0]["units"], "mmol/L")
        self.assertEqual(records[0]["status"], "F")
        self.assertEqual(records[0]["operator"], "OID002")

        # the range the analyzer read the value against
        self.assertEqual(records[0]["references"]["low"], "135")
        self.assertEqual(records[0]["references"]["high"], "145")
        self.assertEqual(records[0]["references"]["kind"], "Ref. Range")

        # a result inside its reference range, and one below it
        self.assertEqual(records[0]["abnormal_flag"]["range"], "N")
        self.assertEqual(records[1]["abnormal_flag"]["range"], "L")

        # the analyzer times the message by its first result record only
        self.assertEqual(records[0]["completed_at"], "20210114091759")
        for record in records[1:]:
            self.assertEqual(record["completed_at"], None)

    def test_parameter_type_of_a_measurement(self):
        """The measured parameter is the fifth component of the test id
        """
        record = wrap(r"R|1|^^^Na+^M|136|mmol/L||^N^||F|||||").to_dict()

        self.assertEqual(record["test"]["name"], "Na+")
        self.assertEqual(record["test"]["parameter_type"], "M")
        self.assertEqual(record["test"]["calibration_type"], None)

    def test_calibration_shifts_the_parameter_type(self):
        """A calibration result names its function in that component

        The "M" the measurement carries in the fifth component moves one
        along, into the sixth. A schema of five components would refuse the
        record, and with it every calibration the analyzer reports
        """
        for name, function in [("Measured1", "Measured1"),
                               ("Slope", "Slope"),
                               ("Drift2", "Drift2")]:
            record = wrap(
                r"R|1|^^^Na+^%s^M|145|mmol/L||^N^||F|||||" % name).to_dict()

            self.assertEqual(record["test"]["name"], "Na+")
            self.assertEqual(record["test"]["parameter_type"], function)
            self.assertEqual(record["test"]["calibration_type"], "M")

    def test_quality_control_records(self):
        """A quality control run names its lot and carries a verdict
        """
        order = wrap(
            r"O|1||A200625999-Q8||||||||||||QC^Other^210114^FULL RANGE"
            r"|||||||||||||||").to_dict()

        # no sample number: the laboratory did not order this run
        self.assertEqual(order["sample_id"], None)
        self.assertEqual(order["biomaterial"]["descriptor"], "QC")
        self.assertEqual(order["biomaterial"]["lot"], "Other")
        self.assertEqual(order["biomaterial"]["lot_description"],
                         "FULL RANGE")

        result = wrap(
            r"R|1|^^^Na+^M|142|mmol/L|20^250^QC Range|^N^ACCEPTED||F||||"
            r"20210114093210|").to_dict()

        self.assertEqual(result["references"]["kind"], "QC Range")
        self.assertEqual(result["abnormal_flag"]["qc_status"], "ACCEPTED")

    def test_a_parameter_the_analyzer_could_not_report(self):
        """The value arrives as a dash, with the reason in the flag

        The reason is read as text rather than as a closed set: the manual's
        own examples carry `PD`, which its table of codes does not list
        """
        record = wrap(
            r"R|4|^^^Ca2+^M|-|mmol/L||PD^^||F|||||").to_dict()

        self.assertEqual(record["value"], "-")
        self.assertEqual(record["abnormal_flag"]["error"], "PD")
        self.assertEqual(record["abnormal_flag"]["range"], None)

        slope_error = wrap(
            r"R|1|^^^Na+^Slope^M|-|||SE^^||F|||||").to_dict()

        self.assertEqual(slope_error["abnormal_flag"]["error"], "SE")

    def test_draw_time_is_read_as_hhmm(self):
        """The analyzer sends the draw time without seconds

        `strptime` matches one or two digits per directive, so reading
        `0830` with the canonical `%H%M%S` yields 08:03:00 — a sample
        quietly moved 27 minutes earlier. The field has to be read as
        `%H%M`
        """
        order = r"O|1|SID002|A200625999-S5||||0830||||||||Blood||||||||||" \
                r"|||||"

        self.assertEqual(wrap(order).to_dict()["sampled_at"], "0830")

        for value in ["0005", "2359"]:
            record = order.replace("0830", value)
            self.assertEqual(wrap(record).to_dict()["sampled_at"], value)


class ISmart30LiveTransmission(ASTMTestBase):
    """Test the schema against two transmissions as the analyzer sent them

    The frames of this fixture are the bytes an installed analyzer put on
    the wire, with the patient names and the operator replaced and the
    checksums recomputed. Nothing else was touched: the framing, the field
    layout and every value are the analyzer's own.

    Two of them are kept together because what they show only appears
    across a pair -- the capture date on the first result record of each
    message, and an operator on one transmission but not the other.
    """

    async def asyncSetUp(self):
        path = self.get_instrument_file_path("i_smart_30_live.txt")
        self.lines = self.read_file_lines(path)
        self.envelope = Wrapper(self.lines).to_dict()

    def test_two_messages_in_one_capture(self):
        """Each transmission keeps its own sample and its own results
        """
        envelope = self.envelope

        self.assertEqual(len(envelope["H"]), 2)
        self.assertEqual(len(envelope["O"]), 2)
        self.assertEqual(len(envelope["R"]), 8)

        self.assertEqual([o["sample_id"] for o in envelope["O"]],
                         ["5963", "5908"])

    def test_the_sample_is_not_the_cartridge(self):
        """The number the laboratory knows is the one the operator keyed in

        The analyzer puts its own identifier, the cartridge serial and the
        run number on it, in the field beside it. Reading that one would
        match no sample at all
        """
        order = self.envelope["O"][0]

        self.assertEqual(order["sample_id"], "5963")
        self.assertEqual(order["instrument"], "A260727237-S71")

    def test_the_analyzer_sends_no_patient_id(self):
        """Only a name reaches us, never an identifier

        The interface manual gives the patient id a field of its own, and
        this installation leaves it empty, so nothing but the sample number
        can tie a transmission to a sample
        """
        for patient in self.envelope["P"]:
            self.assertEqual(patient["laboratory_id"], None)

    def test_only_the_first_result_carries_the_date(self):
        """The analyzer dates each message once

        Read record by record, that leaves three of the four parameters of
        every cartridge without a capture date, and an analysis cannot be
        imported without one
        """
        results = self.envelope["R"]

        # four results per message, dated on the first of each
        self.assertEqual(results[0]["completed_at"], "20261201145131")
        self.assertEqual(results[4]["completed_at"], "20261127210747")

        for index in [1, 2, 3, 5, 6, 7]:
            self.assertEqual(results[index]["completed_at"], None)

    def test_a_result_older_than_its_transmission(self):
        """A stored result keeps the time it was measured

        The second message was sent on 1 December and carries a result
        completed on 27 November: the operator sent it again from the
        memory of the analyzer. Dating the analyses from the message rather
        than from the result would move it four days
        """
        header = self.envelope["H"][1]
        result = self.envelope["R"][4]

        self.assertEqual(header["timestamp"], "20261201160211")
        self.assertEqual(result["completed_at"], "20261127210747")
        # and the analyzer still reports it as not transmitted before
        self.assertEqual(result["status"], "F")

    def test_the_operator_is_sent_on_one_message_only(self):
        """It travels on the dated record, when it travels at all
        """
        self.assertEqual(self.envelope["R"][0]["operator"], None)
        self.assertEqual(self.envelope["R"][4]["operator"], "OP1")

    def test_ionised_calcium_reads_against_a_total_calcium_range(self):
        """Every ionised calcium this analyzer runs is flagged low

        The range configured on it, 2.28 to 2.69, is a total calcium range,
        and the parameter it is read against is ionised calcium, which runs
        around 1.1 mmol/L. Both samples of this capture come back flagged
        low on a value that is not. The flag is the analyzer's own and is
        imported from nowhere, but it is why the parameter is worth a
        service of its own before any of it is mapped
        """
        for index in [3, 7]:
            result = self.envelope["R"][index]

            self.assertEqual(result["test"]["name"], "Ca2+")
            self.assertEqual(result["units"], "mmol/L")
            self.assertEqual(result["references"]["low"], "2.28")
            self.assertEqual(result["references"]["high"], "2.69")
            self.assertEqual(result["abnormal_flag"]["range"], "L")

        self.assertEqual(self.envelope["R"][3]["value"], "1.05")
        self.assertEqual(self.envelope["R"][7]["value"], "1.07")

    def test_the_other_three_parameters_are_in_range(self):
        """Sodium, potassium and chloride read against their own ranges
        """
        expected = [("Na+", "135", "135", "145"),
                    ("K+", "3.7", "3.5", "5.1"),
                    ("Cl-", "99", "98", "107")]

        for result, (name, value, low, high) in zip(self.envelope["R"],
                                                    expected):
            self.assertEqual(result["test"]["name"], name)
            self.assertEqual(result["value"], value)
            self.assertEqual(result["units"], "mmol/L")
            self.assertEqual(result["references"]["low"], low)
            self.assertEqual(result["references"]["high"], high)
            self.assertEqual(result["abnormal_flag"]["range"], "N")
