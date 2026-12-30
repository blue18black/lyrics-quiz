import base64
import json
import random
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

from flask import Flask, jsonify, render_template, request, send_from_directory
from ytmusicapi import YTMusic

import deezer

app = Flask(__name__)
# Force browsers to revalidate static/*.css and *.js on every request instead of
# trusting a locally cached copy for a while -- otherwise a browser that already
# had the page open can keep running an old script.js/style.css for a long time
# after a deploy, since neither file's URL changes between deploys.
app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 0

# English locale is used for all catalog/track fetching -- Japanese-artist track
# titles come through in Japanese either way (with a romanized " - romaji" suffix
# that deezer.clean_title() strips), but Japanese locale makes YT Music surface extra
# katakana-transliterated duplicate tracks for non-Japanese artists (e.g. "Blinding
# Lights" also appearing as "ブラインディング・ライツ"). Japanese locale is only used
# separately (yt_ja) for the artist-name suggestion dropdown, since English-locale
# search results romanize Japanese artist names (e.g. "Cho Tokimeki Sendenbu"
# instead of "超ときめき♡宣伝部").
yt = YTMusic()
yt_ja = YTMusic(language="ja")


# ---- Song discovery: Deezer for the catalog/ranking, YT Music for lyrics ----
#
# Deezer (deezer.py) finds and ranks the artist's songs -- see that module's
# docstring for why (no MV/live-video mixing, a per-track popularity rank
# covering the whole catalog). Neither Deezer's nor iTunes' public API expose
# lyrics text at all, so lyrics still have to come from YT Music: each
# Deezer-ranked track is searched for on YT Music (by title + the single/
# album/EP it's released on, then by title + performing artist name) to find
# the matching video, and fetch_lyrics() is called on that.

_YTMUSIC_AUDIO_ONLY_TYPE = "MUSIC_VIDEO_TYPE_ATV"


def _yt_search_songs(query: str, limit: int = 12) -> list[dict]:
    # YT Music's search results are noisy from call to call (a query that turns
    # up nothing can succeed on a second try) -- observed repeatedly enough
    # this session to be worth a single retry here too, same as fetch_lyrics.
    for attempt in range(2):
        try:
            results = yt.search(query, filter="songs", limit=limit)
            if results:
                return results
        except Exception:
            pass
        if attempt == 0:
            time.sleep(0.4)
    return []


def _yt_search_albums(query: str, limit: int = 3) -> list[dict]:
    try:
        return yt.search(query, filter="albums", limit=limit)
    except Exception:
        return []


def _yt_get_album_tracks(browse_id: str) -> list[dict]:
    try:
        return yt.get_album(browse_id).get("tracks") or []
    except Exception:
        return []


def _artist_name_variants(artist_name: str | None) -> list[str]:
    """artist_name plus its parenthetical-stripped bare form (e.g. "辻野かなみ
    (超ときめき♡宣伝部)" -> also "辻野かなみ"), for both search-query construction
    and match verification."""
    if not artist_name:
        return []
    bare = re.sub(r"[\(\[（【].*?[\)\]）】]", "", artist_name).strip()
    variants = [artist_name]
    if bare and bare != artist_name:
        variants.append(bare)
    return variants


def _normalize_name_for_match(name: str) -> str:
    return re.sub(r"[^\w]", "", (name or "").lower())


def _names_loosely_match(a: str, b: str) -> bool:
    a, b = _normalize_name_for_match(a), _normalize_name_for_match(b)
    return bool(a) and bool(b) and (a in b or b in a)


_DURATION_TOLERANCE_SECONDS = 3


def _duration_closely_matches(candidate: dict, expected_duration: int | None) -> bool:
    """Two different songs that happen to share a title text are very unlikely to
    also happen to have almost exactly the same duration -- used as a second,
    artist-independent way to confirm a title match, for cases where the artist
    name can't be verified (e.g. YT Music's cross-script search fallback doesn't
    surface the right candidate for an unusual name)."""
    if not expected_duration:
        return False
    candidate_duration = candidate.get("duration_seconds")
    if not candidate_duration:
        return False
    return abs(candidate_duration - expected_duration) <= _DURATION_TOLERANCE_SECONDS


