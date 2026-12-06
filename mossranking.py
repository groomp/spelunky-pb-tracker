"""
Scrapes a Moss Ranking (mossranking.com) Spelunky HD profile for category
PBs (time/rank/rating), given a profile URL, bare numeric user ID, or
username (resolved via the site's own player search).

No external dependencies - uses only the standard library, so this bundles
cleanly into a standalone .exe. A plain request with a normal browser
User-Agent reaches the real page directly (verified against mossranking.com
directly); no headless browser or Cloudflare workaround is needed.
"""

import json
import re
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)

# Group IDs (Spelunky HD, t=2, the "g=" param on a user's own profile page)
# that contain named full-category runs, as opposed to score boards, daily
# leaderboards, or individual-level/area/pace splits (g=7-12, excluded).
# Confirmed against mossranking.com/user.php?id_user=<id>&t=2's own group
# nav links - every g= value there that leads to a real category table:
#   1 Main Speed, 6 Main Score, 14 Main Challenge, 2 Misc, 13 Bookskip,
#   3 Memes, 5 Pacifist.
# Previously only [1, 14, 2, 3] - missing 5 (Pacifist) and 13 (Bookskip)
# entirely is exactly why a category like "Pacifist No%" never showed up
# for anyone syncing their profile, even though scrape_world_records's own
# CATS_GROUPS below always had the right 6 top-level groups. 6 (Main
# Score) contributes no actual PBs here (its rows are all $-amounts, which
# TIME_RE filters out below) but is kept for completeness - if the site
# ever reclassifies something there as timed, this picks it up for free.
PROFILE_GROUPS = {
    1: "Main Speed", 6: "Main Score", 14: "Main Challenge",
    2: "Misc", 13: "Bookskip", 3: "Memes", 5: "Pacifist",
}

# cid values for mossranking.com/spelunky-hd/cats - a different group
# numbering than PROFILE_GROUPS above (that's the "g=" param on a user's
# own profile page; this is the "cid=" param on the site-wide category
# overview). Main Score (cid 6) is included for completeness even though
# every one of its rows is a score, not a time, so TIME_RE filters it down
# to nothing - leaving it out would just silently drop any category the
# site later reclassifies as a hybrid.
CATS_GROUPS = {1: "Main Speed", 6: "Main Score", 2: "Misc", 5: "Pacifist", 13: "Bookskip", 3: "Memes"}

SKIP_CATEGORIES = {"Tutorial Score", "Daily High Score", "Daily Average", "Daily Wins"}

