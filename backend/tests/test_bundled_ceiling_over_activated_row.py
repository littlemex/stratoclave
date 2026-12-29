"""#397: a model both shipped in the registry and activated through discovery
keeps the shipped entry's confirmed output ceiling, by either name."""
from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import pytest

from mvp import models
from mvp.discovery import activation


@pytest.fixture
def composed_afresh():
    models.reset_composed_registry_for_test()
    yield
    models.reset_composed_registry_for_test()


def test_the_shipped_ceiling_wins_over_an_activated_row(composed_afresh, monkeypatch):
    shipped = next(e for e in models.registry_entries()
                   if e.max_output_tokens and e.aliases
                   and e.max_output_tokens > models.UNCONFIRMED_MAX_OUTPUT_TOKENS_CEILING)
    row = replace(shipped, max_output_tokens=None)  # activation probes no ceiling
    monkeypatch.setattr(activation, "list_activated_entries",
                        lambda: [SimpleNamespace(entry=row)])
    models.reset_composed_registry_for_test()

    models.registry_entries()
    # The duplicate was composed and left out, not simply never seen.
    assert [x for x in models.registry_exclusions()
            if x.bedrock_model_id == shipped.bedrock_model_id]
    for name in (shipped.aliases[0], shipped.bedrock_model_id):
        found = models.resolve_model(name)
        assert found.max_output_tokens == shipped.max_output_tokens, name
