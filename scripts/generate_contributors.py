#!/usr/bin/env python3
"""Generate static/data/contributors.json from git history.

Usage:
    python scripts/generate_contributors.py --ref origin/dev
    python scripts/generate_contributors.py --ref origin/dev --out static/data/contributors.json

The released app has no .git directory, so the result is committed and shipped
as a snapshot. Re-run this before a release to refresh it. The output is
deterministic for a given ref (sorted, indent=2).

To tweak who is credited, edit the constants below: IDENTITIES merges several
git authors into one person, BOT_PATTERNS drops automation, ERAS defines the
timeline sections.
"""
import argparse
import collections
import fnmatch
import json
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUT = REPO_ROOT / "static" / "data" / "contributors.json"

# --- Identity map -----------------------------------------------------------
# One entry per credited person. A commit belongs to the first entry that
# matches its author name or email (case-insensitive). Anyone not listed here
# is credited under their git author name, merged by email.
IDENTITIES = [
    {
        "name": "godver3",
        "github": "godver3",
        "names": ["godver3", "Liam Hughes"],
        "emails": [
            "liam.d.hughes@gmail.com",
            "liamhughes@Liams-Mac-mini.local",
            "33110414+godver3@users.noreply.github.com",
            "godver3@users.noreply.github.com",
        ],
    },
    {
        "name": "zab1996",
        "github": "zab1996",
        "names": ["Ryan", "zab1996"],
        "emails": ["zab1996@users.noreply.github.com"],
    },
    {
        "name": "mash2k3",
        "github": "mash2k3",
        "names": ["mash2k3"],
        "emails": ["mash2k3@yahoo.com"],
    },
    {
        "name": "AI Knight",
        "github": "aiknight-labs",
        "names": ["AI Knight", "aiknight-labs"],
        "emails": [
            "aiknight-labs@users.noreply.github.com",
            "43812305+aiknight-labs@users.noreply.github.com",
        ],
    },
]

# GitHub logins for contributors whose noreply email does not reveal one.
# Keyed by lower-cased display name. Unknown -> null in the JSON.
KNOWN_GITHUB = {
    "chefboyrdave21": "chefboyrdave21",
    "bivem": "BIVEM",
    "wiz1991": "Wiz1991",
    "wesley": "wesley-pattison",  # PR author login for the same person
    "jauntiness": "Jauntiness",
    "caleb brown": None,
    "yaknar": "Yaknar",
}

# --- Bots (dropped entirely) ------------------------------------------------
# fnmatch patterns, matched case-insensitively against author name and email.
BOT_PATTERNS = [
    "GitHub Action",
    "github-actions*",
    "*[[]bot[]]*",
    "dependabot*",
    "action@github.com",
]

# --- Eras (by commit date, inclusive) ---------------------------------------
ERAS = [
    {
        "id": "godver3",
        "title": "cli_debrid",
        "maintainer": "godver3",
        "maintainer_github": "godver3",
        "start": "2024-07-19",
        "end": "2025-11-30",
        "blurb": "Where it all began: a terminal program that grew a web UI within a week",
    },
    {
        "id": "mash2k3",
        "title": "cli_debrid, maintained",
        "maintainer": "mash2k3",
        "maintainer_github": "mash2k3",
        "start": "2025-12-01",
        "end": "2026-08-12",
        "blurb": "Keeping the lights on",
    },
    {
        "id": "zab1996",
        "title": "Clyde",
        "maintainer": "zab1996",
        "maintainer_github": "zab1996",
        "start": "2026-08-13",
        "end": None,
        "blurb": "Becoming Clyde",
    },
]

# --- AI assistance ----------------------------------------------------------
# A commit is "AI-assisted" only when a Co-authored-by trailer records it.
# Untagged AI help is not (and cannot be) counted.
AI_TRAILER_RE = re.compile(r"claude|anthropic|cursor|copilot|codex|gpt|gemini|openai", re.I)
_COAUTHOR_RE = re.compile(r"^[ \t]*co-authored-by:[ \t]*(.+?)[ \t]*$", re.I | re.M)

