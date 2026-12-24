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

    def test_a_missing_name_is_a_plain_answer_or_a_type_error(self):
        result, _ = self.run_code(
            "const errors = [];"
            "for (const call of [() => job.get_safe_name(null), () => job.matches_variable(null, 'x'),"
            "                    () => job.update_variables(3), () => job.set_metadata('text')]) {"
            "  try { call(); errors.push('none'); } catch (error) { errors.push(error.name + ':' + error.message); }"
            "}"
            "return [job.has_plugin(null), job.get_tool_path(null), job.get_safe_filename(null), ...errors].join('|');")
        self.assertEqual(result["value"], "false|||TypeError:Expected a name|TypeError:Expected a variable name|"
                                          "TypeError:Expected an object of variables|TypeError:Expected an object of metadata")

    def test_copy_and_move_answer_ok_and_error(self):
        def host(message):
            failed = message["path"] == "missing"
            return {"operationResult": {"Value": not failed, "ValueOrDefault": not failed,
                                        "Error": "File does not exist" if failed else None, "IsFailed": failed}}

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "sample.txt"
            path.write_text("sample")
            result = native_javascript.run_flow_code(
                "return JSON.stringify([job.move_file('there'), job.copy_file('sample.txt', 'missing')]);",
                {"file.path": str(path)}, str(path), str(path), lambda _: None, working_file_access=host)
        self.assertEqual(result["value"], '[{"ok":true,"error":null},{"ok":false,"error":"File does not exist"}]')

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
