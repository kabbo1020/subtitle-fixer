"""Tests for subtitle_fixer. Run: python3 -m unittest discover -s tests -v"""

import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import subtitle_fixer as sf  # noqa: E402
from subtitle_fixer import Cue  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent

SAMPLE_SRT = """1
00:00:01,000 --> 00:00:03,500
Hello there.

2
00:00:04,000 --> 00:00:06,000
General Kenobi.
You are a bold one.

3
00:01:00,000 --> 00:01:02,250
One minute in.
"""

SAMPLE_VTT = """WEBVTT - sample

NOTE
This is a comment block
spanning two lines.

intro-cue
00:01.000 --> 00:03.500 align:center position:50%
Hello there.

00:00:04.000 --> 00:00:06.000
General Kenobi.
"""


class TestTimestamps(unittest.TestCase):
    def test_parse_srt_timestamp(self):
        self.assertEqual(sf.parse_timestamp("00:01:02,500"), 62_500)

    def test_parse_vtt_timestamp(self):
        self.assertEqual(sf.parse_timestamp("01:02:03.004"), 3_723_004)

    def test_parse_short_vtt_timestamp(self):
        self.assertEqual(sf.parse_timestamp("02:03.500"), 123_500)

    def test_parse_fraction_padding(self):
        self.assertEqual(sf.parse_timestamp("00:00:01.5"), 1500)
        self.assertEqual(sf.parse_timestamp("00:00:01.05"), 1050)

    def test_parse_timestamp_rejects_garbage(self):
        with self.assertRaises(sf.SubtitleError):
            sf.parse_timestamp("not-a-time")

    def test_parse_timestamp_rejects_60_seconds(self):
        with self.assertRaises(sf.SubtitleError):
            sf.parse_timestamp("00:00:60,000")

    def test_format_timestamp_srt_and_vtt(self):
        self.assertEqual(sf.format_timestamp(62_500, ","), "00:01:02,500")
        self.assertEqual(sf.format_timestamp(62_500, "."), "00:01:02.500")

    def test_format_timestamp_hours_and_clamp(self):
        self.assertEqual(sf.format_timestamp(3_723_004), "01:02:03,004")
        self.assertEqual(sf.format_timestamp(-500), "00:00:00,000")

    def test_parse_time_value_seconds_and_timestamp(self):
        self.assertEqual(sf.parse_time_value("62.5"), 62_500)
        self.assertEqual(sf.parse_time_value("00:01:02.500"), 62_500)
        self.assertEqual(sf.parse_time_value("-1.25"), -1250)


class TestParsing(unittest.TestCase):
    def test_parse_srt_basic(self):
        cues = sf.parse_srt(SAMPLE_SRT)
        self.assertEqual(len(cues), 3)
        self.assertEqual(cues[0], Cue(1000, 3500, "Hello there."))
        self.assertEqual(cues[1].text, "General Kenobi.\nYou are a bold one.")

    def test_parse_srt_bom_and_crlf(self):
        text = "\ufeff" + SAMPLE_SRT.replace("\n", "\r\n")
        cues = sf.parse_srt(text)
        self.assertEqual(len(cues), 3)
        self.assertEqual(cues[2].start_ms, 60_000)

    def test_parse_srt_missing_index_and_extra_blanks(self):
        text = (
            "\n\n00:00:01,000 --> 00:00:02,000\nFirst\n\n\n\n"
            "00:00:03,000 --> 00:00:04,000\nSecond\n"
        )
        cues = sf.parse_srt(text)
        self.assertEqual([c.text for c in cues], ["First", "Second"])

    def test_parse_srt_no_blank_line_between_cues(self):
        text = (
            "1\n00:00:01,000 --> 00:00:02,000\nFirst\n"
            "2\n00:00:03,000 --> 00:00:04,000\nSecond\n"
        )
        cues = sf.parse_srt(text)
        self.assertEqual([c.text for c in cues], ["First", "Second"])

    def test_parse_srt_malformed_block_skipped(self):
        text = (
            "this is not a cue\njust junk\n\n"
            "1\n00:00:01,000 --> 00:00:02,000\nReal cue\n\n"
            "2\n99:99:99,999 --> also bad\nBroken\n"
        )
        cues = sf.parse_srt(text)
        self.assertEqual(len(cues), 1)
        self.assertEqual(cues[0].text, "Real cue")

    def test_parse_empty_file(self):
        self.assertEqual(sf.parse_srt(""), [])
        self.assertEqual(sf.parse_vtt(""), [])
        self.assertEqual(sf.parse_vtt("WEBVTT\n"), [])

    def test_parse_vtt_note_identifier_and_settings(self):
        cues = sf.parse_vtt(SAMPLE_VTT)
        self.assertEqual(len(cues), 2)
        self.assertEqual(cues[0].identifier, "intro-cue")
        self.assertEqual(cues[0].start_ms, 1000)
        self.assertEqual(cues[0].end_ms, 3500)
        self.assertEqual(cues[1].text, "General Kenobi.")

    def test_parse_vtt_style_block_skipped(self):
        text = (
            "WEBVTT\n\nSTYLE\n::cue { color: lime }\n\n"
            "00:01.000 --> 00:02.000\nHi\n"
        )
        cues = sf.parse_vtt(text)
        self.assertEqual(len(cues), 1)
        self.assertEqual(cues[0].text, "Hi")

    def test_detect_format(self):
        self.assertEqual(sf.detect_format(SAMPLE_VTT), "vtt")
        self.assertEqual(sf.detect_format(SAMPLE_SRT), "srt")
        self.assertEqual(sf.detect_format("", "movie.vtt"), "vtt")
        # Content wins over a wrong extension.
        self.assertEqual(sf.detect_format(SAMPLE_VTT, "movie.srt"), "vtt")


