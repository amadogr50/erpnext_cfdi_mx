"""Matches the lines of an invoice with what was already received.

Plain Python (no frappe) so it can be tested on its own. Quantities are always
in the item's stock unit.
"""

from __future__ import annotations

TOLERANCE = 0.001


def allocate(lines: list[dict], received: list[dict]) -> list[dict]:
	"""Spread each invoice line over the received rows of the same item, in order.

	lines:    [{"key", "item", "qty"}]
	received: [{"name", "item", "qty"}]  (qty = received and not yet invoiced)
	Returns [{"key", "received": row name | None, "qty"}]. `received` is None for
	what was invoiced but has not arrived.
	"""
	left = {row["name"]: row["qty"] for row in received}
	result = []
	for line in lines:
		pending = line["qty"]
		for row in received:
			if pending <= TOLERANCE:
				break
			if row["item"] != line["item"] or left[row["name"]] <= TOLERANCE:
				continue
			taken = min(pending, left[row["name"]])
			left[row["name"]] -= taken
			pending -= taken
			result.append({"key": line["key"], "received": row["name"], "qty": taken})
		if pending > TOLERANCE:
			result.append({"key": line["key"], "received": None, "qty": pending})
	return result


def compare(lines: list[dict], received: list[dict]) -> list[dict]:
	"""Invoiced vs received quantity per item, in the order they appear."""
	items: dict[str, dict] = {}
	for field, rows in (("invoiced", lines), ("received", received)):
		for row in rows:
			entry = items.setdefault(row["item"], {"item": row["item"], "invoiced": 0.0, "received": 0.0})
			entry[field] += row["qty"]
	for entry in items.values():
		entry["difference"] = round(entry["invoiced"] - entry["received"], 3)
	return list(items.values())


def split_amount(amount: float, weights: list[float]) -> list[float]:
	"""Split an amount by weight, to the cent; the last part takes the remainder."""
	total = sum(weights) or 1.0
	parts = [round(amount * weight / total, 2) for weight in weights[:-1]]
	return [*parts, round(amount - sum(parts), 2)]
