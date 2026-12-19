#!/usr/bin/env python3
"""subtitle-fixer: fix out-of-sync SRT and WebVTT subtitles.

A dependency-free Python 3.10+ command-line tool to shift subtitle delay,
rescale timing (including frame-rate conversion), resync drifting subtitles
with two anchor points, convert between SRT and WebVTT, clean common
subtitle problems, and report timing / reading-speed statistics.

Examples:
    python3 subtitle_fixer.py shift movie.srt --by 2.5
    python3 subtitle_fixer.py shift movie.srt --by -1.25 --in-place --backup
    python3 subtitle_fixer.py scale movie.srt --fps-from 25 --fps-to 23.976
    python3 subtitle_fixer.py sync movie.srt \
        --anchor1 00:01:00.000=00:01:02.000 \
        --anchor2 01:30:00.000=01:31:10.000
    python3 subtitle_fixer.py convert movie.srt --to vtt
    python3 subtitle_fixer.py clean movie.srt --strip-tags
    python3 subtitle_fixer.py stats movie.srt --json
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Iterable, Optional, Sequence

__version__ = "1.0.0"

# Reading-speed threshold (visible characters per second) above which a cue
# is flagged in `stats`. ~20 cps is a common upper guideline for subtitles.
DEFAULT_MAX_CPS = 20.0

_TIMESTAMP_RE = re.compile(
    r"^\s*(?:(\d+):)?(\d{1,2}):(\d{2})(?:[.,](\d{1,3}))?\s*$"
)
_TIMING_RE = re.compile(
    r"^\s*(\S+)\s+-->\s+(\S+)(?:\s+.*)?$"
)
_TAG_RE = re.compile(r"<[^>]+>")
# WebVTT voice/class tags can also appear as e.g. <v Speaker>text</v>.
_ENTITY_MAP = {
    "&amp;": "&",
    "&lt;": "<",
    "&gt;": ">",
    "&nbsp;": " ",
    "&quot;": '"',
    "&#39;": "'",
    "&apos;": "'",
}


class SubtitleError(Exception):
    """A friendly, user-facing error (bad input, refused overwrite, ...)."""


@dataclass
class Cue:
    """One subtitle cue. Times are integer milliseconds."""

    start_ms: int
    end_ms: int
    text: str
    identifier: Optional[str] = None

    @property
    def duration_ms(self) -> int:
        return self.end_ms - self.start_ms

    def visible_text(self) -> str:
        """Text with markup tags removed (for stats / duplicate checks)."""
        return strip_tags(self.text)


# ---------------------------------------------------------------------------
# Timestamp helpers
# ---------------------------------------------------------------------------

def parse_timestamp(value: str) -> int:
    """Parse 'HH:MM:SS,mmm', 'HH:MM:SS.mmm' or 'MM:SS.mmm' to milliseconds.

    Raises SubtitleError on malformed input.
    """
    match = _TIMESTAMP_RE.match(value.strip())
    if not match:
        raise SubtitleError(f"invalid timestamp: {value!r}")
    hours_s, minutes_s, seconds_s, millis_s = match.groups()
    hours = int(hours_s) if hours_s else 0
    minutes = int(minutes_s)
    seconds = int(seconds_s)
    if minutes >= 60 or seconds >= 60:
        raise SubtitleError(f"invalid timestamp: {value!r}")
    # ".5" means 500 ms, ".05" means 50 ms: right-pad to 3 digits.
    millis = int((millis_s or "0").ljust(3, "0"))
    return ((hours * 60 + minutes) * 60 + seconds) * 1000 + millis


def parse_time_value(value: str) -> int:
    """Parse a CLI time: plain seconds ('62.5') or a timestamp.

    Accepts '90', '90.5', '01:30.500', '00:01:30,500'. Negative plain
    seconds are allowed (useful for anchors near zero is not typical, but
    harmless); negative timestamps are not.
    """
    text = value.strip()
    if ":" in text:
        return parse_timestamp(text)
    try:
        seconds = float(text)
    except ValueError:
        raise SubtitleError(
            f"invalid time {value!r}: use seconds (e.g. 62.5) "
            "or a timestamp (e.g. 00:01:02.500)"
        ) from None
    return int(round(seconds * 1000))


def format_timestamp(ms: int, separator: str = ",") -> str:
    """Format milliseconds as HH:MM:SS<sep>mmm. Negative values clamp to 0."""
    ms = max(0, int(ms))
    hours, rem = divmod(ms, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    seconds, millis = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}{separator}{millis:03d}"


def strip_tags(text: str) -> str:
    """Remove HTML/VTT markup tags and decode a few common entities."""
    cleaned = _TAG_RE.sub("", text)
    for entity, char in _ENTITY_MAP.items():
        cleaned = cleaned.replace(entity, char)
    return cleaned


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------

def detect_format(text: str, filename: str = "") -> str:
    """Return 'vtt' or 'srt'. Content wins; extension is the fallback."""
    stripped = text.lstrip("\ufeff \t\r\n")
    if stripped.startswith("WEBVTT"):
        return "vtt"
    suffix = Path(filename).suffix.lower()
    if suffix == ".vtt":
        return "vtt"
    if suffix == ".srt":
        return "srt"
    # A timing line with a dot-millisecond timestamp and no index numbers is
    # ambiguous; default to SRT, whose parser also accepts dot timestamps.
    return "srt"


def _normalise_lines(text: str) -> list[str]:
    text = text.lstrip("\ufeff")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return text.split("\n")


def _parse_timing_line(line: str) -> Optional[tuple[int, int]]:
    match = _TIMING_RE.match(line)
    if not match:
        return None
    try:
        return parse_timestamp(match.group(1)), parse_timestamp(match.group(2))
    except SubtitleError:
        return None


def parse_srt(text: str) -> list[Cue]:
    """Parse SRT content tolerantly.

    Handles BOM, CRLF, missing index numbers, extra blank lines, dot or
    comma milliseconds, and multi-line cue text. Malformed blocks (no valid
    timing line) are skipped rather than crashing the whole file.
    """
    lines = _normalise_lines(text)
    cues: list[Cue] = []
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i].strip()
        if not line:
            i += 1
            continue
        timing = _parse_timing_line(line)
        if timing is None:
            # Possible index number: the timing line should be next.
            if line.isdigit() and i + 1 < n:
                timing = _parse_timing_line(lines[i + 1].strip())
                if timing is not None:
                    i += 1  # consume the index line
            if timing is None:
                i += 1  # skip junk / malformed block line
                continue
        start_ms, end_ms = timing
        i += 1
        text_lines: list[str] = []
        while i < n:
            current = lines[i]
            if not current.strip():
                i += 1
                break
            # A new cue starting without a separating blank line.
            if _parse_timing_line(current.strip()) is not None:
                break
            if (
                current.strip().isdigit()
                and i + 1 < n
                and _parse_timing_line(lines[i + 1].strip()) is not None
                and text_lines
            ):
                break
            text_lines.append(current.rstrip())
            i += 1
        cues.append(Cue(start_ms, end_ms, "\n".join(text_lines).strip("\n")))
    return cues


def parse_vtt(text: str) -> list[Cue]:
    """Parse WebVTT content tolerantly.

    Handles BOM, CRLF, the WEBVTT header (with optional trailing text),
    NOTE / STYLE / REGION blocks, cue identifiers, cue settings after the
    end timestamp (ignored), MM:SS.mmm timestamps, and multi-line text.
    Malformed blocks are skipped.
    """
    lines = _normalise_lines(text)
    cues: list[Cue] = []
    i = 0
    n = len(lines)
    # Skip header line if present.
    while i < n and not lines[i].strip():
        i += 1
    if i < n and lines[i].lstrip("\ufeff").strip().startswith("WEBVTT"):
        i += 1
    while i < n:
        line = lines[i].strip()
        if not line:
            i += 1
            continue
        upper = line.upper()
        if upper == "NOTE" or upper.startswith("NOTE ") or upper.startswith("NOTE\t"):
            i = _skip_block(lines, i)
            continue
        if upper in ("STYLE", "REGION"):
            i = _skip_block(lines, i)
            continue
        timing = _parse_timing_line(line)
        identifier: Optional[str] = None
        if timing is None:
            # Possible cue identifier: timing line should be next.
            if i + 1 < n:
                timing = _parse_timing_line(lines[i + 1].strip())
                if timing is not None:
                    identifier = line
                    i += 1
            if timing is None:
                i += 1
                continue
        start_ms, end_ms = timing
        i += 1
        text_lines = []
        while i < n:
            current = lines[i]
            if not current.strip():
                i += 1
                break
            if _parse_timing_line(current.strip()) is not None and text_lines:
                break
            text_lines.append(current.rstrip())
            i += 1
        cues.append(
            Cue(start_ms, end_ms, "\n".join(text_lines).strip("\n"), identifier)
        )
    return cues


def _skip_block(lines: list[str], i: int) -> int:
    """Skip a NOTE/STYLE/REGION block: up to and including the blank line."""
    n = len(lines)
    i += 1
    while i < n and lines[i].strip():
        i += 1
    return i + 1 if i < n else i


def parse_subtitles(text: str, filename: str = "") -> tuple[list[Cue], str]:
    """Parse subtitle text; return (cues, detected_format)."""
    fmt = detect_format(text, filename)
    cues = parse_vtt(text) if fmt == "vtt" else parse_srt(text)
    return cues, fmt


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------

def render_srt(cues: Sequence[Cue]) -> str:
    """Render cues as SRT (comma milliseconds, renumbered from 1)."""
    blocks = []
    for index, cue in enumerate(cues, start=1):
        blocks.append(
            f"{index}\n"
            f"{format_timestamp(cue.start_ms, ',')} --> "
            f"{format_timestamp(cue.end_ms, ',')}\n"
            f"{cue.text}"
        )
    return "\n\n".join(blocks) + ("\n" if blocks else "")


def render_vtt(cues: Sequence[Cue]) -> str:
    """Render cues as WebVTT (dot milliseconds, identifiers preserved)."""
    blocks = []
    for cue in cues:
        lines = []
        if cue.identifier:
            lines.append(cue.identifier)
        lines.append(
            f"{format_timestamp(cue.start_ms, '.')} --> "
            f"{format_timestamp(cue.end_ms, '.')}"
        )
        lines.append(cue.text)
        blocks.append("\n".join(lines))
    if not blocks:
        return "WEBVTT\n"
    return "WEBVTT\n\n" + "\n\n".join(blocks) + "\n"


def render(cues: Sequence[Cue], fmt: str) -> str:
    if fmt == "vtt":
        return render_vtt(cues)
    if fmt == "srt":
        return render_srt(cues)
    raise SubtitleError(f"unknown format: {fmt!r} (expected 'srt' or 'vtt')")


# ---------------------------------------------------------------------------
# Timing operations
# ---------------------------------------------------------------------------

def _clamp_and_filter(cues: Iterable[Cue]) -> list[Cue]:
    """Clamp negative starts to 0; drop cues that end at or before 0.

    A cue that starts before 0 but ends after 0 is kept with its start
    clamped to 0 (it is still partly visible). A cue ending at/before 0
    can never be shown, so it is dropped.
    """
    result = []
    for cue in cues:
        if cue.end_ms <= 0:
            continue
        result.append(replace(cue, start_ms=max(0, cue.start_ms)))
    return result


def shift_cues(cues: Sequence[Cue], offset_ms: int) -> list[Cue]:
    """Shift every cue by offset_ms (positive = subtitles appear later)."""
    shifted = [
        replace(cue, start_ms=cue.start_ms + offset_ms,
                end_ms=cue.end_ms + offset_ms)
        for cue in cues
    ]
    return _clamp_and_filter(shifted)


def scale_cues(cues: Sequence[Cue], factor: float) -> list[Cue]:
    """Multiply every timestamp by factor (must be positive)."""
    if factor <= 0:
        raise SubtitleError(f"scale factor must be positive, got {factor}")
    scaled = [
        replace(
            cue,
            start_ms=int(round(cue.start_ms * factor)),
            end_ms=int(round(cue.end_ms * factor)),
        )
        for cue in cues
    ]
    return _clamp_and_filter(scaled)


def fps_factor(fps_from: float, fps_to: float) -> float:
    """Factor converting timings made for fps_from to fps_to playback.

    Subtitles timed for a 25 fps release shown with 23.976 fps video must
    stretch by 25 / 23.976 ~= 1.0427, hence factor = fps_from / fps_to.
    """
    if fps_from <= 0 or fps_to <= 0:
        raise SubtitleError("frame rates must be positive")
    return fps_from / fps_to


def two_point_sync(
    cues: Sequence[Cue],
    sub1_ms: int,
    correct1_ms: int,
    sub2_ms: int,
    correct2_ms: int,
) -> list[Cue]:
    """Linearly resync drifting subtitles from two anchor points.

    Anchor 1 says "the cue shown at sub1 should be at correct1"; anchor 2
    says the same for sub2/correct2. Every timestamp t is mapped with

        correct = correct1 + (t - sub1) * (correct2 - correct1) / (sub2 - sub1)

    This fixes both a constant offset and progressive drift in one pass.
    Results before 0 are clamped/dropped exactly like `shift`.
    """
    if sub1_ms == sub2_ms:
        raise SubtitleError(
            "the two subtitle anchor times must be different"
        )
    if correct1_ms == correct2_ms:
        raise SubtitleError(
            "the two correct anchor times must be different"
        )
    slope = (correct2_ms - correct1_ms) / (sub2_ms - sub1_ms)
    if slope <= 0:
        raise SubtitleError(
            "anchor points would reverse time; check their order"
        )

    def map_time(t: int) -> int:
        return int(round(correct1_ms + (t - sub1_ms) * slope))

    synced = [
        replace(cue, start_ms=map_time(cue.start_ms),
                end_ms=map_time(cue.end_ms))
        for cue in cues
    ]
    return _clamp_and_filter(synced)


# ---------------------------------------------------------------------------
# Cleaning
# ---------------------------------------------------------------------------

def clean_cues(
    cues: Sequence[Cue],
    *,
    strip_markup: bool = False,
    remove_duplicates: bool = True,
    fix_overlaps: bool = True,
    sort: bool = True,
) -> list[Cue]:
    """Clean common subtitle problems.

    - sorts by start time (then end time)
    - optionally strips HTML/VTT tags
    - fixes invalid cues (end <= start) by extending the end to
      start + 1000 ms (overlap fixing may then trim it again)
    - removes duplicate consecutive cues: identical visible text where the
      later cue starts at or before the earlier cue's end + 500 ms; the
      kept cue's end is extended to cover both. Identical lines repeated
      later in the film (a real second "Yes.") are kept.
    - fixes overlaps by trimming the previous cue's end to the next cue's
      start (if that would make it empty, its end becomes start + 1 ms...
      see below: cues that cannot be trimmed sensibly are left and will be
      reported by `stats`)
    - drops cues with empty text
    """
    cleaned: list[Cue] = []
    for cue in cues:
        text = strip_tags(cue.text) if strip_markup else cue.text
        text = text.strip("\n")
        if not text.strip():
            continue
        start, end = cue.start_ms, cue.end_ms
        if end <= start:
            end = start + 1000
        cleaned.append(replace(cue, start_ms=start, end_ms=end, text=text))

    if sort:
        cleaned.sort(key=lambda c: (c.start_ms, c.end_ms))

    if remove_duplicates:
        deduped: list[Cue] = []
        for cue in cleaned:
            if deduped:
                prev = deduped[-1]
                same_text = (
                    prev.visible_text().strip() == cue.visible_text().strip()
                    and cue.visible_text().strip()
                )
                if same_text and cue.start_ms <= prev.end_ms + 500:
                    deduped[-1] = replace(
                        prev, end_ms=max(prev.end_ms, cue.end_ms)
                    )
                    continue
            deduped.append(cue)
        cleaned = deduped

    if fix_overlaps:
        for i in range(len(cleaned) - 1):
            current, nxt = cleaned[i], cleaned[i + 1]
            if nxt.start_ms < current.end_ms:
                # Trim the earlier cue so it ends when the next begins.
                # If both start together, keep a 1 ms sliver rather than
                # producing an invalid end <= start cue.
                new_end = max(nxt.start_ms, current.start_ms + 1)
                cleaned[i] = replace(current, end_ms=new_end)
    return cleaned


# ---------------------------------------------------------------------------
# Statistics
# ---------------------------------------------------------------------------

def cue_stats(cues: Sequence[Cue], max_cps: float = DEFAULT_MAX_CPS) -> dict:
    """Compute timing / reading-speed statistics as a JSON-ready dict."""
    ordered = sorted(cues, key=lambda c: (c.start_ms, c.end_ms))
    count = len(ordered)
    if count == 0:
        return {
            "cue_count": 0,
            "duration_ms": 0,
            "first_start_ms": None,
            "last_end_ms": None,
            "total_visible_chars": 0,
            "average_cue_duration_ms": 0,
            "average_chars_per_second": 0.0,
            "max_chars_per_second": 0.0,
            "gap_count": 0,
            "max_gap_ms": 0,
            "average_gap_ms": 0.0,
            "gaps_over_5s": 0,
            "overlap_count": 0,
            "invalid_count": 0,
            "reading_speed_warning_count": 0,
            "reading_speed_warnings": [],
            "max_cps_threshold": max_cps,
        }

    first_start = ordered[0].start_ms
    last_end = max(c.end_ms for c in ordered)
    total_chars = 0
    durations = []
    warnings = []
    max_cps_seen = 0.0
    cps_values = []
    invalid = 0
    for index, cue in enumerate(ordered, start=1):
        visible = cue.visible_text().replace("\n", " ").strip()
        chars = len(visible)
        total_chars += chars
        durations.append(max(0, cue.duration_ms))
        if cue.end_ms <= cue.start_ms:
            invalid += 1
            continue
        cps = chars / (cue.duration_ms / 1000.0)
        cps_values.append(cps)
        max_cps_seen = max(max_cps_seen, cps)
        if cps > max_cps:
            warnings.append(
                {
                    "cue": index,
                    "start_ms": cue.start_ms,
                    "start": format_timestamp(cue.start_ms, "."),
                    "chars_per_second": round(cps, 1),
                    "text_preview": visible[:60],
                }
            )

    gaps = []
    overlaps = 0
    for prev, nxt in zip(ordered, ordered[1:]):
        gap = nxt.start_ms - prev.end_ms
        if gap > 0:
            gaps.append(gap)
        elif gap < 0:
            overlaps += 1

    return {
        "cue_count": count,
        "duration_ms": max(0, last_end - first_start),
        "first_start_ms": first_start,
        "last_end_ms": last_end,
        "total_visible_chars": total_chars,
        "average_cue_duration_ms": int(round(sum(durations) / count)),
        "average_chars_per_second": (
            round(sum(cps_values) / len(cps_values), 2) if cps_values else 0.0
        ),
        "max_chars_per_second": round(max_cps_seen, 2),
        "gap_count": len(gaps),
        "max_gap_ms": max(gaps) if gaps else 0,
        "average_gap_ms": round(sum(gaps) / len(gaps), 1) if gaps else 0.0,
        "gaps_over_5s": sum(1 for g in gaps if g > 5000),
        "overlap_count": overlaps,
        "invalid_count": invalid,
        "reading_speed_warning_count": len(warnings),
        "reading_speed_warnings": warnings,
        "max_cps_threshold": max_cps,
    }


def format_stats_text(name: str, stats: dict) -> str:
    """Human-readable stats report."""
    if stats["cue_count"] == 0:
        return f"{name}: no cues found"
    lines = [
        f"{name}",
        f"  cues:            {stats['cue_count']}",
        f"  first cue:       {format_timestamp(stats['first_start_ms'], '.')}",
        f"  last cue ends:   {format_timestamp(stats['last_end_ms'], '.')}",
        f"  duration:        {stats['duration_ms'] / 1000:.1f} s",
        f"  avg cue length:  {stats['average_cue_duration_ms']} ms",
        f"  visible chars:   {stats['total_visible_chars']}",
        f"  avg reading:     {stats['average_chars_per_second']} chars/sec",
        f"  max reading:     {stats['max_chars_per_second']} chars/sec",
        f"  gaps:            {stats['gap_count']} "
        f"(max {stats['max_gap_ms']} ms, {stats['gaps_over_5s']} over 5 s)",
        f"  overlaps:        {stats['overlap_count']}",
        f"  invalid cues:    {stats['invalid_count']}",
        f"  too-fast cues:   {stats['reading_speed_warning_count']} "
        f"(over {stats['max_cps_threshold']:g} chars/sec)",
    ]
    for warning in stats["reading_speed_warnings"][:10]:
        lines.append(
            f"    cue {warning['cue']} at {warning['start']}: "
            f"{warning['chars_per_second']} chars/sec "
            f"{warning['text_preview']!r}"
        )
    extra = stats["reading_speed_warning_count"] - 10
    if extra > 0:
        lines.append(f"    ... and {extra} more")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# File handling / CLI
# ---------------------------------------------------------------------------

def read_subtitle_file(path: Path) -> tuple[list[Cue], str]:
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise SubtitleError(f"cannot read {path}: {exc.strerror or exc}") from None
    # utf-8-sig strips a BOM; errors='replace' keeps odd bytes from crashing.
    text = raw.decode("utf-8-sig", errors="replace")
    return parse_subtitles(text, path.name)


def _output_path(
    source: Path,
    *,
    suffix: str,
    extension: str,
    out_dir: Optional[Path],
    output: Optional[Path],
    in_place: bool,
) -> Path:
    if output is not None:
        return output
    if in_place:
        # Same format: overwrite the input. Conversion: new extension next
        # to the input (the original file is left in place).
        return source.with_suffix(extension)
    directory = out_dir if out_dir is not None else source.parent
    return directory / f"{source.stem}{suffix}{extension}"


def write_output(
    destination: Path,
    content: str,
    *,
    source: Path,
    force: bool,
    in_place: bool,
    backup: bool,
) -> None:
    """Write content, refusing to clobber unless allowed.

    Rules: an existing destination is only overwritten with --force, or
    when --in-place explicitly targets the input file itself. --backup
    (with --in-place) first copies the original to '<name>.bak'.
    """
    same_as_source = destination.resolve() == source.resolve() if destination.exists() or source.exists() else destination == source
    if destination.exists() and not force and not (in_place and same_as_source):
        raise SubtitleError(
            f"refusing to overwrite existing file {destination} "
            "(use --force to overwrite)"
        )
    if backup and source.exists():
        backup_path = source.with_name(source.name + ".bak")
        if backup_path.exists() and not force:
            raise SubtitleError(
                f"refusing to overwrite existing backup {backup_path} "
                "(use --force to overwrite)"
            )
        shutil.copyfile(source, backup_path)
    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(content, encoding="utf-8", newline="\n")
    except OSError as exc:
        raise SubtitleError(
            f"cannot write {destination}: {exc.strerror or exc}"
        ) from None


def _parse_anchor(value: str) -> tuple[int, int]:
    if "=" not in value:
        raise SubtitleError(
            f"invalid anchor {value!r}: expected SUBTITLE_TIME=CORRECT_TIME, "
            "e.g. 00:01:00.000=00:01:02.500 or 60=62.5"
        )
    left, right = value.split("=", 1)
    return parse_time_value(left), parse_time_value(right)


def _add_common_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("inputs", nargs="+", metavar="FILE",
                        help="input subtitle file(s), .srt or .vtt")
    parser.add_argument("-o", "--output", type=Path, default=None,
                        help="output file (single input only)")
    parser.add_argument("--out-dir", type=Path, default=None,
                        help="directory for output files (batch mode)")
    parser.add_argument("--in-place", action="store_true",
                        help="overwrite the input file(s) "
                             "(for convert: write the new extension "
                             "beside the input, original kept)")
    parser.add_argument("--backup", action="store_true",
                        help="with --in-place, save '<file>.bak' first")
    parser.add_argument("--force", action="store_true",
                        help="overwrite existing output files")
    parser.add_argument("--to", choices=("srt", "vtt"), default=None,
                        help="output format (default: same as input)")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="subtitle-fixer",
        description="Fix out-of-sync SRT/WebVTT subtitles: shift delay, "
                    "rescale timing, two-point resync for drift, convert, "
                    "clean, and inspect subtitle statistics.",
    )
    parser.add_argument("--version", action="version",
                        version=f"subtitle-fixer {__version__}")
    sub = parser.add_subparsers(dest="command", metavar="COMMAND")

    p_shift = sub.add_parser(
        "shift", help="shift all cues by an offset in seconds")
    _add_common_arguments(p_shift)
    p_shift.add_argument("--by", type=float, required=True, metavar="SECONDS",
                         help="offset in seconds, e.g. 2.5 or -1.25 "
                              "(positive = subtitles later)")

    p_scale = sub.add_parser(
        "scale", help="scale all timings by a factor or frame-rate change")
    _add_common_arguments(p_scale)
    p_scale.add_argument("--factor", type=float, default=None,
                         help="multiply all timestamps by this factor")
    p_scale.add_argument("--fps-from", type=float, default=None,
                         help="frame rate the subtitles were timed for")
    p_scale.add_argument("--fps-to", type=float, default=None,
                         help="frame rate of the video you are watching")

    p_sync = sub.add_parser(
        "sync", help="two-point sync: fix offset + drift from two anchors")
    _add_common_arguments(p_sync)
    p_sync.add_argument("--anchor1", required=True, metavar="SUB=CORRECT",
                        help="first anchor, e.g. 00:01:00.000=00:01:02.000")
    p_sync.add_argument("--anchor2", required=True, metavar="SUB=CORRECT",
                        help="second anchor, e.g. 01:30:00.000=01:31:10.000")

    p_convert = sub.add_parser(
        "convert", help="convert between SRT and WebVTT")
    _add_common_arguments(p_convert)
    # --to is required for convert; argparse cannot easily re-require the
    # shared optional, so it is validated in main() with a friendly error.

    p_clean = sub.add_parser(
        "clean", help="sort, de-duplicate, fix overlaps and invalid cues")
    _add_common_arguments(p_clean)
    p_clean.add_argument("--strip-tags", action="store_true",
                         help="remove HTML/VTT markup tags from cue text")
    p_clean.add_argument("--keep-duplicates", action="store_true",
                         help="do not remove duplicate consecutive cues")
    p_clean.add_argument("--keep-overlaps", action="store_true",
                         help="do not trim overlapping cues")

    p_stats = sub.add_parser(
        "stats", aliases=["info"],
        help="show cue count, duration, gaps, reading-speed warnings")
    p_stats.add_argument("inputs", nargs="+", metavar="FILE",
                         help="input subtitle file(s), .srt or .vtt")
    p_stats.add_argument("--json", action="store_true",
                         help="output statistics as JSON")
    p_stats.add_argument("--max-cps", type=float, default=DEFAULT_MAX_CPS,
                         help="reading-speed warning threshold in "
                              "chars/sec (default: %(default)g)")
    return parser


_SUFFIXES = {
    "shift": ".shifted",
    "scale": ".scaled",
    "sync": ".synced",
    "convert": "",
    "clean": ".cleaned",
}


def _transform(args: argparse.Namespace, cues: list[Cue]) -> list[Cue]:
    command = args.command
    if command == "shift":
        return shift_cues(cues, int(round(args.by * 1000)))
    if command == "scale":
        if args.factor is not None and (
            args.fps_from is not None or args.fps_to is not None
        ):
            raise SubtitleError(
                "use either --factor or --fps-from/--fps-to, not both"
            )
        if args.factor is not None:
            factor = args.factor
        elif args.fps_from is not None and args.fps_to is not None:
            factor = fps_factor(args.fps_from, args.fps_to)
        else:
            raise SubtitleError(
                "scale needs --factor, or both --fps-from and --fps-to"
            )
        return scale_cues(cues, factor)
    if command == "sync":
        sub1, correct1 = _parse_anchor(args.anchor1)
        sub2, correct2 = _parse_anchor(args.anchor2)
        return two_point_sync(cues, sub1, correct1, sub2, correct2)
    if command == "convert":
        return list(cues)
    if command == "clean":
        return clean_cues(
            cues,
            strip_markup=args.strip_tags,
            remove_duplicates=not args.keep_duplicates,
            fix_overlaps=not args.keep_overlaps,
        )
    raise SubtitleError(f"unknown command: {command}")


def _run_stats(args: argparse.Namespace) -> int:
    results = []
    exit_code = 0
    for name in args.inputs:
        path = Path(name)
        try:
            cues, _fmt = read_subtitle_file(path)
        except SubtitleError as exc:
            print(f"error: {exc}", file=sys.stderr)
            exit_code = 1
            continue
        stats = cue_stats(cues, max_cps=args.max_cps)
        results.append({"file": str(path), **stats})
        if not args.json:
            print(format_stats_text(str(path), stats))
    if args.json:
        payload = results[0] if len(results) == 1 else results
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    return exit_code


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.command:
        parser.print_help()
        return 2
    if args.command in ("stats", "info"):
        return _run_stats(args)
    if args.command == "convert" and not args.to:
        print("error: convert needs --to srt or --to vtt", file=sys.stderr)
        return 2
    if getattr(args, "output", None) is not None and len(args.inputs) > 1:
        print("error: --output works with a single input file; "
              "use --out-dir for batch mode", file=sys.stderr)
        return 2
    if getattr(args, "backup", False) and not args.in_place:
        print("error: --backup only makes sense with --in-place",
              file=sys.stderr)
        return 2

    exit_code = 0
    for name in args.inputs:
        source = Path(name)
        try:
            cues, source_fmt = read_subtitle_file(source)
            if not cues:
                print(f"warning: {source}: no cues found", file=sys.stderr)
            transformed = _transform(args, cues)
            out_fmt = args.to or source_fmt
            destination = _output_path(
                source,
                suffix=_SUFFIXES[args.command],
                extension=f".{out_fmt}",
                out_dir=args.out_dir,
                output=args.output,
                in_place=args.in_place,
            )
            write_output(
                destination,
                render(transformed, out_fmt),
                source=source,
                force=args.force,
                in_place=args.in_place,
                backup=args.backup,
            )
            dropped = len(cues) - len(transformed)
            note = f" ({dropped} cue(s) dropped)" if dropped > 0 else ""
            print(f"{source} -> {destination} "
                  f"[{len(transformed)} cues]{note}")
        except SubtitleError as exc:
            print(f"error: {exc}", file=sys.stderr)
            exit_code = 1
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