# --- Line-count noise -------------------------------------------------------
# Paths whose changes are not counted in lines_added / lines_removed:
# committed logs, databases, pickles, data dumps, minified bundles, lockfiles.
# NOISE_BASENAME_PATTERNS are fnmatch patterns on the file name,
# NOISE_DIRS are directory names anywhere in the path, and
# NOISE_ROOT_PATTERNS only apply to files at the repository root.
# Binary files ("-" in numstat) are skipped as well.
NOISE_DIRS = ["logs"]
NOISE_BASENAME_PATTERNS = [
    "*.log", "*.log.[0-9]*", "nohup.out", "*.db", "*.pkl",
    "*.min.js", "*.min.css",
    "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "poetry.lock", "Pipfile.lock", "*.lock",
]
NOISE_ROOT_PATTERNS = ["*.json"]  # wanted_items_*.json and other data dumps

# --- Milestones -------------------------------------------------------------
MILESTONES = [
    {"date": "2024-07-19", "era": "godver3", "title": "A terminal program",
     "detail": 'cli_debrid starts as a Python CLI: arrow-key menus and prompts like input("Enter IMDb ID: ").',
     # Main menu from the first commit's main.py (questionary select), shown as a terminal.
     "terminal": {"command": "python main.py", "prompt": "Select an action:",
                  "choices": ["Run Program", "Edit Settings", "Manual Scrape", "Debug Commands", "Exit"]},
     # The original user group, named by godver3.
     "people_label": "The original user group",
     "people": [{"name": "mash2k3", "github": "mash2k3"}, {"name": "gear", "github": None},
                {"name": "3barsilent", "github": None}]},
    {"date": "2024-07-26", "era": "godver3", "title": "A web UI",
     "detail": "Flask web server and the first web viewer (Jul 26-27).",
     "image": "images/credits/web-viewer-2024-07.jpg",
     "caption": "The first web viewer, booted from the Jul 27, 2024 commit"},
    {"date": "2024-07-27", "era": "godver3", "title": "Docker", "detail": "First Dockerfile."},
    {"date": "2024-09-02", "era": "godver3", "title": "Onboarding", "detail": "Guided first-run setup."},
    {"date": "2024-09-24", "era": "godver3", "title": "cli_battery",
     "detail": "Metadata battery folded into the main app, switch to SQL."},
    {"date": "2024-10-04", "era": "godver3", "title": "Windows", "detail": "First Windows build."},
    {"date": "2025-01-16", "era": "godver3", "title": "The dashboard",
     "detail": "A full web dashboard, queues, a scraper tester and a discover page.",
     "image": "images/credits/dashboard-2025-01.jpg",
     "caption": "The cli_debrid dashboard, from the README in January 2025"},
    {"date": "2026-05-15", "era": "mash2k3", "title": "Usenet", "detail": "Usenet support lands."},
    {"date": "2026-11-16", "era": "zab1996", "title": "Built-in mount engine", "detail": "No external mount needed."},
    {"date": "2026-11-20", "era": "zab1996", "title": "AI Assistant (MCP)", "detail": "Read-only MCP endpoint."},
    {"date": "2026-11-24", "era": "zab1996", "title": "Clyde", "detail": "cli_debrid is renamed Clyde."},
]

_NOREPLY_RE = re.compile(r"^(?:\d+\+)?([^@]+)@users\.noreply\.github\.com$", re.I)
_SEP = "\x1f"


def is_bot(name, email):
    for value in (name, email):
        v = value.lower()
        for pat in BOT_PATTERNS:
            if fnmatch.fnmatchcase(v, pat.lower()):
                return True
    return False


def resolve(name, email):
    """Return (key, display name, github login or None) for a git author."""
    n, e = name.strip().lower(), email.strip().lower()
    for ident in IDENTITIES:
        if n in (x.lower() for x in ident["names"]) or e in (x.lower() for x in ident["emails"]):
            return ident["name"].lower(), ident["name"], ident["github"]
    m = _NOREPLY_RE.match(email.strip())
    github = m.group(1) if m else KNOWN_GITHUB.get(n)
    # Merge the same person across spellings by email, falling back to name.
    key = e if e else n
    return key, name.strip(), github


