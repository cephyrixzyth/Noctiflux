import tempfile
import unittest
from pathlib import Path

import native_javascript


class ScriptNameTests(unittest.TestCase):
    def run_code(self, code, variables=None):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "sample.txt"
            path.write_text("sample")
            lines = []
            result = native_javascript.run_flow_code(code, {"file.path": str(path), **(variables or {})},
                                                     str(path), str(path), lines.append)
            return result, lines

    def test_log_writes_each_level(self):
        result, lines = self.run_code("log.info('a'); log.warn('b'); log.error('c'); log.debug('d'); return 1;")
        self.assertEqual((result["ok"], result["value"]), (True, 1))
        self.assertEqual(lines, ["Info: a", "Warn: b", "Error: c", "Debug: d"])

    def test_earlier_names_are_not_defined(self):
        result, _ = self.run_code(
            "return [typeof Variables, typeof Logger, typeof Flow, Array.isArray(vars.names())].join('|');")
        self.assertEqual(result["value"], "undefined|undefined|undefined|true")

    def test_job_exposes_members_in_lower_case(self):
        result, _ = self.run_code(
            "return [job.working_file_name, typeof job.get_variable, typeof job.fail, job.WorkingFileName].join('|');")
        self.assertEqual(result["value"], "sample.txt|function|function|")

    def test_vars_reads_and_writes_by_published_name(self):
        result, _ = self.run_code(
            "vars.set('made.here', 7); vars.set('file.name', 'renamed');"
            "return [vars.get('file.path').endsWith('sample.txt'), vars.has('file.path'), vars.has('file.size'),"
            " vars.get('count'), vars.get('made.here'), vars.remove('count'), vars.has('count')].join('|');",
            {"count": 3})
        self.assertEqual(result["value"], "true|true|false|3|7|true|false")
        self.assertEqual(result["variables"].get("file.name"), "renamed")
        self.assertNotIn("count", result["variables"])


if __name__ == "__main__":
    unittest.main()
