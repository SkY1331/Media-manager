"""python -m unittest discover -s tests (depuis backend/)"""
import asyncio
import json
import shutil
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path[:0] = [str(Path(__file__).parent), str(Path(__file__).parent.parent)]
import fakes  # noqa: E402
from fakes import MOVIES, SERIES, TORRENTS  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402

from app import db as D, library, main, series, services  # noqa: E402
from app.config import settings  # noqa: E402

TAG = "MULTI.1080p.WEB-DL.H265-GRP"


class Base(unittest.TestCase):
    def setUp(self):
        for folder in (MOVIES, SERIES):
            shutil.rmtree(folder, ignore_errors=True)
            folder.mkdir()
        self.db = D.SessionLocal()
        for table in reversed(D.Base.metadata.sorted_tables):
            self.db.execute(table.delete())
        self.db.commit()
        TORRENTS.clear()
        series._meta_cache.clear(), series._discovery_cache.clear(), series._urls.clear(), series._last_results.clear()
        self.sent = []

        def add(url, download_dir=None):
            self.sent.append((url, download_dir))
            return {"torrent-added": {"hashString": f"h{len(self.sent)}"}}

        for target, name, value in ((series, "_tmdb", fakes.tmdb), (series, "c411_query", fakes.c411),
                                    (services.transmission, "add_url", add)):
            p = patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.db.close)
        self.api = TestClient(main.app)  # sans « with » : pas de boucles automatiques

    def file(self, root, path):
        p = root / path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x")

    def names(self):
        return [d.label for d in self.db.query(D.SeriesDownload).all()]


class Parsing(unittest.TestCase):
    def check(self, name, title, scope, seasons, episodes=None):
        p = series.parse_series_name(name)
        self.assertIsNotNone(p, name)
        self.assertEqual((p["title"], p["scope"], p["seasons"]), (title, scope, seasons), name)
        if episodes is not None:
            self.assertEqual([e for _, e in p["episodes"]], episodes, name)

    def test_names(self):
        self.check(f"Severance.S01E02.{TAG}", "Severance", "episode", [1], [2])
        self.check("Severance.S01E02-1080p.x265", "Severance", "episode", [1], [2])
        self.check("Severance.S01E01E02.x265", "Severance", "episode", [1], [1, 2])
        self.check("Severance.S01E01-E04.x265", "Severance", "episode", [1], [1, 2, 3, 4])
        self.check("Severance.S01E01-04.x265", "Severance", "episode", [1], [1, 2, 3, 4])
        self.check("Severance 1x05 x265", "Severance", "episode", [1], [5])
        self.check("Severance Saison 1 Episode 5", "Severance", "episode", [1], [5])
        self.check(f"Severance.S02.{TAG}", "Severance", "season", [2])
        self.check("Severance.S02-1080p.x265", "Severance", "season", [2])
        self.check("Severance.S01-S03.1080p", "Severance", "seasons", [1, 2, 3])
        self.check("Severance.S01.S02.1080p", "Severance", "seasons", [1, 2])
        self.check("Kaamelott Saison 1 à 6 1080p", "Kaamelott", "seasons", [1, 2, 3, 4, 5, 6])
        self.check("Kaamelott.INTÉGRALE.1080p", "Kaamelott", "complete", [])
        self.check("Doctor.Who.2005.S01.1080p", "Doctor Who", "season", [1])
        self.check("1923.S01E01.1080p", "1923", "episode", [1], [1])
        self.assertIsNone(series.parse_series_name("Inception.2010.MULTI.1080p.x265-GRP"))

    def test_movies(self):
        for name, title, year in [
            ("2001.A.Space.Odyssey.1968.1080p.mkv", "2001 A Space Odyssey", 1968), ("1917.2019.1080p.mkv", "1917", 2019),
            ("1917.mkv", "1917", None), ("Blade.Runner.2049.2017.x265.mkv", "Blade Runner 2049", 2017),
            ("Inception (2010) {tmdb-27205}.mkv", "Inception", 2010), ("Dune.2021.MULTI.x265-2020.mkv", "Dune", 2021),
        ]:
            self.assertEqual(library.parse_name(name)[:2], (title, year), name)


