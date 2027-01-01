"""The indexer's own words reach the log and the Queue page, without keys or markup."""
import pytest

from usenet.nzb_fetch_cooldown import refusal_message


@pytest.mark.parametrize('body, expected', [
    ('', ''),
    ('<error code="429" description="Slow down &amp; wait"/>', 'Slow down & wait'),
    ('{"message": "Grab limit reached"}', 'Grab limit reached'),
    ('{"message": 5}', ''),
    ('{broken', ''),
    ('error code: 1015', 'error code: 1015'),
    ('<!DOCTYPE html><html><head><title>Too Many\n Requests</title></head><body>x</body></html>', 'Too Many Requests'),
    ('Try https://x.example/getnzb?id=1&r=abc later', 'Try ... later'),
    ('bad apikey=secret123 or 0123456789abcdef0123456789abcdef', 'bad ... or ...'),
])
def test_message(body, expected):
    assert refusal_message(body) == expected


def test_message_is_short():
    assert len(refusal_message('wait ' * 200)) <= 120
