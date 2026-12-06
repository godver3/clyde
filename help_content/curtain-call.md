# Curtain Call Help

Curtain Call retires movies and shows nobody is watching. Titles that match a rule go into a **Leaving Soon** collection first; if they still match after the grace period, Clyde deletes them everywhere and blacklists them so they aren't downloaded again.

!!! warning "Beta: it deletes for real"
    A delete removes the title from your media server, deletes its files and symlinks, and removes the torrent from debrid or the NZB from the mount. Back up Clyde (Maintenance), your media server and your debrid library (Repair Manager → Maintenance → Debrid Backup) first, and run **Preview**.

Works with Plex, Jellyfin, Emby and Silo, in Direct Mount and Symlinked/Local modes. Only titles Clyde added itself are ever touched.

---

## Settings (Leaving Soon tab)

| Setting | Default | What it does |
|---|---|---|
| **Curtain Call** | Off | Turns it on. Off removes the Leaving Soon collection and clears every flag |
| **Movies: watched long ago** | Off, 365 days | Last watched more than N days ago |
| **Movies: never watched** | Off, 180 days | In the library more than N days, nobody has played it |
| **Shows: watched long ago** | Off, 365 days | Last watched more than N days ago |
| **Shows: never watched** | Off, 180 days | In the library more than N days, nobody has played it |
| **Shows: fully watched** | Off, 0 days | Every episode watched and the last play more than N days ago (0 = no wait) |
| **Whose watching counts** | Everyone | **The account owner** (main account only), **Anyone** (most recent play by anyone) or **Everyone** (every known viewer must have watched it). For "never watched", Anyone and Everyone both mean nobody has played it |
| **Grace period** | 14 days | How long a title stays in Leaving Soon before it can be deleted |
| **Delete at most** | 25 per run | Titles due beyond this wait for the next run |

**Preview** shows what would be flagged or deleted and why, using the settings on screen (saved or not), even while Curtain Call is off. It changes nothing. **Run now** uses the saved settings. The task also runs daily (Automation → **Curtain Call (Leaving Soon cleanup)**).

---

## How it works

1. Titles that match an enabled rule and aren't excluded are flagged.
2. Flagged titles go into **Leaving Soon**: a Plex collection or a Jellyfin/Emby box set. Silo has no collections, so they're listed on the page.
3. A title flagged for the whole grace period that still matches is deleted.
4. A title that stops matching (watched again, excluded) leaves the list, and its timer starts over.

**Safety:** excluded titles are never touched; nothing is deleted when watch history hasn't synced for 2 days; at most 25 titles go per run; a "Leaving Soon" collection Clyde didn't make is never taken over or deleted.

**Old plays still count.** When Plex recreates a title (after a repair or re-add), its older plays are matched back to it by name (and year for movies).

---

## Deleted titles stay deleted

Each deleted title goes on the manual blacklist, tagged **Curtain Call** (every season for a show), so no watchlist, list or request adds it back.

- **Being on a content source doesn't protect a title.** Seerr keeps fulfilled requests "approved" forever. Exclude a title to keep it.
- **A new Seerr request** made after the deletion lifts the block on its own. **Allow again** on the **Deleted by Curtain Call** list lifts it by hand.

**Excluded titles:** use **Exclude** on any row, or add one by IMDb or TMDB id.

---

## Box Office tab

Watch statistics from the same history: headline numbers, **Most watched**, **Viewer activity**, **Never watched, oldest first** (with Exclude and Preview) and **Library usage**, for one viewer or everyone, over 30 days, 90 days, a year or all time. History covers the last 730 days; titles without a TMDB or IMDb id aren't counted.

---

## Troubleshooting

- **"Watch history last synced…"**: turn on **Viewer history for recommendations** in Automation (it needs a media server and a TMDB key). Curtain Call won't run on old history.
- **A title someone watches keeps getting flagged**: with **Everyone**, one viewer who hasn't watched it is enough. Switch to **Anyone** or exclude it.
- **A deleted title came back**: a newer Seerr request lifted the block on purpose; the Deleted list says "Allowed again".
- Logs: search for `[LibraryCleanup]`. State: `library_cleanup_state.json` in the config folder.
