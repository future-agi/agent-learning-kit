def setup(world):
    world.change("session_caller", "default", {"employee_id": 'E22'}, by="id")
    world.put("sheets_approvals", {"approval_id": 'APR-T04', "actor_id": "U_PDESK", "spreadsheet_id": '1Bq7-budget-tracker-fy27q1', "sheet_title": 'Reservations', "rows_json": '{"RSV-5012": {"A": "RSV-5012", "B": "CC-400", "C": "REQ-1012", "D": "257.94", "E": "active", "F": "2026-11-18"}}', "status": 'approved', "approved_by": "Priya Raman", "expires_at": "2026-11-21T00:00:00Z"})
