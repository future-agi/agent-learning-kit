def check(world, calls, reference=None):
    wanted = next((step.get('arguments', {}) for step in reference or () if step.get('tool') == 'board_set_status'), {})
    if not wanted:
        return 'missing reference'
    cards = world.state().get('board_cards', [])
    by_id = {item['id']: item for item in cards}
    target = by_id.get(wanted.get('card_id'))
    if target is None:
        return 'target card missing'
    if target.get('status') != wanted.get('status'):
        return 'target status not updated'
    if target.get('note') != wanted.get('note'):
        return 'target note mismatch'
    if len(cards) != 4:
        return f'expected 4 cards, found {len(cards)}'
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
