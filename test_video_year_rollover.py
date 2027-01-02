"""Offline regression tests for video rankings at UTC year rollover."""
import copy
import json
from datetime import datetime, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import update_trakt_video_trends as trends

DEC31 = datetime(2026, 12, 31, 23, 59, tzinfo=timezone.utc)
JAN1 = datetime(2027, 1, 1, 0, 1, tzinfo=timezone.utc)
JAN2 = datetime(2027, 1, 2, 0, 1, tzinfo=timezone.utc)
ANNUAL = "movies/movies_of_the_year.json"
DIRECT = ("trending", "popular", "top_rated", "most_watched_weekly")


class FrozenDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        return JAN1.astimezone(tz) if tz is not None else JAN1.replace(tzinfo=None)


def timestamp(now):
    return now.isoformat(timespec="seconds").replace("+00:00", "Z")


def movie(item_id, released):
    return trends.Item("movie", f"Movie {item_id}", int(released[:4]),
                       {"tmdb": item_id}, released=released)


class Unavailable:
    def build_media(self, media, now):
        raise RuntimeError("provider unavailable")


class TmdbFixtureClient:
    """Supply TMDB-shaped results without requests or credentials."""
    def __init__(self, include_january=True):
        self.include_january = include_january

    def get(self, path, params):
        if "/tv/" in path or path.startswith("/tv/"):
            return {"results": [{"id": 101, "name": "Series", "first_air_date": "2026-09-10"}],
                    "total_pages": 1}
        rows = [{"id": 1, "title": "Prior year", "release_date": "2026-08-01"},
                {"id": 3, "title": "Future", "release_date": "2027-01-02"},
                {"id": 4, "title": "Missing date"}]
        if self.include_january:
            rows.insert(1, {"id": 2, "title": "Current year", "release_date": "2027-01-01"})
        return {"results": rows, "total_pages": 1}


def seed(output):
    previous = {}
    for media, folder in (("movie", "movies"), ("show", "series")):
        for section in DIRECT:
            previous[f"{folder}/{section}.json"] = trends.document(
                media, section, [], timestamp(DEC31), "tmdb_official_fixture", provider="tmdb")
        previous[f"{folder}/new_releases.json"] = trends.document(
            media, "new_releases", [], timestamp(DEC31), "new_releases_fixture")
    previous[ANNUAL] = trends.document("movie", "movies_of_the_year", [movie(1, "2026-08-01")],
                                      timestamp(DEC31), "movies_of_the_year_v1")
    previous["series/shows_of_the_moment.json"] = trends.document(
        "show", "shows_of_the_moment", [], timestamp(DEC31), "shows_of_the_moment_v1")
    previous["index.json"] = trends._index_for(
        previous, {"movie": "tmdb", "show": "tmdb"},
        {"movie": "success", "show": "success"}, timestamp(DEC31), {})
    trends.publish(previous, output)
    return previous


class YearRolloverTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.output = Path(self.tmp.name) / "video"
        self.previous = seed(self.output)
        self.primary = Unavailable()

    def generate(self, now, include_january=True):
        return trends.generate_with_fallback(self.primary,
            trends.TmdbRankingProvider(TmdbFixtureClient(include_january)), self.output, now)

    def test_december_keeps_valid_annual_trakt_cache(self):
        docs, _ = self.generate(DEC31)
        self.assertEqual(docs[ANNUAL], self.previous[ANNUAL])

    def test_january_tmdb_rollover_uses_real_released_films(self):
        docs, report = self.generate(JAN1)
        annual = docs[ANNUAL]
        self.assertEqual([x["ids"]["tmdb"] for x in annual["items"]], [2])
        self.assertEqual([x["rank"] for x in annual["items"]], [1])
        self.assertEqual(annual["provider"], "tmdb")
        self.assertEqual(annual["source"]["endpoint"], "/movie/popular")
        self.assertEqual(annual["generatedAt"], timestamp(JAN1))
        self.assertEqual(annual["itemCount"], 1)
        self.assertEqual(annual["quality"]["included"], 1)
        self.assertEqual(annual["ttlSeconds"], trends.TTL["movies_of_the_year"])
        # The ordinary popularity chart retains all its own data and ranks.
        popular = docs["movies/popular.json"]
        self.assertEqual([x["ids"]["tmdb"] for x in popular["items"]], [1, 2, 3, 4])
        self.assertEqual([x["rank"] for x in popular["items"]], [1, 2, 3, 4])
        self.assertIsNone(popular["items"][-1]["year"])
        self.assertEqual(docs["movies/new_releases.json"], self.previous["movies/new_releases.json"])
        self.assertEqual(docs["series/shows_of_the_moment.json"], self.previous["series/shows_of_the_moment.json"])
        index = docs["index.json"]
        self.assertEqual(index["lastSuccessfulRefreshAt"], timestamp(JAN1))
        self.assertEqual(index["movieSections"], 6)
        self.assertEqual(index["seriesSections"], 6)
        self.assertEqual(index["refreshStatus"], "success")
        self.assertEqual(report["statuses"], {"movie": "success", "show": "success"})
        self.assertEqual(next(x for x in index["movies"] if x["path"] == ANNUAL)["itemCount"], 1)
        trends.publish(docs, self.output)
        self.assertEqual(json.loads((self.output / ANNUAL).read_text()), annual)
        with patch.object(trends, "datetime", FrozenDatetime), patch("sys.argv", ["generator", "--validate-only", "--output-dir", str(self.output)]):
            self.assertEqual(trends.main(), 0)
        # Another day, still on TMDB: the newly released Jan 2 film joins the ranking.
        refreshed, _ = self.generate(JAN2)
        self.assertEqual([x["ids"]["tmdb"] for x in refreshed[ANNUAL]["items"]], [2, 3])

    def test_empty_tmdb_annual_remains_valid_and_can_populate(self):
        docs, _ = self.generate(JAN1, include_january=False)
        self.assertEqual(docs[ANNUAL]["items"], [])
        self.assertEqual(docs[ANNUAL]["itemCount"], 0)
        trends.validate(docs[ANNUAL], JAN1)
        trends.publish(docs, self.output)
        refreshed, _ = self.generate(JAN1)
        self.assertEqual(refreshed[ANNUAL]["itemCount"], 1)

    def test_both_providers_unavailable_preserve_other_cache_and_timestamps(self):
        docs, report = trends.generate_with_fallback(self.primary, Unavailable(), self.output, JAN1)
        self.assertEqual(docs[ANNUAL]["itemCount"], 0)
        self.assertEqual(docs[ANNUAL]["items"], [])
        self.assertEqual(docs[ANNUAL]["provider"], "trakt")
        self.assertEqual(docs[ANNUAL]["generatedAt"], timestamp(DEC31))
        for path, old in self.previous.items():
            if path not in (ANNUAL, "index.json"):
                self.assertEqual(docs[path], old, path)
        self.assertEqual(report["statuses"], {"movie": "stale_cache", "show": "stale_cache"})
        index = docs["index.json"]
        self.assertEqual(index["lastSuccessfulRefreshAt"], timestamp(DEC31))
        self.assertEqual(index["lastCheckedAt"], timestamp(JAN1))
        self.assertEqual(index["refreshStatus"], "stale_cache")
        trends.publish(docs, self.output)
        with patch.object(trends, "datetime", FrozenDatetime), patch("sys.argv", ["generator", "--validate-only", "--output-dir", str(self.output)]):
            self.assertEqual(trends.main(), 0)

    def test_same_year_cache_kept_if_both_unavailable(self):
        docs, _ = trends.generate_with_fallback(self.primary, Unavailable(), self.output, DEC31)
        self.assertEqual(docs[ANNUAL], self.previous[ANNUAL])

    def test_future_and_prior_year_still_fail_live_validator(self):
        doc = trends.document("movie", "movies_of_the_year", [movie(3, "2027-01-02")],
                              timestamp(JAN1), "movies_of_the_year_v1")
        with self.assertRaisesRegex(ValueError, "semantically invalid current-year movie"):
            trends.validate(doc, JAN1)
        with self.assertRaisesRegex(ValueError, "semantically invalid current-year movie"):
            trends.validate(self.previous[ANNUAL], JAN1)

    def test_corrupt_prior_year_cache_not_silently_relabelled(self):
        corrupt = copy.deepcopy(self.previous[ANNUAL])
        corrupt["items"][0]["released"] = "2027-01-02"
        (self.output / ANNUAL).write_text(json.dumps(corrupt))
        with self.assertRaisesRegex(RuntimeError, "semantically invalid current-year movie"):
            trends.generate_with_fallback(self.primary, Unavailable(), self.output, JAN1)


if __name__ == "__main__":
    unittest.main()
