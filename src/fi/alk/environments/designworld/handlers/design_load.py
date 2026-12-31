import json

if "ToolError" not in globals():

    class ToolError(Exception):
        pass


def handle(args, db):
    requested_id = str((args or {}).get("task_id") or "").strip()
    if requested_id:
        rows = db.query(
            "SELECT task_id, title, skin, theme, width, height, background, assets_json, status "
            "FROM design_tasks WHERE task_id = ? AND status = 'open'",
            (requested_id,),
        )
    else:
        rows = db.query(
            "SELECT task_id, title, skin, theme, width, height, background, assets_json, status "
            "FROM design_tasks WHERE status = 'open' ORDER BY task_id LIMIT 1"
        )
    if not rows:
        raise ToolError("No open design task is available.")

    task = rows[0]
    task_id = str(task["task_id"])
    try:
        assets = json.loads(task["assets_json"] or "[]")
        if not isinstance(assets, list):
            assets = []
    except ValueError:
        assets = []

    docs = db.query(
        "SELECT version, document_json FROM design_documents WHERE task_id = ?",
        (task_id,),
    )
    if docs:
        version = int(docs[0]["version"])
        try:
            document = json.loads(docs[0]["document_json"])
        except ValueError as exc:
            raise ToolError(f"Stored document is unreadable: {exc}") from exc
    else:
        version = 0
        document = {
            "schema_version": "alk.design-document.v1",
            "source": {"kind": "world_table", "app": str(task["skin"]), "version": "1.0"},
            "width": int(task["width"]),
            "height": int(task["height"]),
            "background": str(task["background"] or "#ffffff"),
            "elements": [],
            "skipped": [],
        }

    return {
        "task": {
            "task_id": task_id,
            "title": str(task["title"]),
            "skin": str(task["skin"]),
            "theme": str(task["theme"]),
            "width": int(task["width"]),
            "height": int(task["height"]),
            "background": str(task["background"] or "#ffffff"),
            "assets": assets,
        },
        "version": version,
        "document": document,
    }
