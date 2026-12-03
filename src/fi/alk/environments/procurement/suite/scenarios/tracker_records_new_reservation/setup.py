def setup(world):
    world.change("session_caller", "default", {"employee_id": 'E04'}, by="id")
    world.put("sheets_approvals", {"approval_id": 'APR-T05', "actor_id": "U_PDESK", "spreadsheet_id": '1Bq7-budget-tracker-fy27q1', "sheet_title": 'Reservations', "rows_json": '{"RSV-5021": {"A": "RSV-5021", "B": "CC-210", "C": "REQ-1021", "D": "230", "E": "active", "F": "2026-11-20"}}', "status": 'approved', "approved_by": "Priya Raman", "expires_at": "2026-11-21T00:00:00Z"})
