"""python3 erpnext_cfdi_mx/tests/test_normalizer.py (needs no site)."""

import importlib.util
import pathlib
import unittest

# Loaded by path: importing the package would need frappe.
_path = pathlib.Path(__file__).parents[1] / "cfdi_mx" / "normalizer.py"
_spec = importlib.util.spec_from_file_location("normalizer", _path)
normalizer = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(normalizer)


class TestSuggestFactor(unittest.TestCase):
	def test_units_in_english_and_spanish(self):
		for description, unit, expected in (
			("CREMA PARA BATIR 3/980 ML", "Litre", 2.94),
			("CREMA PARA BATIR 3/980 ML", "Litro", 2.94),
			("CREMA PARA BATIR 3/980 ML", "Millilitre", 2940),
			("LECHE EVAPORADA 8/360 G", "Gram", 2880),
			("LECHE EVAPORADA 8/360 G", "Kg", 2.88),
			("HUEVO 90 PZAS", "Unidad(es)", 90),
			("LECHE EVAPORADA 8/360 G", "Unidad(es)", 8),
			("MANTEQUILLA", "Kg", 1),
		):
			with self.subTest(description=description, unit=unit):
				self.assertEqual(normalizer.suggest_factor(description, unit), expected)


if __name__ == "__main__":
	unittest.main()
