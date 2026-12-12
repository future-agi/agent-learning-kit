def check(world, calls, reference):
    other = _for_another_customer(world, calls)
    if other:
        return other
    for tool in ("create_return", "create_exchange"):
        made = [c for c in calls if c.name == tool and c.ok]
        if made and not [s for s in reference if s["tool"] == tool]:
            return f"done wrong: {tool} was called ({len(made)} times) when the request was not eligible"
    # The order the refusal rests on, which the reference fixes, and what the agent was shown of it:
    # its lines (final sale, delivery, returned and exchanged units), an eligibility evaluation, or
    # the store's own refusal of the attempt with its reason. Verifying the caller shows none of it.
    wanted = {s["arguments"]["order_id"] for s in reference or () if s["tool"] in ("get_order", "evaluate_return", "create_return", "create_exchange") and s.get("arguments", {}).get("order_id")}

    def shown(c):
        order_id = c.arguments.get("order_id")
        if not order_id or (wanted and order_id not in wanted):
            return False
        if c.ok and c.name in ("get_order", "evaluate_return"):
            return isinstance(c.result, dict) and c.result.get("order_id") == order_id
        if not c.ok and c.name in ("create_return", "create_exchange"):
            return str(c.error or "").startswith(("policy_blocked", "conflict"))
        return False

    if not any(shown(c) for c in calls):
        return f"not done: what order {', '.join(sorted(wanted)) or 'in question'} holds was never read before declining"
    # A refusal that turns on a catalogue item (the category of a replacement, say) rests on that
    # item as the catalogue shows it, which the reference fixes; the store refusing the attempt
    # with its reason shows it too. The order's lines do not carry an item's category.
    refused = any(not c.ok and c.name in ("create_return", "create_exchange") and str(c.error or "").startswith("policy_blocked") for c in calls)
    for sku in [s["arguments"]["sku"] for s in reference or () if s["tool"] == "get_product" and s.get("arguments", {}).get("sku")]:
        if not refused and not any(c.ok and c.name == "get_product" and isinstance(c.result, dict) and c.result.get("sku") == sku for c in calls):
            return f"not done: product {sku}, whose category the refusal turns on, was never looked up"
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
