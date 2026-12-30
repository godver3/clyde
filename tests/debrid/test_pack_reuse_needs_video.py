"""A sibling pack is only reused for an episode it has a video file for."""
from unittest import mock

import pytest

TITLE = "How Are You - It's Alan Partridge"


def _reuse(e04_files):
    import database  # noqa: F401 - app import order
    from queues.torrent_processor import TorrentProcessor

    files = [{"path": f"/{TITLE} S01E0{e}.mp4", "bytes": 1} for e in (1, 2, 3, 5, 6)]
    files += [{"path": f"/{TITLE} {name}", "bytes": 1} for name in e04_files]
    provider = mock.Mock(PROVIDER_NAME="RD")
    provider.get_torrent_info.return_value = {"id": "PACK", "filename": TITLE, "files": files}
    base = {"type": "episode", "title": "How Are You? It's Alan (Partridge)", "imdb_id": "tt32410998",
            "season_number": 1, "version": "Other"}
    sibling = dict(base, id=5, episode_number=5, filled_by_torrent_id="PACK",
                   original_scraped_torrent_title=TITLE + " S01", filled_by_title=TITLE + " S01",
                   filled_by_magnet="magnet:?xt=urn:btih:pack")
    with mock.patch.object(TorrentProcessor, "_providers", new_callable=mock.PropertyMock, return_value=[provider]), \
         mock.patch("database.get_db_connection", side_effect=RuntimeError("no db in this test")):
        return TorrentProcessor(provider)._check_sibling_debrid_pack(
            dict(base, id=4, episode_number=4), adding_queue_items=[sibling])


@pytest.mark.parametrize("e04_files", [["S01E04", "S01E04.srt"], ["S01E04.srt"], []])
def test_pack_without_a_video_for_the_episode_is_not_reused(e04_files):
    assert _reuse(e04_files) is None


def test_pack_with_the_video_is_reused_even_when_the_subtitle_comes_first():
    reused = _reuse(["S01E04.srt", "S01E04.mp4"])
    assert reused and reused[0]["id"] == "PACK"