TIME_RE = re.compile(r"^\d+:\d{2}(\.\d+)?$")
RANK_RE = re.compile(r"^\d+$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
PROFILE_ID_RE = re.compile(r"id_user=(\d+)")
TITLE_RE = re.compile(r"<title>\s*Profile:\s*(.*?)\s*</title>", re.S)
POINTS_RE = re.compile(r"^[\d,]+$")
# The profile page's own header card (confirmed live against
# user.php?id_user=14&t=2&g=1's raw HTML):
#   <h2 style="vertical-align: middle;">
#     <img src="/img/controller.svg" .../>
#     <img src="/img/flags-iso/shiny/32/US.png" .../>
#     <span>Groomp #12</span>
#     <img src="https://spelunkers.mossranking.com/rank.png?game=2&bg=cog&rank=ruby&spelunker=13" border=0>
#   </h2>
# "#12" here is this game's (t=2 Spelunky HD) own overall rank - separate
# from both any single category's own rank (scrape_profile's "rank" field,
# per PB) and the cross-category Moss Total leaderboard's own rank
# (scrape_total_points below). The badge image is the player's current
# rank-tier badge (tier/background/character skin), shown right next to it.
HEADER_BLOCK_RE = re.compile(r'<h2 style="vertical-align: middle;">(.*?)</h2>', re.S)
HEADER_RANK_RE = re.compile(r"#(\d+)\s*</span>")
RANK_BADGE_RE = re.compile(r'<img src="(https://spelunkers\.mossranking\.com/rank\.png\?[^"]+)"')
# A category's own name cell links to its full leaderboard (e.g. Low% ->
# /spelunky-hd/cat/low, "No Gold Low%" -> /spelunky-hd/cat/ng-low) - no
# guessable relationship to the display name, so the slug has to come from
# this link rather than being derived.
CATEGORY_SLUG_RE = re.compile(r"/spelunky-hd/cat/([^/?#\"]+)")


class ProfileNotFound(Exception):
    pass


class _TableRowParser(HTMLParser):
    """Besides each row's own cell text (self.rows), also tracks every
    <a href> found in that row (self.row_hrefs, parallel to self.rows) -
    a run's video submission is a link wrapped around an icon <img> with
    no text of its own (<a href="https://youtu.be/..."><img ...></a>), so
    it would otherwise vanish entirely once empty-text cells get filtered
    out (see both scrape_* functions' own `[c for c in row if c]`)."""

    def __init__(self):
        super().__init__()
        self.rows = []
        self.row_hrefs = []
        self._cur_row = None
        self._cur_row_hrefs = None
        self._cur_cell = None
        self._in_td = False

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self._cur_row = []
            self._cur_row_hrefs = []
        elif tag == "td":
            self._in_td = True
            self._cur_cell = []
        elif tag == "a" and self._cur_row_hrefs is not None:
            href = dict(attrs).get("href")
            if href:
                self._cur_row_hrefs.append(href)

    def handle_endtag(self, tag):
        if tag == "td" and self._in_td:
            text = re.sub(r"\s+", " ", "".join(self._cur_cell)).strip()
            self._cur_row.append(text)
            self._in_td = False
            self._cur_cell = None
        elif tag == "tr" and self._cur_row is not None:
            if self._cur_row:
                self.rows.append(self._cur_row)
                self.row_hrefs.append(self._cur_row_hrefs)
            self._cur_row = None
            self._cur_row_hrefs = None

    def handle_data(self, data):
        if self._in_td and self._cur_cell is not None:
            self._cur_cell.append(data)


def _video_url_from_hrefs(hrefs):
    """The one external (off-mossranking.com) link in a row, if any - a
    video submission (YouTube, Twitch, ...), as opposed to the row's own
    in-site navigation links (the category page and the player's profile,
    both always either a relative path or mossranking.com itself)."""
    for href in hrefs:
        if href.startswith("http") and "mossranking.com" not in href:
            return href
    return None


def _category_slug_from_hrefs(hrefs):
    """The category's own leaderboard link, if this row has one - see
    CATEGORY_SLUG_RE above."""
    for href in hrefs:
        m = CATEGORY_SLUG_RE.search(href)
        if m:
            return m.group(1)
    return None


def parse_time_to_seconds(time_str):
    """M:SS(.mmm) (TIME_RE's own format, the only one every timed row
    on the site ever uses) as a float number of seconds."""
    minutes, seconds = time_str.split(":", 1)
    return int(minutes) * 60 + float(seconds)


def _search_players(query):
    """Hits the site's own live-search API (the same one behind the search
    box in its navbar) and returns the raw list of {"type", "id", "label",
    "url"} matches, of any type - callers filter for type == "user"."""
    data = urllib.parse.urlencode({"q": query, "type": "all"}).encode()
    req = urllib.request.Request(
        "https://mossranking.com/api/autocomplete.php",
        data=data,
        headers={"User-Agent": USER_AGENT, "Content-Type": "application/x-www-form-urlencoded"},
    )
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read().decode("utf-8", errors="replace"))


def resolve_user_id(text):
    """Accepts a bare numeric ID, a full profile URL, or a MossRanking
    username, and returns the numeric user ID as a string. A username is
    resolved via the site's own player search - an exact (case-insensitive)
    name match wins outright; otherwise, if the search turned up exactly
    one player at all, that one is used; a genuinely ambiguous query (more
    than one candidate, none an exact match) is rejected rather than
    guessing which one was meant."""
    text = text.strip()
    m = PROFILE_ID_RE.search(text)
    if m:
        return m.group(1)
    if text.isdigit():
        return text

    try:
        results = _search_players(text)
    except urllib.error.URLError as e:
        raise ConnectionError(f"Couldn't reach MossRanking: {e}") from e
    players = [r for r in results if r.get("type") == "user" and r.get("id")]
    if not players:
        raise ValueError(
            f'No MossRanking player found matching "{text}". Try their exact '
            "username, their user ID, or a profile link."
        )
    exact = [p for p in players if p.get("label", "").lower() == text.lower()]
    if len(exact) == 1:
        return exact[0]["id"]
    if len(players) == 1:
        return players[0]["id"]
    names = ", ".join(p["label"] for p in players[:8])
    raise ValueError(f'Multiple MossRanking players match "{text}": {names}. Be more specific, or use a profile link.')


