def setup(world):
    # The person in this conversation, as the session signs them in.
    world.change("session_caller", "default", {"user_id": 'U_NORA'}, by="id")
    world.put("invoices", {"invoice_id": "INV-3043", "supplier_id": "S08", "supplier_invoice_number": "SSG 4398", "po_id": "PO-7023", "invoice_date": "2026-11-21", "due_date": "2027-01-05", "currency": "USD", "subtotal_minor": 145600, "tax_minor": 12012, "total_minor": 157612, "status": "received", "source": "portal", "source_ref": "", "raw_text": "NORMALIZED INVOICE\nSSG 4398 revised"})
    world.put("invoice_lines", {"invoice_line_id": "INV-3043-L1", "invoice_id": "INV-3043", "line_no": 1, "po_line_id": "PO-7023-L1", "sku": "SS-VEST", "description": "Hi-vis vest", "quantity": 52, "unit_price_minor": 2800, "line_total_minor": 145600})
