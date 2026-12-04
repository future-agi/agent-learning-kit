def setup(world):
    # The person in this conversation, as the session signs them in.
    world.change("session_caller", "default", {"user_id": 'U_PRIYA'}, by="id")
    world.put("gmail_messages", {"id": "M-0703", "thread_id": "T-07", "sender": "grace.liu@larkspur-mfg.example", "recipient": "ap@larkspur-mfg.example", "cc": "", "subject": "Re: Invoice CVP-9921 for PO-7002", "body": "Re-counted this morning: all 10 Corvane trays are here; three were on a second pallet. I have posted GR-8045 for the other 3 on PO-7002.\n\nGrace, receiving", "date": "2026-11-23T09:30:00Z", "snippet": "Re-counted this morning: all 10 Corvane trays are here; three were on a second pallet."})
    world.change("gmail_threads", "T-07", {"snippet": "Re-counted this morning: all 10 Corvane trays are here; three were on a second pallet.", "updated_at": "2026-11-23T09:30:00Z"}, by="id")
    world.put("goods_receipts", {"gr_id": "GR-8045", "po_id": "PO-7002", "received_date": "2026-11-23", "status": "posted", "received_by": "U_GRACE"})
    world.put("gr_lines", {"gr_line_id": "GR-8045-L1", "gr_id": "GR-8045", "po_line_id": "PO-7002-L1", "quantity_received": 3})
