"""The release date of a movie with no digital or physical date."""
from datetime import datetime, timedelta

from metadata.metadata import get_release_date


def _day(days_ago):
    return (datetime.now() - timedelta(days=days_ago)).strftime('%Y-%m-%d')


def _date(*releases):
    dates = {str(i): [{'date': _day(ago), 'type': kind}] for i, (ago, kind) in enumerate(releases)}
    return get_release_date({'title': 'Movie'}, 'tt1', release_dates=dates)


def test_one_early_screening_is_not_the_release():
    # Paper Tiger: France 200 days ago (Cannes), in cinemas nearly everywhere now
    assert _date((200, 'theatrical'), (10, 'theatrical'), (7, 'theatrical (limited)'), (-60, 'theatrical')) == 'Unknown'


def test_old_theatrical_run_still_counts():
    assert _date((400, 'theatrical'), (390, 'theatrical'), (300, 'theatrical')) == _day(300)
    # A late release somewhere doesn't hold back a movie that is out
    assert _date((400, 'theatrical'), (390, 'theatrical'), (20, 'theatrical')) == _day(390)


def test_digital_date_wins():
    assert _date((200, 'theatrical'), (10, 'theatrical'), (7, 'theatrical'), (-20, 'digital'), (-25, 'digital')) == _day(-20)


def test_a_few_countries_on_the_cinema_day_are_not_the_release():
    # Cliff Booth: in cinemas, Japan lists "digital" the same day, 28 countries
    # list Netflix four weeks later.
    dates = {'us': [{'date': _day(14), 'type': 'theatrical (limited)'}],
             'tw': [{'date': _day(14), 'type': 'theatrical (limited)'}],
             'gb': [{'date': _day(12), 'type': 'theatrical'}],
             'jp': [{'date': _day(14), 'type': 'digital'}]}
    for i in range(28):
        dates[f'c{i}'] = [{'date': _day(-14), 'type': 'digital'}]
    assert get_release_date({'title': 'Movie'}, 'tt1', release_dates=dates) == _day(-14)


def test_same_day_release_everywhere_still_counts():
    # Most countries stream it the day it opens in cinemas: that is the release.
    dates = {'us': [{'date': _day(5), 'type': 'theatrical'}]}
    for i in range(5):
        dates[f'd{i}'] = [{'date': _day(5), 'type': 'digital'}]
    dates['late'] = [{'date': _day(-30), 'type': 'digital'}]
    assert get_release_date({'title': 'Movie'}, 'tt1', release_dates=dates) == _day(5)


def test_lone_digital_on_cinema_day_is_still_ignored():
    assert _date((10, 'theatrical'), (10, 'digital')) == 'Unknown'
