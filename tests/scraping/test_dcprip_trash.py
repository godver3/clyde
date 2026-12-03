"""DCPRips are copies of the cinema file: trash like CAM and TS."""
import pytest

from scraper.functions.file_processing import parse_torrent_info
from scraper.functions.ptt_parser import parse_with_ptt


@pytest.mark.parametrize('name, trash', [
    ('PAPER TIGER (2026) 1080p HC DCPRip AAC5 1 [Ukr Dub]', True),
    ('Movie.2026.1080p.DCP-Rip.x264', True),
    ('Movie.2026.1080p.dcp.rip.x264', True),
    ('Movie.2026.1080p.CAM.x264', True),
    ('Movie.2026.1080p.HC.WEB-DL.x264', False),   # hardcoded subs alone are fine
    ('Movie.2026.1080p.BluRay.x264-DCP', False),
])
def test_trash(name, trash):
    assert bool(parse_with_ptt(name).get('trash')) is trash
    assert bool(parse_torrent_info(name).get('trash')) is trash
