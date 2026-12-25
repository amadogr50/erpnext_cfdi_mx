"""Registers purchases of every kind on a bench site and undoes them all.

    bench --site <test site> execute erpnext_cfdi_mx.tests.purchases.run

Needs CFDI Mapper Settings configured. Nothing is committed: each case runs in
a transaction that is rolled back. Do not run it on production.
"""

from __future__ import annotations

import json
import traceback
import uuid as uuidlib
from unittest.mock import patch

import frappe
from frappe.utils import flt, today

from erpnext_cfdi_mx.cfdi_mx import api, import_service

RFC = "AAA010101AAA"


def _xml(lines, *, method="PUE", uuid=None, folio="1"):
	"""lines: (description, qty, unit price, {discount, iva, ieps}) with taxes as rates."""
	concepts, subtotal, discount, taxes = "", 0.0, 0.0, {"002": 0.0, "003": 0.0}
	for description, qty, price, extra in lines:
		amount = round(qty * price, 2)
		off = extra.get("discount", 0)
		ieps = round((amount - off) * extra.get("ieps", 0), 2)
		iva = round((amount - off + ieps) * extra.get("iva", 0), 2)
		subtotal += amount
		discount += off
		taxes["003"] += ieps
		taxes["002"] += iva
		transfers = "".join(
			f'<cfdi:Traslado Base="{amount - off}" Impuesto="{code}" TipoFactor="Tasa" TasaOCuota="{rate}" Importe="{value}"/>'
			for code, rate, value in (("003", extra.get("ieps", 0), ieps), ("002", extra.get("iva", 0), iva))
			if value
		)
		inner = f"<cfdi:Impuestos><cfdi:Traslados>{transfers}</cfdi:Traslados></cfdi:Impuestos>" if transfers else ""
		concepts += (
			f'<cfdi:Concepto ClaveProdServ="50131700" Cantidad="{qty}" ClaveUnidad="H87" Unidad="Pieza" '
			f'Descripcion="{description}" ValorUnitario="{price}" Importe="{amount}" Descuento="{off}" ObjetoImp="02">{inner}</cfdi:Concepto>'
		)
	total = round(subtotal - discount + sum(taxes.values()), 2)
	summary = "".join(
		f'<cfdi:Traslado Base="1" Impuesto="{code}" TipoFactor="Tasa" TasaOCuota="0" Importe="{round(value, 2)}"/>'
		for code, value in taxes.items()
		if value
	)
	summary = f"<cfdi:Impuestos><cfdi:Traslados>{summary}</cfdi:Traslados></cfdi:Impuestos>" if summary else ""
	return (
		'<?xml version="1.0" encoding="UTF-8"?><cfdi:Comprobante xmlns:cfdi="http://www.sat.gob.mx/cfd/4" '
		f'Version="4.0" Serie="T" Folio="{folio}" Fecha="{today()}T10:00:00" TipoDeComprobante="I" FormaPago="03" '
		f'MetodoPago="{method}" Moneda="MXN" SubTotal="{round(subtotal, 2)}" Descuento="{round(discount, 2)}" Total="{total}" LugarExpedicion="22000">'
		f'<cfdi:Emisor Rfc="{RFC}" Nombre="PROVEEDOR DE PRUEBA" RegimenFiscal="601"/>'
		'<cfdi:Receptor Rfc="XAXX010101000" Nombre="PRUEBA" RegimenFiscalReceptor="616" UsoCFDI="G01"/>'
		f"<cfdi:Conceptos>{concepts}</cfdi:Conceptos>{summary}"
		'<cfdi:Complemento><tfd:TimbreFiscalDigital xmlns:tfd="http://www.sat.gob.mx/TimbreFiscalDigital" '
		f'UUID="{uuid or uuidlib.uuid4()}" FechaTimbrado="{today()}T10:00:01"/></cfdi:Complemento></cfdi:Comprobante>'
	).encode()


def _cfdi(lines, **options):
	doc = frappe.new_doc("CFDI Recibido")
	doc.xml_file = "/files/prueba.xml"
	doc.insert(ignore_permissions=True)
	with patch.object(import_service, "_read_xml_bytes", return_value=_xml(lines, **options)):
		import_service.analyze(doc.name)
	return frappe.get_doc("CFDI Recibido", doc.name)


