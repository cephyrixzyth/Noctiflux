import unittest
from unittest.mock import Mock, patch

from native_arr import send_command


class CommandPollingTests(unittest.TestCase):
    def test_transient_poll_errors_preserve_original_command(self):
        for terminal_status, port in (("completed", 1), ("failed", 2)):
            with self.subTest(status=terminal_status):
                request = Mock(side_effect=[
                    {"id": 3}, OSError("503"), ValueError("invalid JSON"),
                    {}, {"status": terminal_status},
                ])
                with patch("native_arr.time.sleep") as sleep:
                    self.assertEqual(send_command(request, {}, 30), port)
                self.assertEqual(sleep.call_count, 3)
                self.assertEqual([call.args for call in request.call_args_list],
                                 [("command", {})] + [("command/3",)] * 4)


class PathMatchingTests(unittest.TestCase):
    def test_mapping_uses_ordinal_comparison_and_preserves_other_spelling(self):
        from native_arr import mapped_path
        mapping = [{"Key": "i", "Value": "Z"}, {"Key": "ß", "Value": "SS"}]
        self.assertEqual(mapped_path("/İ/I/ı/i/ß", mapping), "/İ/Z/ı/Z/ß")

    def test_movie_root_selection(self):
        from native_arr import match_path
        roots = [{"path": "/Straße"}, {"path": "/Strasse"}, {"path": "/Strasse/"}]
        self.assertIs(match_path(roots, "/STRASSE/film", []), roots[2])
        self.assertIs(match_path(roots, "/straße/film", []), roots[0])

    def test_empty_filename_requires_exact_path(self):
        from native_arr import match_file
        files = [{"path": "/library/"}]
        self.assertIsNone(match_file(files, "/other/", []))
        self.assertIs(match_file(files, "/LIBRARY/", []), files[0])


class SeriesTitleTests(unittest.TestCase):
    def test_filename_with_adjacent_episode_marker_selects_remake(self):
        from native_arr import match_series_title
        entries = [{"title": "Foo", "year": 1995}, {"title": "Foo", "year": 2020}]
        self.assertIs(match_series_title(entries, "/incoming/Foo(2020)S01E02.mkv"), entries[1])

    def test_tagged_folder_precedes_filename(self):
        from native_arr import match_series_title
        entries = [{"title": "Folder Show"}, {"title": "Filename Show"}]
        self.assertIs(match_series_title(entries, "/[HD] Folder Show/Filename.Show.S01E02.mkv"), entries[0])


class EpisodeLookupTests(unittest.TestCase):
    def test_episode_selection_and_variables(self):
        from native_arr import episode_lookup
        path = "/tmp/FooS01E02-03.mkv"
        rows = [{"seasonNumber": season, "episodeNumber": episode, "title": str(episode)}
                for season, episode in [(2, 1), (1, 3), (1, 2)]]
        for files, endpoint, last in [
            ([{"id": 9, "path": path}], "episode?episodeFileId=9", 1),
            ([], "episode?seriesId=9&seasonNumber=1", 3),
        ]:
            with self.subTest(endpoint=endpoint):
                variables = {}
                request = Mock(side_effect=[files, rows])
                self.assertEqual(episode_lookup(request, {"id": 9}, path, [], variables), 1)
                self.assertEqual(request.call_args.args, (endpoint,))
                self.assertEqual(variables["episode.season"], 1)
                self.assertEqual(variables["episode.episode"], 2)
                self.assertEqual(variables["episode.last_episode"], last)


class MovieMetadataTests(unittest.TestCase):
    def test_missing_fields_and_nonpositive_runtime(self):
        from native_arr import movie_metadata
        metadata = movie_metadata({"id": 1, "runtime": -1, "certification": "  "},
                                  [{"type": "cast"}, {"job": "Director"}], None, 82)
        self.assertEqual(metadata["releaseDate"], "0001-01-01T00:00:00")
        self.assertEqual(metadata["reference"], "radarr-82")
        self.assertEqual(metadata["movieReference"], "radarr-1")
        self.assertIsNone(metadata["runtimeMinutes"])
        self.assertIsNone(metadata["rating"])
        self.assertEqual(metadata["title"], "")
        self.assertEqual(metadata["cast"], [{"actor": "", "role": "", "photo": None}])
        self.assertEqual(metadata["creators"], [""])

    def test_cinema_date_and_rating_whitespace(self):
        from native_arr import movie_metadata
        metadata = movie_metadata({"id": 1, "inCinemas": "2024-04-06", "certification": " PG "}, [], None, 82)
        self.assertEqual(metadata["releaseDate"], "2024-04-06T00:00:00")
        self.assertEqual(metadata["rating"], " PG ")


class ManualImportTests(unittest.TestCase):
    def test_movie_search_uses_first_ordinal_title_match_even_with_zero_id(self):
        from native_arr import manual_import
        path = "STRASSE.mkv"
        request = Mock(side_effect=[
            [{"path": path}], [{"title": "Straße", "id": 4}, {"title": "Strasse", "id": 0}],
            {"id": 11}, {"status": "completed"},
        ])
        self.assertEqual(manual_import(request, path, True, False), 1)
        calls = request.call_args_list
        self.assertEqual(calls[0].args, ("manualimport?folder=STRASSE.mkv",))
        self.assertEqual(calls[1].args, ("movie/lookup?term=STRASSE",))
        self.assertEqual(calls[2].args[1]["files"][0]["movieId"], 0)

    def test_nested_movie_and_series_ids_override_flat_ids(self):
        from native_arr import manual_import
        path = "/a/Film.S01E02.mkv"
        for movie, field, nested in [(True, "movieId", "movie"), (False, "seriesId", "series")]:
            with self.subTest(field=field):
                request = Mock(side_effect=[[{"path": path, nested: {}, field: 17, "episodes": [{}]}],
                                            {"id": 11}, {"status": "completed"}])
                self.assertEqual(manual_import(request, path, movie, False), 1)
                item = request.call_args_list[1].args[1]["files"][0]
                self.assertEqual(item[field], 0)
                if not movie:
                    self.assertEqual(item["episodeIds"], [0])