def _candidate_matches_artist(
    candidate: dict, video_id: str, search_title: str, artist_name: str | None, plain_artist_name: str | None = None
) -> bool:
    """Verify a title-matching candidate really belongs to the expected artist --
    a title match is never accepted on its own, since a generic-enough title (e.g.
    "Happy Time") can just as easily belong to a completely unrelated song by a
    different artist (observed: it matched a Korean artist's same-titled track).
    Tries direct name comparison first, which works whenever both sides are in the
    same script (true for most non-Japanese artists). That's inconclusive for
    Japanese artists, since YT Music's (English-locale) search reports the
    candidate's artist name romanized while Deezer's artist_name is native-script
    Japanese and shares no characters with the romanized form -- for that case,
    fall back to a title+artist-name search and check the candidate turns up there
    too, reusing YT Music's own cross-script fuzzy matching (which reliably
    resolves a native-script Japanese artist name to the right romanized-credit
    channel, confirmed empirically) as the verification oracle."""
    expected_names = _artist_name_variants(artist_name) + _artist_name_variants(plain_artist_name)
    if not expected_names:
        return False
    candidate_names = [a.get("name", "") for a in (candidate.get("artists") or [])]
    for expected in expected_names:
        for got in candidate_names:
            if _names_loosely_match(expected, got):
                return True

    seen_queries = set()
    for name in expected_names:
        if name in seen_queries:
            continue
        seen_queries.add(name)
        for c in _yt_search_songs(f"{search_title} {name}", limit=20):
            if c.get("videoId") == video_id:
                return True
    return False


def _search_ytmusic_video(
    search_title: str,
    query_suffix: str,
    artist_name: str | None,
    plain_artist_name: str | None = None,
    expected_duration: int | None = None,
) -> tuple[str, str, str | None, str | None] | None:
    """Search "search_title query_suffix" on YT Music and return (videoId, its own
    cleaned title, album name, album browseId) of the first audio-only (ATV)
    candidate whose title matches AND (performing artist matches OR duration
    closely matches). None if nothing matches."""
    for c in _yt_search_songs(f"{search_title} {query_suffix}"):
        if c.get("videoType") != _YTMUSIC_AUDIO_ONLY_TYPE:
            continue
        song_title = deezer.clean_title(c.get("title") or "")
        if deezer._has_unwanted_keyword(song_title):
            continue
        if not deezer._search_titles_match(search_title, song_title):
            continue
        video_id = c.get("videoId")
        if not (
            _candidate_matches_artist(c, video_id, search_title, artist_name, plain_artist_name)
            or _duration_closely_matches(c, expected_duration)
        ):
            continue
        album = c.get("album") or {}
        return video_id, song_title, album.get("name"), album.get("id")
    return None


def _search_ytmusic_video_by_album_browse(
    search_title: str,
    album_title: str | None,
    artist_name: str | None,
    plain_artist_name: str | None = None,
    expected_duration: int | None = None,
) -> tuple[str, str, str] | None:
    """Last resort for a song that never shows up in filter="songs" results at all:
    find the one matching album via filter="albums" and scan its own track list.
    Returns (videoId, title, album browseId)."""
    if not album_title:
        return None
    query = f"{artist_name} {album_title}" if artist_name else album_title
    for album in _yt_search_albums(query):
        browse_id = album.get("browseId")
        if not browse_id:
            continue
        for c in _yt_get_album_tracks(browse_id):
            if c.get("videoType") != _YTMUSIC_AUDIO_ONLY_TYPE:
                continue
            song_title = deezer.clean_title(c.get("title") or "")
            if deezer._has_unwanted_keyword(song_title):
                continue
            if not deezer._search_titles_match(search_title, song_title):
                continue
            video_id = c.get("videoId")
            if not (
                _candidate_matches_artist(c, video_id, search_title, artist_name, plain_artist_name)
                or _duration_closely_matches(c, expected_duration)
            ):
                continue
            return video_id, song_title, browse_id
    return None


def _query_suffixes_for(album_title: str | None, artist_name: str | None) -> list[tuple[str, str]]:
    bare_artist_name = re.sub(r"[\(\[（【].*?[\)\]）】]", "", artist_name or "").strip()
    artist_suffix = bare_artist_name or artist_name
    suffixes = []
    if album_title:
        if "/" in album_title:
            for part in album_title.split("/"):
                part = part.strip()
                if part:
                    suffixes.append(("album", part))
        suffixes.append(("album", album_title))
    if artist_suffix:
        suffixes.append(("artist", artist_suffix))
    return suffixes


