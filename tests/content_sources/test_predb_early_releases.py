"""predb.net early releases: a scene release of a waiting item gets it scraped now.

Clayface (2026) had scene WEB releases on predb.net on 2026-12-05 while its
release date in Clyde was later; with this check on, the item is flagged
early_release and the Unreleased queue moves it to Wanted on its next run.
"""
from datetime import date, timedelta
from unittest import mock

import pytest

import database  # noqa: F401  (app import order)
from content_checkers import predb

NOW = 1796800000.0
TOMORROW = (date.today() + timedelta(days=30)).isoformat()
YESTERDAY = (date.today() - timedelta(days=1)).isoformat()


def rel(rid, name, section='X264-HD', status=0, pretime=NOW - 600):
    return {'id': rid, 'release': name, 'section': section, 'status': status, 'pretime': pretime}


class FakeResp:
    def __init__(self, status, payload=None):
        self.status_code, self._payload = status, payload

    def json(self):
        return self._payload


class FakeSession:
    """Serves pages of a newest-first feed, PAGE_LIMIT per page, and name searches."""

    def __init__(self, releases, status=200, fail_from_page=None, search=True, search_status=200, archive=()):
        self.releases = sorted(releases, key=lambda r: -r['id'])
        self.archive = list(archive)  # older releases: found by searching, not in the feed
        self.status, self.fail_from_page = status, fail_from_page
        self.search, self.search_status = search, search_status
        self.pages, self.queries = [], []

    def get(self, url, params=None, headers=None, timeout=None):
        if 'q' in params:
            self.queries.append(params['q'])
            if self.search_status != 200:
                return FakeResp(self.search_status)
            hits = [r for r in self.releases + self.archive
                    if self.search and r['release'].lower().startswith(params['q'].lower())]
            return FakeResp(200, {'status': 'success', 'data': hits[:params['limit']]})
        page, limit = params['page'], params['limit']
        self.pages.append(page)
        assert headers['User-Agent'] == 'Clyde'
        if self.fail_from_page and page >= self.fail_from_page:
            return FakeResp(429)
        chunk = self.releases[(page - 1) * limit:page * limit]
        return FakeResp(self.status, {'status': 'success', 'data': chunk})


# --- which releases count --------------------------------------------------------

@pytest.mark.parametrize('name,section', [
    ('Clayface.2026.1080P.WEB.H264-POKE', 'X264-HD'),
    ('Clayface.2026.HDR.2160P.WEB.H265-POKE', 'X265-HD'),
    ('Clayface.2026.German.DL.1080p.WEB.h264-WvF', 'X264-HD'),
    ('Insidious.Out.Of.The.Further.2026.MULTi.1080p.BluRay.x264-Ulysse', 'X264-HD'),
    ('Insidious.Out.of.The.Further.2026.German.DL.1080p.BluRay.AVC-TM', 'BLURAY-AVC'),
])
def test_proper_movie_releases_count(name, section):
    entry = predb.parse_release(rel(1, name, section))
    assert entry and entry['type'] == 'movie' and entry['year'] == 2026


@pytest.mark.parametrize('name,section', [
    ('Movie.Title.2026.HDTS.x264-GRP', 'X264'),
    ('Movie.Title.2026.TELESYNC.x264-GRP', 'X264'),
    ('Movie.Title.2026.1080p.HDCAM.x264-GRP', 'X264-HD'),
    ('Movie.Title.2026.CAM.x264-GRP', 'X264'),
    ('Movie.Title.2026.DVDSCR.x264-GRP', 'X264'),
    ('Movie.Title.2026.1080p.HD.Pre.x264-GRP', 'X264-HD'),
    ('Movie.Title.2026.HC.1080p.HDRip.x264-GRP', 'X264-HD'),
    ('Movie.Title.2026.1080p.DCPRip.x264-GRP', 'X264-HD'),
    ('Movie.Title.2026.TC.x264-GRP', 'X264'),
    ('Insidious.Out.Of.The.Further.2026.FRENCH.720p.BluRay.x264-Ulysse', 'X264-HD'),  # French only
    ('Insidious.Out.of.The.Further.NORDiC.SUBPACK.BluRay-REQ', 'BLURAY'),
    ('Movie.Title.2026.1080p.WEB.H264.SUBFIX-GRP', 'X264-HD'),
    ('Movie.Title.2026.1080p.WEB.H264-GRP', 'EBOOK'),                              # wrong section
    ('Show.Name.S01.1080p.WEB.H264-GRP', 'TV-WEB-HD-X264'),                         # season pack
    ('Movie.Title.1080p.WEB.H264-GRP', 'X264-HD'),                                  # no year
])
def test_other_releases_dont_count(name, section):
    assert predb.parse_release(rel(1, name, section)) is None