class Fixes(Base):
    def test_accents(self):
        self.file(MOVIES, "Le.Fabuleux.Destin.d.Amelie.Poulain.2001.MULTI.mkv")
        library.scan(self.db)
        self.assertTrue(library.local_matches(self.db, "Le Fabuleux Destin d'Amélie Poulain", None, 2001))
        self.assertFalse(library.local_matches(self.db, "Autre", None, 2001))

    def test_empty_mount_keeps_stock(self):
        self.file(MOVIES, "Dune.2021.mkv")
        self.file(SERIES, "Severance/Severance.S01E01.mkv")
        main.scan_all(self.db)
        shutil.rmtree(MOVIES)
        (SERIES / "Severance/Severance.S01E01.mkv").unlink()
        out = main.scan_all(self.db)
        self.assertIn("error", out["movies"])
        self.assertIn("error", out["series"])
        self.assertEqual((self.db.query(D.LibraryFile).count(), self.db.query(D.EpisodeFile).count()), (1, 1))

    def test_wishlist_failure_does_not_resend(self):
        for i, title in enumerate("AB", 1):
            self.db.add(D.Movie(id=i, tmdb_id=i, title=title, year=2020))
            self.db.flush()
            self.db.add(D.Wishlist(movie_id=i, auto_download=True))
        self.db.commit()

        def search(title, *a, **k):
            if title == "B":
                raise RuntimeError("C411")
            return [dict(title="A.2020.MULTI.1080p-X", size_bytes=1, seeders=9, leechers=0, score=1, accepted=True,
                         tmdb_match=True, infohash="aa", download_url="http://x")]
        with patch.object(main, "c411_search", search):
            main.process_wishlist()
            main.process_wishlist()
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.db.query(D.Download).count(), 1)

    def test_loop_does_not_block(self):
        async def go():
            with patch.object(main, "run_scan", lambda: time.sleep(.5)):
                task = asyncio.create_task(main.wishlist_loop())
                start = time.monotonic()
                await asyncio.sleep(.01)
                elapsed = time.monotonic() - start
                task.cancel()
                return elapsed
        self.assertLess(asyncio.run(go()), .3)

    def test_settings_survive_restart(self):
        before = settings.quality_max_size_gb
        self.addCleanup(setattr, settings, "quality_max_size_gb", before)
        self.api.put("/api/settings/grab-download", json={"quality_max_size_gb": 12, "quality_min_seeders": settings.quality_min_seeders})
        self.assertEqual(json.loads(self.db.get(D.AppSetting, "grab_download").value), {"quality_max_size_gb": 12})
        settings.quality_max_size_gb = before
        main.apply_grab_settings(self.db)
        self.assertEqual(settings.quality_max_size_gb, 12)

    def test_c411_json_falls_back(self):
        calls = []

        def get(url, params=None):
            calls.append(url)
            if "/api/api/" in url:
                e = services.requests.HTTPError()
                e.response = type("R", (), {"status_code": 404})()
                raise e
            return {"data": []}
        with patch.object(services, "_c411_json_get", get), patch.object(services, "_c411_json_root", None):
            services.c411_json("/api/torrents/x")
            services.c411_json("/api/torrents/x")
        self.assertEqual(calls, ["https://c411.org/api/api/torrents/x"] + ["https://c411.org/api/torrents/x"] * 2)