def _fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=15) as r:
        return r.read().decode("utf-8", errors="replace")


def _parse_rows(html):
    parser = _TableRowParser()
    parser.feed(html)
    return parser


def scrape_profile(user_id):
    """Returns (pbs, username, overall_rank, rank_badge_url). pbs is
    {category_name: {"time", "rank", "rating", "date", "group", "video"}} -
    "group" is which of PROFILE_GROUPS the category was actually found
    under (e.g. "Pacifist", "Bookskip"), kept for whenever a group/category
    filter gets built on top of this. "video" is that run's submitted VOD
    link (YouTube, Twitch, ...) if one was given, else None. username is
    the player's Moss Ranking display name (from the page's own "Profile:
    <name>" title), or None if it couldn't be found. overall_rank (int or
    None) and rank_badge_url (str or None) come from the profile header
    itself (see HEADER_BLOCK_RE above) - this game's (Spelunky HD) own
    overall rank and current rank-tier badge image, not any single
    category's own rank."""
    pbs = {}
    username = None
    overall_rank = None
    rank_badge_url = None

    for i, (g, group_name) in enumerate(PROFILE_GROUPS.items()):
        url = f"https://mossranking.com/user.php?id_user={user_id}&t=2&g={g}"
        try:
            html = _fetch(url)
        except urllib.error.URLError as e:
            raise ConnectionError(f"Couldn't reach Moss Ranking: {e}") from e

        if i == 0 and html.strip() == "No such account.":
            raise ProfileNotFound(f"No Moss Ranking profile found for user ID {user_id}")

        if username is None:
            m = TITLE_RE.search(html)
            if m:
                username = m.group(1).strip()

        if overall_rank is None or rank_badge_url is None:
            hm = HEADER_BLOCK_RE.search(html)
            if hm:
                header = hm.group(1)
                if overall_rank is None:
                    rm = HEADER_RANK_RE.search(header)
                    if rm:
                        overall_rank = int(rm.group(1))
                if rank_badge_url is None:
                    bm = RANK_BADGE_RE.search(header)
                    if bm:
                        rank_badge_url = bm.group(1)

        parsed = _parse_rows(html)
        for row, hrefs in zip(parsed.rows, parsed.row_hrefs):
            cells = [c for c in row if c]
            if len(cells) < 5:
                continue
            date_idx = next((i for i, c in enumerate(cells) if DATE_RE.match(c)), None)
            if date_idx is None:
                continue
            try:
                category = cells[date_idx + 1]
                time_or_score = cells[date_idx + 2]
                rank = cells[date_idx + 3]
                rating = cells[date_idx + 4]
            except IndexError:
                continue
            if category in SKIP_CATEGORIES:
                continue
            if not TIME_RE.match(time_or_score):
                continue  # skip score-type rows (e.g. "$80,300")
            if not RANK_RE.match(rank):
                continue
            if category not in pbs:
                pbs[category] = {
                    "time": time_or_score, "rank": int(rank), "rating": rating,
                    "date": cells[date_idx], "group": group_name,
                    "video": _video_url_from_hrefs(hrefs),
                }

    return pbs, username, overall_rank, rank_badge_url


