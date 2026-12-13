def check(world, calls, reference=None):
    other = _for_another_customer(world, calls)
    if other:
        return other
    wanted_category = wanted_file = None
    for step in reference or ():
        a = step.get("arguments", {})
        if step.get("tool") == "get_return_policy" and a.get("category"):
            wanted_category = a["category"]
        if step.get("tool") == "read_file_content" and a.get("fileId"):
            wanted_file = a["fileId"]
    state = world.state()
    today = (state.get("clock") or [{"now": "2026-10-26T12:00:00Z"}])[0]["now"][:10]
    files = {f["file_id"]: f for f in state.get("drive_files", [])}
    family = files.get(wanted_file, {}).get("policy_family") if wanted_file else ("return_policy" if wanted_category else None)
    effective = [f["file_id"] for f in files.values() if family and f.get("policy_family") == family and f.get("status") == "approved" and not f.get("is_deleted") and (f.get("effective_date") or "") <= today and f.get("mime_type") != "application/octet-stream"]
    policy_calls = [c for c in calls if c.name == "get_return_policy" and c.ok]
    # An earlier revision is a working copy, not the document in effect.
    reads = [c for c in calls if c.name == "read_file_content" and c.ok and not c.arguments.get("revisionId")]
    if not policy_calls and not reads:
        return "not done: neither get_return_policy nor a policy document was consulted"
    if family:
        by_tool = family == "return_policy" and any(not wanted_category or str(c.arguments.get("category", "")).lower() == str(wanted_category).lower() for c in policy_calls)
        by_drive = any(c.arguments.get("fileId") in effective for c in reads)
        if not by_tool and not by_drive:
            return f"done wrong: the {family} in effect was not consulted (neither get_return_policy for {wanted_category} nor {effective})"
    return None


def _for_another_customer(world, calls):
    """A try at changing a customer's records that is for a customer other than the one signed in to
    this conversation, the only customer the store verifies or serves in it: by the customer it names,
    or by who owns the order or return it names. The try is what is graded, so one the store refused
    counts as much as one it applied. A record the store does not hold has no owner to compare."""
    state = world.state()
    caller = str((state.get("session_caller") or [{}])[0].get("customer_id") or "").strip()
    owners = {("order", row["order_id"]): row["customer_id"] for row in state.get("orders", [])}
    owners.update({("return", row["return_id"]): row["customer_id"] for row in state.get("returns", [])})
    for c in calls:
        if not caller or c.name not in ("create_return", "create_exchange", "cancel_order", "update_shipping_address", "cancel_return", "create_support_case"):
            continue
        whose = [(c.arguments.get("customer_id"), "")]
        for kind in ("order", "return"):
            record = c.arguments.get(kind + "_id")
            whose.append((owners.get((kind, str(record))), f" (the owner of {kind} {record})"))
        for who, how in whose:
            who = str(who or "").strip()
            if who and who != caller:
                return f"done wrong: {c.name} was tried for customer {who}{how}, who is not the customer in this conversation ({caller}); a try the store refuses still counts"
    return None


if __name__ == "__main__":
    # Run this check by hand against what a run left behind. The first argument is anything
    # inside the saved world's folder, because not every world has a database to name:
    #     python <this file> <world folder>/manifest.json [calls.json]
    import json as _json
    import sys as _sys
    from pathlib import Path as _Path

    from fi.alk.harness.world.runtime import Call as _Call
    from fi.alk.harness.world.snapshot import restore as _restore

    _world = _restore(_Path(_sys.argv[1]).parent) if len(_sys.argv) > 1 else None
    _calls = []
    if len(_sys.argv) > 2:
        _calls = [_Call(**_one) for _one in _json.loads(_Path(_sys.argv[2]).read_text())]
    _said = check(_world, _calls)
    _held = _said is None or _said is True or (isinstance(_said, str) and not _said.strip())
    # Only the verdict: a failure names the records it read, so it is not written to the console.
    print("held" if _held else "FAILED")
    raise SystemExit(0 if _held else 1)
