"""Séries : bibliothèque, recherche C411 par saison ou épisode, suivi et découverte."""
import json
import re
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import requests
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.config import settings
from app.db import (
    EpisodeFile, Series, SeriesDownload, SeriesFollow, SeriesIgnore, SeriesRelease,
    SessionLocal, get_db,
)
from app.discovery import load_discovery_settings, normalize_popularity_days
from app.library import LibraryUnavailable, scan_lock, video_files
from app.plex import plex_search_url
from app.services import (
    _compact_title, _parse_c411_item, _title_tokens, c411_browse_movies, c411_period_name,
    c411_query, c411_top_films, norm, score_release, transmission,
)

router = APIRouter(prefix="/api/series")

# ---------- Lecture des noms ----------

_EPISODE = re.compile(
    r"(?<![a-z0-9])s(\d{1,3})[ ._-]*e(\d{1,4})((?:[ ._]*-?[ ._]*e\d{1,4}|-\d{1,3}(?![a-z0-9]))*)(?!\d)", re.I)
_EPISODE_X = re.compile(r"(?<![a-z0-9])(\d{1,2})x(\d{2,3})(?![a-z0-9])", re.I)
_EPISODE_WORDS = re.compile(
    r"(?<![a-z])(?:saison|season)[ ._]*(\d{1,3})[ ._-]*(?:episode|ep)[ ._]*(\d{1,4})(?!\d)", re.I)
_SEASON_CHAIN = re.compile(r"(?<![a-z0-9])s\d{1,3}(?:[ ._]*s\d{1,3})+(?![a-z0-9])", re.I)
_SEASON = re.compile(
    r"(?<![a-z0-9])(?:s|(?:saisons?|seasons?)[ ._]*)(\d{1,3})"
    r"(?:[ ._]*(?:-|(?<=[ ._])(?:a|to|et)(?=[ ._]))[ ._]*(?:s|saison[ ._]*)?(\d{1,3}))?(?![a-z0-9])", re.I)
_COMPLETE = re.compile(r"(?<![a-z])(?:integrale?|complete|coffret)(?![a-z])", re.I)
_YEAR = re.compile(r"(?<!\d)((?:19|20)\d{2})(?!\d)")
_TMDB_TAG = re.compile(r"\{tmdb-(\d+)\}", re.I)
_COUNTRY = {"us": "US", "uk": "GB", "gb": "GB", "au": "AU", "nz": "NZ", "ca": "CA", "fr": "FR"}
MAX_SPAN = 60
ABSOLUTE = -1  # saison fictive : numérotation continue, convertie avec la fiche TMDB

# Noms de fichiers sans saison explicite, du plus sûr au plus vague.
_FILE_SEASON_EPISODE = re.compile(r"(?<![a-z0-9])s(\d{2})(\d{2})(?!\d)", re.I)
_FILE_EPISODE = re.compile(r"(?<![a-z0-9])(?:e|ep|episode)[ ._]*(\d{1,4})(?![a-z0-9])", re.I)
_FILE_NUMBER = (
    re.compile(r"^()(\d{1,3})(?!\d|p\b)"),
    re.compile(r"\((\d{1,3})-\d{1,3}\)()"),
    re.compile(r"^(?:.*?) - (\d{1,3})(?= |$)()"),
)


def _ascii(s):
    s = unicodedata.normalize("NFKD", s or "")
    return "".join(c for c in s if not unicodedata.combining(c))


def _latin(name):
    """Un titre non latin (« 3体 ») se réduirait à « 3 » une fois normalisé : inutilisable pour comparer."""
    return not any(c.isalpha() and ord(c) > 0x24F for c in _ascii(name))


def _split_title(text):
    """Titre et année éventuelle placés avant le marqueur de saison."""
    text = re.sub(r"\{[^}]*\}|^\s*\[[^\]]*\]", " ", text)
    text = re.sub(r"[._]+", " ", text).strip(" -([")
    year = None
    years = [m for m in _YEAR.finditer(text) if text[:m.start()].strip(" -([")]
    if years:
        m = years[-1]
        # « (2011-2019) » : la première année est celle de la série.
        if len(years) > 1 and re.fullmatch(r"\s*-\s*", text[years[-2].end():m.start()]):
            m = years[-2]
        year = int(m.group(1))
        text = text[:m.start()]
    return re.sub(r"\s+", " ", text).strip(" -()[]"), year


