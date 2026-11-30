"""Parser / schema / path tests (no torch required)."""

import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from training.data import parser  # noqa: E402
from training.data.schema import (SCHEMA_CFX7, SCHEMA_CFX8, SchemaError,  # noqa: E402
                                  extract_fields, get_schema, with_output_fields)

import helpers  # noqa: E402


class ParserSchemaTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_detect_and_read_both_schemas(self):
        for schema_id, ncols in (("cfx8", 8), ("cfx7", 7)):
            root = self.root / schema_id
            helpers.make_flat_fixture(root, n_cases=2, schema=schema_id)
            path = root / "domain1" / "blade_sample_1.dat"
            self.assertEqual(parser.detect_ncolumns(path), ncols)
            schema = get_schema("auto", n_columns=ncols)
            self.assertEqual(schema.schema_id, schema_id)
            arr = parser.read_dat(path, expected_rows=12, n_columns=ncols)
            self.assertEqual(arr.shape, (12, ncols))
            fields = extract_fields(arr, schema)
            self.assertEqual(fields.shape, (12, len(schema.output_fields)))
            self.assertTrue(np.isfinite(fields).all())

    def test_mach_derivation_matches_formula(self):
        helpers.make_flat_fixture(self.root, n_cases=1, schema="cfx8")
        arr = parser.read_dat(self.root / "domain1" / "blade_sample_1.dat")
        fields = extract_fields(arr, with_output_fields(SCHEMA_CFX8, ["mach"]))
        rho, p = arr[:, 2], arr[:, 3]
        vy, vz = arr[:, 5], arr[:, 6]
        expected = np.hypot(vy, vz) / np.sqrt(1.4 * p / rho)
        np.testing.assert_allclose(fields[:, 0], expected, rtol=1e-12)

    def test_native_mach_is_not_recomputed(self):
        helpers.make_flat_fixture(self.root, n_cases=1, schema="cfx7")
        arr = parser.read_dat(self.root / "domain1" / "blade_sample_1.dat")
        fields = extract_fields(arr, with_output_fields(SCHEMA_CFX7, ["mach"]))
        np.testing.assert_allclose(fields[:, 0], arr[:, 6], rtol=0)

    def test_row_count_is_a_hard_constraint(self):
        helpers.make_flat_fixture(self.root, n_cases=1)
        path = self.root / "domain1" / "blade_sample_1.dat"
        with self.assertRaises(parser.ParseError):
            parser.read_dat(path, expected_rows=11)

    def test_truncated_and_nonfinite_are_rejected(self):
        path = self.root / "bad.dat"
        path.write_text("1 2 3\n4 5 6\n", encoding="ascii")
        with self.assertRaises(parser.ParseError):
            parser.read_dat(path, n_columns=4)  # 6 values, not a multiple of 4
        path.write_text("1 2 3 nan\n4 5 6 7\n", encoding="ascii")
        with self.assertRaises(parser.ParseError):
            parser.read_dat(path, n_columns=4)
        relaxed = parser.read_dat(path, n_columns=4, allow_nonfinite=True)
        self.assertEqual(relaxed.shape, (2, 4))

    def test_empty_and_temporary_files_are_rejected(self):
        empty = self.root / "empty.dat"
        empty.write_bytes(b"")
        with self.assertRaises(parser.ParseError):
            parser.read_dat(empty, n_columns=7)
        pending = self.root / "x.pending.dat"
        pending.write_text("1 2 3 4 5 6 7\n", encoding="ascii")
        with self.assertRaises(parser.ParseError):
            parser.read_dat(pending, n_columns=7)

    def test_unknown_column_count_raises(self):
        with self.assertRaises(SchemaError):
            get_schema("auto", n_columns=9)
        with self.assertRaises(SchemaError):
            with_output_fields(SCHEMA_CFX8, ["not_a_field"])

    def test_zone_paths_for_both_layouts(self):
        flat = parser.zone_path(self.root, "train", "domain1", "3",
                                layout="flat",
                                filename_template="blade_sample_{case_id}.dat")
        self.assertEqual(flat, self.root / "domain1" / "blade_sample_3.dat")
        cfx = parser.zone_path(self.root, "val", "domain3", "G0000002",
                               layout="cfx", data_subdir="CFX_dat")
        self.assertEqual(cfx, self.root / "CFX_dat" / "val" / "domain3" /
                         "G0000002.dat")

    def test_discover_and_natural_sort(self):
        helpers.make_cfx_fixture(self.root, counts=(3, 1, 1))
        ids = parser.discover_case_ids(self.root, "train", layout="cfx")
        self.assertEqual(ids, ["G0000001", "G0000002", "G0000003"])
        self.assertEqual(sorted(["G10", "G2"], key=parser.natural_key),
                         ["G2", "G10"])


if __name__ == "__main__":
    unittest.main()