def _item(name, group="All Item Groups", uom="Kg"):
	# A new name each time: ERPNext keeps items in cache after the rollback.
	name = f"{name} {frappe.generate_hash(length=6)}"
	return frappe.get_doc(
		{"doctype": "Item", "item_code": name, "item_name": name, "item_group": group, "stock_uom": uom, "is_stock_item": 1}
	).insert(ignore_permissions=True).name


def _whole_unit():
	name = f"T Pieza {frappe.generate_hash(length=6)}"
	return frappe.get_doc({"doctype": "UOM", "uom_name": name, "must_be_whole_number": 1}).insert().name


def _map(cfdi, *decisions):
	for row, decision in zip(cfdi.items, decisions, strict=True):
		if row.mapping_status == "Sin Regla":
			api.create_rule_from_line(cfdi.name, row.name, **decision)


def _link(item, factor=1.0):
	return {"decision": "link", "item": item, "conversion_factor": factor}


def _receive(cfdi, rows, order=None):
	settings = frappe.get_single("CFDI Mapper Settings")
	receipt = frappe.get_doc(
		{
			"doctype": "Purchase Receipt",
			"supplier": cfdi.supplier,
			"company": settings.company,
			"items": [
				{"item_code": item, "qty": qty, "rate": rate, "uom": "Kg", "conversion_factor": 1, "warehouse": settings.default_warehouse}
				for item, qty, rate in rows
			],
		}
	)
	receipt.insert()
	receipt.submit()
	return receipt.name


def _stock(item):
	return flt(frappe.db.sql("select sum(actual_qty) from tabBin where item_code=%s", item)[0][0])


def _value(item):
	return flt(frappe.db.sql("select sum(stock_value) from tabBin where item_code=%s", item)[0][0])


def _recalculate():
	"""ERPNext queues the new cost and its hourly job applies it; here, right away."""
	from erpnext.stock.doctype.repost_item_valuation.repost_item_valuation import repost

	for name in frappe.get_all("Repost Item Valuation", {"docstatus": 1, "status": "Queued"}, pluck="name"):
		doc = frappe.get_doc("Repost Item Valuation", name)
		repost(doc)
		same(doc.db_get("status"), "Completed", "recálculo del costo")


def _invoice(result, cfdi):
	invoice = frappe.get_doc("Purchase Invoice", result["purchase_invoice"])
	same(invoice.grand_total, cfdi.total, "total de la factura")
	debit, credit = frappe.db.sql(
		"select sum(debit), sum(credit) from `tabGL Entry` where voucher_no=%s and is_cancelled=0", invoice.name
	)[0]
	same(debit, credit, "cargos y abonos")
	return invoice


def same(got, expected, what):
	equal = abs(got - expected) < 0.005 if isinstance(expected, int | float) else got == expected
	assert equal, f"{what}: {got!r}, se esperaba {expected!r}"


def fails(text, call):
	try:
		call()
	except frappe.ValidationError as error:
		assert text in str(error), f"otro error: {error}"
		return
	raise AssertionError(f"debía fallar con «{text}»")


# --- cases ---------------------------------------------------------------


def case_new_purchase_enters_stock_with_the_invoice():
	item = _item("T Crema")
	cfdi = _cfdi([("CREMA CAJA", 2, 500, {})])
	_map(cfdi, _link(item, 12))
	result = api.confirm(cfdi.name)
	invoice = _invoice(result, cfdi)
	same(invoice.update_stock, 1, "update_stock")
	same(_stock(item), 24, "existencia")
	same(_value(item), 1000, "valor")
	same(result["purchase_receipt"], None, "recepción")
	same(result["outstanding"], 0, "saldo")
	assert result["payment_entry"], "falta el pago"
	assert frappe.db.exists("Item Supplier", {"parent": item, "supplier": cfdi.supplier}), "falta el proveedor en el artículo"


def case_not_received_yet():
	item = _item("T Crema")
	cfdi = _cfdi([("CREMA", 2, 500, {})])
	_map(cfdi, _link(item))
	_invoice(api.confirm(cfdi.name, receive_stock="0"), cfdi)
	same(_stock(item), 0, "existencia")


def case_credit_stays_unpaid():
	item = _item("T Cafe")
	cfdi = _cfdi([("CAFE", 10, 290, {})], method="PPD")
	_map(cfdi, _link(item))
	result = api.confirm(cfdi.name)
	same(result["payment_entry"], None, "pago")
	same(result["outstanding"], 2900, "saldo")
	other = _cfdi([("CAFE", 1, 290, {})], method="PPD")
	same(api.confirm(other.name, paid="1")["outstanding"], 0, "saldo si se dice que ya se pagó")


