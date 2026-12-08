"""One Plex report followed through every step, as Jayshai's Pizza Movie went.

The movie plays a broken playWEB release that cli_mount holds as a job. A report
comes in; the next search finds that release from four indexers plus a different
one (HHWEB); the add step still sees the old playWEB job in cli_mount; the new
release lands; the report is checked. Each step runs the real code on a real
database - only Plex, the indexers and cli_mount are faked.

Two bugs hid in the middle steps: the search only skipped one indexer's link to
the reported release (#652), and the add step reused the old job by its name
prefix, recording the new release's name, so Checking waited forever (#653).
"""
import json
import sys
import types
from unittest import mock

import database  # noqa: F401  (app import order)
from queues.scraping_queue import _is_excluded_release
from queues.torrent_processor import TorrentProcessor
from routes.scraper_routes import _build_nzb_title

SERVER = '1326c35fea09ea0a4f5ff561c25bf023157b5ee9'
IMDB, TMDB = 'tt37209937', '1493859'
PLAYWEB = 'Pizza.Movies.2026.1080p.AMZN.WEB-DL.DD+5.1.H.264-playWEB'
HHWEB = 'Pizza.Movie.2026.1080p.DSNP.WEB-DL.DDP5.1.H.264-HHWEB'
OLD_JOB = 'Pizza Movie (2026) - {imdb-tt37209937} - 1080p - (1080p.AMZN.WEB-DL.DD+5.1.H.264-playWEB)'
PLEX_FILE = f'/movies-debrid/movies/{OLD_JOB}/{PLAYWEB}.mkv'
HH_URL = 'https://api.nzbgeek.info/api?t=get&id=hh'
NZB_XML = '<?xml version="1.0"?><nzb xmlns="http://www.newzbin.com/DTD/2003/nzb"></nzb>'


class _Resp:
    def __init__(self, status, text=''):
        self.status_code, self.text = status, text


def _naming(section, key, default=None):
    return {'enable_nzb_naming': True, 'include_version_in_nzb_naming': True,
            'url': 'http://climount:8282', 'api_token': ''}.get(key, default)


def test_report_replaces_the_release_end_to_end(app_db, monkeypatch):
    conn = app_db()
    item_id = conn.execute(
        """INSERT INTO media_items (imdb_id, tmdb_id, title, year, type, state, version,
               filled_by_torrent_id, filled_by_file, filled_by_title, original_scraped_torrent_title,
               filled_by_magnet, location_on_disk)
           VALUES (?, ?, 'Pizza Movie', 2026, 'movie', 'Collected', '1080p*', 'nzb:oldjob', ?, ?, ?, ?, ?)""",
        (IMDB, TMDB, PLAYWEB + '.mkv', OLD_JOB, OLD_JOB, 'https://ix0.example/getnzb/181f330e.nzb', PLEX_FILE)).lastrowid
    conn.commit()

    def row():
        return dict(conn.execute("SELECT * FROM media_items WHERE id = ?", (item_id,)).fetchone())

    # --- Plex: the report, the reported item, replies ------------------------
    import utilities.plex_reported_issues as pri
    inbox, replies, notes = [], [], []

    def graphql(token, query, variables):
        if 'createReportComment' in query:
            replies.append(variables['input']['message'])
            return {'createReportComment': {'id': 'c'}}
        return {'reports': {'nodes': list(inbox), 'pageInfo': {'hasNextPage': False, 'endCursor': None}}}

    metadata = {'type': 'movie', 'title': 'Pizza Movie', 'year': 2026,
                'Guid': [{'id': f'imdb://{IMDB}'}, {'id': f'tmdb://{TMDB}'}],
                'Media': [{'Part': [{'file': PLEX_FILE}]}]}
    monkeypatch.setattr(pri, '_plex_credentials', lambda: ('http://plex:32400', 'TOKEN'))
    monkeypatch.setattr(pri, '_graphql', graphql)
    monkeypatch.setattr(pri, '_server_machine_id', lambda u, t: SERVER)
    monkeypatch.setattr(pri, '_plex_metadata', lambda u, t, key: metadata if key == '149678' else None)
    monkeypatch.setattr(pri, '_notify_owner', notes.append)
    monkeypatch.setitem(sys.modules, 'routes.database_routes',
                        types.SimpleNamespace(sync_queues_after_rescrape=lambda ids: None))

    pri.process_reported_issues()  # first run: records the (empty) inbox
    inbox.append({'id': 'r1', 'message': 'not playing', 'date': '2026-12-08T18:09:00Z',
                  'url': f'server://{SERVER}/com.plexapp.plugins.library/library/metadata/149678',
                  'user': {'id': 'u', 'username': 'Jayshai', 'displayName': 'Jayshai'}, 'commentCount': 0})

    # 1. The report sends the item back to Wanted, remembering the release by name.
    assert pri.process_reported_issues() == {'replacing': 1}
    item = row()
    assert item['state'] == 'Wanted'
    assert json.loads(item['replaced_files'])[0]['filled_by_torrent_id'] == 'nzb:oldjob'

    # 2. The search: the reported release from four indexers, and a different one.
    results = [{'original_title': PLAYWEB, 'title': PLAYWEB, 'nzb_url': f'https://ix{i}.example/getnzb/{i}.nzb'}
               for i in range(1, 5)]
    results.append({'original_title': HHWEB, 'title': HHWEB, 'nzb_url': HH_URL, 'parsed_info': {}})
    kept = [r for r in results if not _is_excluded_release(item, r)]
    assert [r['title'] for r in kept] == [HHWEB], 'another indexer\'s copy of the reported release got through'

    # 3. The add step, with the old playWEB job still in cli_mount.
    client = mock.Mock()
    client.is_enabled.return_value = True
    client.last_missing_segments = False
    client.add_nzb.return_value = None
    client.add_nzb_content.return_value = 'newjob'
    client.get_job_status.return_value = {'state': 'downloading'}
    client.iter_queue_jobs = lambda **kw: iter([{'name': OLD_JOB, 'info_hash': 'oldjob', 'status': 'completed'}])
    api = mock.Mock()
    api.get.side_effect = lambda url, **kw: _Resp(200, NZB_XML) if url == HH_URL else _Resp(404)
    with mock.patch('utilities.settings.get_setting', _naming), \
            mock.patch('usenet.get_usenet_client', return_value=client), \
            mock.patch('usenet.reset_usenet_client'), \
            mock.patch('usenet.is_nzb_job_alive', return_value=True), \
            mock.patch('queues.torrent_processor.time.sleep'), \
            mock.patch('database.not_wanted_magnets.is_nzb_guid_not_wanted', return_value=False), \
            mock.patch('database.not_wanted_magnets.is_nzb_segment_not_wanted', return_value=False), \
            mock.patch('database.not_wanted_magnets.is_magnet_not_wanted', return_value=False), \
            mock.patch('routes.api_tracker.api', api):
        new_job_name = _build_nzb_title('Pizza Movie', '2026', IMDB, '1080p', HHWEB, media_type='movie')
        out = TorrentProcessor.__new__(TorrentProcessor)._process_nzb_result(dict(kept[0]), item)
    assert out, 'nothing was submitted'
    assert out[0]['id'] == 'newjob', f"reused job {out[0]['id']!r} instead of submitting the new release"
    assert out[0]['filename'] == new_job_name
    client.add_nzb_content.assert_called_once()

    # 4. The new release lands: Checking finds the new job's folder and collects it.
    conn.execute("""UPDATE media_items SET state = 'Collected', filled_by_torrent_id = 'nzb:newjob',
                        filled_by_title = ?, filled_by_file = ?, original_scraped_torrent_title = ?,
                        replaced_files = NULL WHERE id = ?""",
                 (out[0]['filename'], HHWEB + '.mkv', HHWEB, item_id))
    conn.commit()

    # 5. The report is checked: a different release, so it's replaced.
    pri.process_reported_issues()
    status = conn.execute("SELECT status FROM plex_reported_issues WHERE report_id = 'r1'").fetchone()[0]
    assert status == 'replaced'
    assert any('has been replaced' in r for r in replies)
    conn.close()


