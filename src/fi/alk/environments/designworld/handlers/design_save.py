import json
import math

if "ToolError" not in globals():

    class ToolError(Exception):
        pass


_MAX_DOCUMENT_BYTES = 256 * 1024
_MAX_ELEMENTS = 200
_VALID_KINDS = ("image", "text", "shape")


def _finite_number(value, name, *, min_val=None, max_val=None):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ToolError(f"Field {name!r} must be a finite number.")
    num = float(value)
    if not math.isfinite(num):
        raise ToolError(f"Field {name!r} must be finite.")
    if min_val is not None and num < min_val:
        raise ToolError(f"Field {name!r} ({num}) is below minimum {min_val}.")
    if max_val is not None and num > max_val:
        raise ToolError(f"Field {name!r} ({num}) exceeds maximum {max_val}.")
    return num


def _validate_document(doc, known_assets):
    if not isinstance(doc, dict):
        raise ToolError("document must be a JSON object.")

    width = _finite_number(doc.get("width"), "width", min_val=1, max_val=10000)
    height = _finite_number(doc.get("height"), "height", min_val=1, max_val=10000)
    background = doc.get("background")
    if not isinstance(background, str) or not background.strip() or len(background) > 64:
        raise ToolError("document.background must be a non-empty string up to 64 chars.")

    raw_elements = doc.get("elements")
    if not isinstance(raw_elements, list):
        raise ToolError("document.elements must be a list.")
    if len(raw_elements) > _MAX_ELEMENTS:
        raise ToolError(f"document.elements exceeds maximum of {_MAX_ELEMENTS} elements.")

    seen_ids = set()
    cleaned_elements = []
    for idx, el in enumerate(raw_elements):
        if not isinstance(el, dict):
            raise ToolError(f"elements[{idx}] must be an object.")
        eid = el.get("id")
        if not isinstance(eid, str) or not eid.strip() or len(eid) > 128:
            raise ToolError(f"elements[{idx}].id must be a non-empty string.")
        if eid in seen_ids:
            raise ToolError(f"Duplicate element id {eid!r}.")
        seen_ids.add(eid)

        kind = el.get("kind")
        if kind not in _VALID_KINDS:
            raise ToolError(
                f"elements[{idx}].kind {kind!r} must be one of {_VALID_KINDS}."
            )
        x = _finite_number(el.get("x", 0), f"elements[{idx}].x", min_val=-20000, max_val=20000)
        y = _finite_number(el.get("y", 0), f"elements[{idx}].y", min_val=-20000, max_val=20000)
        w = _finite_number(el.get("width", 10), f"elements[{idx}].width", min_val=0, max_val=20000)
        h = _finite_number(el.get("height", 10), f"elements[{idx}].height", min_val=0, max_val=20000)
        angle = _finite_number(
            el.get("angle", 0), f"elements[{idx}].angle", min_val=-3600, max_val=3600
        )
        opacity = _finite_number(
            el.get("opacity", 1), f"elements[{idx}].opacity", min_val=0.0, max_val=1.0
        )

        asset_id = str(el.get("asset_id") or "")
        text = str(el.get("text") or "")
        font_family = str(el.get("font_family") or "")
        font_size_raw = el.get("font_size", 0)
        if kind == "image":
            if not asset_id or asset_id not in known_assets:
                raise ToolError(
                    f"elements[{idx}].asset_id {asset_id!r} is not a known asset for this task."
                )
            font_size = 0.0
        elif kind == "text":
            if not isinstance(el.get("text", ""), str):
                raise ToolError(f"elements[{idx}].text must be a string.")
            font_size = _finite_number(
                font_size_raw if font_size_raw else 24,
                f"elements[{idx}].font_size",
                min_val=1,
                max_val=1000,
            )
        else:
            font_size = 0.0

        cleaned = {
            "id": eid,
            "kind": kind,
            "x": x,
            "y": y,
            "width": w,
            "height": h,
            "angle": angle,
            "opacity": opacity,
            "asset_id": asset_id,
            "text": text,
            "font_family": font_family,
            "font_size": font_size,
        }
        if isinstance(el.get("fill"), str):
            cleaned["fill"] = el["fill"][:64]
        if isinstance(el.get("shape"), str):
            cleaned["shape"] = el["shape"][:32]
        cleaned_elements.append(cleaned)

    source = doc.get("source")
    if not isinstance(source, dict):
        source = {"kind": "world_table", "app": "designworld", "version": "1.0"}

    normalized = {
        "schema_version": "alk.design-document.v1",
        "source": {
            "kind": "world_table",
            "app": str(source.get("app") or "designworld")[:64],
            "version": str(source.get("version") or "1.0")[:32],
        },
        "width": width,
        "height": height,
        "background": background.strip(),
        "elements": cleaned_elements,
        "skipped": [],
    }
    encoded = json.dumps(normalized, sort_keys=True, separators=(",", ":")).encode("utf-8")
    if len(encoded) > _MAX_DOCUMENT_BYTES:
        raise ToolError(
            f"Serialized document exceeds {_MAX_DOCUMENT_BYTES} byte cap ({len(encoded)} bytes)."
        )
    return normalized, encoded.decode("utf-8")


def handle(args, db):
    args = args or {}
    task_id = str(args.get("task_id") or "").strip()
    if not task_id:
        raise ToolError("task_id is required.")

    expected_version = args.get("expected_version")
    if isinstance(expected_version, bool) or not isinstance(expected_version, int) or expected_version < 0:
        raise ToolError("expected_version must be a non-negative integer.")

    tasks = db.query(
        "SELECT task_id, assets_json, status FROM design_tasks WHERE task_id = ?",
        (task_id,),
    )
    if not tasks:
        raise ToolError(f"Unknown task_id {task_id!r}.")
    task = tasks[0]
    if str(task["status"]) != "open":
        raise ToolError(f"Task {task_id!r} is not open and cannot be modified.")

    try:
        raw_assets = json.loads(task["assets_json"] or "[]")
    except ValueError:
        raw_assets = []
    known_assets = set()
    for item in raw_assets if isinstance(raw_assets, list) else []:
        if isinstance(item, dict) and item.get("id"):
            known_assets.add(str(item["id"]))
        elif isinstance(item, str) and item:
            known_assets.add(item)

    existing = db.query(
        "SELECT version FROM design_documents WHERE task_id = ?",
        (task_id,),
    )
    current_version = int(existing[0]["version"]) if existing else 0
    if expected_version != current_version:
        raise ToolError(
            f"Version mismatch for task {task_id!r}: expected {expected_version}, current is {current_version}."
        )

    normalized, serialized = _validate_document(args.get("document"), known_assets)
    next_version = current_version + 1
    if existing:
        db.execute(
            "UPDATE design_documents SET version = ?, document_json = ? WHERE task_id = ?",
            (next_version, serialized, task_id),
        )
    else:
        db.execute(
            "INSERT INTO design_documents (task_id, version, document_json) VALUES (?, ?, ?)",
            (task_id, next_version, serialized),
        )
    return {
        "ok": True,
        "task_id": task_id,
        "version": next_version,
        "element_count": len(normalized["elements"]),
    }