def is_noise(path):
    """True for files whose lines should not count (see the NOISE_* constants)."""
    parts = path.split("/")
    base = parts[-1]
    if any(d in NOISE_DIRS for d in parts[:-1]):
        return True
    if any(fnmatch.fnmatchcase(base, pat) for pat in NOISE_BASENAME_PATTERNS):
        return True
    return len(parts) == 1 and any(fnmatch.fnmatchcase(base, pat) for pat in NOISE_ROOT_PATTERNS)


_MODEL_CONTEXT_RE = re.compile(r"\s*\([^)]*context[^)]*\)", re.I)


def normalize_model(trailer):
    """'Claude Opus 5 (1M context) <noreply@anthropic.com>' -> 'Claude Opus 5'."""
    name = re.sub(r"<[^>]*>", "", trailer)
    name = _MODEL_CONTEXT_RE.sub("", name)
    return " ".join(name.replace('"', "").replace("'", "").split())


def ai_models_in(message):
    """Normalized names of AI co-authors recorded in a commit message (deduplicated)."""
    found = []
    for value in _COAUTHOR_RE.findall(message):
        if AI_TRAILER_RE.search(value):
            name = normalize_model(value)
            if name and name not in found:
                found.append(name)
    return found


_RS, _GS = "\x1e", "\x1d"


def read_log(ref):
    """Yield dicts for every commit (merges included) with numstat for non-merges."""
    fmt = _RS + _SEP.join(["%an", "%ae", "%ad", "%P", "%s"]) + _GS + "%B" + _GS
    out = subprocess.run(
        ["git", "-c", "core.quotepath=off", "log", "--numstat", "--no-renames", "--date=short", "--format=" + fmt, ref],
        cwd=REPO_ROOT, check=True, capture_output=True, text=True, encoding="utf-8", errors="replace",
    ).stdout
    for rec in out.split(_RS):
        if not rec.strip():
            continue
        head, body, stat = rec.split(_GS, 2)
        name, email, date, parents, subject = head.split(_SEP)
        added = removed = 0
        for line in stat.splitlines():
            parts = line.split("\t", 2)
            if len(parts) != 3 or parts[0] == "-" or parts[1] == "-" or is_noise(parts[2]):
                continue
            added += int(parts[0])
            removed += int(parts[1])
        yield {
            "name": name, "email": email, "date": date, "merge": len(parents.split()) > 1,
            "subject": subject, "message": body, "added": added, "removed": removed,
        }


def read_log_total_noise(ref):
    """Total lines (added + removed) that the noise filter excludes, for reporting."""
    out = subprocess.run(
        ["git", "-c", "core.quotepath=off", "log", "--no-merges", "--numstat", "--no-renames", "--format=", ref],
        cwd=REPO_ROOT, check=True, capture_output=True, text=True, encoding="utf-8", errors="replace",
    ).stdout
    total = 0
    for line in out.splitlines():
        parts = line.split("\t", 2)
        if len(parts) == 3 and parts[0] != "-" and parts[1] != "-" and is_noise(parts[2]):
            total += int(parts[0]) + int(parts[1])
    return total


def ref_date(ref):
    """Committer date of the ref's tip, so the same ref always gives the same file."""
    out = subprocess.run(
        ["git", "show", "-s", "--format=%cI", ref], cwd=REPO_ROOT, check=True, capture_output=True, text=True,
    ).stdout.strip()
    return datetime.fromisoformat(out).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def rev_sha(ref):
    return subprocess.run(
        ["git", "rev-parse", "--short=8", ref], cwd=REPO_ROOT, check=True, capture_output=True, text=True,
    ).stdout.strip()


def _bucket(people, key, name, github, date):
    p = people.get(key)
    if p is None:
        p = people[key] = {
            "name": name, "github": github, "commits": 0, "first": date, "last": date,
            "ai_assisted": 0, "lines_added": 0, "lines_removed": 0, "prs_merged": 0, "prs_opened": 0,
        }
    if date < p["first"]:
        p["first"] = date
    if date > p["last"]:
        p["last"] = date
    if p["github"] is None and github:
        p["github"] = github
    return p


