import importlib.util

import pytest

from tests.conftest import ROOT

_spec = importlib.util.spec_from_file_location(
    "register_site", ROOT / "scripts" / "register_site.py"
)
assert _spec is not None and _spec.loader is not None
register_site = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(register_site)


@pytest.mark.parametrize(
    ("api_url", "risky"),
    [
        ("http://frigate:5000", False),
        ("http://127.0.0.1:5000", False),
        ("http://192.168.1.20:5000", False),
        ("https://shop.example.com", False),
        ("http://shop.example.com:5000", True),
        # Python counts the documentation ranges (203.0.113.0/24) as private: a real address.
        ("http://8.8.8.8:5000", True),
        ("http://100.101.102.103:5000", False),
        ("http://shop.tail1234.ts.net:5000", False),
        ("http://frigate.local:5000", False),
    ],
)
def test_plain_http_to_another_network_is_flagged(api_url: str, risky: bool) -> None:
    assert register_site.cleartext_risk(api_url) is risky
