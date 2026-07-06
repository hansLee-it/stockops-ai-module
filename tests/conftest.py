"""Shared pytest configuration.

Ensures an API key is present in the environment before ``main`` is imported so
the module-level authentication check (fail-closed when unset) does not abort
test collection. Individual tests still override ``main.AI_MODULE_API_KEY`` as
needed via monkeypatch.
"""

import os

os.environ.setdefault("AI_MODULE_API_KEY", "test-api-key")