class SeriesFlow(Base):
    def follow(self, tmdb_id, **body):
        r = self.api.put(f"/api/series/{tmdb_id}/follow", json={"seasons": [], "future": False, "auto_download": True, **body})
        self.assertEqual(r.status_code, 200, r.text)
        return next(x for x in self.api.get("/api/series/follows").json()["items"] if x["tmdb_id"] == tmdb_id)

    def test_library_states(self):
        self.file(SERIES, "Severance (2022)/Season 01/Severance - S01E01.mkv")
        self.file(SERIES, "Rupture/Saison 1/02 - Demi boucle.mkv")
        self.file(SERIES, "Autre {tmdb-10}/S01E03.mkv")
        self.file(SERIES, "The Office/S01E04.mkv")
        self.assertEqual(series.scan_series(self.db)["added"], 4)
        d = self.api.get("/api/series/10").json()
        states = {s["number"]: [e["state"] for e in s["episodes"]] for s in d["seasons"]}
        self.assertEqual(states[1], ["owned", "owned", "owned", "missing"])
        self.assertEqual(states[2], ["missing", "missing", "upcoming", "upcoming"])
        self.assertEqual(series.scan_series(self.db)["unchanged"], 4)

    def test_real_file_names(self):
        for path, episodes, titles in [
            ("Band of Brothers (2001) MULTi [1080p]/Band of Brothers E01 (Currahee).mkv", [[-1, 1]], {"Band of Brothers"}),
            ("Bref - Intégrale/Bref - Episode 82 - Bref.mkv", [[-1, 82]], {"Bref"}),
            ("En Therapie - Saison 2/En thérapie - Saison 2 (9-35)_Arte_2022_04_14.mp4", [[2, 9]], {"En Therapie"}),
            ("L'attaque des titans Saison 1 Complete FR/UBT-L.Attaque.VOL04.ep25.FINAL.avi", [[1, 25]], {"L'attaque des titans"}),
            ("Rome/Season 2/Rome S0210.mkv", [[2, 10]], {"Rome"}),
            ("S01 - Never Have I Ever/S01E01 Pilote.mkv", [[1, 1]], {"Never Have I Ever"}),
            ("[SR-71] Naruto integrale [1080p]/Saison 2/Naruto - 36 VF [1080p][X265].mkv", [[2, 36]], {"Naruto"}),
            ("Game Of Thrones (2011-2019)/S01E01.mkv", [[1, 1]], {"Game Of Thrones"}),
        ]:
            info = series.parse_episode_file(SERIES / path, SERIES)
            self.assertIsNotNone(info, path)
            self.assertEqual(json.loads(info["episodes"]), episodes, path)
            self.assertLessEqual(titles, {info["title"], info["folder_title"]}, path)
        for path in ("Conan - Films/Conan.Film.01.1080p.mkv", "Bref/Bref..mkv", "Serge/Bloques #105 - Les aventures.mp4"):
            self.assertIsNone(series.parse_episode_file(SERIES / path, SERIES), path)

    def test_continuous_numbering(self):
        self.file(SERIES, "Finie/Finie E01.mkv")
        self.file(SERIES, "Finie/Finie E03.mkv")
        series.scan_series(self.db)
        owned = series.owned_episodes(series.library_index(self.db), series.series_meta(20))
        self.assertEqual(owned, {(1, 1), (2, 1)})
        for season, numbers in ((1, (1, 2)), (2, (36, 37)), (3, (1, 2))):
            for n in numbers:
                self.file(SERIES, f"Naruto/Saison {season}/Naruto - {n:02d} VF.mkv")
        series.scan_series(self.db)
        found = {tuple(json.loads(f.episodes)[0]) for f in self.db.query(D.EpisodeFile).all() if f.folder_title == "Naruto"}
        self.assertEqual(found, {(1, 1), (1, 2), (-1, 36), (-1, 37), (3, 1), (3, 2)})

    def test_release_checks(self):
        TORRENTS.extend([(f"Severance.S01.{TAG}", 11, 9), (f"Severance.S01.REPACK.{TAG}", 13, 9), (f"Autre.Serie.S01.{TAG}", 5, 9),
                         (f"Severance.S01E01.{TAG}", 2, 9), (f"Severance.S01E02.FRENCH.1080p.x265-A", 2, 9), (f"Severance.S02E01.{TAG}", 2, 9)])
        r = self.api.get("/api/series/10/releases?season=1")
        self.assertNotIn("apikey", r.text)
        rows = {x["title"]: x for x in r.json()["results"]}
        self.assertEqual(len(rows), 5)
        self.assertTrue(rows[f"Severance.S01.{TAG}"]["accepted"])
        self.assertIn("> 12 Go", rows[f"Severance.S01.REPACK.{TAG}"]["rejection_reason"])
        self.assertFalse(rows[f"Autre.Serie.S01.{TAG}"]["tmdb_match"])
        self.assertIn("MULTI", rows["Severance.S01E02.FRENCH.1080p.x265-A"]["rejection_reason"])
        self.assertEqual({x["label"] for x in self.api.get("/api/series/10/releases?season=1&episode=1").json()["results"]
                          if x["tmdb_match"]}, {"S01E01", "Saison 1"})

    def test_non_latin_titles(self):
        meta = {"tmdb_id": 1, "title": "Le Problème à 3 corps", "original_title": "3 Body Problem", "alt_titles": ["3体"]}
        self.assertFalse(series.title_matches(meta, "3"))
        self.assertTrue(series.title_matches(meta, "3 Body Problem"))
        self.assertTrue(series.title_matches({"tmdb_id": 2, "title": "3%"}, "3"))
        self.assertTrue(series.title_matches({"tmdb_id": 3, "title": "Cœur Été"}, "Coeur Ete"))

    def test_country_suffix(self):
        meta = series.series_meta(30)
        self.assertTrue(series.title_matches(meta, "The Office US"))
        self.assertFalse(series.title_matches(meta, "The Office UK"))
        self.assertFalse(series.title_matches(meta, "The Office", 2001))

    def test_manual_download(self):
        TORRENTS.append((f"Severance.S01.FRENCH.1080p.x265-A", 4, 9))
        rel = self.api.get("/api/series/10/releases?season=1").json()["results"][0]
        self.assertEqual(self.api.post(f"/api/series/releases/{rel['id']}/download").status_code, 409)
        series._urls.clear()  # URL privée expirée : nouvelle recherche
        with patch.object(settings, "transmission_series_download_dir", "/tv"):
            self.assertEqual(self.api.post(f"/api/series/releases/{rel['id']}/download?force=true").status_code, 200)
        self.assertEqual(self.sent[0][1], "/tv")
        torrent = dict(id=1, hashString="h1", name="x", percentDone=.5, status=4, leftUntilDone=5)
        with patch.object(services.transmission, "list", lambda: [torrent]):
            self.assertEqual(self.api.get("/api/downloads").json()["items"][0]["title"], "Rupture · Saison 1")
        with patch.object(services.transmission, "list", lambda: [{**torrent, "percentDone": 1, "status": 6}]):
            self.assertEqual(self.api.get("/api/downloads").json()["items"], [])

    def test_auto_prefers_pack_and_never_resends(self):
        TORRENTS.extend([(f"Severance.S01E0{i}.{TAG}", 2, 50) for i in range(1, 5)] + [(f"Severance.S01.{TAG}", 8, 5)])
        f = self.follow(10, seasons=[1])
        self.assertEqual(self.names(), ["Saison 1"])
        self.assertEqual((f["have"], f["wanted"]), (4, 4))
        series.process_follows()
        self.assertEqual(len(self.sent), 1)

    def test_running_season_uses_episodes(self):
        TORRENTS.extend([(f"Severance.S02.{TAG}", 5, 50), (f"Severance.S02E01.{TAG}", 2, 5), (f"Severance.S02E02.{TAG}", 2, 5)])
        self.follow(10, seasons=[2])
        self.assertEqual(sorted(self.names()), ["S02E01", "S02E02"])

    def test_owned_episodes_avoid_pack(self):
        for i in (1, 2, 3):
            self.file(SERIES, f"Severance/Severance.S01E0{i}.mkv")
        series.scan_series(self.db)
        TORRENTS.extend([(f"Severance.S01.{TAG}", 8, 50), (f"Severance.S01E04.{TAG}", 2, 5)])
        self.follow(10, seasons=[1])
        self.assertEqual(self.names(), ["S01E04"])

    def test_complete_pack(self):
        TORRENTS.extend([(f"Finished.Show.INTEGRALE.{TAG}", 10, 5), (f"Finished.Show.S01.{TAG}", 5, 50), (f"Finished.Show.S02.{TAG}", 5, 50)])
        self.follow(20, seasons=[1, 2])
        self.assertEqual(self.names(), ["Intégrale"])

    def test_future_only(self):
        TORRENTS.append((f"Severance.S02E02.{TAG}", 2, 5))
        f = self.follow(10, future=True)
        self.assertEqual((f["wanted"], self.sent), (0, []))
        row = self.db.query(D.SeriesFollow).one()
        row.created_at = row.created_at.replace(year=2000)
        row.seasons = "[]"
        self.db.commit()
        series.process_follows()
        self.assertEqual(self.names(), ["S02E02"])

    def test_without_auto_or_library_nothing_is_sent(self):
        TORRENTS.append((f"Severance.S01.{TAG}", 8, 5))
        self.assertEqual(self.follow(10, seasons=[1], auto_download=False)["status"], "FOUND")
        shutil.rmtree(SERIES)
        self.assertIn("suspendu", self.follow(10, seasons=[1])["note"])
        self.assertEqual(self.sent, [])

    def test_partial_failure_keeps_sent(self):
        TORRENTS.extend([(f"Severance.S02E01.{TAG}", 2, 5), (f"Severance.S02E02.{TAG}", 2, 5)])
        real, calls = services.transmission.add_url, []

        def flaky(*a, **k):
            calls.append(a)
            if len(calls) > 1 and len(calls) < 5:
                raise RuntimeError("down")
            return real(*a, **k)
        with patch.object(services.transmission, "add_url", flaky):
            self.assertEqual(self.follow(10, seasons=[2])["note"], "Envoi à Transmission impossible")
        series.process_follows()
        self.assertEqual(sorted(self.names()), ["S02E01", "S02E02"])

    def test_discovery_calendar_search(self):
        TORRENTS.extend([(f"Severance.S02E0{i}.{TAG}", 2, 5) for i in range(1, 3)] + [(f"Finished.Show.S01.{TAG}", 5, 50)])
        top = [{"title": t[0], "grabs": 10 + i, "infohash": str(i)} for i, t in enumerate(TORRENTS)] * 2
        with patch.object(series, "c411_top_films", lambda *a, **k: top):
            d = self.api.get("/api/series/discovery?days=7").json()
            self.assertEqual([x["title"] for x in d["populaires"]], ["Finie", "Rupture"])
            self.assertIsNone(d["error"])
            self.follow(10, future=True, auto_download=False)
            self.api.post("/api/series/20/ignore")
            self.assertEqual(self.api.get("/api/series/discovery?days=7").json()["populaires"], [])
        self.assertEqual([(x["season"], x["episode"]) for x in self.api.get("/api/series/calendar").json()["items"]], [(2, 3), (2, 4)])
        self.assertTrue(self.api.get("/api/series/search?q=rupt").json()["results"][0]["followed"])
        self.assertEqual(self.api.delete("/api/series/10/follow").status_code, 200)
        self.assertEqual(self.api.get("/api/series/calendar").json()["items"], [])


if __name__ == "__main__":
    unittest.main()
