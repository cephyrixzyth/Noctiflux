import io
import json
import unittest
from unittest.mock import patch

import native_anilist


class AniListResponseTests(unittest.TestCase):
    def lookup(self, media):
        response = io.BytesIO(json.dumps({"data": {"Media": media}}).encode())
        variables = {}
        with patch.object(native_anilist, "urlopen", return_value=response):
            route = native_anilist.execute({}, "Show Episode 1.mkv", variables, lambda _: None)
        return route, variables

    def test_nullable_score_and_case_insensitive_media_fields(self):
        route, variables = self.lookup({"TITLE": {"ENGLISH": "Show"}, "STARTDATE": {}})
        self.assertEqual(route, 1)
        self.assertEqual(variables["show.title"], "Show")
        self.assertEqual(variables["show.year"], 0)
        self.assertIsNone(variables["show.score"])
        self.assertIsNone(variables["VideoMetadata"]["Score"])

    def test_zero_score(self):
        self.assertEqual(self.lookup({"title": {}, "startDate": {}, "averageScore": 0})
                         [1]["show.score"], 0)

    def test_invalid_field_types_take_failure_branch(self):
        for fields in ({"startDate": {"year": None}}, {"averageScore": True},
                       {"averageScore": 2**31}, {"description": []}, {"title": None}):
            with self.subTest(fields=fields):
                self.assertEqual(self.lookup({"title": {}, "startDate": {}, **fields}), (2, {}))
