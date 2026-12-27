import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    """Safety net: no test may ever reach the real ntfy.sh or Binance."""
    import requests

    def blocked(*a, **k):
        raise RuntimeError("Network access is disabled in tests")

    monkeypatch.setattr(requests.Session, "request", blocked)
    monkeypatch.setattr(requests, "post", blocked)
    monkeypatch.setattr(requests, "get", blocked)