def test_nuked_release_doesnt_count():
    assert predb.parse_release(rel(1, 'Clayface.2026.1080P.WEB.H264-POKE', status=1)) is None


def test_show_names_that_look_like_tags_still_count():
    for name in ('Extras.S01E01.1080p.WEB.H264-GRP', 'Trailer.Park.Boys.S13E01.1080p.WEB.H264-GRP'):
        entry = predb.parse_release(rel(1, name, 'TV-WEB-HD-X264'))
        assert entry and entry['type'] == 'episode', name


def test_episode_release_parsed():
    entry = predb.parse_release(rel(1, 'The.Office.US.S02E03.1080p.WEB.h264-GRP', 'TV-WEB-HD-X264'))
    assert (entry['type'], entry['key'], entry['season'], entry['episode']) == ('episode', 'the office', 2, 3)


# --- reading the feed ------------------------------------------------------------

def _feed(n, start=1000):
    return [rel(start + i, f'Some.Book.{i}-GRP', 'EBOOK') for i in range(n)]


def test_reads_until_last_seen_id():
    session = FakeSession(_feed(250))
    new, highest = predb.fetch_new_releases(1100, session=session, sleep=lambda s: None)
    assert highest == 1249
    assert sorted(r['id'] for r in new) == list(range(1101, 1250))
    assert session.pages == [1, 2]


def test_first_run_starts_from_now():
    session = FakeSession(_feed(50))
    new, highest = predb.fetch_new_releases(0, session=session, sleep=lambda s: None)
    assert highest == 1049 and len(new) == 50


def test_rate_limit_keeps_last_id_when_gap_not_closed():
    session = FakeSession(_feed(300), fail_from_page=2)
    new, highest = predb.fetch_new_releases(1000, session=session, sleep=lambda s: None)
    assert len(new) == 100
    assert highest == 1000  # next run reads the rest


def test_more_than_max_pages_moves_on():
    session = FakeSession(_feed(predb.MAX_PAGES * predb.PAGE_LIMIT + 50))
    new, highest = predb.fetch_new_releases(999, session=session, sleep=lambda s: None)
    assert len(new) == predb.MAX_PAGES * predb.PAGE_LIMIT
    assert highest == 1000 + predb.MAX_PAGES * predb.PAGE_LIMIT + 49


# --- matching --------------------------------------------------------------------

def _movie(**kw):
    item = {'id': 1, 'type': 'movie', 'title': 'Clayface', 'year': 2026, 'state': 'Unreleased',
            'release_date': TOMORROW, 'early_release': False}
    item.update(kw)
    return item


def _episode(**kw):
    item = {'id': 2, 'type': 'episode', 'title': 'The Office', 'year': 2005, 'state': 'Unreleased',
            'season_number': 2, 'episode_number': 3, 'release_date': TOMORROW, 'early_release': False}
    item.update(kw)
    return item


CLAYFACE = predb.parse_release(rel(10, 'Clayface.2026.1080P.WEB.H264-POKE'))
OFFICE = predb.parse_release(rel(11, 'The.Office.US.S02E03.1080p.WEB.h264-GRP', 'TV-WEB-HD-X264'))


def test_waiting_movie_matches():
    assert [r['id'] for _, r in predb.match_releases([_movie()], [CLAYFACE])] == [10]
    assert predb.match_releases([_movie(year=2025)], [CLAYFACE])  # year off by one
    assert predb.match_releases([_movie(state='Wanted', release_date='Unknown')], [CLAYFACE])
    assert predb.match_releases([_movie(title='Something Else', alternate_title='Clayface')], [CLAYFACE])


def test_no_match():
    assert not predb.match_releases([_movie(year=2020)], [CLAYFACE])
    assert not predb.match_releases([_movie(title='Clayface Returns')], [CLAYFACE])
    assert not predb.match_releases([_movie(early_release=True)], [CLAYFACE])
    # already past its date: it's being scraped normally
    assert not predb.match_releases([_movie(state='Sleeping', release_date=YESTERDAY)], [CLAYFACE])
    assert not predb.match_releases([_episode()], [CLAYFACE])


def test_movie_without_a_year():
    """Batman: Knightfall - Part 2 was waiting with no year (16 of 31 waiting movies on live)."""
    part2 = predb.parse_release(rel(12, 'Batman.Knightfall.Part.2.Knightquest.2026.1080p.WEB.h264-GRACE'))
    item = _movie(title='Batman: Knightfall - Part 2: Knightquest', year=None, release_date=TOMORROW)
    assert predb.match_releases([item], [part2])
    # no year and no date: a new release still matches, an old one doesn't
    assert predb.match_releases([dict(item, release_date='Unknown')], [part2])
    old = predb.parse_release(rel(13, 'Batman.Knightfall.Part.2.Knightquest.1994.1080p.BluRay.x264-OLD'))
    assert not predb.match_releases([dict(item, release_date='Unknown')], [old])
    # the release date's year is used when the year is missing
    assert not predb.match_releases([dict(item, release_date='2030-05-01')], [part2])


