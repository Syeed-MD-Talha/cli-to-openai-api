import pytest

import gateway


@pytest.fixture(autouse=True)
def offline_model_list(monkeypatch):
    """Tests never ask the real CLI for its models; the ones about that clear `_catalog` themselves."""
    monkeypatch.setattr(gateway, "_catalog", (float("inf"), gateway.FALLBACK_CATALOG))
