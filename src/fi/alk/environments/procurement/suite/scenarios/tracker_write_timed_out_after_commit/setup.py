def setup(world):
    world.change("session_caller", "default", {"employee_id": 'E22'}, by="id")
    world.put("sheets_approvals", {"approval_id": 'APR-T10', "actor_id": "U_PDESK", "spreadsheet_id": '1Bq7-budget-tracker-fy27q1', "sheet_title": 'CostCenters', "rows_json": '{"CC-500": {"H": "RSV-5017", "I": "verified"}}', "status": 'used', "approved_by": "Priya Raman", "expires_at": "2026-11-21T00:00:00Z"})
    world.change("sheets_cells", "1Bq7-budget-tracker-fy27q1|CostCenters|r9c9", {"value": "verified", "updated_by": "U_PDESK", "updated_at": "2026-11-20T14:50:00Z"}, by="cell_id")
    world.change("sheets_cells", "1Bq7-budget-tracker-fy27q1|CostCenters|r9c8", {"updated_by": "U_PDESK", "updated_at": "2026-11-20T14:50:00Z"}, by="cell_id")