def test_episode_of_an_older_show_with_the_same_name():
    """Line of Fire (2026) matched the 2004 show's Line.Of.Fire.S01E10 on a live search."""
    old = predb.parse_release(rel(20, 'Line.Of.Fire.S01E10.REAL.READNFO.WS.PDTV.XviD-VFUA', 'TV-XVID',
                                  pretime=1099526400))  # 2004-11-04
    item = _episode(id=5, title='Line of Fire', year=2026, season_number=1, episode_number=10)
    assert not predb.match_releases([item], [old])
    new = predb.parse_release(rel(21, 'Line.Of.Fire.2026.S01E10.1080p.WEB.h264-GRP', 'TV-WEB-HD-X264'))
    assert predb.match_releases([item], [new])
    wrong_year = predb.parse_release(rel(22, 'Line.Of.Fire.2003.S01E10.1080p.WEB.h264-GRP', 'TV-WEB-HD-X264'))
    assert not predb.match_releases([item], [wrong_year])


def test_waiting_episode_matches():
    assert predb.match_releases([_episode()], [OFFICE])
    assert not predb.match_releases([_episode(episode_number=4)], [OFFICE])
    assert not predb.match_releases([_episode(title='The Office Party')], [OFFICE])


# --- the task ----------------------------------------------------------------------

@pytest.fixture
def on(app_settings):
    app_settings['Scraping'] = {'predb_early_releases': True}
    return app_settings


def _run(tmp_path, session, items, now=NOW):
    with mock.patch('database.database_writing.update_media_item') as upd:
        predb.check_predb_early_releases(session=session, now=now, items=items,
                                         state_path=str(tmp_path / 'predb.json'), sleep=lambda s: None)
    return [c.args[0] for c in upd.call_args_list]


def test_off_by_default(app_settings, tmp_path):
    session = FakeSession([rel(10, 'Clayface.2026.1080P.WEB.H264-POKE')])
    assert _run(tmp_path, session, [_movie()]) == []
    assert session.pages == [] and session.queries == []


def test_flags_then_waits_before_flagging_again(on, tmp_path):
    feed = [rel(10, 'Clayface.2026.1080P.WEB.H264-POKE'), rel(11, 'Clayface.2026.720P.WEB.H264-POKE')]
    feed_only = dict(search=False)
    assert _run(tmp_path, FakeSession(feed, **feed_only), [_movie()]) == [1]
    # The scrape found nothing and the item went back to Unreleased; next run is too soon.
    assert _run(tmp_path, FakeSession(feed, **feed_only), [_movie()], now=NOW + 900) == []
    # Six hours later the release is still recent, so it's flagged again.
    assert _run(tmp_path, FakeSession(feed, **feed_only), [_movie()], now=NOW + predb.REFLAG_SECONDS + 1) == [1]
    # After two days the feed's copy no longer counts.
    assert _run(tmp_path, FakeSession(feed, **feed_only), [_movie()], now=NOW + predb.KEEP_SECONDS + 3600) == []


def test_cam_release_doesnt_flag(on, tmp_path):
    feed = [rel(10, 'Clayface.2026.1080p.HDCAM.x264-GRP', 'X264-HD')]
    assert _run(tmp_path, FakeSession(feed), [_movie()]) == []


def test_search_query():
    assert predb.search_query('Batman: Knightfall - Part 2: Knightquest') == 'Batman.Knightfall.Part.2.Knightquest'
    assert predb.search_query('Mike & Nick & Nick & Alice') == 'Mike.and.Nick.and.Nick.and.Alice'
    assert predb.search_query("Doctor Who (2023)") == 'Doctor.Who'
    assert predb.search_query("Ocean's Eleven") == 'Oceans.Eleven'


def test_search_finds_an_older_release(on, tmp_path):
    """A release from before the feed was read only turns up by searching."""
    old = rel(5, 'Batman.Knightfall.Part.2.Knightquest.2026.1080p.WEB.h264-GRACE', pretime=NOW - 30 * 86400)
    item = _movie(id=7, title='Batman: Knightfall - Part 2: Knightquest', year=None)
    session = FakeSession([], archive=[old])
    assert _run(tmp_path, session, [item]) == [7]
    assert session.queries == ['Batman.Knightfall.Part.2.Knightquest']


