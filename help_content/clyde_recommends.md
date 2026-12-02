# Clyde Recommends Help

Clyde Recommends gives each person you pick their own row of up to 20 titles already in your library that they haven't watched yet. Nothing is downloaded.

Find it under **Settings → Media Server → Clyde Recommends** (hidden on Silo).

| Media server | What each person gets |
|---|---|
| **Plex** | A collection on each library's **Recommended** tab, right below Recently Added, that only they can see |
| **Jellyfin / Emby** | A playlist called **Clyde Recommends** in their own account |
| **Silo** | Not supported |

---

## Settings

| Setting | Default | What it does |
|---|---|---|
| **Make Clyde Recommends rows for the people ticked below** | Off | Turns it on |
| **People** | None ticked | One checkbox per person. On Plex: everyone on your plex.tv account (friends and Home users). On Jellyfin/Emby: users appear after the watch history has synced. "(no history yet)" marks people who get popular titles instead |
| **Run Now** | | Refreshes every row. Save first if you changed who is ticked |

Rows refresh daily (Automation → **Clyde Recommends**, on only while this is switched on) and when you save. The status line shows the last run and how many titles each person got.

---

## How picks are made

- TMDB's recommendations for what the person has watched, kept only when the title is in your library and they haven't watched it.
- A show counts as watched at about 90% of its library episodes; partly watched shows can stay.
- If that doesn't fill 20, the rest is what's most popular on your server. People with no history get only that.
- Watched titles drop off at the next refresh. Unticking someone removes their row.

Watch history comes from **Viewer history for recommendations** (Automation, every 6 hours, needs a TMDB key).

---

## Privacy on Plex

Each row is a collection with its own label. Clyde hides it from everyone else by adding an exclude-label restriction to their Plex sharing settings, friends and Home users alike, and keeps any restrictions you set yourself. As the owner you see every row under Collections.

**If anyone can't be given that restriction, no Plex rows are made at all**, so nobody sees another person's row. That happens with a managed user on a kids' restriction preset, or restrictions that use OR. The status line says when this blocks the run.

Logs: search for `[ClydeRecommends]`.