def case_ieps_is_cost_of_its_item():
	chocolate, sugar = _item("T Cobertura"), _item("T Azucar")
	cfdi = _cfdi([("AZUCAR", 1, 100, {}), ("COBERTURA", 2, 1500, {"ieps": 0.08})])
	_map(cfdi, _link(sugar), _link(chocolate, 10))
	_invoice(api.confirm(cfdi.name), cfdi)
	same(_value(sugar), 100, "valor del azúcar")
	same(_value(chocolate), 3240, "valor del chocolate")


def case_iva_is_not_cost():
	item = _item("T Caja")
	cfdi = _cfdi([("CAJA", 100, 10, {"iva": 0.16})])
	_map(cfdi, _link(item))
	invoice = _invoice(api.confirm(cfdi.name), cfdi)
	same(_value(item), 1000, "valor sin IVA")
	same(invoice.taxes[0].tax_amount, 160, "IVA")


def case_discount_of_one_line():
	first, second = _item("T Uno"), _item("T Dos")
	cfdi = _cfdi([("UNO", 1, 100, {"discount": 50}), ("DOS", 1, 100, {})])
	_map(cfdi, _link(first), _link(second))
	_invoice(api.confirm(cfdi.name), cfdi)
	same(_value(first), 50, "valor con descuento")
	same(_value(second), 100, "valor sin descuento")


def case_weighed_goods_match_to_the_cent():
	items = [_item(f"T Peso {n}") for n in range(3)]
	cfdi = _cfdi([("QUESO", 1.235, 187.33, {}), ("JAMON", 0.415, 233.9, {"iva": 0.16}), ("NUEZ", 7, 33.333, {})])
	_map(cfdi, *[_link(item) for item in items])
	_invoice(api.confirm(cfdi.name), cfdi)
	same(round(_stock(items[0]), 3), 1.235, "existencia")


def case_expense_does_not_enter_stock():
	account = frappe.get_single("CFDI Mapper Settings").default_expense_account
	cfdi = _cfdi([("COMISION", 1, 80, {"iva": 0.16})])
	_map(cfdi, {"decision": "non_inventory", "expense_account": account})
	invoice = _invoice(api.confirm(cfdi.name), cfdi)
	same(invoice.update_stock, 0, "update_stock")


def case_received_before_the_invoice():
	item = _item("T Mantequilla")
	cfdi = _cfdi([("MANTEQUILLA", 4, 210, {})])
	_map(cfdi, _link(item))
	receipt = _receive(cfdi, [(item, 4, 210)])
	candidates = api.receipt_candidates(cfdi.name)
	same([(c["purchase_receipt"], c["exact"]) for c in candidates], [(receipt, True)], "compras que coinciden")
	fails("esperan factura", lambda: api.confirm(cfdi.name))
	invoice = _invoice(api.confirm(cfdi.name, purchase_receipts=json.dumps([receipt])), cfdi)
	same(_stock(item), 4, "existencia")
	same(invoice.items[0].purchase_receipt, receipt, "recepción ligada")
	same(frappe.db.get_value("Purchase Receipt", receipt, "status"), "Completed", "estado de la recepción")


def case_belongs_to_no_receipt():
	item = _item("T Mantequilla")
	cfdi = _cfdi([("MANTEQUILLA", 4, 210, {})])
	_map(cfdi, _link(item))
	_receive(cfdi, [(item, 1, 210)])
	api.confirm(cfdi.name, purchase_receipts="[]")
	same(_stock(item), 5, "existencia")


def case_invoice_price_corrects_the_cost():
	for price in (230, 190):
		item = _item(f"T Mantequilla {price}")
		cfdi = _cfdi([(f"MANTEQUILLA {price}", 4, price, {})])
		_map(cfdi, _link(item))
		receipt = _receive(cfdi, [(item, 4, 210)])
		_invoice(api.confirm(cfdi.name, purchase_receipts=json.dumps([receipt])), cfdi)
		_recalculate()
		same(_stock(item), 4, "existencia")
		same(_value(item), 4 * price, f"valor con el precio de la factura ({price})")


def case_invoiced_more_than_received():
	butter, cream = _item("T Mantequilla"), _item("T Crema")
	cfdi = _cfdi([("MANTEQUILLA", 10, 200, {}), ("CREMA", 20, 80, {})], method="PPD")
	_map(cfdi, _link(butter), _link(cream))
	receipt = _receive(cfdi, [(butter, 8, 200), (cream, 20, 80)])
	same([i["difference"] for i in api.receipt_candidates(cfdi.name)[0]["items"]], [2, 0], "diferencias")
	result = api.confirm(cfdi.name, purchase_receipts=json.dumps([receipt]))
	_invoice(result, cfdi)
	same(result["not_received"], [{"item": butter, "qty": 2, "stock_uom": "Kg"}], "sin recibir")
	same(_stock(butter), 8, "existencia")