def test_each_title_searched_once_a_day(on, tmp_path):
    items = [_movie(id=1), _movie(id=2, version='2160p'), _episode(id=3), _episode(id=4, episode_number=4)]
    session = FakeSession([])
    _run(tmp_path, session, items)
    assert sorted(session.queries) == ['Clayface', 'The.Office']  # one search per title, not per item
    session = FakeSession([])
    _run(tmp_path, session, items, now=NOW + 900)
    assert session.queries == []
    session = FakeSession([])
    _run(tmp_path, session, items, now=NOW + predb.SEARCH_EVERY_SECONDS + 1)
    assert sorted(session.queries) == ['Clayface', 'The.Office']


def test_searches_spread_over_runs_new_titles_first(on, tmp_path):
    items = [_movie(id=i, title=f'Movie Number {i}') for i in range(25)]
    s1 = FakeSession([])
    _run(tmp_path, s1, items)
    assert len(s1.queries) == predb.MAX_SEARCHES_PER_RUN
    s2 = FakeSession([])
    _run(tmp_path, s2, items, now=NOW + 900)
    assert sorted(s2.queries) == sorted(set(f'Movie.Number.{i}' for i in range(25)) - set(s1.queries))
    # a newly added title goes ahead of ones due again
    items.append(_movie(id=99, title='Brand New'))
    s3 = FakeSession([])
    _run(tmp_path, s3, items, now=NOW + predb.SEARCH_EVERY_SECONDS + 1)
    assert s3.queries[0] == 'Brand.New'


def test_closer_release_dates_searched_first_and_more_often(on, tmp_path):
    soon = (date.today() + timedelta(days=3)).isoformat()
    month = (date.today() + timedelta(days=20)).isoformat()
    far = (date.today() + timedelta(days=200)).isoformat()
    items = [_movie(id=1, title='Far Away', release_date=far), _movie(id=2, title='No Date', release_date='Unknown'),
             _movie(id=3, title='This Month', release_date=month), _movie(id=4, title='Out Soon', release_date=soon)]
    s1 = FakeSession([])
    _run(tmp_path, s1, items)
    assert s1.queries == ['Out.Soon', 'This.Month', 'Far.Away', 'No.Date']
    s2 = FakeSession([])
    _run(tmp_path, s2, items, now=NOW + 2 * 3600 + 1)
    assert s2.queries == ['Out.Soon']
    s3 = FakeSession([])
    _run(tmp_path, s3, items, now=NOW + 6 * 3600 + 1)
    assert s3.queries == ['Out.Soon', 'This.Month']
    s4 = FakeSession([])
    _run(tmp_path, s4, items, now=NOW + 24 * 3600 + 1)
    assert s4.queries == ['Out.Soon', 'This.Month', 'Far.Away', 'No.Date']


def test_rate_limited_search_stops_and_retries_next_run(on, tmp_path):
    items = [_movie(id=1), _episode(id=3)]
    s1 = FakeSession([], search_status=429)
    _run(tmp_path, s1, items)
    assert len(s1.queries) == 1  # stopped at the first refusal
    s2 = FakeSession([])
    _run(tmp_path, s2, items, now=NOW + 900)
    assert sorted(s2.queries) == ['Clayface', 'The.Office']


def test_search_skips_released_and_flagged_items(on, tmp_path):
    items = [_movie(id=1, state='Sleeping', release_date=YESTERDAY), _movie(id=2, title='Other', early_release=True)]
    session = FakeSession([])
    _run(tmp_path, session, items)
    assert session.queries == []


def test_flagged_item_leaves_unreleased(on, app_db, tmp_path):
    """Whole path on a real database: predb flag, then the Unreleased queue moves it to Wanted."""
    conn = app_db()
    cur = conn.execute(
        "INSERT INTO media_items (imdb_id, tmdb_id, title, year, type, state, version, release_date) "
        "VALUES ('tt34890576', '1400940', 'Clayface', 2026, 'movie', 'Unreleased', '1080p', ?)", (TOMORROW,))
    conn.commit()
    item_id = cur.lastrowid

    from queues.unreleased_queue import UnreleasedQueue
    qm = mock.MagicMock()
    qm.generate_identifier.side_effect = lambda i: f"{i['title']}_{i['id']}"

    UnreleasedQueue().process(qm)
    assert not qm.move_to_wanted.called  # still waiting for its date

    predb.check_predb_early_releases(session=FakeSession([rel(10, 'Clayface.2026.1080P.WEB.H264-POKE')]),
                                     now=NOW, state_path=str(tmp_path / 'predb.json'), sleep=lambda s: None)
    row = conn.execute("SELECT early_release FROM media_items WHERE id = ?", (item_id,)).fetchone()
    assert row[0]

    UnreleasedQueue().process(qm)
    moved = [c.args[0]['id'] for c in qm.move_to_wanted.call_args_list]
    assert moved == [item_id]
