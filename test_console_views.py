"""What the console's page asks the server for: the rows of one queue view, a page at a time."""
from contextlib import closing
from http.server import ThreadingHTTPServer
import http.client
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch

import app


class ConsoleViewTests(unittest.TestCase):
    def test_only_the_shown_rows_are_sent(self):
        with TemporaryDirectory() as temp, patch.object(app, "DATA", Path(temp)):
            app.setup()
            with closing(app.db()) as con, con:
                for number in range(5):
                    con.execute("INSERT INTO jobs VALUES(?,?,'Copy file','[]','Queued','','')",
                                (f"job-{number}", f"Holiday clip {number}.mkv"))
            with ThreadingHTTPServer(("127.0.0.1", 0), app.Handler) as server, \
                    patch.object(app, "PORT", server.server_port):
                threading.Thread(target=server.serve_forever, daemon=True).start()

                def snapshot(query):
                    with closing(http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)) as client:
                        client.request("GET", "/api" + query)
                        reply = client.getresponse()
                        return reply.status, json.loads(reply.read())

                try:
                    self.assertEqual(len(snapshot("")[1]["jobs"]), 5)
                    self.assertEqual(snapshot("?jobs=view")[1]["jobs"], [])

                    _, page = snapshot("?jobs=view&queue=1&status=0&shown=2")
                    self.assertEqual(page["queueView"]["total"], 5)
                    self.assertEqual({job["id"] for job in page["jobs"]},
                                     {row["id"] for row in page["queueView"]["rows"]})
                    self.assertEqual(len(page["jobs"]), 2)

                    _, page = snapshot("?jobs=view&queue=1&status=0&filter=CLIP%203")
                    self.assertEqual([job["id"] for job in page["jobs"]], ["job-3"])
                    _, page = snapshot("?jobs=view&queue=1&status=0&filter=absent")
                    self.assertEqual((page["jobs"], page["queueView"]["total"]), ([], 0))
                    self.assertEqual(snapshot("?jobs=view&queue=1&shown=0")[0], 400)
                finally:
                    server.shutdown()


if __name__ == "__main__":
    unittest.main()