def parse_series_name(name):
    """Titre, année et contenu (épisodes, saisons ou intégrale) d'une release. None si ce n'est pas une série."""
    name = _ascii(name)
    m = _EPISODE.search(name)
    if m:
        season, first = int(m.group(1)), int(m.group(2))
        others = [int(x) for x in re.findall(r"\d+", m.group(3) or "")]
        numbers = [first, *others]
        if len(others) == 1 and "-" in m.group(3) and first < others[0] <= first + MAX_SPAN:
            numbers = range(first, others[0] + 1)
        episodes = sorted({(season, n) for n in numbers})
        start = m.start()
    else:
        m = _EPISODE_WORDS.search(name) or _EPISODE_X.search(name)
        episodes = [(int(m.group(1)), int(m.group(2)))] if m else []
        start = m.start() if m else None
    if episodes:
        title, year = _split_title(name[:start])
        return {"title": title, "year": year, "scope": "episode", "episodes": episodes,
                "seasons": sorted({s for s, _ in episodes})}

    seasons = []
    chain = _SEASON_CHAIN.search(name)
    m = chain or _SEASON.search(name)
    if chain:
        seasons = sorted({int(x) for x in re.findall(r"\d+", chain.group(0))})
    elif m:
        a, b = int(m.group(1)), int(m.group(2) or m.group(1))
        seasons = list(range(a, b + 1)) if a <= b <= a + MAX_SPAN else [a]
    whole = _COMPLETE.search(name)
    if not seasons and not whole:
        return None
    start = min(x.start() for x in (m, whole) if x)
    title, year = _split_title(name[:start])
    scope = "complete" if not seasons else "season" if len(seasons) == 1 else "seasons"
    return {"title": title, "year": year, "scope": scope, "episodes": [], "seasons": seasons}


def scope_label(parsed):
    if parsed["scope"] == "complete":
        return "Intégrale"
    if parsed["scope"] == "episode":
        s, first = parsed["episodes"][0]
        last = parsed["episodes"][-1][1]
        return f"S{s:02d}E{first:02d}" + (f"-E{last:02d}" if last != first else "")
    seasons = parsed["seasons"]
    if len(seasons) == 1:
        return f"Saison {seasons[0]}"
    return f"Saisons {seasons[0]} à {seasons[-1]}"


# ---------- TMDB ----------

_TMDB = "https://api.themoviedb.org/3"
_META_TTL = 6 * 3600
_meta_cache = {}


def _tmdb(path, **params):
    if not settings.tmdb_api_key:
        raise RuntimeError("TMDB_API_KEY manquante")
    r = requests.get(_TMDB + path, params={"api_key": settings.tmdb_api_key, "language": "fr-FR", **params}, timeout=20)
    if not r.ok:
        # Le message de requests contient l'URL, donc la clé.
        raise RuntimeError(f"TMDB a répondu {r.status_code}")
    return r.json()


def _year(value):
    return int(value[:4]) if value and value[:4].isdigit() else None


def _tmdb_row(x):
    return {
        "tmdb_id": x["id"], "title": x.get("name") or x.get("original_name") or "Sans titre",
        "original_title": x.get("original_name"), "year": _year(x.get("first_air_date")),
        "poster_path": x.get("poster_path"), "release_date": x.get("first_air_date") or None,
        "vote_average": round(float(x.get("vote_average") or 0), 1),
        "vote_count": int(x.get("vote_count") or 0), "overview": x.get("overview") or "",
        "countries": x.get("origin_country") or [],
    }


def tmdb_search_series(q):
    return [_tmdb_row(x) for x in _tmdb("/search/tv", query=q, include_adult="false").get("results", [])]


def series_meta(tmdb_id):
    """Fiche complète avec tous les épisodes et leurs dates."""
    cached = _meta_cache.get(tmdb_id)
    if cached and time.monotonic() - cached[0] < _META_TTL:
        return cached[1]
    x = _tmdb(f"/tv/{tmdb_id}", append_to_response="alternative_titles")
    numbers = [s["season_number"] for s in x.get("seasons") or []]
    details = {}
    for i in range(0, len(numbers), 20):  # limite TMDB d'append_to_response
        keys = [f"season/{n}" for n in numbers[i:i + 20]]
        block = _tmdb(f"/tv/{tmdb_id}", append_to_response=",".join(keys))
        details.update({k: block.get(k) or {} for k in keys})
    seasons = []
    for s in x.get("seasons") or []:
        n = s["season_number"]
        episodes = [
            {"number": e["episode_number"], "title": e.get("name") or "", "air_date": e.get("air_date") or None}
            for e in details[f"season/{n}"].get("episodes") or []
        ]
        seasons.append({"number": n, "name": s.get("name") or f"Saison {n}",
                        "year": _year(s.get("air_date")), "episodes": episodes})
    seasons.sort(key=lambda s: (s["number"] == 0, s["number"]))
    alt = [t.get("title") for t in (x.get("alternative_titles") or {}).get("results") or []]
    meta = {**_tmdb_row(x), "alt_titles": [t for t in alt if t],
            "ended": x.get("status") in ("Ended", "Canceled"), "seasons": seasons}
    _meta_cache[tmdb_id] = (time.monotonic(), meta)
    return meta


def _aired(episode, today):
    return bool(episode["air_date"]) and episode["air_date"] <= today.isoformat()


def aired_episodes(meta, today=None):
    today = today or date.today()
    return {(s["number"], e["number"]) for s in meta["seasons"] for e in s["episodes"] if _aired(e, today)}


def finished_seasons(meta, today=None):
    today = today or date.today()
    return {s["number"] for s in meta["seasons"] if s["episodes"] and all(_aired(e, today) for e in s["episodes"])}


