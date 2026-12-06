"""_titled_special_words: a special named by its title alone, strictly."""
import database  # noqa: F401  (app import order)
from scraper.functions.filter_results import _titled_special_words as words


def test_whole_episode_title_after_the_show_name():
    assert words('sherlock the abominable bride', ['sherlock'], 'The Abominable Bride') == 'the abominable bride'


def test_episode_title_that_repeats_the_show_name():
    assert words('sherlock uncovered the return', ['sherlock'], 'Sherlock Uncovered: The Return') == 'uncovered the return'


def test_part_of_another_specials_title_is_not_enough():
    assert words('sherlock uncovered', ['sherlock'], 'Sherlock Uncovered: The Return') == ''
    assert words('sherlock the abominable', ['sherlock'], 'The Abominable Bride') == ''


def test_one_word_titles_and_missing_show_name_are_too_weak():
    assert words('show christmas', ['show'], 'Christmas') == ''
    assert words('the abominable bride', ['sherlock'], 'The Abominable Bride') == ''
