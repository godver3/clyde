"""Restore to Debrid-Link with "Cached torrents only".

Debrid-Link has no cache check and starts downloading an uncached torrent on
add, so the restore must add synchronously, see the torrent isn't complete
and remove it again, instead of treating every torrent as cached.
"""
import json
from unittest import mock

import utilities.debrid_backup as db

CACHED, UNCACHED, PRESENT = 'a' * 40, 'b' * 40, 'c' * 40


class _Resp:
    def __init__(self, payload, status=200):
        self.status_code = status
        self.text = json.dumps(payload)

    def json(self):
        return json.loads(self.text)


def _run(tmp_path, cached_only, dry_run=False):
    (tmp_path / 'b.json').write_text(json.dumps(
        [{'hash': CACHED}, {'hash': UNCACHED}, {'hash': PRESENT}]))
    posts, deletes = [], []

    def post(url, json=None, headers=None, timeout=None):
        posts.append(json)
        h = json['url'].split('btih:')[1]
        pct = 100 if h == CACHED else 3
        return _Resp({'success': True, 'value': {'id': 'id-' + h[:1], 'downloadPercent': pct}})

    def delete(url, headers=None, timeout=None):
        deletes.append(url)
        return _Resp({'success': True})

    with mock.patch.object(db, 'get_backup_dir', return_value=str(tmp_path)), \
         mock.patch.object(db, 'fetch_dl_torrents', return_value=[{'hash': PRESENT}]), \
         mock.patch('requests.post', side_effect=post), \
         mock.patch('requests.delete', side_effect=delete), \
         mock.patch.object(db.time, 'sleep'):
        out = db.restore_from_file_to_provider('b.json', 'debridlink', 'key',
                                               dry_run=dry_run, cached_only=cached_only)
    return out, posts, deletes


def test_cached_only_removes_uncached(tmp_path):
    out, posts, deletes = _run(tmp_path, cached_only=True)
    assert (out['added'], out['not_cached'], out['skipped'], out['failed']) == (1, 1, 1, 0)
    assert all('async' not in p for p in posts)  # sync add: reply carries progress
    assert deletes == ['https://debrid-link.com/api/v2/seedbox/id-b/remove']


def test_without_cached_only_adds_everything(tmp_path):
    out, posts, deletes = _run(tmp_path, cached_only=False)
    assert (out['added'], out['not_cached'], out['skipped']) == (2, 0, 1)
    assert all(p.get('async') is True for p in posts)
    assert deletes == []


def test_dry_run_flags_unchecked_cache(tmp_path):
    out, posts, _ = _run(tmp_path, cached_only=True, dry_run=True)
    assert out['cache_unchecked'] is True and out['added'] == 2 and posts == []


def test_failed_removal_is_reported(tmp_path):
    with mock.patch.object(db, '_dl_remove', return_value=False):
        out, _, _ = _run(tmp_path, cached_only=True)
    assert out['failed'] == 1 and 'not cached' in out['failures'][0]['reason']


def test_dl_complete():
    assert db._dl_complete({'downloadPercent': 100})
    assert db._dl_complete({'downloaded': True, 'downloadPercent': 0})
    assert not db._dl_complete({'downloadPercent': 99.5})
    assert not db._dl_complete(None)