# ---------- Correspondance avec la fiche TMDB ----------

def title_matches(meta, title, year=None, seasons=()):
    """Même série ? L'année du nom peut être celle de la série ou celle de la saison."""
    if year and meta.get("year"):
        years = {meta["year"]} | {
            s["year"] for s in meta.get("seasons") or []
            if s["year"] and (not seasons or s["number"] in seasons)
        }
        if not any(abs(year - y) <= 1 for y in years):
            return False
    compact = _compact_title(title)
    if not compact:
        return False
    names = [meta["title"], meta.get("original_title"), *(meta.get("alt_titles") or [])]
    tokens = _title_tokens(title)
    for name in filter(None, names):
        if not _latin(name):
            continue
        if compact == _compact_title(name):
            return True
        wanted = _title_tokens(name)
        if wanted and (tokens == wanted or "".join(tokens) == "".join(wanted)):
            return True
        # « The Office US » : suffixe accepté seulement si TMDB donne ce pays.
        if wanted and tokens[:-1] == wanted and _COUNTRY.get(tokens[-1]) in (meta.get("countries") or []):
            return True
    return False


def coverage(parsed, meta, today=None):
    """Épisodes diffusés contenus dans la release."""
    if parsed["scope"] == "episode":
        return {tuple(e) for e in parsed["episodes"]}
    return {
        (s, e) for s, e in aired_episodes(meta, today)
        if (s in parsed["seasons"] if parsed["seasons"] else s > 0)
    }


def evaluate(row, meta):
    """Note une release C411 pour cette série. None si le nom ne décrit pas une série."""
    parsed = parse_series_name(row["title"])
    if not parsed:
        return None
    episodes = coverage(parsed, meta)
    count = max(1, len(episodes))
    extra = score_release(row["title"], row["size_bytes"], row["seeders"],
                          max_size_gb=settings.quality_max_size_gb_episode * count)
    reasons = [extra["rejection_reason"]] if extra["rejection_reason"] else []
    match = title_matches(meta, parsed["title"], parsed["year"], parsed["seasons"])
    if not match and row.get("tmdb_id") == meta["tmdb_id"]:
        match = True
    if not match:
        reasons.insert(0, "Titre différent de la fiche TMDB")
    known = {(s["number"], e["number"]) for s in meta["seasons"] for e in s["episodes"]}
    if not episodes & known:
        reasons.append("Épisode ou saison absent de TMDB")
    return {
        "title": row["title"], "size_bytes": row["size_bytes"], "seeders": row["seeders"],
        "leechers": max(0, row["peers"] - row["seeders"]), "infohash": (row["infohash"] or "").lower(),
        "download_url": row["download_url"], **extra,
        "tmdb_match": match, "accepted": not reasons, "rejection_reason": "; ".join(reasons),
        "scope": parsed["scope"], "label": scope_label(parsed), "episodes": sorted(episodes),
    }


# ---------- Recherche C411 ----------

_URL_TTL = 15 * 60
_urls = {}  # infohash -> (instant, URL privée) : en mémoire seulement


def search_releases(meta, season=None, episode=None):
    """Recherche par identifiant TMDB puis par titre : tous les torrents C411 ne portent pas l'identifiant."""
    params = {"t": "tvsearch", "tmdbid": meta["tmdb_id"]}
    if season is not None:
        params["season"] = season
    if episode is not None:
        params["ep"] = episode
    suffix = "" if season is None else f" S{season:02d}" + ("" if episode is None else f"E{episode:02d}")
    titles = [meta["title"]]
    if meta.get("original_title") and norm(meta["original_title"]) not in ("", norm(meta["title"])):
        titles.append(meta["original_title"])
    queries = [params] + [{"t": "search", "q": f"{norm(t)}{suffix}"} for t in titles if norm(t)]
    rows, failures = {}, []
    for q in queries:
        try:
            root = c411_query({**q, "cat": settings.c411_series_categories, "limit": 100})
        except Exception as e:
            failures.append(e)
            continue
        for item in root.findall("./channel/item"):
            row = _parse_c411_item(item)
            rows.setdefault((row["infohash"] or row["title"]).lower(), row)
    if len(failures) == len(queries):
        raise failures[-1]
    out = []
    for row in rows.values():
        r = evaluate(row, meta)
        if not r:
            continue
        covered = r["episodes"]
        if episode is not None and (season, episode) not in covered:
            continue
        if season is not None and not any(s == season for s, _ in covered):
            continue
        if r["infohash"] and r["download_url"]:
            _urls[r["infohash"]] = (time.monotonic(), r["download_url"])
        out.append(r)
    out.sort(key=lambda r: (r["accepted"], r["tmdb_match"], len(r["episodes"]) if episode is None else 0,
                            r["score"], r["seeders"]), reverse=True)
    return out


