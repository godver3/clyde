"""The built-in versions block 3D releases with a pattern that leaves films with
"3D" in the title alone (the defaults used '3D' / '\\b3D\\b')."""
import re

import pytest

import database  # noqa: F401  (app import order)
from routes.settings_routes.default_versions import HARDCODED_DEFAULT_VERSIONS, OLD_THREE_D_FILTERS, THREE_D_FILTER
from scraper.functions.other_functions import smart_search

BLOCK = ['From.S03.1080p.3D.FULL-SBS.HEVC.ENG-HUN.iFA-AI3D', 'Movie.2020.1080p.3D.HSBS.BluRay.x264-GRP',
         'Avatar.2009.3D.1080p.BluRay.Half-OU.DTS-x264', 'Gravity 2013 3D BluRay 1080p Half-SBS',
         'Texas.Chainsaw.2013.BluRay.1080p.Half-SBS.DTSHD-MA.7.1-LEGi0N', 'Avatar.The.Way.of.Water.2022.3D.2160p.MVC',
         'The.Final.Destination.4.2009.3D.H-OU.H264.1080p.ENG.dts.GER.ac3.z-man.The3DTeam',
         'Movie.2020.1080p.BluRay.H-OU.x264-GRP', 'Movie (2020) [3D] [1080p]', 'Movie.2020.3D.GERMAN.DL.1080p.BluRay']
PASS = ['Texas.Chainsaw.3D.2013.1080p.BluRay.x264-GRP', 'Step.Up.3D.2010.1080p.BluRay', 'Final.Destination.3D.2009.720p',
        'Movie.2020.1080p.BluRay.DTS-HD.MA.5.1-3DMAGiC', 'The.3D.Printer.Story.2019.1080p.WEB',
        '[Erai-raws] Jujutsu Kaisen - 06 [1080p][Multiple Subtitle][1B6A7B3D].mkv']


@pytest.mark.parametrize('title', BLOCK)
def test_blocks_3d_releases(title):
    assert smart_search(THREE_D_FILTER, title)


@pytest.mark.parametrize('title', PASS)
def test_leaves_3d_titles_alone(title):
    assert not smart_search(THREE_D_FILTER, title)


def test_every_builtin_version_has_it():
    re.compile(THREE_D_FILTER)
    for name, v in HARDCODED_DEFAULT_VERSIONS['versions'].items():
        assert THREE_D_FILTER in v['filter_out'], name
        assert not any(re.search(r'(?<![A-Za-z])3D(?![A-Za-z])', p) for p in v['filter_out'] if p != THREE_D_FILTER), name


def test_saved_versions_get_the_current_pattern(monkeypatch):
    from routes.settings_routes import _common
    old = OLD_THREE_D_FILTERS[0]
    config = {'Scraping': {'versions': {
        'dict form': {'filter_out': ['CAM', {'pattern': old, 'source': 'nzb'}]},
        'plain form': {'filter_out': [old]},
        'edited': {'filter_out': [old + '|MYOWN', '3D']},
        'no filters': {},
    }}}
    saved = []
    monkeypatch.setattr(_common, 'load_config', lambda: config)
    monkeypatch.setattr(_common, 'save_config', saved.append)
    _common.migrate_three_d_filter()
    versions = config['Scraping']['versions']
    assert versions['dict form']['filter_out'] == ['CAM', {'pattern': THREE_D_FILTER, 'source': 'nzb'}]
    assert versions['plain form']['filter_out'] == [THREE_D_FILTER]
    assert versions['edited']['filter_out'] == [old + '|MYOWN', '3D']
    _common.migrate_three_d_filter()
    assert len(saved) == 1  # nothing left to change the second time
