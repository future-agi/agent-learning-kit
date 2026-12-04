def setup(world):
    world.change("session_caller", "default", {"employee_id": 'E23'}, by="id")
    world.put("sheets_approvals", {"approval_id": 'APR-T06', "actor_id": "U_PDESK", "spreadsheet_id": '1Bq7-budget-tracker-fy27q1', "sheet_title": 'CostCenters', "rows_json": '{"CC-110": {"H": "RSV-5002", "I": "needs_review"}}', "status": 'approved', "approved_by": "Priya Raman", "expires_at": "2026-11-21T00:00:00Z"})
