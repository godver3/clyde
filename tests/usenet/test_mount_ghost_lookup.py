"""Ghost checks ask the mount about the broken releases only, never page through it."""
import urllib.parse

import database  # noqa: F401  (app import order)
from usenet import debrid_repair_engine as dre
from usenet.climount_client import CliMountClient


def _client(answers, calls):
    c = CliMountClient.__new__(CliMountClient)

    def call(method, path, **kw):
        calls.append(path)
        return answers.get(urllib.parse.unquote(path.rsplit('/', 1)[1]), None), None
    c._call = call
    return c


def test_only_a_404_counts_as_missing():
    calls = []
    c = _client({'Here [1080p]': 200, 'Gone/x': 404, 'Error': 500}, calls)  # 'Down' gets no answer
    assert c.missing_mount_torrents({'Here [1080p]', 'Gone/x', 'Error', 'Down', ''}) == {'Gone/x'}
    assert len(calls) == 4


def test_ghost_names_checks_missing_link_entries_only():
    calls = []
    c = _client({'Gone': 404, 'Here': 200, 'Other': 404}, calls)
    entries = [{'entry_name': 'Gone.mkv', 'failure_reason': 'missing_provider_link'},
               {'entry_name': 'Here', 'failure_reason': 'missing_provider_link'},
               {'entry_name': 'Other', 'failure_reason': 'hoster_unavailable'}]
    assert dre._ghost_names(c, entries) == {'Gone.mkv'}
    assert len(calls) == 2


def test_ghost_cleanup_deletes_nothing_when_the_mount_stops_answering(monkeypatch):
    c = _client({}, [])
    c.list_repair_health = lambda timeout=60, status='': [
        {'protocol': 'torrent', 'status': 'broken', 'entry_name': 'A', 'failure_reason': 'missing_provider_link'}]
    deleted = []
    c.delete_repair_health = lambda n: deleted.append(n) or 200
    monkeypatch.setattr(dre, '_client', lambda: c)
    monkeypatch.setattr(dre, '_backend_enabled', lambda: True)
    assert dre.delete_ghost_health_records() == {'deleted': 0, 'skipped': 1, 'errors': 0}
    assert deleted == []