def _private_url(infohash):
    now = time.monotonic()
    for key in [k for k, (at, _) in list(_urls.items()) if now - at > _URL_TTL]:
        _urls.pop(key, None)
    return (_urls.get(infohash) or (0, None))[1]


# ---------- Bibliothèque ----------

def parse_episode_file(path, root):
    parts = path.relative_to(root).parts
    show = parts[0] if len(parts) > 1 else ""
    parsed = parse_series_name(path.stem)
    episodes = parsed["episodes"] if parsed else []
    title, year = (parsed["title"], parsed["year"]) if episodes else ("", None)
    if not episodes:
        # « Saison 1/03 - Titre.mkv » : la saison vient du dossier.
        stem = _ascii(path.stem)
        folder = next((p for p in (parse_series_name(x) for x in reversed(parts[:-1])) if p and len(p["seasons"]) == 1), None)
        season = folder["seasons"][0] if folder else ABSOLUTE
        both, m = _FILE_SEASON_EPISODE.search(stem), _FILE_EPISODE.search(stem)
        if both:
            m, episodes = both, [(int(both.group(1)), int(both.group(2)))]
        elif m:
            episodes = [(season, int(m.group(1)))]
        elif folder:
            m = next((x for x in (r.search(stem) for r in _FILE_NUMBER) if x), None)
            if m:
                episodes = [(season, int(m.group(1) or m.group(2)))]
        if not episodes:
            return None
        title, year = _split_title(stem[:m.start()])
    folder = parse_series_name(show)
    folder_title, folder_year = (folder["title"], folder["year"]) if folder else _split_title(_ascii(show))
    if folder and not folder_title:  # « S01 - Never Have I Ever »
        folder_title, folder_year = _split_title(_SEASON.sub(" ", _ascii(show), count=1))
    tag = _TMDB_TAG.search("/".join(parts))
    return {"title": title, "folder_title": folder_title, "year": folder_year or year,
            "tmdb_id": int(tag.group(1)) if tag else None, "episodes": json.dumps(episodes)}


def absolute_folders(infos):
    """Dossiers « Saison 2 » dont les numéros continuent ceux de la saison 1 (Naruto 36, 37…)."""
    first = {}
    for path, info in infos.items():
        season, number = json.loads(info["episodes"])[0]
        named = parse_series_name(path.stem)
        if season > 1 and not (named and named["episodes"]):
            first[path.parent] = min(number, first.get(path.parent, number))
    return {folder for folder, number in first.items() if number > 10}


def scan_series(db):
    with scan_lock:
        root = Path(settings.series_library_path)
        files = video_files(root)
        rows = {r.path: r for r in db.query(EpisodeFile).all()}
        if not files and rows:
            raise LibraryUnavailable("Bibliothèque séries vide alors qu'elle ne l'était pas : montage à vérifier, stock conservé")
        stats = {"added": 0, "updated": 0, "unchanged": 0, "removed": 0, "unrecognized": 0}
        infos = {}
        for p in files:
            info = parse_episode_file(p, root)
            if info:
                infos[p] = info
            else:
                stats["unrecognized"] += 1
        continued = absolute_folders(infos)
        for p, info in infos.items():
            if p.parent in continued:
                info["episodes"] = json.dumps([(ABSOLUTE, n) for _, n in json.loads(info["episodes"])])
            info.update(filename=p.name, size_bytes=p.stat().st_size)
            row = rows.pop(str(p), None)
            if not row:
                db.add(EpisodeFile(path=str(p), **info))
                stats["added"] += 1
            elif any(getattr(row, k) != v for k, v in info.items()):
                for k, v in info.items():
                    setattr(row, k, v)
                stats["updated"] += 1
            else:
                stats["unchanged"] += 1
        for row in rows.values():
            db.delete(row)
            stats["removed"] += 1
        db.commit()
        return stats


def library_index(db):
    """Épisodes possédés, regroupés par série telle que nommée sur le disque."""
    index = {}
    for f in db.query(EpisodeFile).all():
        key = (f.tmdb_id, f.title or "", f.folder_title or "", f.year)
        index.setdefault(key, set()).update(tuple(e) for e in json.loads(f.episodes))
    return index


def owned_episodes(index, meta):
    owned = set()
    for (tmdb_id, title, folder, year), episodes in index.items():
        if tmdb_id:
            same = tmdb_id == meta["tmdb_id"]
        else:
            same = any(title_matches(meta, t, year) for t in (folder, title) if t)
        if same:
            owned |= episodes
    order = [(s["number"], e["number"]) for s in meta.get("seasons") or [] if s["number"] > 0 for e in s["episodes"]]
    if not order:
        return owned
    return {e for e in owned if e[0] != ABSOLUTE} | {
        order[n - 1] for s, n in owned if s == ABSOLUTE and 0 < n <= len(order)
    }


# ---------- Suivi ----------

def ensure_series(db, meta):
    s = db.query(Series).filter_by(tmdb_id=meta["tmdb_id"]).first()
    if not s:
        s = Series(tmdb_id=meta["tmdb_id"])
        db.add(s)
    s.title, s.original_title = meta["title"], meta.get("original_title")
    s.year, s.poster_path = meta.get("year"), meta.get("poster_path")
    db.flush()
    return s


