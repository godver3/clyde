"""The Mounted Files check must not list a whole (possibly huge) library."""
import os
from unittest import mock

import database  # noqa: F401 - app import order
from routes import connections_routes as cr


def test_check_does_not_list_the_whole_folder(tmp_path):
    (tmp_path / "a").mkdir()
    with mock.patch.object(os, "listdir", side_effect=AssertionError("full listing")):
        result = cr._check_path_with_timeout(str(tmp_path))
    assert result == {"exists": True, "accessible": True, "error": None, "listed": True}


def test_empty_folder_still_counts_as_connected(tmp_path):
    assert cr._check_path_with_timeout(str(tmp_path))["listed"]


def test_missing_folder_and_read_error_are_reported(tmp_path):
    assert not cr._check_path_with_timeout(str(tmp_path / "gone"))["listed"]
    with mock.patch.object(os, "scandir", side_effect=OSError(107, "Transport endpoint is not connected")):
        result = cr._check_path_with_timeout(str(tmp_path))
    assert "Transport endpoint" in result["error"] and not result["listed"]
