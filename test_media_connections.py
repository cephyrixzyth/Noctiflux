import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import media_connections as connections


class MediaConnectionTests(unittest.TestCase):
    def test_defaults_overrides_token_retention_and_reset(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(connections,"server_db",None), patch.dict(
                os.environ, {"NOCTIFLUX_EMBY_SERVER":"http://environment","NOCTIFLUX_EMBY_TOKEN":"env-token"}):
            def connect():
                return sqlite3.connect(Path(directory)/"db")
            con = connect()
            self.addCleanup(con.close)
            connections.setup(con,connect)
            config = {"service":"Emby","server_url":"https://library","access_token":"saved",
                      "mapping":[{"Key":"/source","Value":"/dest"}]}
            with con:
                connections.save(con,config)
            with con:
                connections.save(con,{k:v for k,v in config.items() if k!="access_token"})
            self.assertEqual(connections.resolve("Emby",{}),("https://library","saved",config["mapping"]))
            self.assertEqual(connections.resolve("Emby",{"server_url":"https://other"}),("https://other","",[]))
            self.assertEqual(connections.resolve("Emby",{"server_url":"https://library/node","mapping":[]}),
                             ("https://library/node","saved",[]))
            with con:
                connections.save(con,{"service":"Emby","reset":True})
            self.assertEqual(connections.resolve("Emby",{}),("http://environment","env-token",[]))

    def test_saved_connections_drive_plex_sonarr_and_radarr_requests(self):
        import io
        import json
        import native_arr
        import native_plex
        from urllib.parse import parse_qs, urlsplit

        with tempfile.TemporaryDirectory() as directory, patch.object(connections, "server_db", None):
            def connect():
                return sqlite3.connect(Path(directory)/"db")
            con = connect()
            self.addCleanup(con.close)
            connections.setup(con, connect)
            for service in ("Plex", "Sonarr", "Radarr"):
                with self.subTest(service=service):
                    with con:
                        connections.save(con, {"service": service, "server_url": "http://fixture",
                                           "access_token": service, "mapping": [{"Key":"/src","Value":"/library"}]})
                    if service == "Plex":
                        section = {"MediaContainer":{"Directory":[{"key":"7","Location":[{"path":"/library"}]}]}}
                        with patch("native_plex.urlopen", side_effect=[io.BytesIO(json.dumps(section).encode()),io.BytesIO()]) as send:
                            self.assertEqual(native_plex.execute(native_plex.UPDATER, {}, "/src/Movie/file", False), 1)
                            url = urlsplit(send.call_args.args[0].full_url)
                            self.assertEqual(url.path, "/library/sections/7/refresh")
                            self.assertEqual(parse_qs(url.query), {"path":["/library/Movie"]})
                            self.assertEqual(send.call_args.args[0].get_header("X-plex-token"), "Plex")
                    else:
                        replies = [[{"id":7,"path":"/library/Movie"}], {"id":4}, {"status":"completed"}]
                        with patch("native_arr.urlopen", side_effect=[io.BytesIO(json.dumps(r).encode()) for r in replies]) as send:
                            kind = native_arr.RADARR if service == "Radarr" else native_arr.SONARR
                            self.assertEqual(native_arr.execute(kind, {}, {}, "/src/Movie/file"), 1)
                            for call in send.call_args_list:
                                self.assertEqual(call.args[0].get_header("X-api-key"),service)
                            expected = "RescanMovie" if service == "Radarr" else "RescanSeries"
                            self.assertEqual(json.loads(send.call_args_list[1].args[0].data)["name"], expected)