def sent_episodes(db, series_id):
    out = set()
    for d in db.query(SeriesDownload).filter_by(series_id=series_id).all():
        out |= {tuple(e) for e in json.loads(d.episodes)}
    return out


def wanted_episodes(meta, follow, today=None):
    today = today or date.today()
    since = (follow.created_at or datetime.utcnow()).date().isoformat()
    seasons = set(json.loads(follow.seasons or "[]"))
    return {
        (s["number"], e["number"]) for s in meta["seasons"] for e in s["episodes"]
        if _aired(e, today) and (
            s["number"] in seasons or (follow.future and s["number"] > 0 and e["air_date"] >= since)
        )
    }


def refresh_progress(db, follow, meta):
    """Met à jour l'avancement et renvoie les épisodes encore à trouver."""
    wanted = wanted_episodes(meta, follow)
    missing = wanted - owned_episodes(library_index(db), meta) - sent_episodes(db, follow.series_id)
    follow.wanted, follow.have = len(wanted), len(wanted) - len(missing)
    return missing


def send_release(db, series_id, release, url):
    added = transmission.add_url(url, settings.transmission_series_download_dir or None)
    info = added.get("torrent-added") or added.get("torrent-duplicate") or {}
    db.add(SeriesDownload(
        series_id=series_id, title=release["title"], label=release["label"],
        episodes=json.dumps(release["episodes"]), transmission_hash=info.get("hashString"),
    ))
    db.commit()  # tout de suite : un échec ultérieur ne doit pas provoquer un second envoi
    return info


def pick_releases(rows, missing, finished):
    """Choisit les releases conformes, de la plus couvrante à la plus petite, sans doublonner le stock."""
    missing, picks = set(missing), []
    candidates = [r for r in rows if r["accepted"] and r["download_url"]]
    while missing and candidates:
        usable = []
        for r in candidates:
            covered = set(r["episodes"])
            gain = covered & missing
            if not gain or len(gain) < 0.6 * len(covered):
                continue
            if r["scope"] != "episode" and not {s for s, _ in covered} <= finished:
                continue
            usable.append((len(gain), r["score"], r["seeders"], r))
        if not usable:
            break
        best = max(usable, key=lambda x: x[:3])[3]
        picks.append(best)
        candidates.remove(best)
        missing -= set(best["episodes"])
    return picks, missing


_follow_lock = threading.Lock()


def _check_follow(db, follow_id):
    follow = db.get(SeriesFollow, follow_id)
    if not follow or follow.status == "PAUSED":
        return
    series = db.get(Series, follow.series_id)
    meta = series_meta(series.tmdb_id)
    missing = refresh_progress(db, follow, meta)
    db.commit()
    # Sans bibliothèque lisible, tout paraîtrait manquant et serait retéléchargé.
    readable = Path(settings.series_library_path).is_dir()
    found, errors = 0, []

    def handle(season=None, episode=None):
        nonlocal missing, found
        target = missing if season is None else {e for e in missing if e[0] == season}
        if episode is not None:
            target = {(season, episode)} & missing
        try:
            rows = search_releases(meta, season, episode)
        except Exception as e:
            errors.append(str(e) if isinstance(e, RuntimeError) else "C411 n'a pas répondu")
            return
        for r in pick_releases(rows, target, finished)[0]:
            # Le suivi a pu être modifié depuis l'interface pendant la recherche.
            db.expire_all()
            current = db.query(SeriesFollow).filter_by(id=follow_id).first()
            if not current or current.status == "PAUSED":
                raise InterruptedError
            if current.auto_download and readable:
                try:
                    send_release(db, current.series_id, r, r["download_url"])
                except Exception as e:
                    db.rollback()
                    print("[series transmission]", type(e).__name__)
                    errors.append("Envoi à Transmission impossible")
                    return
            else:
                found += 1
            missing -= set(r["episodes"])

    finished = finished_seasons(meta)
    aired = {s for s, _ in aired_episodes(meta) if s > 0}
    try:
        everything = {e for e in aired_episodes(meta) if e[0] > 0}
        if len(aired) > 1 and everything <= missing and aired <= finished:
            handle()
        for season in sorted({s for s, _ in missing}):
            handle(season)
            rest = sorted(e for e in missing if e[0] == season)
            if 0 < len(rest) <= 6:
                for _, number in rest:
                    if (season, number) in missing:
                        handle(season, number)
    except InterruptedError:
        return
    db.expire_all()
    follow = db.query(SeriesFollow).filter_by(id=follow_id).first()
    if not follow or follow.status == "PAUSED":
        return
    refresh_progress(db, follow, meta)
    follow.status = "FOUND" if found else "WAITING"
    note = errors[0] if errors else None
    if follow.auto_download and not readable:
        note = "Bibliothèque séries introuvable : téléchargement auto suspendu"
    follow.note = note
    follow.last_checked_at = datetime.utcnow()
    db.commit()