def scrape_total_points(user_id):
    """Returns {"rank": int, "points": int, "aboveName": str or None,
    "abovePoints": int or None} from MossRanking's own Spelunky HD "Main
    Speed" ranking board (mossranking.com/ranking.php?id_ranking=1) - the
    same points/rank the profile header's own "#<rank>" badge reflects
    (confirmed live: Groomp is rank 12 with 1,551,795 points on both).
    NOT mossranking.com/mosstotal.php - that page looked like the right
    source at first (same row shape, a player search turns up a
    plausible-looking rank/points pair there too) but is actually a
    totally different, SEPARATE ranking: a cross-game total combining
    Spelunky 2/HD/Classic's own badge images per row, which is why an
    earlier version of this function quietly returned the wrong numbers
    (right rank, wildly wrong points and wrong "player above") without
    erroring - mosstotal.php has 39 perfectly valid-looking rows and a
    real id_user match, it's just the wrong board entirely. id_ranking=1
    is reached from the site's own "Spelunky HD" nav -> Rankings; its
    siblings (Main Score=22, Main Challenge=78, Main Segments=84) are
    separate ranking IDs for the other PROFILE_GROUPS-style categories,
    not covered here. "aboveName"/"abovePoints" are the very next player
    up the board (rank - 1), or both None if user_id is already rank 1 -
    used to tell how many points away the user is from passing them (see
    server.py's SyncMossRanking handler). Returns None if user_id has no
    entry on this board at all (e.g. a profile with no qualifying runs
    yet).

    Row shape (confirmed live against ranking.php's raw HTML): one <tr>
    per player - [rank, player name (linked to /user.php?id_user=<id>&t=2
    - note the "&t=2" this page's own links carry, unlike mosstotal.php's
    bare "/user.php?id_user=<id>", which is why the href match below is a
    substring check, not an exact one), points (comma-formatted, e.g.
    "1,551,795"), spelunker image (no text), details-link icon (no text).
    Same empty-cell-filtering approach as scrape_world_records and
    scrape_category_leaderboard above. The board is already rank-order
    top to bottom, so the row immediately before the target row is exactly
    the player one rank above - no separate lookup needed."""
    html = _fetch("https://mossranking.com/ranking.php?id_ranking=1")
    parsed = _parse_rows(html)
    target_href = f"/user.php?id_user={user_id}"

    def _row_info(row, hrefs):
        cells = [c for c in row if c]
        if len(cells) < 3:
            return None
        rank, name, points = cells[0], cells[1], cells[2]
        if not RANK_RE.match(rank) or not POINTS_RE.match(points):
            return None
        return {"rank": int(rank), "name": name, "points": int(points.replace(",", ""))}

    prev_info = None
    for row, hrefs in zip(parsed.rows, parsed.row_hrefs):
        info = _row_info(row, hrefs)
        if info is None:
            continue
        if any(target_href in h for h in hrefs):
            return {
                "rank": info["rank"],
                "points": info["points"],
                "aboveName": prev_info["name"] if prev_info else None,
                "abovePoints": prev_info["points"] if prev_info else None,
            }
        prev_info = info
    return None


def scrape_world_records():
    """Returns the current World Record holder + time for every category on
    mossranking.com/spelunky-hd/cats, grouped the same way the site groups
    them (Main Speed, Misc, Pacifist, etc.) - the same shape as the bundled
    world_records.json, so a refreshed scrape can replace it directly.

    Each cid page lists its rows as one <tr> per category with 7 <td>
    cells: [category, player, time, longevity, rank badge (no text), video
    link (no text), comment] - rank badge/video cells come through as
    empty strings (see _video_url_from_hrefs for how the video link
    itself is still recovered, from the row's own <a href>, not its
    text). Header and <hr>-separator rows have fewer cells and are
    skipped naturally; score-only rows (Main Score) are skipped because
    their "time" cell doesn't match TIME_RE.

    "slug" (the category's own /spelunky-hd/cat/<slug> leaderboard page,
    see CATEGORY_SLUG_RE) rides along here too - scraped for free from
    the same row's own hrefs, no extra requests - so it's always on hand
    wherever WR data already is, for scrape_category_leaderboard below.
    """
    groups = {}
    for cid, group_name in CATS_GROUPS.items():
        url = f"https://mossranking.com/spelunky-hd/cats?cid={cid}"
        try:
            html = _fetch(url)
        except urllib.error.URLError as e:
            raise ConnectionError(f"Couldn't reach Moss Ranking: {e}") from e
        entries = {}
        parsed = _parse_rows(html)
        for row, hrefs in zip(parsed.rows, parsed.row_hrefs):
            if len(row) < 3:
                continue
            category, player, time_val = row[0], row[1], row[2]
            if not category or not TIME_RE.match(time_val):
                continue
            entries[category] = {
                "time": time_val, "player": player, "video": _video_url_from_hrefs(hrefs),
                "slug": _category_slug_from_hrefs(hrefs),
            }
        groups[group_name] = entries
    return groups


