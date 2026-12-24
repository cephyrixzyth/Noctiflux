import io
import unittest
from unittest.mock import patch

import native_plex


class AnalyzeTests(unittest.TestCase):
    def test_sibling_traversal_after_bad_response_and_after_match(self):
        responses = [
            b'{"MEDIACONTAINER":{"directory":[{"KEY":"1","location":[{"PATH":"/movies"}]}]}}',
            b'{"MediaContainer":{"Metadata":[{"key":"broken"},{"key":"season"},{"key":"other"}]}}',
            b"invalid",
            b'<MediaContainer><Video ratingKey="4"><Media><Part file="/movies/film"/></Media></Video></MediaContainer>',
            b'{"MediaContainer":{"Metadata":[]}}',
            b"",
        ]
        urls = []
        def send(request, **options):
            urls.append((request.method, request.full_url.split("?")[0]))
            return io.BytesIO(responses[len(urls)-1])
        with patch("native_plex.urlopen", side_effect=send):
            port = native_plex.execute(native_plex.ANALYZE, {"server_url":"http://plex","access_token":"test"},
                                       "/movies/film", False)
        self.assertEqual(port, 1)
        self.assertEqual(urls[-4:], [("GET","http://plex/broken"), ("GET","http://plex/season"),
                                     ("GET","http://plex/other"), ("PUT","http://plex/library/metadata/4/analyze")])

    def test_xml_metadata_requires_rating_key(self):
        data = native_plex.container(b'<MediaContainer><Directory key="section"/><Video ratingKey="2"/></MediaContainer>')
        self.assertEqual([item["ratingKey"] for item in data["Metadata"]], ["2"])
        self.assertEqual(data["Directory"][0]["key"], "section")

    def test_section_selection_uses_original_path_length_and_stable_ties(self):
        sections = [{"key": str(i), "Location": [{"path": path}]} for i, path in
                    enumerate(["", "/Café", "/Cafe\u0301", "/Cafe\u0301", "/Café/"])]
        self.assertIs(native_plex.select_section(sections, "/Café/"), sections[2])
        self.assertIs(native_plex.select_section(sections, "/unmatched"), sections[0])
        self.assertIsNone(native_plex.select_section(sections[1:], "/other"))
        self.assertIsNone(native_plex.select_section([{"Location":[{"path":"/i"}]}], "/İstanbul"))

    def test_imported_null_replacement_and_escaped_refresh_path(self):
        from interchange import native_outputs
        model = {"server_url":"http://plex", "access_token":"test",
                 "mapping":[{"Key":"/remove","Value":None},{"Key":"/library","Value":"/Movies"}]}
        for kind in (native_plex.UPDATER, native_plex.ANALYZE):
            self.assertEqual(native_outputs(kind, model), 2)
        responses = [io.BytesIO(b'<MediaContainer><Directory key="7"><Location path="/Movies"/></Directory></MediaContainer>'), io.BytesIO()]
        with patch("native_plex.urlopen", side_effect=responses) as send:
            port = native_plex.execute(native_plex.UPDATER,model,"/remove/library/Café & #1+%/clip.mkv",False)
        self.assertEqual(port,1)
        self.assertEqual(send.call_args.args[0].full_url,
                         "http://plex/library/sections/7/refresh?path=%2FMovies%2FCaf%C3%A9%20%26%20%231%2B%25")
        self.assertEqual(send.call_args.args[0].get_header("X-plex-token"), "test")