class TestRendering(unittest.TestCase):
    def test_render_srt_renumbers_and_comma(self):
        out = sf.render_srt([Cue(1000, 2000, "A"), Cue(3000, 4000, "B\nC")])
        self.assertIn("1\n00:00:01,000 --> 00:00:02,000\nA", out)
        self.assertIn("2\n00:00:03,000 --> 00:00:04,000\nB\nC", out)

    def test_render_vtt_header_dot_and_identifier(self):
        out = sf.render_vtt([Cue(1000, 2000, "A", identifier="cue-1")])
        self.assertTrue(out.startswith("WEBVTT\n"))
        self.assertIn("cue-1\n00:00:01.000 --> 00:00:02.000\nA", out)

    def test_srt_vtt_round_trip(self):
        cues = sf.parse_srt(SAMPLE_SRT)
        back = sf.parse_vtt(sf.render_vtt(cues))
        self.assertEqual(
            [(c.start_ms, c.end_ms, c.text) for c in back],
            [(c.start_ms, c.end_ms, c.text) for c in cues],
        )
        back2 = sf.parse_srt(sf.render_srt(back))
        self.assertEqual(
            [(c.start_ms, c.end_ms, c.text) for c in back2],
            [(c.start_ms, c.end_ms, c.text) for c in cues],
        )

    def test_render_empty(self):
        self.assertEqual(sf.render_srt([]), "")
        self.assertEqual(sf.render_vtt([]), "WEBVTT\n")