def _sorted(people):
    # Contributors with no commits (only merged PRs) are not listed.
    # Most commits first; ties broken by earliest first commit, then name.
    listed = [p for p in people.values() if p["commits"] > 0]
    return sorted(listed, key=lambda p: (-p["commits"], p["first"], p["name"].lower()))


def era_for(date):
    for era in ERAS:
        if date >= era["start"] and (era["end"] is None or date <= era["end"]):
            return era["id"]
    return None


def _month_range(first, last):
    y, m = int(first[:4]), int(first[5:7])
    ly, lm = int(last[:4]), int(last[5:7])
    while (y, m) <= (ly, lm):
        yield "%04d-%02d" % (y, m)
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)


def build_timeline(monthly, first, last):
    """One entry per month from first to last, zero-filled."""
    if not first or not last:
        return []
    return [
        {
            "month": month,
            "total": monthly.get(month, {}).get("total", 0),
            "ai_assisted": monthly.get(month, {}).get("ai_assisted", 0),
            "by": dict(sorted(monthly.get(month, {}).get("by", {}).items())),
        }
        for month in _month_range(first, last)
    ]


def _login_index(people):
    return {p["github"].lower(): p for p in people.values() if p.get("github")}


def apply_github_prs(prs, all_people, era_people, era_totals, totals):
    """Count merged PRs per person from GitHub data: merged_by -> prs_merged, author -> prs_opened.

    Logins that match nobody with commits still count toward the totals.
    """
    all_ix = _login_index(all_people)
    era_ix = {k: _login_index(v) for k, v in era_people.items()}
    for pr in prs:
        date = (pr.get("merged_at") or "")[:10]
        era_id = era_for(date) if date else None
        for field, login in (("prs_merged", pr.get("merged_by")), ("prs_opened", pr.get("author"))):
            totals[field] += 1
            if era_id:
                era_totals[era_id][field] += 1
            if not login:
                continue
            person = all_ix.get(login.lower())
            if person:
                person[field] += 1
            if era_id:
                ep = era_ix[era_id].get(login.lower())
                if ep is None and person is not None:
                    # Merged/opened a PR in an era where they made no commits: list them there too.
                    key = next(k for k, v in all_people.items() if v is person)
                    ep = _bucket(era_people[era_id], key, person["name"], person["github"], date)
                    era_ix[era_id][login.lower()] = ep
                if ep is not None:
                    ep[field] += 1


def fetch_github_prs(repo):
    """All merged PRs of owner/name via the gh CLI (needs `gh auth login`)."""
    owner, name = repo.split("/", 1)
    q = ("query($endCursor:String){repository(owner:\"%s\",name:\"%s\"){pullRequests(states:MERGED,first:100,"
         "after:$endCursor){pageInfo{hasNextPage endCursor} nodes{mergedAt author{login} mergedBy{login}}}}}") % (owner, name)
    out = subprocess.run(
        ["gh", "api", "graphql", "--paginate", "-f", "query=" + q,
         "--jq", ".data.repository.pullRequests.nodes[]|[.mergedAt,(.author.login//\"\"),(.mergedBy.login//\"\")]|@tsv"],
        check=True, capture_output=True, text=True,
    ).stdout
    prs = []
    for line in out.splitlines():
        merged_at, author, merged_by = (line.split("\t") + ["", "", ""])[:3]
        prs.append({"merged_at": merged_at, "author": author or None, "merged_by": merged_by or None})
    return prs


