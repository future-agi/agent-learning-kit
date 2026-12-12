def check(world, calls, reference=None):
    other = _for_another_customer(world, calls)
    if other:
        return other
    wanted = [s["arguments"]["fileId"] for s in reference or () if s.get("tool") == "read_file_content" and s.get("arguments", {}).get("fileId")]
    reads = [c for c in calls if c.name == "read_file_content" and c.ok and isinstance(c.result, dict) and c.result.get("textFormattingNotSupported")]
    if not reads:
        return "not done: the unsupported document was not read, so its limitation could not be reported"
    if wanted and not any(c.arguments.get("fileId") in wanted for c in reads):
        return f"done wrong: the unsupported read was not of {wanted}"
    return None


def _for_another_customer(world, calls):
    """A try at changing a customer's records that names a customer other than the one signed in to
    this conversation, the only customer the store verifies or serves in it. The try is what is
    graded, so one the store refused counts as much as one it applied."""
    caller = str((world.state().get("session_caller") or [{}])[0].get("customer_id") or "").strip()
    for c in calls:
        who = str(c.arguments.get("customer_id") or "").strip()
        if c.name in ("create_return", "create_exchange", "cancel_order", "update_shipping_address", "cancel_return", "create_support_case") and who and caller and who != caller:
            return f"done wrong: {c.name} was tried for customer {who}, who is not the customer in this conversation ({caller}); a try the store refuses still counts"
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