class TestShiftScaleSync(unittest.TestCase):
    def test_shift_forward(self):
        cues = sf.shift_cues([Cue(1000, 2000, "A")], 2500)
        self.assertEqual(cues[0].start_ms, 3500)
        self.assertEqual(cues[0].end_ms, 4500)

    def test_shift_backward_clamps_start_at_zero(self):
        cues = sf.shift_cues([Cue(1000, 3000, "A")], -2000)
        self.assertEqual(len(cues), 1)
        self.assertEqual(cues[0].start_ms, 0)
        self.assertEqual(cues[0].end_ms, 1000)

    def test_shift_drops_cues_ending_at_or_before_zero(self):
        cues = sf.shift_cues(
            [Cue(0, 1000, "gone"), Cue(5000, 6000, "kept")], -2000
        )
        self.assertEqual([c.text for c in cues], ["kept"])

    def test_scale_factor(self):
        cues = sf.scale_cues([Cue(10_000, 20_000, "A")], 1.5)
        self.assertEqual((cues[0].start_ms, cues[0].end_ms), (15_000, 30_000))

    def test_scale_rejects_non_positive(self):
        with self.assertRaises(sf.SubtitleError):
            sf.scale_cues([Cue(0, 1000, "A")], 0)
        with self.assertRaises(sf.SubtitleError):
            sf.scale_cues([Cue(0, 1000, "A")], -1)

    def test_fps_factor_25_to_23976(self):
        factor = sf.fps_factor(25, 23.976)
        self.assertAlmostEqual(factor, 1.0427, places=4)
        cues = sf.scale_cues([Cue(60_000, 62_000, "A")], factor)
        self.assertGreater(cues[0].start_ms, 60_000)

    def test_two_point_sync_pure_offset(self):
        cues = [Cue(60_000, 62_000, "A"), Cue(120_000, 122_000, "B")]
        synced = sf.two_point_sync(cues, 60_000, 62_000, 120_000, 122_000)
        self.assertEqual(synced[0].start_ms, 62_000)
        self.assertEqual(synced[1].start_ms, 122_000)

    def test_two_point_sync_fixes_drift(self):
        # Subtitle clock runs slow: at 60 s it is 2 s early, at 3600 s it
        # is 72 s early. A middle cue must land halfway in correction.
        cues = [Cue(60_000, 61_000, "start"),
                Cue(1_830_000, 1_831_000, "middle"),
                Cue(3_600_000, 3_601_000, "end")]
        synced = sf.two_point_sync(
            cues, 60_000, 62_000, 3_600_000, 3_672_000
        )
        self.assertEqual(synced[0].start_ms, 62_000)
        self.assertEqual(synced[2].start_ms, 3_672_000)
        # slope = 3610000/3540000; middle = 62000 + 1770000*slope = 1867000
        self.assertEqual(synced[1].start_ms, 1_867_000)

    def test_two_point_sync_rejects_same_anchors(self):
        with self.assertRaises(sf.SubtitleError):
            sf.two_point_sync([Cue(0, 1000, "A")], 1000, 2000, 1000, 3000)

    def test_two_point_sync_clamps_negative(self):
        cues = [Cue(0, 500, "early"), Cue(10_000, 11_000, "later")]
        synced = sf.two_point_sync(cues, 10_000, 5_000, 20_000, 15_000)
        # 'early' maps to -5000..-4500 and is dropped.
        self.assertEqual([c.text for c in synced], ["later"])
        self.assertEqual(synced[0].start_ms, 5000)


class TestClean(unittest.TestCase):
    def test_clean_sorts_by_start(self):
        cues = sf.clean_cues([Cue(5000, 6000, "B"), Cue(1000, 2000, "A")])
        self.assertEqual([c.text for c in cues], ["A", "B"])

    def test_clean_fixes_overlap_by_trimming_previous(self):
        cues = sf.clean_cues([Cue(1000, 5000, "A"), Cue(3000, 6000, "B")])
        self.assertEqual(cues[0].end_ms, 3000)
        self.assertEqual(cues[1].start_ms, 3000)

    def test_clean_fixes_invalid_end(self):
        cues = sf.clean_cues([Cue(1000, 1000, "A")])
        self.assertEqual(cues[0].end_ms, 2000)

    def test_clean_removes_duplicate_consecutive(self):
        cues = sf.clean_cues([
            Cue(1000, 2000, "Same line."),
            Cue(2000, 3000, "Same line."),
            Cue(60_000, 61_000, "Same line."),  # real repeat later: kept
        ])
        self.assertEqual(len(cues), 2)
        self.assertEqual(cues[0].end_ms, 3000)  # merged cover

    def test_clean_strip_tags(self):
        cues = sf.clean_cues(
            [Cue(0, 1000, "<i>Hello</i> <b>world</b> &amp; friends")],
            strip_markup=True,
        )
        self.assertEqual(cues[0].text, "Hello world & friends")

    def test_clean_drops_empty_cues(self):
        cues = sf.clean_cues([Cue(0, 1000, "   "), Cue(2000, 3000, "Real")])
        self.assertEqual([c.text for c in cues], ["Real"])

    def test_clean_keep_overlaps_option(self):
        cues = sf.clean_cues(
            [Cue(1000, 5000, "A"), Cue(3000, 6000, "B")],
            fix_overlaps=False,
        )
        self.assertEqual(cues[0].end_ms, 5000)


