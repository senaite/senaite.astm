# -*- coding: utf-8 -*-
"""Boditech ichroma II — HL7 ``OUL^R24`` parsing.

The fixtures are messages an installed analyzer put on the wire, with
the patient names, the operator and the device serial replaced; the
field layout and every result are the device's own.

What these tests pin is mostly where the device departs from *LIS
Communication Protocol Specification HL7 Rev. 0.6*, because a reader
of that document alone gets each of them wrong:

- the MSH fields are shifted one position left of the specification;
- no specimen identifier is sent, in any field;
- only the first OBX of a message names its parameter;
- ORC and SPM are not bucketed, so they reach a consumer through
  ``metadata.unmapped_segments``.

The dates in the fixtures are a year behind: the clock of the
analyzer they came from is wrong, and every message it sends is
stamped with the right day, month and time of the previous year.
They are kept as sent, because what a parser test pins is what
arrived, but no date here should be read as the date of capture.

Device-specific interpretation stays out of this package, as it does
for the HemoScreen: these tests cover the parse, not the mapping.
"""

import os
import unittest

from senaite.astm.transports.hl7.parser import parse

HERE = os.path.dirname(__file__)
FIXTURE_DIR = os.path.join(HERE, "data", "hl7")


def load_fixture(name):
    with open(os.path.join(FIXTURE_DIR, name), "rb") as fh:
        return fh.read()


class IchromaHeaderTest(unittest.TestCase):
    """The MSH segment, which the firmware shifts"""

    @classmethod
    def setUpClass(cls):
        cls.envelope = parse(load_fixture("ichroma_ii_single_result.hl7"))

    def test_message_type_is_an_unsolicited_observation(self):
        msh = self.envelope.H[0]
        self.assertEqual(msh["9"], "OUL^R24^OUL_R24")
        self.assertEqual(msh["12"], "2.6")

    def test_the_header_is_shifted_one_field_left_of_the_spec(self):
        """Rev. 0.6 puts the protocol version in MSH-4, the model in
        MSH-5 and the device serial in MSH-6. This firmware puts them
        in MSH-3, MSH-4 and MSH-5, and leaves MSH-6 empty. Read as the
        document describes, the serial is taken for the model name
        """
        msh = self.envelope.H[0]

        self.assertEqual(msh["3"], "1")
        self.assertEqual(msh["4"], "ichroma2")
        self.assertEqual(msh["5"], "NC000000")
        self.assertEqual(msh["6"], "")

    def test_the_shift_is_confirmed_by_the_spec_own_rule(self):
        """The specification requires ORC-18 to match MSH-6. It does
        not: it matches MSH-5, which is where the serial really is
        """
        msh = self.envelope.H[0]
        orc = self.envelope.metadata.unmapped_segments["ORC"][0]

        self.assertEqual(orc["18"], "NC000000")
        self.assertEqual(orc["18"], msh["5"])
        self.assertNotEqual(orc["18"], msh["6"])


class IchromaNoSpecimenIdTest(unittest.TestCase):
    """Nothing in the message identifies a specimen"""

    @classmethod
    def setUpClass(cls):
        cls.envelope = parse(load_fixture("ichroma_ii_single_result.hl7"))

    def test_the_specimen_barcode_and_device_id_are_empty(self):
        """PID-3 is the specimen barcode and PID-4 the identifier the
        device assigns. Both are empty, so neither can match a sample
        """
        pid = self.envelope.P[0]

        self.assertEqual(pid["3"], "")
        self.assertEqual(pid["4"], "")

    def test_the_only_identifier_is_a_free_text_patient_name(self):
        """PID-2 is the operator-keyed field. It holds a name, typed
        by hand, and the captures show the same patient spelled
        differently between runs
        """
        pid = self.envelope.P[0]

        self.assertEqual(pid["2"], "DOE JANE")

    def test_the_specimen_segment_carries_a_lot_not_a_specimen(self):
        """SPM-2 is the cartridge lot and SPM-19 its expiry date. A
        lot is shared by every sample run on it, so it identifies the
        reagent, never the specimen
        """
        spm = self.envelope.metadata.unmapped_segments["SPM"][0]

        self.assertEqual(spm["1"], "1")
        self.assertEqual(spm["2"], "DFRUDF12")
        self.assertEqual(spm["19"], "20251130")


class IchromaOrderTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.envelope = parse(load_fixture("ichroma_ii_single_result.hl7"))

    def test_the_order_names_the_test_and_the_run(self):
        obr = self.envelope.O[0]

        self.assertEqual(obr["2"], "Ferritin")
        # OBR-3 is the mode: 0 or G general, 1 or Q control, 2 or C
        # calibration. Every message captured so far is a general run
        self.assertEqual(obr["3"], "0")

    def test_the_order_carries_the_time_and_the_operator(self):
        obr = self.envelope.O[0]

        self.assertEqual(obr["7"], "20251127105618")
        self.assertEqual(obr["10"], "OP1")


class IchromaSingleResultTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.envelope = parse(load_fixture("ichroma_ii_single_result.hl7"))

    def test_one_observation(self):
        self.assertEqual(len(self.envelope.R), 1)

    def test_the_result_is_named_with_its_value_and_unit(self):
        obx = self.envelope.R[0]

        self.assertEqual(obx["2"], "TX")
        self.assertEqual(obx["3"], "Ferritin")
        self.assertEqual(obx["5"], "45.06")
        self.assertEqual(obx["6"], "ng/mL")
        # OBX-8 is the result type: 0 quantitative, 1 qualitative,
        # 2 semi-quantitative. OBX-11 R is a final result
        self.assertEqual(obx["8"], "0")
        self.assertEqual(obx["11"], "R")


class IchromaMultiResultTest(unittest.TestCase):
    """IGRA-TB, the case that cannot be mapped from the message alone"""

    @classmethod
    def setUpClass(cls):
        cls.envelope = parse(load_fixture("ichroma_ii_multi_result.hl7"))

    def test_three_observations_one_name(self):
        """Only the first OBX names its parameter. The other two are
        different measurands in the same unit -- for an interferon
        gamma release assay, the nil, antigen and mitogen tubes -- and
        the message gives no way to tell which is which. They cannot
        be filed without the laboratory stating the order the analyzer
        reports them in
        """
        results = self.envelope.R

        self.assertEqual(len(results), 3)
        self.assertEqual(results[0]["3"], "IGRA-TB")
        self.assertEqual(results[1]["3"], "")
        self.assertEqual(results[2]["3"], "")

    def test_all_three_share_one_unit(self):
        """Which is what separates this case from a restatement of the
        same value in another unit
        """
        for obx in self.envelope.R:
            self.assertEqual(obx["6"], "IU/mL")

    def test_values_keep_the_comparator_the_analyzer_sent(self):
        """A value below or above the measuring range arrives with its
        comparator in the field, not as a bare number
        """
        values = [obx["5"] for obx in self.envelope.R]

        self.assertEqual(values, ["0.02", "< 0.02", "8.48"])


class IchromaUnitRestatementTest(unittest.TestCase):
    """D-Dimer, where the second observation is not a second analyte"""

    @classmethod
    def setUpClass(cls):
        cls.envelope = parse(load_fixture("ichroma_ii_unit_restatement.hl7"))

    def test_the_second_observation_restates_the_first(self):
        """175.33 ng/mL is 0.17533 ug/mL. The unnamed second OBX is
        the same measurement in another unit, so filing both would
        report one result twice
        """
        first, second = self.envelope.R

        self.assertEqual(first["3"], "D-Dimer")
        self.assertEqual(first["5"], "175.33")
        self.assertEqual(first["6"], "ng/mL")

        self.assertEqual(second["3"], "")
        self.assertEqual(second["5"], "0.18")
        self.assertEqual(second["6"], "ug/mL")

        self.assertAlmostEqual(
            float(first["5"]) / 1000.0, float(second["5"]), places=2)


class IchromaBelowRangeTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.envelope = parse(load_fixture("ichroma_ii_below_range.hl7"))

    def test_a_result_under_the_measuring_range(self):
        obx = self.envelope.R[0]

        self.assertEqual(obx["3"], "Beta HCG")
        self.assertEqual(obx["5"], "< 5.00")
        self.assertEqual(obx["6"], "mIU/mL")

    def test_the_qualitative_flag_is_not_sent(self):
        """OBX-7 carries Positive/Negative/Indeterminate for a
        qualitative test. This analyzer reports quantitatively and
        leaves it empty, so a consumer reading it finds nothing
        """
        self.assertEqual(self.envelope.R[0]["7"], "")


class IchromaUnmappedSegmentsTest(unittest.TestCase):
    """ORC and SPM are not in the bucket map"""

    @classmethod
    def setUpClass(cls):
        cls.envelope = parse(load_fixture("ichroma_ii_multi_result.hl7"))

    def test_they_are_surfaced_rather_than_dropped(self):
        """The parser buckets MSH, PID, OBR, OBX and NTE. Everything
        else reaches a consumer through the metadata, which is where
        this device's cartridge lot and serial have to be read from
        """
        unmapped = self.envelope.metadata.unmapped_segments

        self.assertEqual(sorted(unmapped), ["ORC", "SPM"])

    def test_the_raw_message_is_kept_verbatim(self):
        self.assertTrue(self.envelope.metadata.hl7.startswith("MSH|^~\\&|1|"))


if __name__ == "__main__":
    unittest.main()