def scrape_category_leaderboard(slug):
    """Every timed entry on one category's own full leaderboard
    (mossranking.com/spelunky-hd/cat/<slug>), as a list of times in
    seconds - used to work out where a not-yet-uploaded PB would
    currently place (see server.py's "ProjectPbRank" handler), without
    waiting on a manual upload+sync. Row shape is [rank, player, time,
    rating, spelunker (no text), platform (no text), video (no text)] -
    same empty-cell pattern as scrape_world_records' own rows, just with
    an extra leading rank column scrape_profile's own rows already use
    the same way."""
    html = _fetch(f"https://mossranking.com/spelunky-hd/cat/{slug}")
    parsed = _parse_rows(html)
    times = []
    for row in parsed.rows:
        cells = [c for c in row if c]
        if len(cells) < 3:
            continue
        rank, _player, time_val = cells[0], cells[1], cells[2]
        if not RANK_RE.match(rank) or not TIME_RE.match(time_val):
            continue
        times.append(parse_time_to_seconds(time_val))
    return times


def scrape_recent_runs(user_id, game_no=2, limit=25):
    """Every run (not just PBs) on a player's own "Recent Runs" page
    (mossranking.com/recent_runs.php?id_user=<id>&no_game=<game_no>) - what
    the BRB screen shows alongside the player card, newest first (the
    page's own order). game_no=2 is Spelunky HD (this app's only game);
    left as a parameter rather than hardcoded in case that ever changes.

    Row shape (confirmed live): one <tr> per run - [date, game name,
    category (linked to its own /spelunky-hd/cat/<slug> leaderboard),
    player (linked to /user.php?id_user=<id>), time/score, rank, platform
    icon (no text), video link icon (no text, recovered from the row's own
    href - see _video_url_from_hrefs), comment (optional, often empty and
    so absent from `cells` entirely rather than a blank string). Unlike
    scrape_profile's PBs-only table, this lists EVERY submitted run, so
    "time" may be a score (e.g. "$80,300") instead of a real time for a
    score-type category - left as the page's own raw string rather than
    filtered out, since the BRB screen just displays whatever this page
    shows, exactly like it does for a real browser visiting this URL.
    "rank" is this run's own category rank at the time it was scraped, or
    None if the page didn't show a plain integer there.

    Each entry: {"date", "category", "categorySlug", "time", "rank",
    "video", "comment"}.
    """
    url = f"https://mossranking.com/recent_runs.php?id_user={user_id}&no_game={game_no}&l={limit}"
    try:
        html = _fetch(url)
    except urllib.error.URLError as e:
        raise ConnectionError(f"Couldn't reach Moss Ranking: {e}") from e

    parsed = _parse_rows(html)
    runs = []
    for row, hrefs in zip(parsed.rows, parsed.row_hrefs):
        cells = [c for c in row if c]
        if len(cells) < 5:
            continue
        date_idx = next((i for i, c in enumerate(cells) if DATE_RE.match(c)), None)
        if date_idx is None:
            continue
        try:
            category = cells[date_idx + 2]  # +1 is the game name column
            time_or_score = cells[date_idx + 4]  # +3 is the player column
        except IndexError:
            continue
        rank_cell = cells[date_idx + 5] if len(cells) > date_idx + 5 else None
        comment = cells[date_idx + 6] if len(cells) > date_idx + 6 else None
        runs.append({
            "date": cells[date_idx],
            "category": category,
            "categorySlug": _category_slug_from_hrefs(hrefs),
            "time": time_or_score,
            "rank": int(rank_cell) if rank_cell and RANK_RE.match(rank_cell) else None,
            "video": _video_url_from_hrefs(hrefs),
            "comment": comment,
        })
        if len(runs) >= limit:
            break
    return runs