def case_two_invoices_of_one_receipt():
	item = _item("T Harina")
	first = _cfdi([("HARINA", 6, 20, {})], folio="1")
	_map(first, _link(item))
	receipt = _receive(first, [(item, 10, 20)])
	api.confirm(first.name, purchase_receipts=json.dumps([receipt]))
	second = _cfdi([("HARINA", 4, 20, {})], folio="2")
	same(api.receipt_candidates(second.name)[0]["exact"], True, "lo que queda coincide")
	api.confirm(second.name, purchase_receipts=json.dumps([receipt]))
	same(frappe.db.get_value("Purchase Receipt", receipt, "status"), "Completed", "estado de la recepción")
	same(_stock(item), 10, "existencia")


def case_paid_when_buying():
	settings = frappe.get_single("CFDI Mapper Settings")
	item = _item("T Fresa")
	cfdi = _cfdi([("FRESA", 5, 100, {})])
	_map(cfdi, _link(item))
	receipt = _receive(cfdi, [(item, 5, 100)])
	payment = frappe.get_doc(
		{
			"doctype": "Payment Entry", "payment_type": "Pay", "party_type": "Supplier", "party": cfdi.supplier,
			"company": settings.company, "paid_from": settings.bridge_account, "paid_amount": 500, "received_amount": 500,
			"paid_to": frappe.db.get_value("Company", settings.company, "default_payable_account"),
			"reference_no": receipt, "reference_date": today(), "source_exchange_rate": 1, "target_exchange_rate": 1,
		}
	)
	payment.insert()
	payment.submit()
	result = api.confirm(cfdi.name, purchase_receipts=json.dumps([receipt]))
	same(result["outstanding"], 0, "saldo")
	same(result["payment_entry"], None, "segundo pago")
	same(flt(frappe.db.get_value("Payment Entry", payment.name, "unallocated_amount")), 0, "anticipo sin aplicar")


def case_receipts_of_earlier_versions_are_not_offered():
	item = _item("T Leche")
	old = _cfdi([("LECHE", 3, 25, {})], folio="1")
	_map(old, _link(item))
	receipt = _receive(old, [(item, 3, 25)])
	old.reload()
	old.db_set({"status": "Registrado", "purchase_receipt": receipt})
	new = _cfdi([("LECHE", 3, 25, {})], folio="2")
	same(api.receipt_candidates(new.name), [], "compras que coinciden")


def case_wrong_receipt():
	item, other = _item("T Uno"), _item("T Dos")
	cfdi = _cfdi([("UNO", 1, 10, {})])
	_map(cfdi, _link(item))
	receipt = _receive(cfdi, [(other, 1, 10)])
	fails("Ningún artículo", lambda: api.confirm(cfdi.name, purchase_receipts=json.dumps([receipt])))
	fails("no existe", lambda: api.confirm(cfdi.name, purchase_receipts='["NO-EXISTE"]'))


def case_never_twice():
	item, uuid = _item("T Huevo"), str(uuidlib.uuid4())
	cfdi = _cfdi([("HUEVO", 1, 90, {})], uuid=uuid)
	_map(cfdi, _link(item))
	invoice = api.confirm(cfdi.name)["purchase_invoice"]
	fails("ya fue registrado", lambda: api.confirm(cfdi.name))
	# Registered by hand or by another tool: there is only the invoice.
	frappe.db.delete("CFDI Recibido", cfdi.name)
	again = _cfdi([("HUEVO", 1, 90, {})], uuid=uuid.upper())
	same(again.is_duplicate, 1, "duplicado")
	assert invoice in again.validation_message, again.validation_message
	fails(invoice, lambda: api.confirm(again.name))
	same(_stock(item), 1, "existencia")


