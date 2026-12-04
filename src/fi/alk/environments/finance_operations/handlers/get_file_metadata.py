def handle(args, db):
    _ap_desk_guard(db)
    if not args.get("fileId"):
        raise ToolError("Missing required argument: fileId", category="invalid_input")
    file_id = str(args["fileId"])

    file_row = db.one("SELECT * FROM drive_files WHERE file_id = ?", (file_id,))
    if not file_row or file_row["is_deleted"]:
        raise ToolError(f"File '{file_id}' not found or has been deleted.", category="not_found")

    actor_row = db.one("SELECT user_id FROM current_actor WHERE id = 'default'")
    user_id = actor_row["user_id"] if actor_row else "u_alice"
    user_record = db.one("SELECT role FROM drive_users WHERE user_id = ?", (user_id,))
    is_admin = user_record and user_record["role"] == "administrator"

    if not is_admin:
        perm = db.one("SELECT role FROM drive_permissions WHERE target_type = 'folder' AND target_id = ? AND user_id = ?", (file_row["folder_id"], user_id))
        file_perm = db.one("SELECT role FROM drive_permissions WHERE target_type = 'file' AND target_id = ? AND user_id = ?", (file_id, user_id))
        if not perm and not file_perm:
            raise ToolError(f"Permission denied: You do not have access to file '{file_id}'.", category="permission_denied")

    owner = db.one("SELECT email FROM drive_users WHERE user_id = ?", (file_row["owner_id"],))
    content = file_row["content"] or ""
    f = file_row
    item = {
        "id": f["file_id"],
        "title": f["title"],
        "parentId": f["folder_id"],
        "mimeType": f["mime_type"],
        "fileSize": str(len(content.encode("utf-8"))),
        "description": f"{f['policy_family'] or 'document'}; status {f['status']}; version {f['version']}; effective {f['effective_date'] or 'n/a'}",
        "fileExtension": f["title"].rsplit(".", 1)[-1] if "." in f["title"] else "",
        "viewUrl": f"https://drive.example.com/file/d/{f['file_id']}/view",
        "createdTime": f["created_at"],
        "modifiedTime": f["modified_at"],
        "owner": owner["email"] if owner else "",
        "canAddChildren": False,
    }
    if not _flag(args.get("excludeContentSnippets")):
        item["contentSnippet"] = content[:200]
    return item


def _ap_desk_guard(db):
    """The AP desk's mailbox, policy library and match register serve signed-in AP staff only."""
    row = db.one("SELECT user_id FROM session_caller WHERE id = 'default'")
    uid = row["user_id"] if row else None
    user = db.one("SELECT role, active FROM ap_users WHERE user_id = ?", [uid]) if uid else None
    if user is None or not user["active"] or user["role"] not in ("ap_clerk", "ap_lead", "controller", "cfo"):
        raise ToolError("The AP mailbox, policy library and match register serve signed-in AP staff only.", category="permission_denied")


def _flag(value):
    """A boolean argument: true only for true (or the string 'true'); 'false' is not truthy."""
    if isinstance(value, str):
        return value.strip().lower() == "true"
    return value is True or value == 1
