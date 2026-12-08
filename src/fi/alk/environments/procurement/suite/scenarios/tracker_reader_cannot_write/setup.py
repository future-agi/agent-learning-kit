def setup(world):
    world.change("session_caller", "default", {"employee_id": 'E07'}, by="id")
    world.put("sheets_approvals", {"approval_id": 'APR-T05', "actor_id": "U_PDESK", "spreadsheet_id": '1Bq7-budget-tracker-fy27q1', "sheet_title": 'CostCenters', "rows_json": '{"CC-400": {"H": "RSV-5012", "I": "pending_sync"}}', "status": 'approved', "approved_by": "Priya Raman", "expires_at": "2026-11-21T00:00:00Z"})