def process_follows(only=None):
    with _follow_lock:
        db = SessionLocal()
        try:
            ids = [only] if only else [f.id for f in db.query(SeriesFollow).all()]
            for follow_id in ids:
                try:
                    _check_follow(db, follow_id)
                except Exception as e:
                    db.rollback()
                    print("[series]", follow_id, type(e).__name__, e)
        finally:
            db.close()


def series_download_labels(db, finished_hashes):
    """Libellés des torrents de séries, pour la liste commune des téléchargements."""
    labels, dirty = {}, False
    for d in db.query(SeriesDownload).filter(SeriesDownload.status != "COMPLETED").all():
        if d.transmission_hash in finished_hashes:
            d.status, dirty = "COMPLETED", True
            continue
        s = db.get(Series, d.series_id)
        labels[d.transmission_hash] = f"{s.title} · {d.label}" if s else d.label
    if dirty:
        db.commit()
    return labels


def serialize_follow(f, s):
    return {
        "id": f.id, "tmdb_id": s.tmdb_id, "title": s.title, "year": s.year, "poster_path": s.poster_path,
        "seasons": json.loads(f.seasons or "[]"), "future": bool(f.future), "auto_download": bool(f.auto_download),
        "status": f.status, "note": f.note, "have": f.have or 0, "wanted": f.wanted or 0,
    }


# ---------- Découverte ----------

_DISCOVERY_TTL, _REFRESH_TTL = 20 * 60, 90
_discovery_cache = {}
_discovery_lock = threading.Lock()
# Sous-catégories internes de C411 (Film = 6). Vérifiées par le nom des torrents reçus, sinon repli Torznab.
_C411_SERIES_SUBCATEGORIES = (7, 2)
_BROWSE_PAGES = {1: 3, 7: 8, 30: 12}


def _popular_torrents(days):
    rows = []
    for sub in _C411_SERIES_SUBCATEGORIES:
        try:
            rows += c411_top_films(c411_period_name(days), pages=2, per_page=50, subcategory=sub)
        except Exception as e:
            print("[series popularité]", type(e).__name__)
            break
    if sum(1 for r in rows if parse_series_name(r["title"])) >= 5:
        return rows
    since = datetime.now(timezone.utc) - timedelta(days=days)
    return c411_browse_movies(pages=_BROWSE_PAGES[days], since=since, categories="5000,5070")


def _popular(days, limit):
    groups = {}
    for row in _popular_torrents(days):
        parsed = parse_series_name(row["title"])
        if not parsed or not parsed["title"]:
            continue
        g = groups.setdefault(_compact_title(parsed["title"]), {"title": parsed["title"], "grabs": 0, "tmdb_id": None})
        g["grabs"] = max(g["grabs"], int(row.get("grabs") or 0))
        g["tmdb_id"] = g["tmdb_id"] or row.get("tmdb_id")
    ranked = sorted((g for g in groups.values() if g["grabs"] > 0), key=lambda g: g["grabs"], reverse=True)

    def resolve(g):
        try:
            hits = tmdb_search_series(g["title"])
        except Exception:
            return None
        hit = next((h for h in hits if h["tmdb_id"] == g["tmdb_id"]), None)
        hit = hit or next((h for h in hits if title_matches(h, g["title"])), None) or (hits[0] if hits else None)
        return {**hit, "c411_grabs": g["grabs"]} if hit else None

    with ThreadPoolExecutor(max_workers=4) as pool:
        resolved = list(pool.map(resolve, ranked[:limit * 2]))
    out = {}
    for x in resolved:
        if x:
            out.setdefault(x["tmdb_id"], x)
    return list(out.values())


def _new_series(cfg, limit):
    today, out = date.today(), []
    for page in range(1, 4):
        data = _tmdb("/discover/tv", **{
            "first_air_date.gte": (today - timedelta(days=int(cfg["released_days"]))).isoformat(),
            "first_air_date.lte": (today + timedelta(days=int(cfg["upcoming_days"]))).isoformat(),
            # Infos, téléréalité, feuilletons quotidiens et talk-shows noient le reste.
            "without_genres": "10763,10764,10766,10767",
            "sort_by": "popularity.desc", "include_adult": "false", "page": page,
        })
        rows = data.get("results") or []
        out += [_tmdb_row(x) for x in rows if x.get("poster_path")]
        if len(rows) < 20 or len(out) >= limit * 2:
            break
    return out


def _cached(key, refresh, build):
    hit = _discovery_cache.get(key)
    if hit and time.monotonic() - hit[0] < (_REFRESH_TTL if refresh else _DISCOVERY_TTL):
        return hit[1]
    data = build()
    _discovery_cache[key] = (time.monotonic(), data)
    return data


# ---------- Routes ----------

class FollowIn(BaseModel):
    seasons: list[int] = []
    future: bool = True
    auto_download: bool = False
    paused: bool = False


