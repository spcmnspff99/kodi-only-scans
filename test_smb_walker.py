"""
Unit tests for SMB video sidecar discovery.
Run with: python -m unittest test_smb_walker -v
"""

import unittest
from unittest.mock import Mock, patch

from smb_walker import walk_videos


ROOT = r"\\server\share\Movies"


def entry(name, is_dir=False):
    result = Mock()
    result.name = name
    result.is_dir.return_value = is_dir
    return result


class TestMovieNfoFallback(unittest.TestCase):
    def walk(self, names, movie_nfo_fallback=False):
        with patch("smb_walker.smbclient.scandir", return_value=[entry(name) for name in names]):
            return list(walk_videos("server", "share", "Movies",
                                    movie_nfo_fallback=movie_nfo_fallback))

    def test_single_movie_uses_movie_nfo_case_insensitively(self):
        videos = self.walk(["Alien.mkv", "Movie.NFO"], movie_nfo_fallback=True)
        self.assertEqual(videos[0].nfo_unc, ROOT + r"\Movie.NFO")

    def test_matching_sidecar_takes_precedence(self):
        videos = self.walk(["Alien.mkv", "Alien.nfo", "movie.nfo"], movie_nfo_fallback=True)
        self.assertEqual(videos[0].nfo_unc, ROOT + r"\Alien.nfo")

    def test_exact_case_sidecars_take_precedence_over_casefold_collisions(self):
        videos = self.walk(["Movie.mkv", "movie.mkv", "Movie.nfo", "movie.nfo"])
        self.assertEqual(
            {video.unc_path: video.nfo_unc for video in videos},
            {
                ROOT + r"\Movie.mkv": ROOT + r"\Movie.nfo",
                ROOT + r"\movie.mkv": ROOT + r"\movie.nfo",
            },
        )

    def test_matching_sidecar_remains_case_insensitive(self):
        videos = self.walk(["Alien.mkv", "alien.NFO"])
        self.assertEqual(videos[0].nfo_unc, ROOT + r"\alien.NFO")

    def test_tv_scan_does_not_use_movie_nfo(self):
        videos = self.walk(["Show.S01E01.mkv", "movie.nfo"])
        self.assertIsNone(videos[0].nfo_unc)

    def test_multiple_videos_do_not_use_movie_nfo(self):
        videos = self.walk(["Alien.mkv", "Other.mkv", "movie.nfo"], movie_nfo_fallback=True)
        self.assertTrue(all(video.nfo_unc is None for video in videos))

    def test_arbitrary_nfo_is_not_used(self):
        videos = self.walk(["Alien.mkv", "other.nfo"], movie_nfo_fallback=True)
        self.assertIsNone(videos[0].nfo_unc)

    def test_fallback_applies_in_subdirectories(self):
        listings = {
            ROOT: [entry("Alien", is_dir=True)],
            ROOT + r"\Alien": [entry("Alien.mkv"), entry("movie.nfo")],
        }
        with patch("smb_walker.smbclient.scandir", side_effect=listings.get):
            videos = list(walk_videos("server", "share", "Movies", movie_nfo_fallback=True))
        self.assertEqual(videos[0].nfo_unc, ROOT + r"\Alien\movie.nfo")


if __name__ == "__main__":
    unittest.main()
