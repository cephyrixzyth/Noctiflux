import io
import json
import unittest
from unittest.mock import patch

from native_jellyfin import EMBY, find_item, supports, update


class MediaLibraryUpdaterTests(unittest.TestCase):
    def test_jellyfin_ordinal_matching_prefers_the_correct_file(self):
        rows = [{"Id": "kelvin", "Path": "/media/K.mkv"}, {"Id": "ascii", "Path": "/MEDIA/K.mkv"}]
        self.assertEqual(find_item(rows, "/media/k.mkv", False), "ascii")

    def test_emby_empty_mapping_and_unicode_path(self):
        model = {"server_url": "http://fixture", "access_token": "test",
                 "mapping": [{"Key": "/remove", "Value": None}]}
        items = [{"Id": "wrong", "Path": "/K"}, {"Id": "right", "Path": "/K"}]
        self.assertTrue(supports(model))
        responses = [io.BytesIO(json.dumps({"Items": items}).encode()), io.BytesIO()]
        with patch("native_jellyfin.urlopen", side_effect=responses) as request:
            self.assertEqual(update(model, "/remove/k/file.mkv", kind=EMBY), 1)
            self.assertIn("Path=%2Fk", request.call_args_list[0].args[0].full_url)
            self.assertIn("/right/Refresh", request.call_args_list[1].args[0].full_url)

    def test_lookup_failure_and_fallback_notification(self):
        from urllib.error import HTTPError
        from native_jellyfin import KIND
        model = {"server_url": "http://fixture", "access_token": "test"}
        for bad_response in [b"null", b'{"Items":{}}', b'{"Items":[true]}',
                             b'{"Items":[{"Path":12}]}', None]:
            for service in (KIND, EMBY):
                with self.subTest(body=bad_response, service=service):
                    first = (io.BytesIO(bad_response) if bad_response is not None else
                             HTTPError("http://fixture/Items", 503, "Unavailable", {}, None))
                    with patch("native_jellyfin.urlopen", side_effect=[first, io.BytesIO()]) as request:
                        result = update(model, "/media/file.mkv", kind=service)
                        if service == EMBY:
                            self.assertEqual(result, 2)
                            self.assertEqual(request.call_count, 1)
                        else:
                            self.assertEqual(result, 1)
                            self.assertTrue(request.call_args.args[0].full_url.endswith("/Library/Media/Updated"))

    def test_refresh_error_routes_to_second_port(self):
        from urllib.error import HTTPError
        from native_jellyfin import KIND
        for service in (KIND, EMBY):
            with self.subTest(service=service):
                responses = [io.BytesIO(b'{"Items":[{"Path":"/media","Id":"1"}]}'),
                             HTTPError("http://fixture/refresh", 503, "Unavailable", {}, None)]
                with patch("native_jellyfin.urlopen", side_effect=responses) as request:
                    self.assertEqual(update({"server_url":"http://fixture","access_token":"test"},
                                            "/media/file.mkv", kind=service), 2)
                    self.assertEqual(request.call_count, 2)

    def test_malformed_row_after_match(self):
        from native_jellyfin import KIND
        for service, route in [(KIND, "Library/Media/Updated"), (EMBY, "Items/first/Refresh")]:
            with self.subTest(service=service):
                responses = [io.BytesIO(b'{"Items":[{"Path":"/k","Id":"first"},42]}'), io.BytesIO()]
                with patch("native_jellyfin.urlopen", side_effect=responses) as request:
                    self.assertEqual(update({"server_url":"http://fixture","access_token":"test"},
                                            "/k", is_directory=True, kind=service), 1)
                    self.assertIn(route, request.call_args.args[0].full_url)

    def test_request_content_for_refresh_and_notification(self):
        from native_jellyfin import KIND
        for service, items in [(EMBY, [{"Path": "/media", "Id": "1"}]),
                               (KIND, [{"Path": "/media", "Id": "1"}]), (KIND, [])]:
            responses = [io.BytesIO(json.dumps({"Items": items}).encode()), io.BytesIO()]
            with patch("native_jellyfin.urlopen", side_effect=responses) as request:
                self.assertEqual(update({"server_url":"http://fixture","access_token":"test"},
                                        "/media/test", kind=service), 1)
                lookup, post = [call.args[0] for call in request.call_args_list]
                self.assertIsNone(lookup.get_header("Content-type"))
                self.assertEqual(post.get_method(), "POST")
                if items:
                    self.assertIsNone(post.data)
                    self.assertIsNone(post.get_header("Content-type"))
                else:
                    self.assertEqual(post.get_header("Content-type"), "application/json; charset=utf-8")
                    self.assertEqual(post.data, b'{"Updates":[{"Path":"/media/test","UpdateType":"Modified"}]}')