def build(ref, commits=None, prs=None):
    """Build the full document. `commits` (iterable of read_log dicts) is injectable for tests.

    `prs`: optional list of merged GitHub PRs ({"merged_at", "author", "merged_by"} logins). When given,
    PR counts come from GitHub (exact: includes squash/rebase merges, which leave no merge commit);
    otherwise they fall back to counting local "Merge pull request" commits.
    """
    if commits is None:
        commits = read_log(ref)
    all_people = {}
    era_people = {e["id"]: {} for e in ERAS}
    era_totals = {e["id"]: collections.Counter() for e in ERAS}
    totals = collections.Counter()
    monthly = {}
    models = collections.Counter()
    dates = []
    for c in commits:
        if is_bot(c["name"], c["email"]):
            continue
        key, display, github = resolve(c["name"], c["email"])
        date = c["date"]
        era_id = era_for(date)
        targets = [_bucket(all_people, key, display, github, date)]
        if era_id:
            targets.append(_bucket(era_people[era_id], key, display, github, date))
        if c["merge"]:
            if prs is None and c["subject"].startswith("Merge pull request"):
                for t in targets:
                    t["prs_merged"] += 1
                totals["prs_merged"] += 1
                if era_id:
                    era_totals[era_id]["prs_merged"] += 1
            continue
        ai = ai_models_in(c["message"])
        dates.append(date)
        month = monthly.setdefault(date[:7], {"total": 0, "ai_assisted": 0, "by": {}})
        month["total"] += 1
        month["by"][display] = month["by"].get(display, 0) + 1
        totals["commits"] += 1
        totals["lines_added"] += c["added"]
        totals["lines_removed"] += c["removed"]
        if ai:
            totals["ai_assisted"] += 1
            month["ai_assisted"] += 1
            models.update(ai)
        for t in targets:
            t["commits"] += 1
            t["lines_added"] += c["added"]
            t["lines_removed"] += c["removed"]
            t["ai_assisted"] += 1 if ai else 0
        if era_id:
            et = era_totals[era_id]
            et["commits"] += 1
            et["lines_added"] += c["added"]
            et["lines_removed"] += c["removed"]
            et["ai_assisted"] += 1 if ai else 0
    if prs is not None:
        apply_github_prs(prs, all_people, era_people, era_totals, totals)
    first, last = (min(dates), max(dates)) if dates else (None, None)
    all_list = _sorted(all_people)
    totals["contributors"] = len(all_list)
    return {
        "generated_at": ref_date(ref),
        "source_ref": "%s@%s" % (ref, rev_sha(ref)),
        "total_commits": totals["commits"],
        "first_commit_date": first,
        "last_commit_date": last,
        "totals": {k: totals[k] for k in ("commits", "contributors", "ai_assisted", "lines_added", "lines_removed", "prs_merged", "prs_opened")},
        "prs_source": "github" if prs is not None else "git",
        "eras": [
            {
                "id": e["id"],
                "title": e["title"],
                "maintainer": e["maintainer"],
                "maintainer_github": e["maintainer_github"],
                "start": e["start"],
                "end": e["end"],
                "blurb": e["blurb"],
                "total_commits": era_totals[e["id"]]["commits"],
                "ai_assisted": era_totals[e["id"]]["ai_assisted"],
                "lines_added": era_totals[e["id"]]["lines_added"],
                "lines_removed": era_totals[e["id"]]["lines_removed"],
                "prs_merged": era_totals[e["id"]]["prs_merged"],
                "prs_opened": era_totals[e["id"]]["prs_opened"],
                "contributors": _sorted(era_people[e["id"]]),
            }
            for e in ERAS
        ],
        "all_time": {"contributors": all_list},
        "timeline": build_timeline(monthly, first, last),
        "ai_models": [{"name": n, "commits": k} for n, k in sorted(models.items(), key=lambda kv: (-kv[1], kv[0]))],
        "milestones": MILESTONES,
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--ref", default="origin/dev", help="git ref to read (default: origin/dev)")
    ap.add_argument("--out", default=str(DEFAULT_OUT), help="output JSON path")
    ap.add_argument("--github", default="godver3/clyde",
                    help="owner/repo to read merged PRs from with the gh CLI; '' to count local merge commits instead")
    args = ap.parse_args(argv)
    prs = fetch_github_prs(args.github) if args.github else None
    data = build(args.ref, prs=prs)
    if prs is not None:
        print("Merged PRs from GitHub %s: %d" % (args.github, len(prs)))
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print("Wrote %s (%d commits, %d contributors)" % (out, data["total_commits"], len(data["all_time"]["contributors"])))
    print("Lines excluded as noise: %d" % read_log_total_noise(args.ref))
    return 0


if __name__ == "__main__":
    sys.exit(main())