def _fallback_search_titles(title: str) -> list[str]:
    titles = [title]
    base = deezer._NEW_VER_RE.sub("", deezer.strip_trailing_version_suffix(title)).strip()
    if base and base != title:
        titles.append(base)
    return titles


def _find_ytmusic_video_for_track(track: dict) -> tuple[str, str, str | None] | None:
    """Find the (videoId, title, album browseId) matching a Deezer-ranked track on
    YT Music, by
    title + the single/album/EP it was released on (most reliable -- that's the
    same release Deezer's ranking refers to), then title + performing artist name,
    then (if the track has no native-script title) the romanized/English title,
    then finally by browsing the one matching album's own track list directly.
    The returned title is YT Music's own (typically native-script Japanese), used
    for display instead of Deezer's -- Deezer's title_short is sometimes only the
    romanized/English form for an otherwise Japanese-titled song."""
    title = track.get("title")
    if not title:
        return None
    album_title = track.get("album")
    artist_name = track.get("artist")
    plain_album_title = track.get("plain_album_title")
    plain_artist_name = track.get("plain_artist")
    expected_duration = track.get("duration")

    default_suffixes = _query_suffixes_for(album_title, artist_name)
    plain_suffixes = _query_suffixes_for(plain_album_title, plain_artist_name) or default_suffixes
    for i, search_title in enumerate(_fallback_search_titles(title)):
        query_suffixes = default_suffixes if i == 0 else plain_suffixes
        active_artist_name = artist_name if i == 0 else (plain_artist_name or artist_name)
        for _, query_suffix in query_suffixes:
            result = _search_ytmusic_video(
                search_title, query_suffix, active_artist_name, plain_artist_name, expected_duration
            )
            if result:
                return result[0], result[1], result[3]

    english_title = track.get("english_title")
    if english_title:
        for _, query_suffix in default_suffixes:
            result = _search_ytmusic_video(
                english_title, query_suffix, artist_name, plain_artist_name, expected_duration
            )
            if result:
                return result[0], result[1], result[3]

    for candidate_album in (album_title, plain_album_title):
        matched = _search_ytmusic_video_by_album_browse(
            title, candidate_album, artist_name, plain_artist_name, expected_duration
        )
        if matched:
            return matched
    return None


def fetch_songs(artist: str, scope: str = "all") -> tuple[str, list[dict]] | None:
    """Resolve an artist via Deezer and return (canonical_name, tracks), tracks
    staying in Deezer-rank order (most popular first). scope="top25"/"top50" is
    applied by the caller (build_questions), which also backfills past the nominal
    cutoff if too many of the top tier don't have a usable YT Music match."""
    result = deezer.get_ranked_tracks(artist)
    if not result or len(result["tracks"]) < 4:
        return None
    return result["artistName"], result["tracks"]


