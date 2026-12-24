import json
import os
from contextlib import closing
import sqlite3
import subprocess
import tempfile
import threading
import unittest
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit, parse_qs
from unittest.mock import patch

import graph
import interchange
import native_files
import native_tmdb as tmdb


class TMDBTests(unittest.TestCase):
    def setUp(self):
        self.requests=[]
        requests=self.requests
        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*args):pass
            def do_GET(self):
                uri=urlsplit(self.path);q=parse_qs(uri.query)
                requests.append((uri.path,q,self.headers.get("Authorization")))
                if uri.path == "/movie/43" or (uri.path.startswith("/search/") and q.get("query") == ["Service Down"]):
                    self.send_error(503);return
                if uri.path.startswith("/search/"):
                    if q.get("query") == ["Partial"]:
                        data = {"results": [{"id":43, "title":"Partial", "release_date":"2017-03-16"}]}
                    else:
                        data={"results":[{"id":42}] if q.get("query") in (["Example"],["Show"]) else []}
                elif uri.path=="/movie/42":
                    data=dict(id=42,title="Example",original_title="Original",tagline="A tagline",release_date="2020-01-01",overview="A & B",
                              genres=[{"name":"Action"}], keywords={"keywords":[{"name":"Super-Hero"}]}, imdb_id="tt123",original_language="en",spoken_languages=[{"iso_639_1":"fr"}])
                elif uri.path=="/tv/42":data=dict(id=42,name="Show",first_air_date="2018-05-04",poster_path="/series.jpg",languages=["ja","cn"],genres=[{"name":"Drama"}],original_name="Show",original_language="ja")
                elif uri.path=="/w500/series.jpg":
                    self.send_response(200);self.end_headers();self.wfile.write(b"poster fixture");return
                elif uri.path=="/tv/42/season/2/episode/3":
                    data=dict(id=55,name="Episode",season_number=2,episode_number=3,air_date="2022-02-01",overview="A & B")
                elif uri.path=="/tv/42/season/2/episode/4":
                    data=dict(id=56,name="Next",season_number=2,episode_number=4,air_date="2022-02-08")
                else:self.send_error(404);return
                self.send_response(200);self.end_headers();self.wfile.write(json.dumps(data).encode())
        server=ThreadingHTTPServer(("127.0.0.1",0),Handler)
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        self.addCleanup(server.server_close);self.addCleanup(server.shutdown)
        patcher=patch.object(tmdb,"BASE",f"http://127.0.0.1:{server.server_port}");patcher.start();self.addCleanup(patcher.stop)
        env=patch.dict(os.environ,{"NOCTIFLUX_TMDB_TOKEN":"fixture"});env.start();self.addCleanup(env.stop)

    def test_remote_errors_use_the_not_found_port(self):
        messages = []
        self.assertEqual(tmdb.evaluate(tmdb.MOVIE, {}, None, "Service Down.mkv", {}, log=messages.append), 2)
        self.assertIn("Error searching for movie 'Service Down': TMDB returned HTTP 503", messages[-1])
        self.assertEqual(tmdb.evaluate(tmdb.MOVIE, {}, None, "Fixture [tmdb-43].mkv", {}, log=messages.append), 2)
        self.assertIn("Error searching for movie by TMDB ID '43': TMDB returned HTTP 503", messages[-1])
        self.assertEqual(tmdb.evaluate(tmdb.TV, {}, None, "Service Down S02E03.mkv", {}, log=messages.append), 2)
        self.assertIn("Failed looking up show: TMDB returned HTTP 503", messages[-1])
        with patch.dict(os.environ, {"NOCTIFLUX_TMDB_TOKEN":"", "NOCTIFLUX_TMDB_API_KEY":""}):
            with self.assertRaisesRegex(ValueError, "Configure NOCTIFLUX_TMDB_TOKEN"):
                tmdb.evaluate(tmdb.MOVIE, {}, None, "Service Down.mkv", {})

    def test_movie_search_identity_is_available_when_enrichment_fails(self):
        from file_properties import ACCESS

        effects = []
        variables = {ACCESS: lambda *args: effects.append(args)}
        self.assertEqual(tmdb.evaluate(tmdb.MOVIE, {}, None, "Partial.mkv", variables), 2)
        self.assertEqual((variables["movie.title"], variables["movie.year"]), ("Partial", 2017))
        self.assertEqual(effects, [("set-display-name", None, "Partial (2017)")])
        self.assertNotIn("VideoMetadata", variables)

    def test_nfo_source_identity_and_existing_destination(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory).resolve()
            src=root/"Example.mkv"
            src.write_bytes(b"original")
            prov=native_files.provenance(root,src.name,src.stat())
            variables={}
            self.assertEqual(tmdb.lookup(tmdb.MOVIE,{},src.name,variables),1)
            nfo=src.with_suffix(".nfo")
            nfo.write_bytes(b"existing")
            self.assertEqual(tmdb.evaluate(tmdb.NFO,{},src,src.name,variables,str(src),prov),1)
            self.assertEqual(nfo.read_bytes(),variables["NFO"].encode())
            with self.assertRaisesRegex(ValueError,"overlaps"):
                tmdb.evaluate(tmdb.NFO,{"destination_file":src.name},src,src.name,variables,str(src),prov)
            self.assertEqual(src.read_bytes(),b"original")
            src.write_bytes(b"changed")
            with self.assertRaisesRegex(ValueError,"identity changed"):
                tmdb.evaluate(tmdb.NFO,{},src,src.name,variables,str(src),prov)

    def test_series_artwork_readable_by_downstream_node(self):
        from native_variables import expand
        with tempfile.TemporaryDirectory() as directory, patch.object(tmdb, "POSTER_BASE", tmdb.BASE + "/w500"):
            source = Path(directory) / "input"
            state = {}
            self.assertEqual(tmdb.evaluate(tmdb.SHOW, {}, source, "Show.S02E03.mkv", state), 1)
            art = Path(expand("{VideoMetadata.ArtJpeg}", state))
            self.assertEqual(art.parent, source.parent)
            self.assertEqual(art.read_bytes(), b"poster fixture")
            self.assertEqual(self.requests[-1], ("/w500/series.jpg", {}, None))
            with patch.object(tmdb, "POSTER_BASE", tmdb.BASE + "/missing"):
                self.assertEqual(tmdb.evaluate(tmdb.SHOW, {}, source, "Show.S02E03.mkv", state), 1)
            self.assertNotIn("ArtJpeg", state["VideoMetadata"])

    def test_series_lookup_by_folder_and_direct_id(self):
        state = {}
        result = tmdb.evaluate(tmdb.SHOW, {"use_folder_name":True}, None, "Show/Season 2/disc.mkv", state)
        self.assertEqual(result, 1)
        self.assertEqual((state["show.title"],state["show.year"]), ("Show",2018))
        self.assertEqual(state["VideoMetadata"]["SpokenLanguages"], ["ja","zho"])
        self.assertEqual(tmdb.evaluate(tmdb.GENRE, {"genres":["Drama"]}, None, "", state), 1)
        self.requests.clear()
        self.assertEqual(tmdb.lookup(tmdb.SHOW, {}, "Other [tmdb-42].mkv", state), 1)
        self.assertEqual([entry[0] for entry in self.requests], ["/tv/42"])
        self.assertEqual(tmdb.lookup(tmdb.SHOW, {}, "Unknown.mkv", state), 2)

    def test_genre_match_accumulates_movie_and_show_metadata(self):
        state = {}
        def branch(genres, all_required=False):
            return tmdb.evaluate(tmdb.GENRE, {"genres":genres,"match_all":all_required}, None, "", state)
        with self.assertRaisesRegex(ValueError, "No genres selected"):
            branch([])
        self.assertEqual(branch(["Drama"]), 2)
        tmdb.lookup(tmdb.MOVIE, {}, "Example.mkv", state)
        self.assertEqual(branch(["action", "Comedy"], True), 2)
        self.assertEqual(branch(["action"], True), 1)
        self.assertEqual(branch(["Act"]), 2)
        tmdb.lookup(tmdb.TV, {}, "Show.S02E03.mkv", state)
        self.assertEqual(branch(["DRAMA"]), 1)
        self.assertEqual(branch(["Action"]), 1)

    def test_genre_order_and_case_distinct_matches(self):
        state = {tmdb.LOOKUP_GENRES: {"tv": ["Drama", "ACTION"], "movie": ["Action", "Drama"]}}
        messages = []
        route = tmdb.evaluate(tmdb.GENRE, {"genres": ["Action"], "match_all": True},
                              None, "", state, log=messages.append)
        self.assertEqual(route, 1)
        self.assertEqual(messages, [
            "Info: Expecting all: Action", "Info: Found movie info", "Info: Found TV Show info",
            "Info: Genres in info: Action, Drama, ACTION", "Info: Matching Genres:Action, ACTION",
        ])
        messages.clear()
        route = tmdb.evaluate(tmdb.GENRE, {"genres": ["Action", "Comedy"], "match_all": True},
                              None, "", state, log=messages.append)
        self.assertEqual(route, 2)
        self.assertEqual(messages[-1], "Info: Not all genres were matched")
        state = {tmdb.LOOKUP_DETAILS: {"movie": {"genres": [{"name": "Drama"}]}}}
        self.assertEqual(tmdb.evaluate(tmdb.GENRE, {"genres": ["drama"]}, None, "", state), 1)

    def test_movie_keyword_branches_after_lookup(self):
        messages = []
        state = {"term":"Super Hero"}
        def branch(terms):
            return tmdb.evaluate(tmdb.KEYWORD, {"keywords":terms}, None, "", state, log=messages.append)
        self.assertEqual(branch(["super"]), 2)
        with self.assertRaisesRegex(ValueError, "No keywords defined"):
            branch([])
        self.assertEqual(tmdb.lookup(tmdb.MOVIE, {}, "Example.mkv", state), 1)
        self.assertIn("keywords", self.requests[-1][1]["append_to_response"][0].split(","))
        self.assertEqual(messages, ["Info: No movie information found"])
        self.assertEqual(branch(["other", "={term}"]), 1)
        self.assertEqual(messages[-2:], ["Info: Movie Keywords: Super-Hero", "Info: Keyword matches found: ={term}"])
        self.assertEqual(branch(["super"]), 1)
        self.assertEqual(branch(["=super", "{missing}"]), 2)

    def test_movie_keywords_and_episode_sidecar_survive_interleaved_lookups(self):
        state = {}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            src = root / "mixed.mkv"
            src.write_bytes(b"fixture")
            provenance = native_files.provenance(root, src.name, src.stat())
            for kind, filename in [(tmdb.MOVIE, "Example.mkv"), (tmdb.TV, "Show.S02E03.mkv")]:
                self.assertEqual(tmdb.lookup(kind, {}, filename, state), 1)
            self.assertEqual(tmdb.evaluate(tmdb.KEYWORD, {"keywords":["super"]}, src, src.name, state), 1)
            self.assertEqual(tmdb.lookup(tmdb.MOVIE, {}, "Example.mkv", state), 1)
            self.assertEqual(tmdb.evaluate(tmdb.NFO, {}, src, src.name, state, str(src), provenance), 1)
            sidecar = ET.parse(src.with_suffix(".nfo")).getroot()
            self.assertEqual((sidecar.tag, sidecar.findtext("title")), ("episodedetails","Episode"))

    def test_embedded_movie_and_episode_ids_bypass_name_search(self):
        for kind, source, expected in [
            (tmdb.MOVIE, "Unknown [tmdb000000000042].mkv", ["/movie/42"]),
            (tmdb.TV, "Unknown [tmdb_42]/Unknown.S02E03.mkv", ["/tv/42", "/tv/42/season/2/episode/3"]),
        ]:
            with self.subTest(kind=kind):
                self.requests.clear()
                self.assertEqual(tmdb.lookup(kind, {}, source, {}), 1)
                self.assertEqual([r[0] for r in self.requests], expected)
        self.requests.clear()
        self.assertEqual(tmdb.lookup(tmdb.MOVIE, {}, "Example [tmdb-999].mkv", {}), 2)
        self.assertEqual([r[0] for r in self.requests], ["/movie/999"])
        self.assertIsNone(tmdb.embedded_tmdb_id("tmdb2147483648"))
        self.assertIsNone(tmdb.embedded_tmdb_id("TMDB42"))

    def test_multi_episode_variables_are_accessible_by_name(self):
        from native_variables import expand
        state = {}
        self.assertEqual(tmdb.lookup(tmdb.TV, {}, "Show.S02E03-04.mkv", state), 1)
        self.assertEqual(expand("{TVShowInfo.Name} / {TVEpisodeInfo.Name} / {TVEpisodeInfo_1.Name}", state),
                         "Show / Episode / Next")
        self.assertEqual(expand("{TVEpisodeInfo_1.Id}:{episode.last_episode}", state), "56:4")

    def test_movie_nfo_credits_order_and_optional_fields(self):
        movie = {"title":"Example", "runtime":0, "vote_average":5.0, "vote_count":0, "credits":{
            "crew":[{"name":"Director","job":"Director"}, {"name":"Writer & Editor","department":"Writing","job":"Story"},
                    {"name":"Writer & Editor","job":"Writer"},{"name":"Director","job":"Director"}],
            "cast":[{"name":"First","order":22},{"name":"Second","order":50}]}}
        doc = ET.fromstring(tmdb.nfo(("movie",movie,[movie])))
        self.assertEqual([c.text for c in doc.findall("credits")], ["Writer & Editor"])
        self.assertEqual([c.text for c in doc.findall("director")], ["Director"])
        self.assertEqual([c.text for c in doc.findall("actor/order")], ["0","1"])
        self.assertIsNone(doc.find("runtime"))
        self.assertIsNone(doc.find("ratings"))

    def test_episode_nfo_uses_episode_crew_guests_and_rating_attribute(self):
        show = {"name":"Series","poster_path":"/series.jpg","production_companies":[{"name":"Studio"}]}
        episode = {"id":12,"name":"Pilot","runtime":40,"vote_count":1,"vote_average":8,
                   "crew":[{"department":"Writing","name":"Story"},{"job":"Director","name":"Director"}],
                   "guest_stars":[{"name":"Guest","character":"Reporter","order":25}],
                   "credits":{"cast":[{"name":"Series regular"}]}}
        doc = ET.fromstring(tmdb.nfo(("tv",show,[episode])))
        self.assertEqual(doc.find("ratings/rating").attrib, {"name":"themoviedb","max":"10"})
        self.assertEqual([doc.findtext(tag) for tag in ("credits","director","actor/name","actor/order")],
                         ["Story","Director","Guest","0"])
        self.assertFalse(any(doc.find(tag) is not None for tag in ("runtime","studio","thumb")))

    def test_configured_nfo_path_and_workflow_variable(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            source = root / "Example.mkv"
            source.write_bytes(b"fixture")
            dest = root / "output"
            dest.mkdir()
            prov = native_files.provenance(root, source.name, source.stat())
            state = {}
            tmdb.lookup(tmdb.MOVIE, {}, source.name, state)
            model = {"destination_path":"/mapped/{movie.genre}", "destination_file":"{movie.tmdb_id}.nfo"}
            with patch.dict(os.environ, NOCTIFLUX_NATIVE_PATH_MAP=json.dumps({"/mapped":str(dest)})):
                self.assertEqual(tmdb.evaluate(tmdb.NFO, model, source, source.name, state, str(source), prov), 1)
            data = (dest / "Action" / "42.nfo").read_bytes()
            self.assertEqual(data, state["NFO"].encode())
            self.assertTrue(data.startswith(b'<?xml version="1.0" encoding="UTF-8" standalone="yes" ?>\n<movie>'))
            self.assertTrue(data.endswith(b"</movie>"))

    def test_upload_writes_mapped_sidecar_using_submitted_name(self):
        import runner
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            work, out = root/"job", root/"out"
            work.mkdir()
            out.mkdir()
            (work/"input").write_bytes(b"fixture")
            steps = {"start":"movie","nodes":[
                {"id":"movie","native":tmdb.MOVIE,"model":{},"ports":{"1":"save","2":None}},
                {"id":"save","native":tmdb.NFO,"model":{"destination_path":"/sidecars/{movie.genre}"},
                 "ports":{"1":None,"2":None}}]}
            with patch.dict(os.environ, NOCTIFLUX_NATIVE_PATH_MAP=json.dumps({"/sidecars":str(out)})):
                runner.run(steps,"Example.mkv",work,"Example.mkv",lambda *args:None)
            self.assertEqual(ET.parse(out/"Action"/"Example.nfo").findtext("title"),"Example")

    def test_movie_selection_compares_year_votes_and_normalized_title(self):
        candidates = [{"id":1,"title":"Example II","release_date":"2020-01-01","vote_count":250},
                      {"id":2,"title":"Example 2","release_date":"2021-01-01","vote_count":251},
                      {"id":3,"title":"Another","release_date":"2020-01-01","vote_count":900}]
        with patch.object(tmdb,"fetch",return_value={"results":candidates}):
            self.assertEqual(tmdb.find_movie("Example II","en",2020)["id"],2)
            self.assertEqual(tmdb.find_movie("Another","en",0)["id"],3)
        with patch.object(tmdb,"fetch",side_effect=[{"results":[]},{"results":candidates}]) as fetch:
            tmdb.find_movie("Aether","de",0)
            fetch.assert_called_with("/search/movie",language="en",query="Äther")

    def test_show_selection_prefers_year_then_normalized_name_then_prefix(self):
        results = [{"id":1,"name":"Unrelated","first_air_date":"2018-01-02"},
                   {"id":2,"name":"Law & Order","first_air_date":"2020-01-02"},
                   {"id":3,"name":"Law","first_air_date":"2018-01-02"}]
        with patch.object(tmdb,"fetch",return_value={"results":results}) as fetch:
            self.assertEqual(tmdb.find_show("Law: and Order","de",None)["id"],2)
            self.assertEqual(tmdb.find_show("Law: and Order","de","2018")["id"],3)
            fetch.assert_called_with("/search/tv",language="de",query="Law: and Order")

    def test_movie_title_year_precedence(self):
        cases = {"2001.A.Space.Odyssey.(1968).1080p":("2001 A Space Odyssey",1968),
                 "Film 1991 (2003) 2020":("Film 1991",2003),
                 "Film_1999_2021":("Film 1999",2021),
                 "Film 1919":("Film 1919",0),
                 "Film 2002 (2002)":("Film",2002)}
        for filename, expected in cases.items():
            with self.subTest(filename=filename):
                self.assertEqual(tmdb.movie_lookup_name(filename),expected)

    def test_episode_identification_from_folder_and_separated_numbers(self):
        for source in ("Show.S02.03-04.mkv","Show.S02 E03-04/source.mkv","Show.2x03-04.mkv"):
            with self.subTest(source=source):
                state = {}
                self.assertEqual(tmdb.lookup(tmdb.TV, {}, source, state), 1)
                self.assertEqual((state["episode.season"],state["episode.episode"],state["episode.last_episode"]), (2,3,4))
        self.assertEqual(tmdb.lookup(tmdb.TV, {}, "Show.S02E03 [tmdb-42]/source.mkv", {}), 2)

    def test_episode_reference_filename_matrix(self):
        cases = [("Show.S02E03-E04","Show",2,3,None), ("Show.S02E03-04","Show",2,3,4),
                 ("Show.S02E03E04","Show",2,3,None), ("Show.S02.03","Show",2,3,None),
                 ("Show.S0203","Show",20,3,None), ("Show.2x03","Show",2,3,None),
                 ("Show.S.W.A.T.S02E03","Show S W A T",2,3,None),
                 ("S.W.A.T.S02E03","S.W.A.T.",2,3,None)]
        for filename, title, season, episode, last in cases:
            with self.subTest(filename=filename), patch.object(tmdb,"fetch") as fetch:
                fetch.side_effect = lambda endpoint, **kw: ({"results":[{"id":42}]} if endpoint.startswith("/search")
                    else {"id":42,"name":title} if endpoint=="/tv/42" else {"id":55,"name":"Episode"})
                state = {}
                self.assertEqual(tmdb.lookup(tmdb.TV, {}, filename+".mkv", state), 1)
                self.assertEqual(fetch.call_args_list[0].kwargs["query"],title)
                self.assertEqual((state["episode.season"],state["episode.episode"],state.get("episode.last_episode")),
                                 (season,episode,last))

    def test_episode_search_uses_clean_title_and_year_from_filename(self):
        cases = [("[Group] Show.S02E03","Show",None), ("Show [US].S02E03","Show",None),
                 ("Show (2018).S02E03","Show","2018"), ("Show.2018.S02E03","Show","2018"),
                 ("[Group] Show (2018) S02E03","Show","2018"), ("Show.S02E03.2020","Show","2020"),
                 ("Show_S02E03","Show_",None), ("Show - S02E03","Show",None)]
        for filename, title, year in cases:
            with self.subTest(filename=filename), patch.object(tmdb,"find_show",return_value=None) as search:
                tmdb.lookup(tmdb.TV, {}, filename+".mkv", {})
                search.assert_called_once_with(title,"en",year)

    def test_show_lookup_name_matches_reference_folder_and_file_cases(self):
        cases = [("Show (2018)/Season 02/[Group] Show.S02E03.mkv",True,"Show","2018"),
                 ("Show (2018)/Season 02/[Group] Show.S02E03.mkv",False,"Show",None),
                 ("Some.Show.2018/S02/other.mkv",True,"Some.Show","2018"),
                 ("Some.Show/Specials/Show_Name.mkv",True,"Some.Show",None),
                 ("Show/Season 1/Show.S02E03.2020.mkv",False,"Show","2020")]
        for source, use_folder, title, year in cases:
            with self.subTest(source=source), patch.object(tmdb,"find_show",return_value=None) as search:
                tmdb.lookup(tmdb.SHOW, {"use_folder_name":use_folder}, source, {})
                search.assert_called_once_with(title,"en",year)
        with patch.object(tmdb,"find_show") as search:
            self.assertEqual(tmdb.lookup(tmdb.SHOW, {}, "Some.Show/Specials/Show_Name.mkv", {}), 2)
            search.assert_not_called()

    def test_lookup_language_names_aliases_and_fallback(self):
        for language, expected in [(" Français ","fr"),("Deutsch","de"),("Māori","mi"),("FRA","fr"),
                                   ("PT-BR","PT-BR"),("qzz","qzz"),("   ","en")]:
            with self.subTest(language=language), patch.object(tmdb,"find_movie",return_value=None) as search:
                self.assertEqual(tmdb.evaluate(tmdb.MOVIE,{"language":language},None,"Example.mkv",{}),2)
                search.assert_called_once_with("Example",expected,0)

    def test_operator_credentials_required(self):
        with patch.dict(os.environ,{},clear=True), self.assertRaisesRegex(ValueError,"Configure NOCTIFLUX_TMDB"):
            tmdb.fetch("/search/movie",query="Example")

    def test_server_formula_movie_and_episode_set_missing_audio_language(self):
        import runner
        import formula_catalog
        import server_formulas
        with tempfile.TemporaryDirectory() as directory, closing(sqlite3.connect(":memory:")) as con:
            root = Path(directory)
            subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i","color=s=160x120:d=1",
                            "-f","lavfi","-i","sine=d=1","-c:v","ffv1","-c:a","pcm_s16le",
                            "-f","matroska",str(root/"input")],check=True)
            formula_catalog.setup(con)
            for mode,source,lang in (("Movie","Example (2020)/clip.mkv","eng"),
                                     ("TVShow","Show/Season 2/Show.S02E03.mkv","jpn")):
                with self.subTest(mode=mode):
                    doc = dict(Uid="96054333-bdfe-40e3-a4fc-9c29f4aa4dab",Name="Lookup",MediaType="Video",
                               Data=dict(Container="mkv",LookupMethod=mode,DefaultLanguage="Original",
                                         Video={"CopyVideo":True},Audio={"CopyAudio":True,"SetMissingLanguages":False},
                                         Subtitle={"ProcessMode":"Remove"}))
                    con.execute("DELETE FROM formulas WHERE uid=?",(doc["Uid"],))
                    formula_catalog.store_import(con,doc)
                    _,raw = server_formulas.snapshot(con,doc["Uid"])
                    runner.run_with_outcome(json.loads(raw),Path(source).name,root,source,lambda *args:None)
                    info = subprocess.check_output(["ffprobe","-v","error","-select_streams","a:0",
                           "-show_entries","stream_tags=language","-of","csv=p=0",str(root/"output")],text=True)
                    self.assertEqual(info.strip(),lang)
            self.assertIn("/movie/42",[r[0] for r in self.requests])
            self.assertIn("/tv/42/season/2/episode/3",[r[0] for r in self.requests])

    def test_folder_lookup_and_missing_title(self):
        state={}
        self.assertEqual(tmdb.lookup(tmdb.MOVIE,{"use_folder_name":True,"use_spoken_language":True,"language":"fr"},"Example (2020)/other.mkv",state),1)
        self.assertEqual(state["OriginalLanguage"],"fr")
        self.assertEqual(state["VideoMetadata"]["OriginalLanguage"], "en")
        self.assertEqual(state["VideoMetadata"]["SpokenLanguages"], ["fr"])
        self.assertEqual(state["VideoMetadata"]["Subtitle"], "A tagline")
        self.assertEqual((state["movie.tmdb_id"], state["movie.imdb_id"], state["movie.genre"]), ("42","tt123","Action"))
        self.assertEqual(self.requests[0][1],{"language":["fr"],"query":["Example"]})
        self.assertEqual(self.requests[0][2],"Bearer fixture")
        self.assertEqual(tmdb.lookup(tmdb.TV,{"use_folder_name":True},"Show/Staffel 2/other - 2x03.mkv",state),1)
        self.assertEqual(state["episode.season"],2)
        self.assertEqual(tmdb.lookup(tmdb.MOVIE,{},"Unavailable.mkv",{}),2)

    @unittest.skipUnless(os.environ.get("NOCTIFLUX_REFERENCE_DB"),"Requires original seeded reference database")
    def test_both_seeded_nfo_creators(self):
        with closing(sqlite3.connect(Path(os.environ["NOCTIFLUX_REFERENCE_DB"]).as_uri()+"?mode=ro",uri=True)) as db:
            rows=db.execute("select Name,Uid,Data from DbObject where Type='Noctiflux.Shared.Models.Flow' and Name like '%NFO Creator'").fetchall()
        self.assertEqual(len(rows),2)
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory).resolve()
            for title,uid,raw in rows:
                steps=interchange.from_native({**json.loads(raw),"Name":title,"Uid":uid})["steps"]
                self.assertFalse(graph.is_native_draft(steps),steps.get("diagnostics"))
                movie=title.startswith("Movie")
                source=root/("Example (2020).mkv" if movie else "Show.S02E03.mkv")
                subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i","color=s=64x64:d=0.1","-c:v","ffv1",source],check=True)
                prov=native_files.provenance(root,source.name,source.stat())
                def run():
                    return list(graph.iterate(steps,lambda:source.name,lambda:source,source_name=str(source),provenance=prov))
                self.assertEqual(run(),[])
                target=source.with_suffix(".nfo")
                doc=ET.parse(target).getroot()
                self.assertEqual(doc.tag,"movie" if movie else "episodedetails")
                self.assertEqual(doc.findtext("plot"),"A & B")
                self.assertEqual(doc.findtext("uniqueid"),"42" if movie else "55")
                before=len(self.requests)
                self.assertEqual(run(),[])
                self.assertEqual(len(self.requests),before)

    @unittest.skipUnless(os.environ.get("NOCTIFLUX_REFERENCE_DB"),"Requires original seeded reference database")
    def test_four_metadata_optimization_seeds(self):
        from operations import apply
        with closing(sqlite3.connect(Path(os.environ["NOCTIFLUX_REFERENCE_DB"]).as_uri()+"?mode=ro",uri=True)) as db:
            rows=db.execute("select Name,Uid,Data from DbObject where Type='Noctiflux.Shared.Models.Flow' and (Name like 'Optimize Movie %' or Name like 'Optimize TV %')").fetchall()
        self.assertEqual(len(rows),4)
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            input_file=root/"input.mkv"
            subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i","testsrc2=s=192x128:r=24:d=3",
                            "-f","lavfi","-i","sine=f=440:d=3","-c:v","ffv1","-c:a","pcm_s16le",
                            "-metadata:s:a:0","language=eng",input_file],check=True)
            for title,uid,raw in rows:
                with self.subTest(flow=title):
                    steps=interchange.from_native({**json.loads(raw),"Name":title,"Uid":uid})["steps"]
                    self.assertFalse(graph.is_native_draft(steps),steps.get("diagnostics"))
                    original="/Movies/Example (2020)/source.mkv" if "Movie" in title else "/TV/Show/Season 2/Show.S02E03.mkv"
                    name=Path(original).name
                    path=input_file
                    for i,op in enumerate(graph.iterate(steps,lambda:name,lambda:path,source_name=original,
                                         library_context={"LibraryOutput":{"ReplaceOriginal":True}})):
                        dest=root/f"{i}-{title.replace('/','-')}"
                        name=apply(op,path,dest,name)
                        path=dest
                    streams=json.loads(subprocess.check_output(["ffprobe","-v","error","-show_streams","-of","json",path]))["streams"]
                    self.assertEqual(streams[0]["codec_name"],"av1" if "AV1" in title else "hevc")
                    self.assertTrue(any(s["codec_name"]=="aac" for s in streams))
