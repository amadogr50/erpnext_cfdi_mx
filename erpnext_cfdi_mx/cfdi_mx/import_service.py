"""Core import pipeline: parse XML -> preview lines with mapping states
-> (on confirm) create the Purchase Invoice and, if it was paid, its Payment Entry.

Stock enters once: with the invoice itself, or with the Purchase Receipt that
was made when the goods arrived, which the invoice is then linked to.

All document creation is atomic per CFDI: if any step fails, the CFDI is
marked "Error" and nothing partial is left submitted.
"""

from __future__ import annotations

import math
import os
from decimal import Decimal, ROUND_HALF_UP

import frappe
from frappe import _
from frappe.utils import flt

from . import matching, mapper, supplier
from .normalizer import normalize_description
from .parser import CFDIValidationError, parse_cfdi

# Mapping states used on the CFDI Recibido Item child table.
STATE_UNMAPPED = "Sin Regla"
STATE_MAPPED = "Mapeado"
STATE_NON_INVENTORY = "No Inventariable"

# SAT tax codes
TAX_IEPS = "003"
# Payment method: "PUE" is paid at once, "PPD" is on credit.
ON_CREDIT = "PPD"


class PipelineError(frappe.ValidationError):
	pass


def _q(v):
	"""Decimal round to 2 places."""
	return float(Decimal(str(v)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _read_xml_bytes(file_url: str) -> bytes:
	"""Resolve a CFDI XML attachment to bytes.

	Prefers the registered File record; falls back to direct filesystem reads
	under public/ and private/ so the flow also works in tests / after backups
	where the file registry may lag behind the disk.
	"""
	# 1) registered File record
	try:
		file_doc = frappe.get_doc("File", {"file_url": file_url})
		path = file_doc.get_full_path()
		if path and os.path.exists(path):
			with open(path, "rb") as f:
				return f.read()
	except (frappe.DoesNotExistError, StopIteration, OSError):
		pass

	# 2) direct site filesystem
	rel = (file_url or "").lstrip("/")
	if rel.startswith("files/"):
		rel = rel[len("files/") :]
	for folder in ("public", "private"):
		for cand in (
			frappe.get_site_path(folder, "files", rel),
			frappe.get_site_path(folder, rel),
		):
			if cand and os.path.exists(cand):
				with open(cand, "rb") as f:
					return f.read()

	raise PipelineError(_("No se pudo localizar el archivo XML adjunto ({0}).").format(file_url))


def analyze(cfdi_name: str) -> dict:
	"""Parse + structure a CFDI Recibido and (re)populate its item rows.

	Used both at upload time and as a `Reprocesar` action. Never touches GL.
	"""
	doc = frappe.get_doc("CFDI Recibido", cfdi_name)
	if not doc.xml_file:
		frappe.throw(_("Sube el archivo XML antes."))

	try:
		xml_bytes = _read_xml_bytes(doc.xml_file)
	except PipelineError as e:
		doc.status = "Error"
		doc.data_ok = 0
		doc.validation_message = str(e)
		doc.save(ignore_permissions=True)
		raise

	try:
		result = parse_cfdi(xml_bytes)
	except CFDIValidationError as e:
		doc.status = "Error"
		doc.data_ok = 0
		doc.validation_message = str(e)
		doc.save(ignore_permissions=True)
		raise PipelineError(str(e)) from e

	data = result.data
	doc.db_set(
		{
			"uuid": data["timbre"].get("uuid", ""),
			"version_cfdi": data["version"],
			"serie": data["serie"],
			"folio": data["folio"],
			"fecha_emision": data["fecha_emision"],
			"fecha_timbrado": data["timbre"].get("fecha_timbrado", ""),
			"tipo_comprobante": data["tipo_comprobante"],
			"metodo_pago": data["metodo_pago"],
			"forma_pago": data["forma_pago"],
			"moneda": data["moneda"],
			"tipo_cambio": data["tipo_cambio"],
			"subtotal": data["subtotal"],
			"descuento": data["descuento"],
			"total": data["total"],
			"emisor_rfc": data["emisor"].get("rfc", ""),
			"emisor_nombre": data["emisor"].get("nombre", ""),
			"emisor_regimen": data["emisor"].get("regimen", ""),
			"receptor_rfc": data["receptor"].get("rfc", ""),
			"receptor_nombre": data["receptor"].get("nombre", ""),
			"uso_cfdi": data["receptor"].get("uso_cfdi", ""),
		}
	)
	transferred = data["impuestos"]["trasladados"]
	doc.iva_trasladado = _q(sum(t["importe"] for t in transferred if t["impuesto"] != TAX_IEPS))
	doc.ieps = _q(sum(t["importe"] for t in transferred if t["impuesto"] == TAX_IEPS))
	doc.retenciones = _q(sum(t["importe"] for t in data["impuestos"]["retenciones"]))

	# Duplicate UUID guard
	dup = frappe.db.get_value(
		"CFDI Recibido", {"uuid": doc.uuid, "name": ("!=", doc.name), "is_duplicate": 0}, "name"
	)
	invoice = _invoice_of(doc.uuid)
	doc.is_duplicate = 1 if dup or invoice else 0

	# Resolve supplier
	supplier_name = None
	if doc.emisor_rfc:
		try:
			supplier_name = supplier.get_or_create_supplier(doc.emisor_rfc, doc.emisor_nombre)
		except frappe.ValidationError:
			supplier_name = None
	doc.supplier = supplier_name

	doc.data_ok = 1 if (result.ok and not doc.is_duplicate) else 0
	already = []
	if invoice:
		already = [_("Este CFDI ya está en la factura {0}.").format(invoice)]
	elif dup:
		already = [_("Este CFDI ya se cargó en {0}.").format(dup)]
	doc.validation_message = "\n".join(already + result.errors + result.warnings)
	if result.errors:
		doc.status = "Error"
		doc.validation_message = "\n".join(result.errors)
	else:
		doc.status = "En Revisión"

	doc.items = []
	for c in data["conceptos"]:
		row = _build_item_child(c)
		# attempt automatic mapping
		rule = (
			mapper.find_rule(doc.emisor_rfc, c["descripcion"], doc.supplier)
			if doc.supplier
			else None
		)
		if rule:
			_apply_rule_to_row(row, rule)
		doc.append("items", row)

	doc.save(ignore_permissions=True)
	return _preview_payload(doc)


def _build_item_child(c: dict) -> dict:
	"""Child row from a parsed concept (before any mapping)."""
	# per-line tax: IVA trasladado + retenciones del concepto
	iva = [t for t in c.get("traslados", []) if t.get("impuesto") == "002"]
	isr = [t for t in c.get("retenciones", []) if t.get("impuesto") in ("001", "019")]
	iva_ret = [t for t in c.get("retenciones", []) if t.get("impuesto") == "002"]
	ieps = [t for t in c.get("traslados", []) if t.get("impuesto") == TAX_IEPS]

	return {
		"clave_prod_serv": c.get("clave_prod_serv", ""),
		"description": c.get("descripcion", "")[:140],  # what a name in ERPNext holds
		"cfdi_unit": c.get("clave_unidad", ""),
		"sat_unit_label": c.get("unidad", ""),
		"quantity": c.get("cantidad", 0),
		"unit_value": c.get("valor_unitario", 0),
		"amount": c.get("importe", 0),
		"discount": c.get("descuento", 0),
		"ieps_amount": _q(sum(t["importe"] for t in ieps)),
		"iva_rate": _q(iva[0]["tasa"] * 100) if iva else 0,
		"iva_amount": _q(sum(t["importe"] for t in iva)),
		"isr_rate": _q(isr[0]["tasa"] * 100) if isr else 0,
		"isr_amount": _q(sum(t["importe"] for t in isr)),
		"iva_ret_rate": _q(iva_ret[0]["tasa"] * 100) if iva_ret else 0,
		"iva_ret_amount": _q(sum(t["importe"] for t in iva_ret)),
		"mapping_status": STATE_UNMAPPED,
	}


def _apply_rule_to_row(row, rule: dict) -> None:
	"""Fill a child row from a matched CFDI Item Rule.

	row is either a plain dict (analyze path, pre-append) or a Frappe child
	Document (create_rule_from_line path) — both are supported.
	"""

	def _set(key: str, value) -> None:
		if isinstance(row, dict):
			row[key] = value
		else:
			setattr(row, key, value)

	def _get(key: str):
		return row.get(key) if isinstance(row, dict) else getattr(row, key)

	_set("rule", rule["name"])
	_set("mapping_status", STATE_MAPPED if rule["is_inventory"] == 1 else STATE_NON_INVENTORY)
	_set("item", rule.get("item"))
	_set("is_stock_item", 1 if rule["is_inventory"] == 1 else 0)
	if rule["is_inventory"] == 1 and rule.get("item"):
		_set("stock_uom", rule.get("stock_uom"))
		cf = rule.get("conversion_factor") or 1.0
		quantity = _get("quantity")
		stock_quantity = round(quantity * cf, 6)
		# Eggs sold by weight: 11.14 kg x 16 are 178 pieces, not 178.24.
		if quantity and round(stock_quantity) and frappe.get_cached_value(
			"UOM", rule.get("stock_uom"), "must_be_whole_number"
		):
			stock_quantity = round(stock_quantity)
			cf = stock_quantity / quantity
		_set("conversion_factor", cf)
		_set("stock_quantity", stock_quantity)
	else:
		_set("expense_account", rule.get("expense_account"))


def preview(cfdi_name: str) -> dict:
	"""Server-side preview: recalculates per-line stock quantities from rules."""
	doc = frappe.get_doc("CFDI Recibido", cfdi_name)
	return _preview_payload(doc)


def _preview_payload(doc) -> dict:
	lines = []
	requires_mapping = False
	for row in doc.items:
		lines.append(
			{
				"name": row.name,
				"idx": row.idx,
				"description": row.description,
				"quantity": row.quantity,
				"cfdi_unit": row.cfdi_unit,
				"amount": row.amount,
				"mapping_status": row.mapping_status,
				"item": row.item,
				"stock_uom": row.stock_uom,
				"stock_quantity": row.stock_quantity,
				"rule": row.rule,
				"cost": _q(row.amount - (row.discount or 0) + (row.ieps_amount or 0)),
			}
		)
		if row.mapping_status == STATE_UNMAPPED:
			requires_mapping = True

	return {
		"cfdi": doc.name,
		"status": doc.status,
		"supplier": doc.supplier,
		"supplier_name": doc.emisor_nombre,
		"supplier_rfc": doc.emisor_rfc,
		"subtotal": doc.subtotal,
		"descuento": doc.descuento,
		"total": doc.total,
		"moneda": doc.moneda,
		"on_credit": doc.metodo_pago == ON_CREDIT,
		"validation_message": doc.validation_message,
		"lines": lines,
		"requires_mapping": requires_mapping,
		"data_ok": doc.data_ok,
	}


def _invoice_of(uuid: str) -> str | None:
	"""The invoice that already carries this CFDI, imported here or by hand."""
	if not uuid:
		return None
	return frappe.db.get_value(
		"Purchase Invoice", {"docstatus": ("<", 2), "remarks": ("like", f"%{uuid}%")}, "name"
	)


def _invoice_quantities(lines) -> list[dict]:
	return [
		{"key": r.name, "item": r.item, "qty": flt(r.quantity) * (flt(r.conversion_factor) or 1.0)}
		for r in lines
	]


def _received_rows(receipts: list[str]) -> list:
	"""Rows of these receipts with what is left to invoice, in stock units."""
	if not receipts:
		return []
	rows = frappe.get_all(
		"Purchase Receipt Item",
		filters={"parent": ("in", receipts), "docstatus": 1},
		fields=[
			"name", "parent", "item_code as item", "item_name", "stock_qty", "returned_qty", "uom",
			"conversion_factor", "rate", "warehouse", "purchase_order", "purchase_order_item",
		],
		order_by="parent asc, idx asc",
		limit_page_length=0,
	)
	billed: dict = {}
	for row in frappe.get_all(
		"Purchase Invoice Item",
		filters={"pr_detail": ("in", [r.name for r in rows] or [""]), "docstatus": 1},
		fields=["pr_detail", "stock_qty"],
		limit_page_length=0,
	):
		billed[row.pr_detail] = billed.get(row.pr_detail, 0) + row.stock_qty
	for row in rows:
		row.qty = flt(row.stock_qty) - flt(row.returned_qty) - billed.get(row.name, 0)
	return [row for row in rows if row.qty > matching.TOLERANCE]


def receipt_candidates(cfdi_name: str) -> list[dict]:
	"""Purchases of this supplier that were received and still wait for their invoice.

	The ones whose items and quantities are the same as the invoice go first.
	"""
	return _candidates(frappe.get_doc("CFDI Recibido", cfdi_name))


def _candidates(doc) -> list[dict]:
	receipts = frappe.get_all(
		"Purchase Receipt",
		filters={"supplier": doc.supplier, "docstatus": 1, "is_return": 0, "per_billed": ("<", 100)},
		fields=["name", "posting_date", "grand_total"],
		order_by="posting_date desc, creation desc",
		limit_page_length=0,
	)
	# Receipts made by earlier versions were invoiced without being linked: ERPNext
	# still shows them as "To Bill", but they are not waiting for anything.
	invoiced = set(
		frappe.get_all(
			"CFDI Recibido",
			filters={"status": "Registrado", "purchase_receipt": ("in", [r.name for r in receipts] or [""])},
			pluck="purchase_receipt",
		)
	)
	linked = set(
		frappe.get_all(
			"Purchase Invoice Item",
			filters={"docstatus": 1, "purchase_receipt": ("in", list(invoiced) or [""])},
			pluck="purchase_receipt",
		)
	)
	lines = _invoice_quantities([r for r in doc.items if r.mapping_status == STATE_MAPPED])
	candidates = []
	for receipt in receipts:
		if receipt.name in invoiced - linked:
			continue
		rows = _received_rows([receipt.name])
		if not {r.item for r in rows} & {line["item"] for line in lines}:
			continue
		items = matching.compare(lines, rows)
		candidates.append(
			{
				"purchase_receipt": receipt.name,
				"date": str(receipt.posting_date),
				"total": receipt.grand_total,
				"exact": all(not i["difference"] for i in items),
				"items": items,
			}
		)
	return sorted(candidates, key=lambda c: not c["exact"])


def confirm_and_register(
	cfdi_name: str,
	receive_stock: bool = True,
	payment_date: str | None = None,
	purchase_receipts: list[str] | None = None,
	paid: bool | None = None,
) -> dict:
	"""Register the purchase of a CFDI whose lines are all mapped/resolved.

	`purchase_receipts`: the receipts this invoice belongs to, so its goods do not
	enter stock again; [] when it belongs to none. With None, it stops if there is
	any that could match, because only the user knows.
	`receive_stock`: whether the goods of an invoice without receipts enter stock now.
	`payment_date`: real payment date (bank statement); the CFDI date by default.
	`paid`: by default, what the CFDI says (PUE = paid, PPD = on credit).
	"""
	# Locked, so a second tap waits and finds it already registered.
	doc = frappe.get_doc("CFDI Recibido", cfdi_name, for_update=True)
	if doc.status == "Registrado":
		raise PipelineError(_("Este CFDI ya fue registrado."))
	invoice = _invoice_of(doc.uuid)
	if invoice:
		raise PipelineError(_("Este CFDI ya está en la factura {0}.").format(invoice))
	if not doc.data_ok or doc.is_duplicate:
		raise PipelineError(_("El CFDI no pasó la validación (data_ok={0}, duplicado={1}).").format(doc.data_ok, doc.is_duplicate))
	if not doc.supplier:
		raise PipelineError(_("Falta el proveedor."))

	unmapped = [r for r in doc.items if r.mapping_status == STATE_UNMAPPED]
	if unmapped:
		raise PipelineError(
			_(f"Hay {len(unmapped)} concepto(s) sin regla de mapeo. Resuélvelos en el preview antes de verificar.")
		)

	settings = frappe.get_single("CFDI Mapper Settings")
	company = settings.company
	if not company or not settings.default_warehouse:
		raise PipelineError(_("Configura CFDI Mapper Settings (compañía y almacén de recepción) primero."))

	inventory_lines = [r for r in doc.items if r.mapping_status == STATE_MAPPED]
	if purchase_receipts is None and inventory_lines:
		waiting = [c["purchase_receipt"] for c in _candidates(doc)]
		if waiting:
			raise PipelineError(
				_("Hay compras de este proveedor que esperan factura ({0}). Indica si este CFDI es de alguna.").format(
					", ".join(waiting)
				)
			)
	receipts = list(dict.fromkeys(purchase_receipts or []))
	_check_receipts(doc, receipts)
	if paid is None:
		paid = doc.metodo_pago != ON_CREDIT

	invoice, not_received = _create_purchase_invoice(
		doc, settings, receipts, update_stock=bool(receive_stock and inventory_lines and not receipts)
	)
	# What was paid when buying is already an advance on the invoice.
	payment_entry = None
	if paid and not invoice.advances and flt(invoice.outstanding_amount) > 0:
		payment_entry = _create_payment_entry(doc, settings, invoice.name, doc.total, payment_date)
	for item in {r.item for r in inventory_lines}:
		_remember_supplier(item, doc.supplier)

	doc.db_set(
		{
			"status": "Registrado",
			"purchase_receipt": receipts[0] if receipts else "",
			"purchase_invoice": invoice.name,
			"payment_entry": payment_entry or "",
		}
	)
	return {
		"cfdi": doc.name,
		"purchase_receipt": receipts[0] if receipts else None,
		"purchase_receipts": receipts,
		"purchase_invoice": invoice.name,
		"payment_entry": payment_entry,
		"total": doc.total,
		"outstanding": flt(frappe.db.get_value("Purchase Invoice", invoice.name, "outstanding_amount")),
		"not_received": not_received,
	}


def _check_receipts(doc, receipts: list[str]) -> None:
	for name in receipts:
		receipt = frappe.db.get_value(
			"Purchase Receipt", name, ["supplier", "docstatus", "is_return"], as_dict=True
		)
		if not receipt or receipt.docstatus != 1 or receipt.is_return:
			raise PipelineError(_("La recepción {0} no existe o no está confirmada.").format(name))
		if receipt.supplier != doc.supplier:
			raise PipelineError(_("La recepción {0} es de otro proveedor.").format(name))


def _remember_supplier(item: str, supplier_name: str) -> None:
	"""Keep in the item who sells it."""
	row = {"parent": item, "parenttype": "Item", "parentfield": "supplier_items"}
	if frappe.db.exists("Item Supplier", {**row, "supplier": supplier_name}):
		return
	frappe.get_doc(
		{"doctype": "Item Supplier", **row, "supplier": supplier_name, "idx": frappe.db.count("Item Supplier", row) + 1}
	).insert(ignore_permissions=True)
	frappe.clear_document_cache("Item", item)


# ---------------------------------------------------------------------------
# Document builders
# ---------------------------------------------------------------------------

def _purchase_uom(r) -> str:
	"""UOM used on the purchase-side line (qty is the CFDI's selling unit).

	Resolution order:
	  1. CFDI UOM Map: the SAT clave (e.g. 'H87') maps to an existing ERPNext
	     UOM (seed these for the units you want to reuse in stock).
	  2. The CFDI's SAT unit label (e.g. 'Paquete'), creating the UOM master
	     row when missing.
	Only when the conversion factor is 1 (qty is already in stock units) it
	falls back to the stock UOM directly.
	"""
	if (r.conversion_factor or 1.0) != 1.0:
		clave = getattr(r, "cfdi_unit", None) or ""
		mapped = frappe.db.get_value("CFDI UOM Map", {"sat_clave": clave}, "erpnext_uom") if clave else None
		if mapped:
			return mapped
		for cand in (getattr(r, "sat_unit_label", None), getattr(r, "cfdi_unit", None)):
			if cand:
				if not frappe.db.exists("UOM", cand):
					uom = frappe.get_doc(
						{"doctype": "UOM", "uom_name": cand, "must_be_whole_number": 0}
					)
					uom.flags.ignore_mandatory = True
					uom.save(ignore_permissions=True)
				return cand
	return r.stock_uom or "Units"


def _warehouse_for(item_code: str, settings) -> str:
	"""Warehouse of the item's group (or its parents), or the one in the settings."""
	group = frappe.db.get_value("Item", item_code, "item_group")
	while group:
		warehouse = frappe.db.get_value(
			"Item Default",
			{"parenttype": "Item Group", "parent": group, "company": settings.company},
			"default_warehouse",
		)
		if warehouse:
			return warehouse
		group = frappe.db.get_value("Item Group", group, "parent_item_group")
	return settings.default_warehouse


def _create_purchase_invoice(doc, settings, receipts: list[str], update_stock: bool):
	"""Returns the submitted invoice and what it charges that has not arrived."""
	pi = frappe.new_doc("Purchase Invoice")
	pi.supplier = doc.supplier
	pi.company = settings.company
	pi.currency = doc.moneda
	if doc.moneda != "MXN":
		pi.conversion_rate = doc.tipo_cambio or 1.0
	pi.bill_no = f"{doc.serie or ''}{doc.folio or ''}".strip() or doc.uuid
	pi.bill_date = _date_from(doc)
	pi.posting_date = _date_from(doc)
	pi.set_posting_time = 1
	pi.remark = f"CFDI {pi.bill_no} UUID {doc.uuid}"
	pi.remarks = pi.remark
	pi.is_return = 0
	pi.update_stock = 1 if update_stock else 0
	# The CFDI total is exact to the cent: never round the payable to whole pesos.
	pi.disable_rounded_total = 1

	discounts = _line_discounts(doc.items, doc.descuento)
	# IEPS is part of what the item costs; IVA is not, it goes in its own tax row.
	cost = {r.name: _q(r.amount - discounts.get(r.name, 0.0) + (r.ieps_amount or 0)) for r in doc.items}
	received = {row.name: row for row in _received_rows(receipts)}
	inventory_lines = [r for r in doc.items if r.mapping_status == STATE_MAPPED]
	matched: dict = {}
	for part in matching.allocate(_invoice_quantities(inventory_lines), list(received.values())):
		matched.setdefault(part["key"], []).append(part)
	if receipts and not any(part["received"] for parts in matched.values() for part in parts):
		raise PipelineError(_("Ningún artículo de este CFDI está en la compra que elegiste."))

	not_received = []
	for r in doc.items:
		common = {"item_name": r.description, "cost_center": _default_cost_center(settings.company)}
		if r.mapping_status != STATE_MAPPED:
			row = {
				**common,
				"item_code": _expense_item(r),
				"qty": 1,
				"rate": cost[r.name],
			}
			if r.expense_account:
				row["expense_account"] = r.expense_account
			pi.append("items", row)
			continue
		if not r.item:
			raise PipelineError(_("Línea '{0}' mapeada sin Item canónico.").format(r.description))
		parts = matched.get(r.name) if receipts else None
		if not parts:
			pi.append(
				"items",
				{
					**common,
					"item_code": r.item,
					"qty": r.quantity or 1.0,
					"uom": _purchase_uom(r),
					"stock_uom": r.stock_uom,
					"conversion_factor": r.conversion_factor or 1.0,
					"rate": cost[r.name] / (r.quantity or 1.0),
					"warehouse": _warehouse_for(r.item, settings),
				},
			)
			continue
		amounts = matching.split_amount(cost[r.name], [part["qty"] for part in parts])
		for part, amount in zip(parts, amounts, strict=True):
			source = received.get(part["received"])
			if source:
				# In the units of the receipt, which is what ERPNext compares.
				factor = flt(source.conversion_factor) or 1.0
				qty = part["qty"] / factor
				extra = {
					"uom": source.uom,
					"conversion_factor": factor,
					"warehouse": source.warehouse,
					"purchase_receipt": source.parent,
					"pr_detail": source.name,
					"purchase_order": source.purchase_order,
					"po_detail": source.purchase_order_item,
				}
			else:
				qty = part["qty"] / (r.conversion_factor or 1.0)
				extra = {
					"uom": _purchase_uom(r),
					"conversion_factor": r.conversion_factor or 1.0,
					"warehouse": _warehouse_for(r.item, settings),
				}
				not_received.append({"item": r.item, "qty": round(part["qty"], 3), "stock_uom": r.stock_uom})
			pi.append(
				"items",
				{**common, "item_code": r.item, "stock_uom": r.stock_uom, "qty": qty, "rate": amount / qty, **extra},
			)

	_add_tax_rows(pi, doc, settings)
	_add_advances(pi, doc, receipts)
	pi.flags.ignore_mandatory = True
	pi.insert()
	_match_total(pi, doc.total, settings)
	pi.submit()
	return pi, not_received


def _match_total(pi, total: float, settings) -> None:
	"""Make the invoice total the same as the XML, to the cent.

	ERPNext computes amount = qty x rate with rounded rates, so a few cents can be
	off. More than what rounding explains means something of the CFDI was left out.
	"""
	most = 0.02 + sum(0.005 * (abs(flt(i.qty)) + 1) for i in pi.items)
	for attempt in range(3):
		delta = _q(flt(total) - flt(pi.grand_total))
		if abs(delta) < 0.01:
			return
		if attempt == 0 and abs(delta) > most:
			raise PipelineError(
				_("El CFDI suma {0} y sus líneas {1}. Reprocésalo; si sigue igual, trae un cargo que no se reconoce.").format(
					total, pi.grand_total
				)
			)
		seat = next((i for i in pi.items if flt(i.qty) == 1 and flt(i.rate) + delta > 0), None)
		if seat:
			seat.rate = _q(seat.rate + delta)
		elif delta > 0:
			pi.append(
				"items",
				{
					"item_code": _expense_item_described("Ajuste redondeo CFDI"),
					"item_name": "Ajuste de redondeo CFDI",
					"qty": 1,
					"rate": delta,
					"expense_account": _default_expense_account(settings.company),
					"cost_center": _default_cost_center(settings.company),
				},
			)
		else:
			# Lower the largest line just enough; the cents left over go in the next round.
			target = max(pi.items, key=lambda i: flt(i.amount))
			target.rate = _q(target.rate - math.ceil(-delta / flt(target.qty) * 100 - 1e-9) / 100)
		pi.save()
	if abs(_q(flt(total) - flt(pi.grand_total))) >= 0.01:
		raise PipelineError(_("No se pudo cuadrar la factura con el total del CFDI ({0}).").format(total))


def _add_advances(pi, doc, receipts: list[str]) -> None:
	"""Apply what was paid when buying: payments that name one of these receipts."""
	if not receipts:
		return
	left = flt(doc.total)
	for payment in frappe.get_all(
		"Payment Entry",
		filters={
			"docstatus": 1,
			"payment_type": "Pay",
			"party_type": "Supplier",
			"party": doc.supplier,
			"reference_no": ("in", receipts),
			"unallocated_amount": (">", 0),
		},
		fields=["name", "unallocated_amount", "remarks"],
		order_by="posting_date asc",
	):
		if left <= 0:
			break
		amount = min(left, payment.unallocated_amount)
		pi.append(
			"advances",
			{
				"reference_type": "Payment Entry",
				"reference_name": payment.name,
				"remarks": payment.remarks,
				"advance_amount": payment.unallocated_amount,
				"allocated_amount": amount,
				"ref_exchange_rate": 1,
			},
		)
		left = _q(left - amount)


def _expense_item_described(description: str) -> str:
	"""Item (non-stock) reused by normalized description for expense lines."""
	key = normalize_description(description)
	item_code = f"CFDI-{key.replace(' ', '-')[:40]}" or "CFDI-NC"
	if frappe.db.exists("Item", item_code):
		return item_code
	item = frappe.new_doc("Item")
	item.item_code = item_code
	item.item_name = description.title()
	item.item_group = "All Item Groups"
	item.is_stock_item = 0
	item.is_purchase_item = 1
	item.stock_uom = "No(s)"
	item.flags.ignore_mandatory = True
	item.save(ignore_permissions=True)
	return item.name


def _expense_item(r) -> str:
	"""Item (non-stock) used for a 'no inventariable' line. Reuses by normalized description."""
	return _expense_item_described(r.description)


def _default_expense_account(company: str) -> str:
	"""App-configured expense account, falling back to the company default."""
	settings = frappe.get_single("CFDI Mapper Settings")
	if settings.get("default_expense_account"):
		return settings.default_expense_account
	return frappe.db.get_value("Company", company, "default_expense_account") or ""


def _line_discounts(lines, discount: float) -> dict:
	"""Discount of each line: its own in the XML, or a proportional share of the header's."""
	own = {r.name: _q(r.discount or 0) for r in lines}
	if abs(sum(own.values()) - _q(discount or 0)) < 0.02:
		return own
	shares: dict = {}
	total_desc = _q(discount or 0)
	if not total_desc:
		return shares
	amounts = [(_q(r.amount), r.name) for r in lines]
	total = sum(a for a, _ in amounts) or 1.0
	remaining = total_desc
	for i, (amt, name) in enumerate(amounts):
		if i < len(amounts) - 1:
			share = _q(amt * total_desc / total)
			remaining -= share
		else:
			share = _q(remaining)  # absorb rounding drift so the sum is exact
		shares[name] = share
	return shares


def _add_tax_rows(pi, doc, settings) -> None:
	"""Add exact tax rows (Actual) so the invoice totals equal the XML exactly."""
	iva = 0.0
	isr = 0.0
	iva_ret = 0.0
	for r in doc.items:
		iva += r.iva_amount
		isr += r.isr_amount
		iva_ret += r.iva_ret_amount

	if iva:
		pi.append(
			"taxes",
			{
				"category": "Total",
				"charge_type": "Actual",
				"account_head": settings.iva_acreditable_account,
				"tax_amount": _q(iva),
				"description": "IVA trasladado (CFDI)",
			},
		)
	if isr:
		pi.append(
			"taxes",
			{
				"category": "Total",
				"charge_type": "Actual",
				"account_head": settings.isr_retention_account,
				"tax_amount": -_q(isr),
				"description": "ISR retenido (CFDI)",
			},
		)
	if iva_ret:
		pi.append(
			"taxes",
			{
				"category": "Total",
				"charge_type": "Actual",
				"account_head": settings.iva_retention_account,
				"tax_amount": -_q(iva_ret),
				"description": "IVA retenido (CFDI)",
			},
		)


def _create_payment_entry(doc, settings, purchase_invoice: str, total: float, payment_date: str | None = None) -> str:
	"""Payment Entry that settles the Purchase Invoice (PUE = already paid)."""
	payment_account, mode = _resolve_payment_account(doc, settings)
	pe = frappe.new_doc("Payment Entry")
	pe.payment_type = "Pay"
	pe.party_type = "Supplier"
	pe.party = doc.supplier
	pe.company = settings.company
	payable = frappe.db.get_value(
		"Supplier Account", {"parent": doc.supplier, "company": settings.company}, "account"
	)
	if not payable:
		payable = frappe.db.get_value("Company", settings.company, "default_payable_account")
	pe.paid_to = payable
	if not pe.paid_to:
		raise PipelineError(_("Falta la cuenta por pagar del proveedor {0}.").format(doc.supplier))
	pe.paid_from = payment_account
	pe.paid_amount = total
	pe.received_amount = total
	pe.reference_no = f"{doc.serie or ''}{doc.folio or ''}".strip() or doc.uuid
	pe.posting_date = payment_date or _date_from(doc)
	pe.reference_date = pe.posting_date
	if mode:
		pe.mode_of_payment = mode
	# read the invoice's live outstanding (it is authoritative, not the XML total)
	live_outstanding = float(
		frappe.db.get_value("Purchase Invoice", purchase_invoice, "outstanding_amount") or total
	)
	allocated = min(total, live_outstanding)
	pe.append(
		"references",
		{
			"reference_doctype": "Purchase Invoice",
			"reference_name": purchase_invoice,
			"total_amount": live_outstanding,
			"outstanding_amount": live_outstanding,
			"allocated_amount": allocated,
		},
	)
	pe.flags.ignore_mandatory = True
	pe.insert()
	pe.submit()
	return pe.name


def _resolve_payment_account(doc, settings):
	"""Per-supplier account row > bridge > error."""
	mode = None
	for row in settings.payment_accounts:
		if row.supplier == doc.supplier:
			return row.payment_account, row.mode_of_payment
	if settings.use_bridge_account and settings.bridge_account:
		return settings.bridge_account, None
	# baseless default exists in ERPNext too
	raise PipelineError(
		_("No se resolvió cuenta de pago para {0}: configura 'Cuenta puente' o una fila por proveedor en CFDI Mapper Settings.").format(
			doc.supplier
		)
	)


def _date_from(doc):
	import datetime

	raw = doc.fecha_emision or None
	if not raw:
		return datetime.date.today()
	try:
		if isinstance(raw, str):
			raw = raw.replace("T", " ")[:19]
			return datetime.datetime.strptime(raw, "%Y-%m-%d %H:%M:%S").date()
		if hasattr(raw, "date"):
			return raw.date()
		return raw
	except ValueError:
		return datetime.date.today()


def _default_cost_center(company: str) -> str:
	cc = frappe.db.get_value("Company", company, "cost_center")
	if cc:
		return cc
	cost_center = frappe.db.get_value("Cost Center", {"company": company, "is_group": 0}, "name")
	if not cost_center:
		cost_center = frappe.db.get_value("Cost Center", {"is_group": 0}, "name")
	return cost_center or ""