def _estimated_wrapped_rows(line: str, chars_per_row: int = 22) -> int:
    """Rough estimate of how many visual rows a lyric line takes once it wraps in the
    quiz card (which is a fixed, narrow width) -- used to bound rendered height."""
    return max(1, -(-len(line) // chars_per_row))  # ceil division


def extract_snippet(
    lyrics_text: str,
    title: str,
    min_lines: int = 2,
    max_lines: int = 4,
    max_visual_rows: int = 4,
) -> str | None:
    """Pick a random run of lyric lines. A single long lyric line can wrap to multiple
    rows on its own, so line count alone doesn't bound the rendered height -- cap by
    estimated wrapped row count instead (still respecting max_lines)."""
    lines = [line.strip() for line in lyrics_text.splitlines()]
    lines = [line for line in lines if line and not re.match(r"^[\[\(].*[\]\)]$", line)]
    if len(lines) < min_lines:
        return None

    title_lower = title.lower()
    attempts = 0
    while attempts < 15:
        attempts += 1
        start = random.randint(0, len(lines) - min_lines)
        snippet_lines = lines[start:start + min_lines]
        rows = sum(_estimated_wrapped_rows(line) for line in snippet_lines)
        for extra_line in lines[start + min_lines:start + max_lines]:
            extra_rows = _estimated_wrapped_rows(extra_line)
            if rows + extra_rows > max_visual_rows:
                break
            snippet_lines.append(extra_line)
            rows += extra_rows

        snippet = "\n".join(snippet_lines)
        if title_lower not in snippet.lower():
            return snippet
    return None


_LYRICS_CACHE: dict[str, str | None] = {}


# YT Music's "next" endpoint (get_watch_playlist -- the normal way to look up a
# song's lyrics browseId) answers datacenter IPs such as Render's with a 403 HTML
# "Sorry..." bot-check page, while "search" and "browse" keep working from the
# same IP. Once that's seen, "next" is skipped for a while and the lyrics
# browseId is derived from the song's album instead (see
# _derive_lyrics_browse_id), so every song doesn't pay for a doomed request.
_NEXT_BLOCK_SECONDS = 30 * 60
_next_blocked_until = 0.0

_ALBUM_TRACKS_CACHE: dict[str, list[dict]] = {}


def _cached_album_tracks(album_id: str) -> list[dict] | None:
    """Album track list, cached since many songs of one artist share an album.
    None on a request error (not cached)."""
    if album_id in _ALBUM_TRACKS_CACHE:
        return _ALBUM_TRACKS_CACHE[album_id]
    try:
        tracks = yt.get_album(album_id).get("tracks") or []
    except Exception:
        return None
    _ALBUM_TRACKS_CACHE[album_id] = tracks
    return tracks


def _derive_lyrics_browse_id(video_id: str, album_id: str | None, title: str | None) -> str | None:
    """A song's lyrics browseId is "MPLYt_" + its album's browseId minus the
    "MPREb_" prefix + "-" + its track number on that album (e.g. album
    MPREb_mCzq1j5XPrU track 2 -> MPLYt_mCzq1j5XPrU-2), verified against "next"'s
    own answer locally. The album page lists the same songs under different
    videoIds than search results do, so the track is found by videoId first and
    then by title."""
    if not album_id or not album_id.startswith("MPREb_"):
        return None
    tracks = _cached_album_tracks(album_id)
    if not tracks:
        return None

    def track_number(index, track):
        return track.get("trackNumber") or index + 1

    for i, t in enumerate(tracks):
        if t.get("videoId") == video_id:
            return f"MPLYt_{album_id[len('MPREb_'):]}-{track_number(i, t)}"
    if title:
        wanted = _normalize_name_for_match(title)
        for i, t in enumerate(tracks):
            if _normalize_name_for_match(deezer.clean_title(t.get("title") or "")) == wanted:
                return f"MPLYt_{album_id[len('MPREb_'):]}-{track_number(i, t)}"
        for i, t in enumerate(tracks):
            if deezer._search_titles_match(title, deezer.clean_title(t.get("title") or "")):
                return f"MPLYt_{album_id[len('MPREb_'):]}-{track_number(i, t)}"
    return None


def _lyrics_browse_id_via_next(video_id: str) -> tuple[bool, str | None]:
    """(answered, lyrics browseId) from the "next" endpoint. answered=False when
    it couldn't be asked (blocked or erroring), so the caller should fall back."""
    global _next_blocked_until
    if time.time() < _next_blocked_until:
        return False, None
    # A burst of concurrent requests to YT Music's (unofficial) API appears to
    # get some fraction of them transiently rejected -- retrying once after a
    # short pause recovers a lot of those.
    for attempt in range(2):
        try:
            return True, yt.get_watch_playlist(video_id).get("lyrics")
        except json.JSONDecodeError:
            # Non-JSON body = the HTML bot-check page; retrying won't help.
            _next_blocked_until = time.time() + _NEXT_BLOCK_SECONDS
            return False, None
        except Exception:
            if attempt == 0:
                time.sleep(0.6)
    return False, None


def fetch_lyrics(video_id: str, album_id: str | None = None, title: str | None = None) -> str | None:
    # "Play again" reshuffles from the same (cached) song pool, so replaying
    # tends to re-hit songs whose lyrics were already fetched last time --
    # cache both hits and confirmed misses so a replay doesn't redo this
    # network round-trip for every song, which was the slow part of a
    # rebuild. Only a confirmed "this song has no lyrics" is cached as a miss
    # though -- a transient network/API error is NOT cached, since that would
    # otherwise permanently blacklist a song that just had a momentary
    # hiccup for the rest of the server's uptime.
    if video_id in _LYRICS_CACHE:
        return _LYRICS_CACHE[video_id]

    answered, lyrics_browse_id = _lyrics_browse_id_via_next(video_id)
    if not answered:
        lyrics_browse_id = _derive_lyrics_browse_id(video_id, album_id, title)
        if not lyrics_browse_id:
            return None
    elif not lyrics_browse_id:
        _LYRICS_CACHE[video_id] = None
        return None

    for attempt in range(2):
        try:
            # None (rather than an exception) when that browseId has no lyrics,
            # which also covers a derived id for a song without any.
            lyrics = (yt.get_lyrics(lyrics_browse_id) or {}).get("lyrics")
            _LYRICS_CACHE[video_id] = lyrics
            return lyrics
        except Exception:
            if attempt == 0:
                time.sleep(0.6)
    return None


_SCOPE_NOMINAL_SIZE = {"top25": 25, "top50": 50}


def build_questions(
    artist: str,
    count: int | None,
    difficulty: str = "normal",
    scope: str = "all",
    on_progress=None,
) -> list[dict]:
    """count=None means "as many as we can find". difficulty="hard" shows a single
    lyric line instead of 2-4, making the source song harder to guess. scope="top50"/
    "top25" limits the song pool to the artist's most popular tracks (by Deezer's
    per-track rank). on_progress(current, total, found), if given, is called after
    each song's YT Music match + lyrics lookup finishes (progress reporting) --
    found is how many of the songs checked so far actually yielded a playable
    question, which can be well below current since not every song has a
    confident YT Music match or has lyrics available."""
    min_lines, max_lines = (1, 1) if difficulty == "hard" else (2, 4)

    resolved = fetch_songs(artist, scope)
    if not resolved:
        return []
    _, songs = resolved

    # Deezer's title_short is sometimes only the romanized/English form for an
    # otherwise Japanese-titled song -- once a track's matching YT Music video is
    # found, its own (typically native-script) title is used for display instead.
    # Keyed by the track dict's id() so distractor titles pick up the same
    # resolution as the correct answer wherever the same song is both.
    resolved_titles: dict[int, str] = {}

    def display_title(song):
        return resolved_titles.get(id(song), song["title"])

    progress_lock = threading.Lock()
    progress_state = {"current": 0, "total": len(songs), "found": 0}

    def build_one(song):
        match = _find_ytmusic_video_for_track(song)
        result = None
        if match:
            video_id, yt_title, album_id = match
            lyrics = fetch_lyrics(video_id, album_id, yt_title)
            if lyrics:
                resolved_titles[id(song)] = yt_title
                snippet = extract_snippet(lyrics, yt_title, min_lines=min_lines, max_lines=max_lines)
                if snippet:
                    result = (song, snippet)
        if on_progress:
            with progress_lock:
                progress_state["current"] += 1
                if result:
                    progress_state["found"] += 1
                on_progress(progress_state["current"], progress_state["total"], progress_state["found"])
        return result

    # Matching each song on YT Music + fetching its lyrics is the slow part (up to
    # a few network calls per song), and doing it one song at a time was slow
    # enough that a large catalog (scope="all" can mean 100+ candidate songs) hit
    # the request timeout before finishing. Fetch concurrently instead -- these
    # are independent lookups.
    nominal = _SCOPE_NOMINAL_SIZE.get(scope)
    if nominal:
        # "全問" (count=None) within a ranked scope means "the full top N" --
        # i.e. Top25 + all questions should aim for exactly 25, not whatever
        # the top 25 alone happens to yield.
        if count is None:
            count = nominal
        # songs stays in Deezer-rank order. Try the nominal top N first (that's
        # what "top 25/50" should mean); only reach past rank N if too few of
        # them have a usable YT Music match to satisfy the requested question
        # count, rather than just falling short of it.
        primary, backfill = songs[:nominal], songs[nominal:]
    else:
        primary, backfill = songs, []
    progress_state["total"] = len(primary)

    with ThreadPoolExecutor(max_workers=8) as pool:
        found = [r for r in pool.map(build_one, primary) if r]

    if count is not None and len(found) < count and backfill:
        progress_state["current"] = 0
        progress_state["total"] = len(backfill)
        with ThreadPoolExecutor(max_workers=8) as pool:
            found += [r for r in pool.map(build_one, backfill) if r]

    random.shuffle(found)  # presentation order, independent of rank

    all_titles = [display_title(s) for s in songs]

    questions = []
    for song, snippet in found:
        if count is not None and len(questions) >= count:
            break

        title = display_title(song)
        distractor_pool = [t for t in all_titles if t != title]
        if len(distractor_pool) < 3:
            continue
        distractors = random.sample(distractor_pool, 3)
        choices = distractors + [title]
        random.shuffle(choices)

        questions.append({
            "snippet": snippet,
            "choices": choices,
            # base64'd, not plaintext -- the answer is still technically visible to
            # anyone who inspects the network response, but this at least keeps it
            # from being readable at a glance.
            "a": base64.b64encode(title.encode("utf-8")).decode("ascii"),
        })

    return questions


@app.route("/")
def index():
    return render_template("index.html")


# ホーム画面に追加(ダウンロード)するための2つ。sw.js はサイト全体を受け持つので、/static/ ではなく / から配る
@app.route("/manifest.webmanifest")
def web_manifest():
    return send_from_directory(app.static_folder, "manifest.webmanifest", mimetype="application/manifest+json")


@app.route("/sw.js")
def service_worker():
    response = send_from_directory(app.static_folder, "sw.js", mimetype="text/javascript")
    response.headers["Cache-Control"] = "no-cache"
    return response


_SUGGESTION_NAME_CACHE: dict[str, str | None] = {}


def resolve_suggestion_name(raw: str) -> str | None:
    """get_search_suggestions sometimes returns a truncated/partial artist name
    (e.g. "ときめき宣伝部" for 超ときめき♡宣伝部) or an "artist songname" completion
    (e.g. "YOASOBI 夜に駆ける") -- resolve it to just the artist's actual full name so
    that's what's shown in the dropdown. Returns None (dropped by the caller) rather
    than the raw, possibly song-name-containing text when it can't be resolved.
    """
    if raw in _SUGGESTION_NAME_CACHE:
        return _SUGGESTION_NAME_CACHE[raw]
    try:
        results = yt_ja.search(raw, filter="artists", limit=1)
    except Exception:
        results = []
    resolved = results[0].get("artist") if results else None
    _SUGGESTION_NAME_CACHE[raw] = resolved
    return resolved


def _direct_artist_matches(query: str) -> list[str]:
    # get_search_suggestions' own autocomplete phrases sometimes miss an artist
    # entirely for a short/generic query (e.g. "超" for "超ときめき♡宣伝部" -- none
    # of YT Music's suggested completions resolve to it), even though a direct
    # artist-name search for that same raw text does surface it. Searching the
    # raw query directly (not just resolving autocomplete phrases) catches these.
    try:
        # ytmusicapi's `limit` only controls how many result pages it fetches, not
        # how many it returns -- a single page is already ~20 items, so slice.
        results = yt_ja.search(query, filter="artists", limit=5)[:5]
    except Exception:
        results = []
    return [r["artist"] for r in results if r.get("artist")]


@app.route("/api/suggest")
def suggest():
    query = (request.args.get("q") or "").strip()
    if len(query) < 1:
        return jsonify([])
    try:
        raw = yt.get_search_suggestions(query)
    except Exception:
        raw = []

    # get_search_suggestions mixes bare artist names in with "artist songname"
    # completions. Some real artist names are themselves multi-word (e.g. "SEKAI
    # NO OWARI"), so a space can't be used to tell those apart -- instead resolve
    # every candidate through resolve_suggestion_name below, which collapses both
    # cases down to the actual artist name.
    seen = set()
    candidates = []
    for text in raw:
        if text in seen:
            continue
        seen.add(text)
        candidates.append(text)
    candidates = candidates[:6]

    with ThreadPoolExecutor(max_workers=len(candidates) + 1) as pool:
        resolve_futures = [pool.submit(resolve_suggestion_name, c) for c in candidates]
        direct_future = pool.submit(_direct_artist_matches, query)
        resolved = [f.result() for f in resolve_futures]
        direct_matches = direct_future.result()

    seen_resolved = set()
    names = []
    for name in resolved + direct_matches:
        if not name or name in seen_resolved:
            continue
        seen_resolved.add(name)
        names.append(name)
    return jsonify(names)


# Building a quiz can take anywhere from a few seconds to well over a minute
# (matching each candidate song against YT Music + fetching its lyrics), so
# /api/quiz/build kicks the work off in a background thread and returns
# immediately with a job id; the frontend polls /api/quiz/progress/<job_id> to
# show a live "X/Y songs checked" progress bar and pick up the result once done.
_JOBS: dict[str, dict] = {}
_JOBS_LOCK = threading.Lock()
_MAX_JOBS = 50


def _run_build_job(job_id: str, artist: str, count: int | None, difficulty: str, scope: str) -> None:
    def on_progress(current, total, found):
        with _JOBS_LOCK:
            job = _JOBS.get(job_id)
            if job:
                job["current"] = current
                job["total"] = total
                job["found"] = found

    try:
        questions = build_questions(artist, count, difficulty, scope, on_progress=on_progress)
    except Exception:
        questions = None

    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        if not job:
            return  # evicted (see _MAX_JOBS) before finishing
        if questions:
            job["status"] = "done"
            job["artist"] = artist
            job["questions"] = questions
        else:
            job["status"] = "error"


@app.route("/api/quiz/build", methods=["POST"])
def build_quiz():
    data = request.get_json(force=True) or {}
    artist = (data.get("artist") or "").strip()
    count_raw = data.get("count", "all")
    count = None if count_raw in (None, "all") else int(count_raw)
    difficulty = "hard" if data.get("difficulty") == "hard" else "normal"
    scope_raw = data.get("scope")
    scope = scope_raw if scope_raw in ("top50", "top25") else "all"

    if not artist:
        return jsonify({"error": "artist is required"}), 400

    job_id = uuid.uuid4().hex
    with _JOBS_LOCK:
        _JOBS[job_id] = {"status": "running", "current": 0, "total": 0, "found": 0}
        if len(_JOBS) > _MAX_JOBS:
            del _JOBS[next(iter(_JOBS))]  # dicts preserve insertion order -- evict oldest

    threading.Thread(
        target=_run_build_job, args=(job_id, artist, count, difficulty, scope), daemon=True
    ).start()
    return jsonify({"job_id": job_id})


@app.route("/api/quiz/progress/<job_id>")
def quiz_progress(job_id):
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
    if not job:
        return jsonify({"error": "job_not_found"}), 404
    response = {
        "status": job["status"],
        "current": job["current"],
        "total": job["total"],
        "found": job.get("found", 0),
    }
    if job["status"] == "done":
        response["artist"] = job["artist"]
        response["questions"] = job["questions"]
    return jsonify(response)


@app.route("/api/debug/match")
def debug_match():
    # Temporary: diagnose why Render's match rate differs from local runs for the
    # same artist -- reports a per-song breakdown (NO_MATCH / NO_LYRICS / OK)
    # instead of just a final count, so a region-specific gap can be pinned down.
    artist = (request.args.get("artist") or "").strip()
    if not artist:
        return jsonify({"error": "artist is required"}), 400
    resolved = fetch_songs(artist, "all")
    if not resolved:
        return jsonify({"error": "artist not found"}), 404
    _, songs = resolved

    def check(song):
        match = _find_ytmusic_video_for_track(song)
        if not match:
            return {"title": song["title"], "artist": song.get("artist"), "status": "NO_MATCH"}
        video_id, yt_title, album_id = match
        lyrics = fetch_lyrics(video_id, album_id, yt_title)
        if not lyrics:
            tracks = _cached_album_tracks(album_id) if album_id else None
            lyrics_id = _derive_lyrics_browse_id(video_id, album_id, yt_title)
            try:
                lyrics_probe = (
                    "has_lyrics" if (yt.get_lyrics(lyrics_id) or {}).get("lyrics") else "none"
                ) if lyrics_id else None
            except Exception as exc:
                lyrics_probe = f"{type(exc).__name__}: {str(exc)[:150]}"
            return {
                "title": song["title"], "artist": song.get("artist"), "status": "NO_LYRICS",
                "video_id": video_id, "yt_title": yt_title, "album_id": album_id,
                "album_tracks": None if tracks is None else [
                    [t.get("videoId"), t.get("trackNumber"), t.get("title")] for t in tracks[:30]
                ],
                "derived_lyrics_id": lyrics_id, "lyrics_probe": lyrics_probe,
            }
        return {"title": song["title"], "artist": song.get("artist"), "status": "OK", "video_id": video_id}

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(check, songs))

    counts = {"total": len(results)}
    for r in results:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    return jsonify({"counts": counts, "results": results})


@app.route("/api/debug/lyrics")
def debug_lyrics():
    # Temporary: fetch_lyrics() folds "no lyrics tab" and "request raised" into
    # the same None, so this calls YT Music uncached and reports which one it was
    # (plus the server's apparent egress country) to tell a region gap apart
    # from the server's IP being blocked.
    import requests

    video_id = (request.args.get("video_id") or "otjWKuKCQGc").strip()

    def describe_error(exc):
        return {"error_type": type(exc).__name__, "error": str(exc)[:500]}

    def probe(client):
        out = {}
        try:
            wp = client.get_watch_playlist(video_id)
        except Exception as exc:
            out["watch_playlist"] = describe_error(exc)
            return out
        lyrics_id = wp.get("lyrics")
        out["watch_playlist"] = {
            "ok": True,
            "tracks": len(wp.get("tracks") or []),
            "lyrics_browse_id": lyrics_id,
            "related_browse_id": wp.get("related"),
        }
        if lyrics_id:
            try:
                lyrics = (client.get_lyrics(lyrics_id) or {}).get("lyrics")
                out["get_lyrics"] = {"ok": True, "length": len(lyrics or ""), "head": (lyrics or "")[:40]}
            except Exception as exc:
                out["get_lyrics"] = describe_error(exc)
        return out

    try:
        geo = requests.get("https://ipinfo.io/json", timeout=5).json()
        egress = {k: geo.get(k) for k in ("country", "region", "city", "org")}
    except Exception as exc:
        egress = describe_error(exc)

    def raw(endpoint, body):
        # Same request ytmusicapi sends, but report the raw HTTP response instead
        # of letting json.loads() blow up on a non-JSON body.
        from ytmusicapi.constants import YTM_BASE_API

        body = {**body, **yt.context}
        try:
            resp = yt._session.post(
                YTM_BASE_API + endpoint + yt.params,
                json=body,
                headers=yt.headers,
                proxies=yt.proxies,
                cookies=yt.cookies,
                timeout=15,
            )
        except Exception as exc:
            return describe_error(exc)
        return {
            "status": resp.status_code,
            "reason": resp.reason,
            "content_type": resp.headers.get("content-type"),
            "length": len(resp.content),
            "final_url": resp.url[:200],
            "head": resp.text[:300],
        }

    # Does the request's declared country (gl) / language (hl) change whether a
    # region-restricted lyrics page is served?
    lyrics_id = (request.args.get("lyrics_id") or "MPLYt_mCzq1j5XPrU-1").strip()
    by_locale = {}
    for label, kwargs in (
        ("default", {}),
        ("hl_ja", {"language": "ja"}),
        ("gl_JP", {"location": "JP"}),
        ("hl_ja_gl_JP", {"language": "ja", "location": "JP"}),
    ):
        try:
            got = (YTMusic(**kwargs).get_lyrics(lyrics_id) or {}).get("lyrics")
            by_locale[label] = (got or "")[:30] or None
        except Exception as exc:
            by_locale[label] = describe_error(exc)

    return jsonify({
        "video_id": video_id,
        "lyrics_id": lyrics_id,
        "lyrics_by_locale": by_locale,
        "egress": egress,
        "yt_default": probe(yt),
        "yt_ja": probe(yt_ja),
        "raw_next": raw("next", {"videoId": video_id, "isAudioOnly": True}),
        "raw_search": raw("search", {"query": "つばきファクトリー"}),
        "raw_browse_lyrics": raw("browse", {"browseId": "MPLYt_riCfqzgOyvE-1"}),
    })


if __name__ == "__main__":
    app.run(debug=True, port=5050, threaded=True)
