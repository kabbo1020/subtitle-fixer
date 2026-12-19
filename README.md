# subtitle-fixer — Fix Subtitle Sync, Delay and Drift (SRT / WebVTT)

**subtitle-fixer** is a free, dependency-free Python command-line tool to
**fix out-of-sync subtitles**: correct **subtitle delay** by shifting all
cues, **resync subtitles** that drift further out over time with a
**two-point sync**, convert timing between frame rates (for example
25 fps → 23.976 fps), **convert SRT to VTT** and VTT to SRT, clean broken
subtitle files, and check subtitle timing and reading speed. If your
subtitles are early, late, or slowly drifting away from the dialogue in
your movie or video, this subtitle resync tool fixes the `.srt` or `.vtt`
file in one command — no installation, no internet, no account.

## Features

- **Shift subtitle delay** — move every cue earlier or later by any offset,
  e.g. `+2.5` or `-1.25` seconds. Cues pushed before `00:00:00` are
  clamped to zero; cues that would end at or before zero are dropped
  (the tool reports how many).
- **Two-point sync (drift fix)** — give two anchor points ("this line
  shows at 1:00 but should be at 1:02; that line shows at 1:30:00 but
  should be at 1:31:10") and every cue in between is corrected linearly.
  This fixes both a constant offset *and* progressive drift in one pass.
- **Scale timing / frame-rate conversion** — multiply all timestamps by a
  factor, or use `--fps-from` / `--fps-to` presets such as
  25 → 23.976, 23.976 → 25, or 29.97 → 25.
- **Convert SRT ↔ WebVTT** — correct timestamp format each way
  (SRT comma milliseconds, VTT dot milliseconds), multi-line cue text
  preserved, VTT cue identifiers kept.
- **Clean subtitles** — sort cues by start time, remove duplicate
  consecutive cues, fix overlapping cues by trimming the previous cue's
  end, fix invalid cues (`end <= start`), renumber, optionally strip
  HTML/VTT tags (`<i>`, `<b>`, `<font ...>`, `<v Speaker>`).
- **Stats / info** — cue count, duration, gaps between cues,
  overlapping and invalid cue counts, and reading-speed warnings for
  cues shown too fast to read (chars/sec). Plain text or `--json`.
- **Batch mode** — process many files at once with `--out-dir`.
  Existing outputs are never overwritten unless you pass `--force`;
  inputs are never modified unless you pass `--in-place`
  (add `--backup` to keep a `.bak` copy first).
- **Tolerant parser** — handles BOM, CRLF line endings, missing SRT index
  numbers, extra blank lines, VTT `NOTE`/`STYLE` blocks, cue identifiers
  and cue settings. Malformed blocks are skipped, not fatal.
- **Zero dependencies** — Python 3.10+ standard library only.

## Installation / Setup

No installation and no dependencies. You only need Python 3.10 or newer:

```bash
git clone <this-repository-url>
cd subtitle-fixer
python3 subtitle_fixer.py --help
```

Or download `subtitle_fixer.py` on its own and run it the same way.

## Usage

Every command takes one or more input files. By default the result is
written next to the input with a suffix (`movie.shifted.srt`,
`movie.synced.srt`, `movie.cleaned.srt`); conversion changes the
extension (`movie.vtt`). Use `-o FILE` for a single custom output name,
`--out-dir DIR` for batch output, `--in-place` to overwrite the input
(with `--backup` for a `.bak` copy), `--force` to allow overwriting an
existing output, and `--to srt|vtt` to choose the output format for any
command.

### Shift subtitles earlier or later (subtitle delay)

```bash
# Subtitles appear 2.5 seconds too early -> delay them
python3 subtitle_fixer.py shift movie.srt --by 2.5

# Subtitles appear 1.25 seconds too late -> show them earlier
python3 subtitle_fixer.py shift movie.srt --by -1.25

# Fix in place, keeping a backup
python3 subtitle_fixer.py shift movie.srt --by 2.5 --in-place --backup

# Batch: shift a whole season into a folder
python3 subtitle_fixer.py shift episodes/*.srt --by 1.5 --out-dir fixed/
```

### Two-point sync — fix subtitles that drift

```bash
python3 subtitle_fixer.py sync movie.srt \
    --anchor1 00:01:00.000=00:01:02.000 \
    --anchor2 01:30:00.000=01:31:10.000
```

Plain seconds work too: `--anchor1 60=62 --anchor2 5400=5470`.

### Scale timing / frame-rate conversion

```bash
# Subtitles timed for 25 fps, video is 23.976 fps
python3 subtitle_fixer.py scale movie.srt --fps-from 25 --fps-to 23.976

# Or any manual factor (stretch everything by 4%)
python3 subtitle_fixer.py scale movie.srt --factor 1.04
```

### Convert SRT to VTT (or VTT to SRT)

```bash
python3 subtitle_fixer.py convert movie.srt --to vtt   # writes movie.vtt
python3 subtitle_fixer.py convert movie.vtt --to srt   # writes movie.srt
```

### Clean a messy subtitle file

```bash
python3 subtitle_fixer.py clean movie.srt --strip-tags
# options: --keep-duplicates, --keep-overlaps
```

### Subtitle statistics

```bash
python3 subtitle_fixer.py stats movie.srt
python3 subtitle_fixer.py stats movie.srt --json
python3 subtitle_fixer.py stats movie.srt --max-cps 17   # stricter reading speed
```

## How two-point sync works

A constant shift only helps when subtitles are off by the same amount for
the whole film. Often they *drift*: fine at the start, seconds off by the
end — usually because the subtitle file was timed for a different frame
rate or a slightly different cut of the video.

Two-point sync fixes this with two reference points you can spot while
watching:

1. Find a line near the **start**: note when the subtitle appears
   (e.g. `00:01:00`) and when the dialogue is actually spoken
   (e.g. `00:01:02`). That is `--anchor1 00:01:00=00:01:02`.
2. Find a line near the **end** and do the same:
   `--anchor2 01:30:00=01:31:10`.
3. The tool maps every timestamp `t` with a straight-line correction:

   ```
   corrected = correct1 + (t - sub1) * (correct2 - correct1) / (sub2 - sub1)
   ```

   Both anchors land exactly on their correct times, and everything
   between (and beyond) is stretched or compressed proportionally —
   offset and drift are corrected together.

## Examples

The `examples/` folder contains an original sample in both formats.

```bash
$ python3 subtitle_fixer.py stats examples/sample.srt
examples/sample.srt
  cues:            8
  first cue:       00:00:01.000
  last cue ends:   00:01:08.000
  duration:        67.0 s
  avg cue length:  2588 ms
  visible chars:   308
  avg reading:     14.86 chars/sec
  max reading:     17.0 chars/sec
  gaps:            7 (max 39500 ms, 1 over 5 s)
  overlaps:        0
  invalid cues:    0
  too-fast cues:   0 (over 20 chars/sec)
```

```bash
$ python3 subtitle_fixer.py shift examples/sample.srt --by 2.5 --out-dir /tmp/out
examples/sample.srt -> /tmp/out/sample.shifted.srt [8 cues]

$ head -n 4 /tmp/out/sample.shifted.srt
1
00:00:03,500 --> 00:00:06,000
The train leaves in ten minutes, Maya.
```

```bash
$ python3 subtitle_fixer.py convert examples/sample.srt --to vtt --out-dir /tmp/out
examples/sample.srt -> /tmp/out/sample.vtt [8 cues]
```

Exit codes: `0` on success, `1` if any input/output file failed
(other files in a batch are still processed), `2` for command-line
usage errors.

## Running tests

```bash
python3 -m unittest discover -s tests -v
```

The suite (60 tests) covers SRT/VTT parsing edge cases, shifting and
clamping, scaling, frame-rate conversion, two-point sync, SRT↔VTT
round-trips, cleaning, statistics, and the CLI including batch mode,
overwrite protection, and in-place backups.

## Keywords

subtitle fixer, fix subtitle sync, subtitles out of sync, subtitle delay,
resync subtitles, subtitle drift fix, shift subtitles, subtitle offset,
SRT, WebVTT, VTT, convert SRT to VTT, convert VTT to SRT, subtitle
converter, subtitle editor, subtitle timing, frame rate conversion,
25 fps to 23.976, clean subtitles, remove duplicate subtitles,
subtitle reading speed, Python CLI tool

## License

MIT — see [LICENSE](LICENSE). Copyright (c) 2026 Abdullah Tools.