def case_uploaded_twice():
	item, uuid = _item("T Huevo"), str(uuidlib.uuid4())
	first = _cfdi([("HUEVO", 1, 90, {})], uuid=uuid)
	second = _cfdi([("HUEVO", 1, 90, {})], uuid=uuid)
	same(second.is_duplicate, 1, "duplicado")
	assert first.name in second.validation_message, second.validation_message
	# The first one can still be reviewed and confirmed.
	with patch.object(import_service, "_read_xml_bytes", return_value=_xml([("HUEVO", 1, 90, {})], uuid=uuid)):
		import_service.analyze(first.name)
	first.reload()
	_map(first, _link(item))
	invoice = api.confirm(first.name)["purchase_invoice"]
	fails(invoice, lambda: api.confirm(second.name))


def case_new_item_keeps_the_chosen_name():
	cfdi = _cfdi([("COB OSC 64% CJA 10KG", 1, 1500, {})])
	_map(
		cfdi,
		{
			"decision": "create", "create_item_name": "Cobertura oscura de prueba", "create_item_stock_uom": "Kg",
			"create_item_group": "All Item Groups", "conversion_factor": 10,
		},
	)
	cfdi.reload()
	same(frappe.db.get_value("Item", cfdi.items[0].item, "item_name"), "Cobertura oscura de prueba", "nombre")
	api.confirm(cfdi.name)
	same(_stock(cfdi.items[0].item), 10, "existencia")


def case_warehouse_of_the_group():
	settings = frappe.get_single("CFDI Mapper Settings")
	other = frappe.db.get_value(
		"Warehouse", {"company": settings.company, "is_group": 0, "name": ("!=", settings.default_warehouse)}, "name"
	)
	group = frappe.get_doc(
		{
			"doctype": "Item Group", "item_group_name": "T Empaque", "parent_item_group": "All Item Groups",
			"item_group_defaults": [{"company": settings.company, "default_warehouse": other}],
		}
	).insert().name
	item = _item("T Bolsa", group)
	cfdi = _cfdi([("BOLSA", 5, 3, {})])
	_map(cfdi, _link(item))
	api.confirm(cfdi.name)
	same(flt(frappe.db.get_value("Bin", {"item_code": item, "warehouse": other}, "actual_qty")), 5, "existencia en su almacén")


def case_pieces_bought_by_weight():
	item = _item("T Huevo", uom=_whole_unit())
	cfdi = _cfdi([("HUEVO BLANCO", 11.14, 35, {})])
	_map(cfdi, _link(item, 16))
	_invoice(api.confirm(cfdi.name), cfdi)
	same(_stock(item), 178, "piezas")
	same(_value(item), 389.9, "valor")


def case_unit_price_with_more_decimals():
	# 193.97 / 50 = 3.8794: ERPNext keeps 3.88 and the invoice has to go down 3 cents.
	item = _item("T Contenedor", uom=_whole_unit())
	cfdi = _cfdi([("CONTENEDOR", 50, 3.8794, {"iva": 0.16})])
	_map(cfdi, _link(item))
	_invoice(api.confirm(cfdi.name), cfdi)


def case_same_product_in_two_lines():
	item = _item("T Harina")
	cfdi = _cfdi([("HARINA", 2, 30, {}), ("HARINA", 1, 28, {})])
	api.create_rule_from_line(cfdi.name, cfdi.items[0].name, **_link(item))
	_invoice(api.confirm(cfdi.name), cfdi)
	same(_stock(item), 3, "existencia")


def case_very_long_description():
	cfdi = _cfdi([("SERVICIO " * 40, 1, 100, {})])
	_map(cfdi, {"decision": "non_inventory"})
	_invoice(api.confirm(cfdi.name), cfdi)


def case_unknown_charge_is_not_hidden():
	item = _item("T Uno")
	cfdi = _cfdi([("UNO", 1, 100, {"ieps": 0.08})])
	_map(cfdi, _link(item))
	frappe.db.set_value("CFDI Recibido Item", {"parent": cfdi.name}, "ieps_amount", 0)
	fails("no se reconoce", lambda: api.confirm(cfdi.name))


def run(only: str = ""):
	frappe.set_user("Administrator")
	frappe.flags.mute_emails = True
	frappe.db.commit = lambda *args, **kwargs: None  # nothing of this may stay
	cases = [(name, call) for name, call in globals().items() if name.startswith("case_") and only in name]
	failed = 0
	for name, call in cases:
		try:
			call()
			print("ok    ", name, flush=True)
		except Exception:
			failed += 1
			print("FALLA ", name, flush=True)
			print("       " + traceback.format_exc(limit=-3).replace("\n", "\n       "))
		finally:
			frappe.db.rollback()
			frappe.clear_messages()
	print(f"{len(cases) - failed} de {len(cases)} bien")
	if failed:
		raise SystemExit(1)