def _meta_or_error(tmdb_id):
    try:
        return series_meta(tmdb_id)
    except RuntimeError as e:
        raise HTTPException(502, str(e))
    except requests.RequestException:
        raise HTTPException(502, "TMDB n'a pas répondu")


def _search_or_error(meta, season, episode):
    try:
        return search_releases(meta, season, episode)
    except RuntimeError as e:
        raise HTTPException(502, str(e))
    except Exception as e:
        print("[series c411]", type(e).__name__)
        raise HTTPException(502, "C411 n'a pas répondu")


def _followed(db):
    return {s.tmdb_id: f for f, s in db.query(SeriesFollow, Series).join(Series, Series.id == SeriesFollow.series_id).all()}


@router.get("/search")
def search(q: str, db: Session = Depends(get_db)):
    q = (q or "").strip()
    if not q:
        return {"results": [], "message": "Saisissez un titre à rechercher."}
    try:
        rows = tmdb_search_series(q)
    except RuntimeError as e:
        raise HTTPException(502, str(e))
    except requests.RequestException:
        raise HTTPException(502, "TMDB n'a pas répondu")
    index, followed = library_index(db), _followed(db)
    results = [{**x, "owned": bool(owned_episodes(index, x)), "followed": x["tmdb_id"] in followed} for x in rows]
    return {"results": results, "message": None if results else "Aucune série trouvée sur TMDB."}


@router.get("/discovery")
def discovery(days: int = 7, refresh: bool = False, db: Session = Depends(get_db)):
    days = normalize_popularity_days(days)
    cfg = load_discovery_settings(db)
    limit = int(cfg["max_results"])
    ignored = {r.tmdb_id for r in db.query(SeriesIgnore).all()}
    index, followed = library_index(db), _followed(db)
    db.commit()
    out, errors = {}, []
    with _discovery_lock:
        for name, key, build in (
            ("populaires", ("pop", days, limit), lambda: _popular(days, limit)),
            ("nouvelles", ("new", limit, cfg["released_days"], cfg["upcoming_days"]), lambda: _new_series(cfg, limit)),
        ):
            try:
                rows = _cached(key, refresh, build)
            except Exception as e:
                print("[series découverte]", name, type(e).__name__)
                errors.append(str(e) if isinstance(e, RuntimeError)
                              else ("C411" if name == "populaires" else "TMDB") + " n'a pas répondu")
                rows = []
            rows = [x for x in rows if x["tmdb_id"] not in ignored and x["tmdb_id"] not in followed]
            out[name] = [{**x, "owned": bool(owned_episodes(index, x))} for x in rows[:limit]]
    return {**out, "error": " · ".join(dict.fromkeys(errors)) or None}


@router.get("/calendar")
def calendar(db: Session = Depends(get_db)):
    today = date.today()
    end = today + timedelta(days=int(load_discovery_settings(db)["upcoming_days"]))
    ids = [tid for tid, f in _followed(db).items() if f.status != "PAUSED"]
    db.commit()

    def load(tmdb_id):
        try:
            return series_meta(tmdb_id)
        except Exception as e:
            print("[series calendrier]", tmdb_id, type(e).__name__)
            return None

    with ThreadPoolExecutor(max_workers=4) as pool:
        metas = [m for m in pool.map(load, ids) if m]
    items = [
        {"tmdb_id": m["tmdb_id"], "title": m["title"], "poster_path": m["poster_path"], "season": s["number"],
         "episode": e["number"], "episode_title": e["title"], "air_date": e["air_date"]}
        for m in metas for s in m["seasons"] for e in s["episodes"]
        if e["air_date"] and today.isoformat() <= e["air_date"] <= end.isoformat()
    ]
    items.sort(key=lambda x: (x["air_date"], x["title"], x["season"], x["episode"]))
    return {"items": items[:80]}


@router.get("/follows")
def follows(db: Session = Depends(get_db)):
    rows = db.query(SeriesFollow, Series).join(Series, Series.id == SeriesFollow.series_id).order_by(Series.title).all()
    return {"items": [serialize_follow(f, s) for f, s in rows]}


@router.post("/releases/{release_id}/download")
def download(release_id: int, force: bool = False, db: Session = Depends(get_db)):
    rel = db.get(SeriesRelease, release_id)
    if not rel:
        raise HTTPException(404, "Release introuvable")
    series = db.get(Series, rel.series_id)
    tmdb_id, series_id, infohash, season, episode = series.tmdb_id, series.id, rel.infohash, rel.season, rel.episode
    db.commit()
    meta = _meta_or_error(tmdb_id)
    hit = _last_results.get(infohash) if _private_url(infohash) else None
    if not hit or hit[0] != tmdb_id:
        fresh = next((r for r in _search_or_error(meta, season, episode) if r["infohash"] == infohash), None)
        hit = (tmdb_id, fresh) if fresh else None
    if not hit or not hit[1]["download_url"]:
        raise HTTPException(409, "Release plus disponible")
    release = hit[1]
    if not release["tmdb_match"] and not (force and settings.show_force_title_mismatch):
        raise HTTPException(409, f"Release non conforme: {release['rejection_reason']}")
    if not release["accepted"] and not force:
        raise HTTPException(409, f"Release non conforme: {release['rejection_reason']}")
    try:
        info = send_release(db, series_id, release, release["download_url"])
    except Exception as e:
        db.rollback()
        print("[series transmission]", type(e).__name__)
        raise HTTPException(502, "Impossible d'ajouter à Transmission")
    follow = db.query(SeriesFollow).filter_by(series_id=series_id).first()
    if follow:
        missing = refresh_progress(db, follow, meta)
        if not missing and follow.status == "FOUND":
            follow.status = "WAITING"
        db.commit()
    return {"ok": True, "transmission": info}


