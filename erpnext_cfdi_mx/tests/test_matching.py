"""python -m unittest erpnext_cfdi_mx/tests/test_matching.py (needs no site)."""

import importlib.util
import pathlib
import unittest

# Loaded by path: importing the package would need frappe.
_path = pathlib.Path(__file__).parents[1] / "cfdi_mx" / "matching.py"
_spec = importlib.util.spec_from_file_location("matching", _path)
matching = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(matching)


def line(key, item, qty):
	return {"key": key, "item": item, "qty": qty}


def row(name, item, qty):
	return {"name": name, "item": item, "qty": qty}


class TestAllocate(unittest.TestCase):
	def test_same_quantities(self):
		self.assertEqual(
			matching.allocate([line("a", "Crema", 6)], [row("1", "Crema", 6)]),
			[{"key": "a", "received": "1", "qty": 6}],
		)

	def test_invoiced_more_than_received(self):
		self.assertEqual(
			matching.allocate([line("a", "Crema", 10)], [row("1", "Crema", 8)]),
			[{"key": "a", "received": "1", "qty": 8}, {"key": "a", "received": None, "qty": 2}],
		)

	def test_two_lines_do_not_use_the_same_goods_twice(self):
		parts = matching.allocate([line("a", "Crema", 5), line("b", "Crema", 5)], [row("1", "Crema", 8)])
		self.assertEqual(
			[(p["key"], p["received"], p["qty"]) for p in parts], [("a", "1", 5), ("b", "1", 3), ("b", None, 2)]
		)

	def test_one_line_over_two_deliveries(self):
		parts = matching.allocate([line("a", "Crema", 10)], [row("1", "Crema", 6), row("2", "Crema", 4)])
		self.assertEqual([(p["received"], p["qty"]) for p in parts], [("1", 6), ("2", 4)])

	def test_other_items_are_not_touched(self):
		self.assertEqual(
			matching.allocate([line("a", "Crema", 1)], [row("1", "Leche", 1)]),
			[{"key": "a", "received": None, "qty": 1}],
		)


class TestCompare(unittest.TestCase):
	def test_differences(self):
		items = matching.compare(
			[line("a", "Mantequilla", 10), line("b", "Crema", 20)],
			[row("1", "Mantequilla", 8), row("2", "Crema", 20), row("3", "Leche", 1)],
		)
		self.assertEqual({i["item"]: i["difference"] for i in items}, {"Mantequilla": 2, "Crema": 0, "Leche": -1})


class TestSplitAmount(unittest.TestCase):
	def test_parts_add_up_to_the_cent(self):
		parts = matching.split_amount(100, [1, 1, 1])
		self.assertEqual(parts, [33.33, 33.33, 33.34])

	def test_single_part(self):
		self.assertEqual(matching.split_amount(12.35, [7]), [12.35])


if __name__ == "__main__":
	unittest.main()