def test_report_is_not_called_replaced_when_the_old_release_comes_back(app_db, monkeypatch):
    """The safety net: whatever brings the reported release back, the report says so."""
    conn = app_db()
    item_id = conn.execute(
        """INSERT INTO media_items (imdb_id, tmdb_id, title, year, type, state, version,
               filled_by_torrent_id, filled_by_file, filled_by_title, location_on_disk)
           VALUES (?, ?, 'Pizza Movie', 2026, 'movie', 'Collected', '1080p', 'nzb:oldjob', ?, ?, ?)""",
        (IMDB, TMDB, PLAYWEB + '.mkv', OLD_JOB, PLEX_FILE)).lastrowid
    conn.commit()
    import utilities.plex_reported_issues as pri
    inbox, notes = [], []
    monkeypatch.setattr(pri, '_plex_credentials', lambda: ('http://plex:32400', 'TOKEN'))
    monkeypatch.setattr(pri, '_graphql', lambda t, q, v: {'createReportComment': {'id': 'c'}} if 'createReportComment' in q
                        else {'reports': {'nodes': list(inbox), 'pageInfo': {'hasNextPage': False, 'endCursor': None}}})
    monkeypatch.setattr(pri, '_server_machine_id', lambda u, t: SERVER)
    monkeypatch.setattr(pri, '_plex_metadata', lambda u, t, key: {
        'type': 'movie', 'title': 'Pizza Movie', 'year': 2026, 'Guid': [{'id': f'imdb://{IMDB}'}],
        'Media': [{'Part': [{'file': PLEX_FILE}]}]})
    monkeypatch.setattr(pri, '_notify_owner', notes.append)
    monkeypatch.setitem(sys.modules, 'routes.database_routes',
                        types.SimpleNamespace(sync_queues_after_rescrape=lambda ids: None))
    pri.process_reported_issues()
    inbox.append({'id': 'r2', 'message': '', 'date': '2026-12-08T13:32:00Z',
                  'url': f'server://{SERVER}/com.plexapp.plugins.library/library/metadata/1',
                  'user': {'id': 'u', 'username': 'Jayshai', 'displayName': 'Jayshai'}, 'commentCount': 0})
    pri.process_reported_issues()
    # Back on the old release (the first report's outcome on 1.0.8).
    conn.execute("UPDATE media_items SET state = 'Collected', filled_by_torrent_id = 'nzb:oldjob', "
                 "filled_by_file = ?, filled_by_title = ?, replaced_files = NULL WHERE id = ?",
                 (PLAYWEB + '.mkv', OLD_JOB, item_id))
    conn.commit()
    pri.process_reported_issues()
    status = conn.execute("SELECT status FROM plex_reported_issues WHERE report_id = 'r2'").fetchone()[0]
    assert status == 'needs_review'
    assert any('same release' in n for n in notes)
    conn.close()
