"""TMDB, C411 et Transmission simulés. À importer avant tout module `app`."""
import os
import tempfile
import xml.etree.ElementTree as ET
from datetime import date, timedelta
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="media-manager-test-"))
MOVIES, SERIES = TMP / "movies", TMP / "series"
MOVIES.mkdir()
SERIES.mkdir()
os.environ.update(
    DATABASE_URL=f"sqlite:///{(TMP / 'test.db').as_posix()}", LIBRARY_PATH=str(MOVIES),
    SERIES_LIBRARY_PATH=str(SERIES), TMDB_API_KEY="x", C411_API_KEY="x", C411_REQUEST_DELAY_SECONDS="0",
    AUTH_ENABLE="false", PLEX_URL="", PLEX_TOKEN="",
)

GB = 1024 ** 3


def day(offset):
    return (date.today() + timedelta(days=offset)).isoformat()


def show(tmdb_id, name, original, first, seasons, status="Returning Series", countries=("US",), alt=()):
    return {"id": tmdb_id, "name": name, "original_name": original, "first_air_date": first, "status": status,
            "origin_country": list(countries), "vote_average": 8.4, "vote_count": 1200, "overview": f"Résumé de {name}.",
            "poster_path": None, "alternative_titles": {"results": [{"title": t} for t in alt]}, "_seasons": seasons}


SHOWS = {
    10: show(10, "Rupture", "Severance", "2022-02-18", {
        0: [day(-900)], 1: [day(-800 + i) for i in range(4)], 2: [day(-14), day(-7), day(7), day(14)]}),
    20: show(20, "Finie", "Finished Show", "2010-01-01", {
        1: ["2010-01-01", "2010-01-08"], 2: ["2011-01-01", "2011-01-08"]}, status="Ended"),
    30: show(30, "The Office", "The Office", "2005-03-24", {1: ["2005-03-24"]}, status="Ended"),
}


def tmdb(path, **params):
    if path == "/search/tv":
        q = params["query"].lower()
        return {"results": [s for s in SHOWS.values() if q in s["name"].lower() or q in s["original_name"].lower()]}
    if path == "/discover/tv":
        return {"results": [{**s, "poster_path": "/x.jpg"} for s in SHOWS.values()]}
    s = SHOWS[int(path.rsplit("/", 1)[1])]
    out = {**s, "seasons": [{"season_number": n, "name": f"Saison {n}" if n else "Épisodes spéciaux", "air_date": e[0]}
                            for n, e in s["_seasons"].items()]}
    for n, dates in s["_seasons"].items():
        out[f"season/{n}"] = {"episodes": [
            {"episode_number": i, "name": f"Épisode {i}", "air_date": d} for i, d in enumerate(dates, 1)]}
    return out


TORRENTS = []  # (nom, Go, seeders)


def c411(params):
    rss = ET.Element("rss")
    channel = ET.SubElement(rss, "channel")
    for i, (name, gb, seeders) in enumerate(TORRENTS):
        item = ET.SubElement(channel, "item")
        ET.SubElement(item, "title").text = name
        ET.SubElement(item, "size").text = str(int(gb * GB))
        for k, v in {"seeders": seeders, "peers": seeders + 1, "infohash": f"{abs(hash(name)):040x}"[:40], "grabs": 100 + i}.items():
            ET.SubElement(item, "{http://torznab.com/schemas/2015/feed}attr", name=k, value=str(v))
        ET.SubElement(item, "enclosure", url=f"http://c411.test/{i}?apikey=secret")
    return rss
