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

    def test_new_id_is_a_uuid_as_text(self):
        result, _ = self.run_code(
            "const first = job.new_id(); return [typeof first, first !== job.new_id(), typeof job.new_guid,"
            " /^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$/.test(first)].join('|');")
        self.assertEqual(result["value"], "string|true|undefined|true")

    def test_vars_reads_and_writes_by_published_name(self):
        result, _ = self.run_code(
            "vars.set('made.here', 7); vars.set('file.name', 'renamed');"
            "return [vars.get('file.path').endsWith('sample.txt'), vars.has('file.path'), vars.has('file.size'),"
            " vars.get('count'), vars.get('made.here'), vars.remove('count'), vars.has('count')].join('|');",
            {"count": 3})
        self.assertEqual(result["value"], "true|true|false|3|7|true|false")
        self.assertEqual(result["variables"].get("file.name"), "renamed")
        self.assertNotIn("count", result["variables"])


class ScriptDurationTests(unittest.TestCase):
    def run_code(self, code, variables):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "sample.txt"
            path.write_text("sample")
            lines = []
            variables["file.path"] = str(path)
            result = native_javascript.run_flow_code(code, variables, str(path), str(path), lines.append)
            return result, lines

    def test_a_duration_is_a_number_of_seconds(self):
        from native_media import VideoTimeSpan

        variables = {"video_info.original_duration": VideoTimeSpan(90.5), "label": "00:00:07"}
        result, lines = self.run_code(
            "const held = vars.get('video_info.original_duration');"
            "log.info(job.replace_variables('{video_info.original_duration}'));"
            "return [typeof held, held, vars.get('label')].join('|');", variables)
        self.assertEqual(result["value"], "number|90.5|00:00:07")
        self.assertEqual(lines, ["Info: 00:01:30.5000000"])
        self.assertIsInstance(variables["video_info.original_duration"], VideoTimeSpan)
        self.assertEqual(variables["video_info.original_duration"], "00:01:30.5000000")
        self.assertIs(type(variables["label"]), str)

    def test_a_changed_duration_is_stored_for_the_next_step(self):
        from native_media import VideoTimeSpan

        variables = {"video_info.original_duration": VideoTimeSpan(4)}
        self.run_code("vars.set('video_info.original_duration', vars.get('video_info.original_duration') * 2 + 0.25);"
                      "return 1;", variables)
        self.assertIsInstance(variables["video_info.original_duration"], VideoTimeSpan)
        self.assertEqual(variables["video_info.original_duration"], "00:00:08.2500000")

    def test_builder_model_durations_are_seconds(self):
        model = {"CutDuration": "00:00:30", "StartTime": None,
                 "VideoInfo": {"VideoStreams": [{"Duration": "00:02:00"}], "Chapters": [{"Start": "00:00:00", "End": "00:01:00"}]}}
        variables = {"FfmpegBuilderModel": model}
        result, _ = self.run_code(
            "const model = vars.get('FfmpegBuilderModel');"
            "const seen = [model.CutDuration, model.StartTime, model.VideoInfo.VideoStreams[0].Duration,"
            "              model.VideoInfo.Chapters[0].End].join('|');"
            "model.VideoInfo.Chapters[0].End = 45; return seen;", variables)
        self.assertEqual(result["value"], "30||120|60")
        stored = variables["FfmpegBuilderModel"]
        self.assertEqual((stored["CutDuration"], stored["VideoInfo"]["VideoStreams"][0]["Duration"]),
                         ("00:00:30", "00:02:00"))
        self.assertEqual(stored["VideoInfo"]["Chapters"][0]["End"], "00:00:45")

    def test_record_additional_info_takes_expiry_in_seconds(self):
        seen = []
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "sample.txt"
            path.write_text("sample")
            result = native_javascript.run_flow_code(
                "job.record_additional_info('Speed', 12.5, 2, 90); job.record_additional_info('Note', 'ready');"
                "try { job.record_additional_info('Bad', 1, 0, '00:01:00'); } catch (error) { return error.name; }",
                {"file.path": str(path)}, str(path), str(path), lambda _: None,
                on_step_info=lambda *event: seen.append(event))
        self.assertEqual(result["value"], "TypeError")
        self.assertEqual(seen, [("Speed", 12.5, 2, 90), ("Note", "ready", 0, None)])


if __name__ == "__main__":
    unittest.main()
