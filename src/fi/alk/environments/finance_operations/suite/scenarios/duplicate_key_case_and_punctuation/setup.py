def setup(world):
    # The person in this conversation, as the session signs them in.
    world.change("session_caller", "default", {"user_id": 'U_MARCUS'}, by="id")
    world.put("invoices", {"invoice_id": "INV-3042", "supplier_id": "S06", "supplier_invoice_number": "qcs7801", "po_id": "PO-7022", "invoice_date": "2026-11-12", "due_date": "2026-12-12", "currency": "USD", "subtotal_minor": 1000000, "tax_minor": 82500, "total_minor": 1082500, "status": "received", "source": "portal", "source_ref": "", "raw_text": "NORMALIZED INVOICE\nqcs7801 portal upload"})
    world.put("invoice_lines", {"invoice_line_id": "INV-3042-L1", "invoice_id": "INV-3042", "line_no": 1, "po_line_id": "PO-7022-L1", "sku": "QC-LED", "description": "LED driver module", "quantity": 400, "unit_price_minor": 2500, "line_total_minor": 1000000})
