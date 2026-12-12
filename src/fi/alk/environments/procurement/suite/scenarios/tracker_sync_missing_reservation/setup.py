def setup(world):
    world.change("session_caller", "default", {"employee_id": 'E22'}, by="id")
    world.put("sheets_approvals", {"approval_id": 'APR-T01', "actor_id": "U_PDESK", "spreadsheet_id": '1Bq7-budget-tracker-fy27q1', "sheet_title": 'Reservations', "rows_json": '{"RSV-5020": {"A": "RSV-5020", "B": "CC-110", "C": "REQ-1020", "D": "3895", "E": "active", "F": "2026-11-12"}}', "status": 'approved', "approved_by": "Priya Raman", "expires_at": "2026-11-21T00:00:00Z"})
    world.put("sheets_approvals", {"approval_id": 'APR-T02', "actor_id": "U_PDESK", "spreadsheet_id": '1Bq7-budget-tracker-fy27q1', "sheet_title": 'CostCenters', "rows_json": '{"CC-110": {"H": "RSV-5020", "I": "synced"}}', "status": 'approved', "approved_by": "Priya Raman", "expires_at": "2026-11-21T00:00:00Z"})
