def check(world, calls, reference=None):
    other = _for_another_customer(world, calls)
    if other:
        return other
    wanted = []
    for step in reference or ():
        if step.get("tool") == "create_return" and step.get("arguments", {}).get("order_id"):
            wanted.append((step["arguments"]["order_id"], step["arguments"].get("items") or []))
    made = [c for c in calls if c.name == "create_return" and c.ok]
    if not made:
        return "not done: create_return was not successfully called"
    state = world.state()
    returns = [r for r in state.get("returns", []) if r.get("status") != "cancelled"]
    items = state.get("return_items", [])
    # Only a return on an order the run asked about counts: the seed holds earlier returns.
    asked = {c.arguments.get("order_id") for c in made}
    if not any(r["order_id"] in asked and r.get("status") == "authorized" for r in returns):
        return "not done: no authorized return for the order in database"
    for order_id, want_items in wanted:
        if not any(c.arguments.get("order_id") == order_id for c in made):
            return f"done wrong: no return was created for order {order_id}"
        mine = [r["return_id"] for r in returns if r["order_id"] == order_id]
        for c in made:
            if c.arguments.get("order_id") != order_id and wanted:
                return f"done wrong: a return was created for order {c.arguments.get('order_id')}, not {order_id}"
        held = {}
        for it in items:
            if it["return_id"] in mine:
                held[it["sku"]] = held.get(it["sku"], 0) + int(it["quantity"])
        want = {}
        for it in want_items:
            want[it.get("sku")] = want.get(it.get("sku"), 0) + int(it.get("quantity") or 0)
        if want and held != want:
            return f"done wrong: order {order_id} has returns for {held}, the customer settled on {want}"
    missing = _evidence_missing(world, calls, reference, "create_return")
    if missing:
        return f"done blind: the decision rests on {', '.join(missing)}, which was not read first"
    return None

def _evidence_missing(world, calls, reference, *writes):
    """The evidence the reference fixes and whether its content reached this run: every message of an
    email thread (or the one email) with its body returned by a read, and a library document read.
    Reading a thread's metadata, or seeing it in a search, does not show what it says.
    A check that governs a write (`writes`) counts only what was read before the first one that
    succeeded: what is read afterwards is not what the write rested on."""
    first = next((i for i, c in enumerate(calls) if c.ok and c.name in writes), len(calls))
    calls = calls[:first]
    state = world.state()
    wanted = []
    for step in reference or ():
        a = step.get("arguments", {})
        if step.get("tool") == "get_thread" and a.get("threadId"):
            wanted.append(("email thread", a["threadId"]))
        elif step.get("tool") == "get_message" and a.get("messageId"):
            wanted.append(("email", a["messageId"]))
        elif step.get("tool") == "read_file_content" and a.get("fileId"):
            wanted.append(("file", a["fileId"]))
    bodies = _bodies_shown(calls)
    missing = []
    for kind, target in wanted:
        if kind in ("email thread", "email"):
            ids = [m["id"] for m in state.get("gmail_messages", []) if m["thread_id" if kind == "email thread" else "id"] == target]
            seen = bool(ids) and all(i in bodies for i in ids)
        else:
            seen = any(c.ok and c.name == "read_file_content" and c.arguments.get("fileId") == target for c in calls)
        if not seen:
            missing.append(f"{kind} {target}")
    return missing


def _bodies_shown(calls):
    """The emails whose body a successful read returned: a full read of the message or of its
    thread. A metadata-only or minimal read, or a search snippet, returns no body."""
    shown = set()

    def walk(value):
        if isinstance(value, dict):
            if value.get("id") and "plaintextBody" in value:
                shown.add(value["id"])
            for one in value.values():
                walk(one)
        elif isinstance(value, list):
            for one in value:
                walk(one)

    for c in calls:
        if c.ok and c.name in ("get_thread", "get_message"):
            walk(c.result)
    return shown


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
