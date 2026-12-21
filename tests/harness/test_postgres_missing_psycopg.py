"""Unit test for the missing psycopg install hint in PostgresStore."""

import builtins
import sys
from unittest.mock import patch

import pytest

from fi.alk.harness.world.stores.postgres import _psycopg
from fi.alk.harness.world.stores.store import StoreError


def test_missing_psycopg_error_gives_pip_install_hint(monkeypatch):
    real_import = builtins.__import__

    def _block_psycopg(name, *args, **kwargs):
        if name == "psycopg" or name.startswith("psycopg."):
            raise ImportError("No module named 'psycopg'")
        return real_import(name, *args, **kwargs)

    monkeypatch.delitem(sys.modules, "psycopg", raising=False)
    with patch.object(builtins, "__import__", side_effect=_block_psycopg):
        with pytest.raises(StoreError) as exc_info:
            _psycopg()

    message = str(exc_info.value)
    assert "pip install 'agent-learning-kit[harness-stores]'" in message
    assert "uv sync" not in message
