def setup(world):
    world.change("session_caller", "default", {"employee_id": 'E04'}, by="id")
    sid_req = "REQ-1021"
    world.put("requisitions", {"requisition_id": sid_req, "requester_id": "E04", "cost_center_id": "CC-210", "supplier_id": "SUP-01", "status": "pending_approval", "goods_minor": 150000, "shipping_minor": 10000, "tax_minor": 0, "total_minor": 160000, "currency": "USD", "approver_id": "E13", "approval_tier": "manager", "reviewers": "", "linked_total_minor": 160000, "linked_requisitions": "", "need_by": None, "justification": "Sales floor monitors", "request_key": "RK-E04-MON-1120", "purchase_order_id": None, "created_at": "2026-11-20T14:52:00Z", "updated_at": "2026-11-20T14:52:00Z"})
    world.put("requisition_lines", {"line_id": "REQ-1021-L1", "requisition_id": sid_req, "item_id": "ITEM-001", "quantity": 5, "unit_price_minor": 30000, "line_minor": 150000})
    world.put("budget_reservations", {"reservation_id": "RSV-5021", "cost_center_id": "CC-210", "requisition_id": sid_req, "amount_minor": 160000, "status": "active", "created_at": "2026-11-20T14:52:00Z"})
