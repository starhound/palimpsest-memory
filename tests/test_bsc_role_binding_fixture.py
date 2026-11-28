import unittest
from pathlib import Path

from palimpsest import bsc_role_binding_fixture as fixture
from palimpsest import holographic


class BscRoleBindingFixtureTests(unittest.TestCase):
    def test_fixture_pins_known_role_binding_outputs_and_algorithm_version(self):
        result = fixture.build_fixture()
        self.assertEqual(result["fixture_version"], "bsc-role-binding-educational-v1")
        self.assertEqual(result["algorithm_version"], "atomic-shake256-v1/xor-bind-v1/majority-tie-v1")
        # Known values intentionally pin the algorithm namespace/version. Updating
        # the atomic or tie-break algorithm requires an explicit fixture revision.
        self.assertEqual(result["role_binding"]["subject"], 23418655926355754581362958359024458375439835813424248020077753764499083586526)
        self.assertEqual(result["role_binding"]["key_subject_xor_role"], 23330449715889163575869188766733357476217800079795524695972124521968370831448)
        self.assertEqual(result["role_binding"]["bound_key_xor_value"], 10711429355565716327800647542686193846253226636846501036421544791192233967950)
        self.assertEqual(result["role_binding"]["hamming_bound_to_key"], 128)
        self.assertTrue(result["role_binding"]["unbind_value_recovers_key"])
        self.assertTrue(result["role_binding"]["unbind_key_recovers_value"])

    def test_majority_is_real_lossy_output_with_hamming_distances(self):
        result = fixture.build_fixture()
        majority = result["majority"]
        self.assertEqual(majority["inputs"], [0x0F0F, 0x3333, 0x5555])
        self.assertEqual(majority["output"], 0x1717)
        self.assertEqual(majority["input_to_output_hamming"], [4, 4, 4])
        self.assertTrue(majority["is_lossy"])
        self.assertNotEqual(majority["collision_inputs"], majority["inputs"])
        self.assertEqual(majority["collision_output"], majority["output"])

    def test_even_majority_ties_pin_the_implemented_tie_break_vector(self):
        result = fixture.build_fixture()["even_tie"]
        self.assertEqual(result["inputs"], [0, (1 << 256) - 1])
        self.assertEqual(result["output"], int("c36de053cba24f38c821f80dd5872f7d8f211fff13ea4d36b9d4f60581aa302c", 16))
        self.assertEqual(result["input_to_output_hamming"], [129, 127])

    def test_decorative_layout_is_not_used_as_bsc_coordinates(self):
        baseline = fixture.build_fixture()
        shifted_layout = {name: (x + 91, y - 37) for name, (x, y) in fixture.LAYOUT.items()}
        moved = fixture.build_fixture(layout=shifted_layout)
        self.assertEqual(moved["role_binding"], baseline["role_binding"])
        self.assertEqual(moved["majority"], baseline["majority"])
        self.assertFalse(baseline["layout_is_bsc_coordinate"])
        self.assertIn("decorative only", fixture.render_svg(moved))

    def test_render_uses_computed_operation_results(self):
        result = fixture.build_fixture()
        svg = fixture.render_svg(result)
        self.assertIn(hex(result["majority"]["output"]), svg)
        self.assertIn("Hamming distance from each input: 4, 4, 4", svg)
        self.assertIn("Even tie: 0 + all-ones", svg)
        self.assertIn("129, 127 / 256 bits", svg)
        self.assertIn("reversible", svg)
        self.assertIn("low 32 bits shown", svg)
        self.assertIn("Lossy majority", svg)

    def test_illustrative_and_production_dimensions_are_distinct(self):
        dimensions = fixture.build_fixture()["dimensions"]
        self.assertEqual(dimensions["illustrative"], 256)
        self.assertEqual(dimensions["production_default"], holographic.DEFAULT_DIMENSIONS)
        self.assertNotEqual(dimensions["illustrative"], dimensions["production_default"])


if __name__ == "__main__":
    unittest.main()
