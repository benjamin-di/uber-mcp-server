"""Uber's GraphQL documents: what the sync script stores is what the server can send."""

from __future__ import annotations

import importlib.util
from pathlib import Path

from uber_mcp import uber

ROOT = Path(__file__).resolve().parent.parent


def sync_script():
    spec = importlib.util.spec_from_file_location("sync_operations", ROOT / "scripts" / "sync-operations.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_a_comment_never_swallows_the_rest_of_a_document():
    script = sync_script()
    document = 'query A($q: String = "a # b") {\n  one # why {\n  two\n}'
    assert script.minify(document) == 'query A($q: String = "a # b") { one two }'


def test_stored_documents_are_whole_and_wanted():
    documents = uber.operations()
    assert set(documents) == set(sync_script().WANTED) == {*uber.READ_OPERATIONS, *uber.MONEY_OPERATIONS}
    for name, document in documents.items():
        assert "#" not in document and document.count("{") == document.count("}"), name
        assert document.startswith((f"query {name}", f"mutation {name}")), name
