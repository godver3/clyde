"""SQL fragments for sending a media_items row back to Wanted. No imports, so
lightweight tools (utilities/junk_symlink_audit.py) can use them without the
database package.
"""

RESET_COLLECTION_STATE_SQL = "collected_at = NULL, original_collected_at = NULL"

# Everything that ties a row to the release it held. A row sent back to Wanted
# for a fresh scrape clears all of it: resets that cleared only filled_by_* left
# the old location, symlink path, debrid folder and NZB segment behind.
RELEASE_FIELDS = (
    'filled_by_file', 'filled_by_title', 'filled_by_magnet', 'filled_by_torrent_id',
    'location_on_disk', 'original_path_for_symlink', 'location_basename',
    'debrid_folder_name', 'nzb_segment_id', 'real_debrid_original_title', 'scrape_results',
)
CLEAR_RELEASE_SQL = ', '.join(f'{c} = NULL' for c in RELEASE_FIELDS) + ', ' + RESET_COLLECTION_STATE_SQL