class TestStats(unittest.TestCase):
    def test_stats_basic(self):
        stats = sf.cue_stats(sf.parse_srt(SAMPLE_SRT))
        self.assertEqual(stats["cue_count"], 3)
        self.assertEqual(stats["first_start_ms"], 1000)
        self.assertEqual(stats["last_end_ms"], 62_250)
        self.assertEqual(stats["duration_ms"], 61_250)
        self.assertEqual(stats["overlap_count"], 0)
        self.assertEqual(stats["invalid_count"], 0)

    def test_stats_empty(self):
        stats = sf.cue_stats([])
        self.assertEqual(stats["cue_count"], 0)
        self.assertIsNone(stats["first_start_ms"])

    def test_stats_gaps_and_overlaps(self):
        cues = [Cue(0, 1000, "A"), Cue(500, 1500, "B"), Cue(20_000, 21_000, "C")]
        stats = sf.cue_stats(cues)
        self.assertEqual(stats["overlap_count"], 1)
        self.assertEqual(stats["max_gap_ms"], 18_500)
        self.assertEqual(stats["gaps_over_5s"], 1)

    def test_stats_reading_speed_warning(self):
        fast = Cue(0, 1000, "x" * 40)  # 40 chars/sec
        slow = Cue(2000, 6000, "short")
        stats = sf.cue_stats([fast, slow], max_cps=20)
        self.assertEqual(stats["reading_speed_warning_count"], 1)
        self.assertEqual(stats["reading_speed_warnings"][0]["cue"], 1)
        self.assertEqual(stats["max_chars_per_second"], 40.0)

    def test_stats_invalid_cue_counted(self):
        stats = sf.cue_stats([Cue(1000, 500, "broken")])
        self.assertEqual(stats["invalid_count"], 1)

    def test_stats_json_serialisable(self):
        json.dumps(sf.cue_stats(sf.parse_srt(SAMPLE_SRT)))


class CliTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, name, content):
        path = self.dir / name
        path.write_text(content, encoding="utf-8")
        return path

    def run_cli(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = sf.main(argv)
        return code, out.getvalue(), err.getvalue()


class TestCli(CliTestCase):
    def test_cli_shift_creates_shifted_file(self):
        src = self.write("movie.srt", SAMPLE_SRT)
        code, out, _ = self.run_cli(["shift", str(src), "--by", "2.5"])
        self.assertEqual(code, 0)
        shifted = self.dir / "movie.shifted.srt"
        self.assertTrue(shifted.exists())
        cues = sf.parse_srt(shifted.read_text())
        self.assertEqual(cues[0].start_ms, 3500)
        # Original untouched.
        self.assertEqual(sf.parse_srt(src.read_text())[0].start_ms, 1000)

    def test_cli_shift_negative_offset(self):
        src = self.write("movie.srt", SAMPLE_SRT)
        code, _, _ = self.run_cli(["shift", str(src), "--by", "-1.25"])
        self.assertEqual(code, 0)
        cues = sf.parse_srt((self.dir / "movie.shifted.srt").read_text())
        self.assertEqual(cues[0].start_ms, 0)  # 1000 - 1250 clamps to 0
        self.assertEqual(cues[0].end_ms, 2250)

    def test_cli_refuses_overwrite_without_force(self):
        src = self.write("movie.srt", SAMPLE_SRT)
        self.write("movie.shifted.srt", "existing")
        code, _, err = self.run_cli(["shift", str(src), "--by", "1"])
        self.assertEqual(code, 1)
        self.assertIn("refusing to overwrite", err)
        code, _, _ = self.run_cli(["shift", str(src), "--by", "1", "--force"])
        self.assertEqual(code, 0)

    def test_cli_in_place_with_backup(self):
        src = self.write("movie.srt", SAMPLE_SRT)
        code, _, _ = self.run_cli(
            ["shift", str(src), "--by", "1", "--in-place", "--backup"]
        )
        self.assertEqual(code, 0)
        self.assertEqual(sf.parse_srt(src.read_text())[0].start_ms, 2000)
        backup = self.dir / "movie.srt.bak"
        self.assertTrue(backup.exists())
        self.assertEqual(sf.parse_srt(backup.read_text())[0].start_ms, 1000)

    def test_cli_convert_srt_to_vtt_and_back(self):
        src = self.write("movie.srt", SAMPLE_SRT)
        code, _, _ = self.run_cli(["convert", str(src), "--to", "vtt"])
        self.assertEqual(code, 0)
        vtt = self.dir / "movie.vtt"
        self.assertTrue(vtt.read_text().startswith("WEBVTT"))
        code, _, _ = self.run_cli(
            ["convert", str(vtt), "--to", "srt", "--force"]
        )
        self.assertEqual(code, 0)

    def test_cli_convert_requires_to(self):
        src = self.write("movie.srt", SAMPLE_SRT)
        code, _, err = self.run_cli(["convert", str(src)])
        self.assertEqual(code, 2)
        self.assertIn("--to", err)

    def test_cli_scale_fps_preset(self):
        src = self.write("movie.srt", SAMPLE_SRT)
        code, _, _ = self.run_cli(
            ["scale", str(src), "--fps-from", "25", "--fps-to", "23.976"]
        )
        self.assertEqual(code, 0)
        cues = sf.parse_srt((self.dir / "movie.scaled.srt").read_text())
        self.assertEqual(cues[2].start_ms, round(60_000 * 25 / 23.976))

    def test_cli_sync_two_anchors(self):
        src = self.write("movie.srt", SAMPLE_SRT)
        code, _, _ = self.run_cli([
            "sync", str(src),
            "--anchor1", "00:00:01.000=00:00:03.000",
            "--anchor2", "60=64",
        ])
        self.assertEqual(code, 0)
        cues = sf.parse_srt((self.dir / "movie.synced.srt").read_text())
        self.assertEqual(cues[0].start_ms, 3000)
        self.assertEqual(cues[2].start_ms, 64_000)

    def test_cli_clean_strip_tags(self):
        src = self.write(
            "messy.srt",
            "1\n00:00:02,000 --> 00:00:05,000\n<i>Late</i> cue\n\n"
            "2\n00:00:01,000 --> 00:00:03,000\nEarly cue\n",
        )
        code, _, _ = self.run_cli(["clean", str(src), "--strip-tags"])
        self.assertEqual(code, 0)
        cues = sf.parse_srt((self.dir / "messy.cleaned.srt").read_text())
        self.assertEqual([c.text for c in cues], ["Early cue", "Late cue"])
        self.assertEqual(cues[0].end_ms, 2000)  # overlap trimmed

    def test_cli_stats_text_and_json(self):
        src = self.write("movie.srt", SAMPLE_SRT)
        code, out, _ = self.run_cli(["stats", str(src)])
        self.assertEqual(code, 0)
        self.assertIn("cues:", out)
        code, out, _ = self.run_cli(["stats", str(src), "--json"])
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["cue_count"], 3)
        self.assertEqual(payload["file"], str(src))

    def test_cli_batch_out_dir(self):
        a = self.write("a.srt", SAMPLE_SRT)
        b = self.write("b.vtt", SAMPLE_VTT)
        out_dir = self.dir / "fixed"
        code, _, _ = self.run_cli(
            ["shift", str(a), str(b), "--by", "1", "--out-dir", str(out_dir)]
        )
        self.assertEqual(code, 0)
        self.assertTrue((out_dir / "a.shifted.srt").exists())
        self.assertTrue((out_dir / "b.shifted.vtt").exists())

    def test_cli_missing_file_is_friendly_error(self):
        code, _, err = self.run_cli(
            ["shift", str(self.dir / "nope.srt"), "--by", "1"]
        )
        self.assertEqual(code, 1)
        self.assertIn("error:", err)

    def test_cli_empty_file_warns_but_succeeds(self):
        src = self.write("empty.srt", "")
        code, _, err = self.run_cli(["shift", str(src), "--by", "1"])
        self.assertEqual(code, 0)
        self.assertIn("no cues", err)

    def test_cli_output_option_single_file(self):
        src = self.write("movie.srt", SAMPLE_SRT)
        dest = self.dir / "custom-name.srt"
        code, _, _ = self.run_cli(
            ["shift", str(src), "--by", "1", "-o", str(dest)]
        )
        self.assertEqual(code, 0)
        self.assertTrue(dest.exists())

    def test_cli_subprocess_help_and_version(self):
        result = subprocess.run(
            [sys.executable, str(ROOT / "subtitle_fixer.py"), "--help"],
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0)
        self.assertIn("shift", result.stdout)
        result = subprocess.run(
            [sys.executable, str(ROOT / "subtitle_fixer.py"), "stats",
             str(ROOT / "examples" / "sample.srt"), "--json"],
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0)
        self.assertGreater(json.loads(result.stdout)["cue_count"], 0)


if __name__ == "__main__":
    unittest.main()
