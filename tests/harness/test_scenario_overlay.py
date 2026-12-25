from contextlib import closing

import pytest

from fi.alk.harness.world import GeneratedWorld, apply_overlay


def test_overlay_quotes_keyword_identifiers():
    with closing(GeneratedWorld(":memory:")) as world:
        db = world.connection
        db.execute('CREATE TABLE "order" ("from" TEXT)')
        assert apply_overlay(world, {"order": [{"from": "a 'quoted' value"}]}) == 1
        assert db.execute('SELECT "from" FROM "order"').fetchone()[0] == "a 'quoted' value"


@pytest.mark.parametrize("name", ['a"b', "two words", "a\x00b", "x" * 64])
@pytest.mark.parametrize("position", ["table", "column"])
def test_overlay_rejects_invalid_identifiers(name, position):
    overlay = {name: [{"value": 1}]} if position == "table" else {"items": [{name: 1}]}
    with closing(GeneratedWorld(":memory:")) as world:
        world.connection.execute("CREATE TABLE items (value INTEGER)")
        with pytest.raises(ValueError, match="invalid scenario overlay identifier"):
            apply_overlay(world, overlay)
        assert world.connection.execute("SELECT count(*) FROM items").fetchone()[0] == 0