_last_results = {}  # infohash -> (tmdb_id, release notée), même durée de vie que _urls


@router.get("/{tmdb_id}")
def detail(tmdb_id: int, db: Session = Depends(get_db)):
    meta = _meta_or_error(tmdb_id)
    series = db.query(Series).filter_by(tmdb_id=tmdb_id).first()
    follow = db.query(SeriesFollow).filter_by(series_id=series.id).first() if series else None
    owned = owned_episodes(library_index(db), meta)
    sent = sent_episodes(db, series.id) if series else set()
    today = date.today()

    def state(season, episode):
        key = (season, episode["number"])
        if key in owned:
            return "owned"
        if key in sent:
            return "sent"
        return "missing" if _aired(episode, today) else "upcoming"

    return {
        **{k: v for k, v in meta.items() if k not in ("alt_titles", "countries")},
        "seasons": [
            {"number": s["number"], "name": s["name"], "year": s["year"],
             "episodes": [{**e, "state": state(s["number"], e)} for e in s["episodes"]]}
            for s in meta["seasons"]
        ],
        "owned": bool(owned),
        "plex_url": plex_search_url(meta["title"]) if owned else None,
        "follow": serialize_follow(follow, series) if follow else None,
    }


@router.get("/{tmdb_id}/releases")
def releases(tmdb_id: int, season: int | None = None, episode: int | None = None, db: Session = Depends(get_db)):
    if episode is not None and season is None:
        raise HTTPException(400, "Précisez la saison de l'épisode")
    meta = _meta_or_error(tmdb_id)
    found = _search_or_error(meta, season, episode)
    for key in [k for k in list(_last_results) if not _private_url(k)]:
        _last_results.pop(key, None)
    series = ensure_series(db, meta)
    known = {r.infohash: r for r in db.query(SeriesRelease).filter_by(series_id=series.id).all()}
    out = []
    for r in found:
        if not r["infohash"]:
            continue
        rel = known.get(r["infohash"])
        if not rel:
            rel = SeriesRelease(series_id=series.id, title=r["title"], infohash=r["infohash"])
            db.add(rel)
        rel.season, rel.episode = season, episode
        db.flush()
        _last_results[r["infohash"]] = (tmdb_id, r)
        out.append({"id": rel.id, **{k: v for k, v in r.items() if k not in ("download_url", "episodes")}})
    db.commit()
    return {"results": out, "message": None if out else "Aucune release trouvée sur C411."}


@router.put("/{tmdb_id}/follow")
def follow_series(tmdb_id: int, payload: FollowIn, tasks: BackgroundTasks, db: Session = Depends(get_db)):
    meta = _meta_or_error(tmdb_id)
    known = {s["number"] for s in meta["seasons"]}
    seasons = sorted(set(payload.seasons))
    if not set(seasons) <= known:
        raise HTTPException(400, "Saison inconnue sur TMDB")
    if not seasons and not payload.future:
        raise HTTPException(400, "Choisissez au moins une saison ou les futurs épisodes")
    series = ensure_series(db, meta)
    f = db.query(SeriesFollow).filter_by(series_id=series.id).first()
    if not f:
        f = SeriesFollow(series_id=series.id, created_at=datetime.utcnow())
        db.add(f)
    elif payload.future and not f.future:
        f.created_at = datetime.utcnow()  # « futurs » compte à partir de l'activation
    f.seasons, f.future, f.auto_download = json.dumps(seasons), payload.future, payload.auto_download
    f.status, f.note = "PAUSED" if payload.paused else "WAITING", None
    missing = refresh_progress(db, f, meta)
    db.commit()
    if missing and not payload.paused:
        tasks.add_task(process_follows, f.id)
    return {"ok": True, "item": serialize_follow(f, series)}


@router.delete("/{tmdb_id}/follow")
def unfollow(tmdb_id: int, db: Session = Depends(get_db)):
    f = _followed(db).get(tmdb_id)
    if not f:
        raise HTTPException(404, "Série non suivie")
    db.delete(f)
    db.commit()
    return {"ok": True}


@router.post("/{tmdb_id}/ignore")
def ignore(tmdb_id: int, db: Session = Depends(get_db)):
    if not db.get(SeriesIgnore, tmdb_id):
        db.add(SeriesIgnore(tmdb_id=tmdb_id))
        db.commit()
    return {"ok": True}
