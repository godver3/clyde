# Plex Preset Collections Help

Ready-made Plex collections you switch on one by one: Christmas Movies, Box Office Blockbusters, Trending, decades, genres, Oscar and Emmy winners, studios (Pixar, A24…). Clyde builds them only from titles already in your Plex library; nothing is downloaded.

Find them under **Settings → Media Server → Plex Collections → Preset collections**. Plex only.

| Setting | Default | What it does |
|---|---|---|
| **Preset checkboxes** | All off | One per collection |
| **Minimum titles for a collection** | 3 | A preset becomes a collection only with at least this many matches; below it, the collection is removed |
| **Run Now** | | Syncs now; the status line shows the last run, collections managed, skipped presets and what's on Home |

They refresh daily (Automation → **Preset collections**), on save and on Run Now. TMDB presets need the TMDB API key.

**Your collections are safe:** switching a preset off deletes only the collection Clyde made. A collection that already existed with the same name is used add-only: Clyde adds titles but never removes any or deletes it.

---

## Home screen rotation

Shows a few of Clyde's preset collections on Plex Home and the Recommended tab, and swaps them on a schedule.

| Setting | Default | What it does |
|---|---|---|
| **Rotate preset collections on the Plex Home screen** | Off | Turns rotation on. Off puts back everything Clyde promoted |
| **Owner's Home / Shared users' Home / Library Recommended** | All ticked | Where rotated collections are shown |
| **Collections shown at a time** | 3 | Per library (1–6) |
| **Swap them every** | 7 days | 1, 2, 3, 7, 14 or 30 days |

- Seasonal presets go first while in season: Valentine's Day 1–14 Feb, Halloween all October, Thanksgiving 15–30 Nov, Christmas 1–26 Dec, New Year's Eve 27 Dec–2 Jan. The collections stay visible in the library all year.
- Only collections Clyde made are rotated. Your own collections, add-only ones and anything you promoted to Home yourself are never touched.

For a personal row per user, see Clyde Recommends (Settings → Media Server).
