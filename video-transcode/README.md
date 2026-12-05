# GPU video transcoding for Windows and Linux

A standalone Python 3.10+ script with no Python package dependencies. Encode
videos sequentially with NVIDIA NVENC, either from files and folders you specify
directly or from an editable JSON queue. AV1 is the default. HEVC is available
for playback compatibility.
Encoding uses the GPU; decoding uses the CPU to accommodate more input formats.
AMD and Intel GPUs are not supported by this version.

## Install prerequisites

Install Python 3.10+ and a current NVIDIA driver. The GPU must support encoding
the selected codec. This script tests the selected encoder before starting a batch;
there is no CPU encoding fallback. Listing an encoder in FFmpeg alone does not
establish hardware support. See [NVIDIA's FFmpeg guide](https://docs.nvidia.com/video-technologies/video-codec-sdk/13.0/ffmpeg-with-nvidia-gpu/index.html).

Windows PowerShell:

```powershell
winget install --id Gyan.FFmpeg --exact
```

The package ID is listed in [Microsoft's WinGet manifests](https://github.com/microsoft/winget-pkgs/tree/master/manifests/g/Gyan/FFmpeg).
Reopen the terminal afterward. If installing manually, add the directory containing
both `ffmpeg.exe` and `ffprobe.exe` to PATH. Run the script with `py -3`.

Ubuntu/Debian Linux:

```bash
sudo apt-get update
sudo apt-get install ffmpeg
```

For other distributions, use their FFmpeg package or a build linked from the
[FFmpeg download page](https://ffmpeg.org/download.html). Ensure NVENC is enabled.
Run the script with `python3`.

Check prerequisites on either platform:

```text
ffmpeg -version
ffprobe -version
nvidia-smi
ffmpeg -h encoder=av1_nvenc
```

## Transcode files and folders directly

Pass a single video, several videos, folders, or a mix. Start with `--dry-run` to
verify the inputs and preview the commands.

```bash
python3 video_transcode.py transcode "movie.mp4" --output "compressed" --dry-run
python3 video_transcode.py transcode "clip 1.mp4" "clip 2.mov" "More videos" --output "compressed" --codec hevc --quality 28
```

On Windows use `py -3` in place of `python3`. Explicit files go directly under
`--output`. Folder inputs are searched recursively, and their subfolders are
preserved relative to each supplied folder. For example, `More videos/Season 1/episode.mp4`
becomes `compressed/Season 1/episode.mp4.hevc.mkv` in the second command.
The first occurrence of a source determines its output location. If two eligible
sources map to the same destination, the batch reports both and exits before encoding.

You can use the source folder as `--output` to write suffixed files beside the
originals. Folder discovery excludes a nested output folder, generated `.av1.mkv`
and `.hevc.mkv` files and their sidecars and logs, temporary encode folders, and
the target's `_logs` directory. Existing outputs are skipped.

Folder discovery only considers files with supported video extensions, so sidecars,
artwork, and other files outside that list are omitted from the skip count. An
explicit file argument with an unsupported extension still produces a warning.
The command also warns about media without a video stream other than cover art
and other skipped inputs. Missing files, access errors, and failed probes are
reported as errors. The remaining eligible files still run, and the command
returns `1` if any input failed and the batch otherwise completed normally.

Direct mode uses the same quality controls, file and runtime limits, and output
validation as `run`. The runtime budget starts after input verification and the
GPU check. Dry runs require FFprobe and leave the filesystem untouched.
Originals are kept by default. `--delete-original` permanently deletes an original
only after the smaller output has passed the same validation and full decode checks
as a queued run. `--delete-nfo` applies the same sidecar deletion rules.

Direct mode prints compression statistics and counts of transcoded, skipped,
and failed inputs for the current batch. Dry runs also count encode previews.
Attempt logs go in `--output/_logs`. Direct mode creates no queue or saved
statistics history. Run `python3 video_transcode.py transcode --help` for all options.

## Scan, review, run

Windows (run from the directory containing the script):

```powershell
py -3 video_transcode.py scan "D:\Videos" "D:\Videos-compressed" --queue queue.json
py -3 video_transcode.py run queue.json --dry-run
py -3 video_transcode.py run queue.json --quality 28
```

Linux:

```bash
python3 video_transcode.py scan "/media/videos" "/media/videos-compressed" --queue queue.json
python3 video_transcode.py run queue.json --dry-run
python3 video_transcode.py run queue.json --quality 28
```

The queue includes relative source paths, original codec, byte size, modification
time, duration for candidates, and `ready`, `skip`, `missing`, or `error` status with reasons.
Open it in a text editor and change unwanted entries from `ready` to `skip`.
Removing an entry excludes it from the next run, and a rescan can add it again.

Rerun `scan` with the same input folder, output folder, and codec to update an
existing queue. Without `--queue`, `scan` uses `queue.json` in the current
directory. The scan keeps the order and saved state of unchanged entries,
including manual skips, no-saving decisions, and compression statistics. It
appends new videos, rechecks previous probe failures, and refreshes changed
videos based on file size and modification time. Changed videos get fresh queue
entries. Absent sources are marked `missing` and retain their compression
statistics. Returning sources are checked again.

`scan` saves the queue atomically. If it detects a change to the queue during the
scan, rerun the command. Use one writer per queue at a time. Use a new `--queue`
filename for different folders or codec, or for a fresh scan with no saved state.
Queues contain absolute paths and must be regenerated when switching machines
or operating systems.

To test five files first:

```bash
python3 video_transcode.py run queue.json --limit 5 --dry-run
python3 video_transcode.py run queue.json --limit 5
```

On Windows use `py -3` instead of `python3`. The limit counts encoding attempts
in queue order, including failures and outputs discarded for no size saving.
Ineligible entries and existing outputs do not count. Dry runs preview the same
selection without modifying the queue. Omit `--limit` to process all eligible entries.

When a transcode produces no size saving, the script discards the output and saves
a `skip` reason with the CQ used. Rerun the same queue with a higher explicit CQ
to retry those entries automatically. After an initial run at 28, these commands
preview and then retry at 32.

```bash
python3 video_transcode.py run queue.json --quality 32 --dry-run
python3 video_transcode.py run queue.json --quality 32
```

The script skips manual exclusions and existing outputs. If a retry also produces no
saving, the new CQ is saved. If the encode fails, the entry stays eligible under
the same conditions as before the attempt. To force a no-saving retry at the same
or a lower CQ, or when either setting is automatic (`0`), change its status to
`ready` before running. To keep a previously no-saving entry manually skipped,
replace its saved reason with your own.

Limit the processing time with `--max-runtime`:

```bash
python3 video_transcode.py run q.json --max-runtime 8h
python3 video_transcode.py run q.json --max-runtime 35m
```

On Windows use `py -3` instead of `python3`. Durations need a positive number
and unit: `h` for hours, `m` for minutes, or `s` for seconds. Decimal values such
as `1.5h` are supported. Without this option, runtime is unlimited.

**By default, the current file finishes.** Once the budget expires, the script
finishes that file's encoding, validation, publication, and queue update, then
stops before starting another. This avoids wasting encoding work but can run
past the specified duration by the time needed to finish the current file.

For a stricter cutoff that interrupts active encoding or validation, opt in:

```bash
python3 video_transcode.py run q.json --max-runtime 35m --stop-current
```

`--stop-current` requires `--max-runtime`. FFmpeg/ffprobe are terminated when the
budget expires; unfinished temporary output is removed, the original is kept,
and the interrupted entry remains `ready` to retry from the beginning. Already
completed outputs and saved statistics are retained. Cleanup, output publication
already in progress, queue writes, and the final statistics report may extend
past the cutoff; blocked filesystem operations cannot be forcibly interrupted.

The timer starts after the initial dependency/GPU check and includes queue checks,
log relocation, and transcoding. Both modes print the usual summary when stopping.
The time and file-count limits can be combined; whichever is reached first stops
new work. A normal finish-current time stop returns `0` unless earlier files
failed; an interrupted `--stop-current` run returns `124`.

Before processing, a real run checks all entries for absent source files and
marks them `missing` with reason `Source file not found`, saving those changes
before encoding starts. Missing sources are skipped without making the run fail
or consuming `--limit`. This includes originals removed by `--delete-original`;
their saved compression data and existing outputs are retained. Other access
errors are reported as errors, not treated as missing files. If a source returns,
run `scan` again to refresh its entry. Dry runs report missing files without
changing their saved status.

After each successful transcode, the queue entry also records `output_bytes`,
`reduction_gb`, and `reduction_percent`. The existing `bytes` field retains the
original size, including when `--delete-original` removes the source. GB uses
decimal units (1 GB = 1,000,000,000 bytes); percentage is rounded to two decimal
places. For example, a 2 GB original reduced to 1.2 GB records:

```json
{
  "bytes": 2000000000,
  "output_bytes": 1200000000,
  "reduction_gb": 0.8,
  "reduction_percent": 40.0
}
```

Statistics are saved immediately after each successful transcode. Existing
outputs are skipped without backfilling statistics; failed and no-saving attempts
do not record successful-output statistics.

Every run prints per-file saved compression statistics, totals for successful
transcodes in **this run**, and cumulative **overall queue** totals. Summaries also
print when processing fails or is interrupted. The last line reports counts for
this invocation. A file deferred by a runtime or file-count limit has no outcome
yet. A batch-level error such as an unavailable GPU is reported in the logs
before the summary. Per-file rows use a compact table
with basename-only filenames, shortened to 36 characters with `...` in the middle
when needed; full filenames remain in the JSON. Sizes use decimal GB/MB/KB with
two decimal places. Skipped entries and entries without saved statistics are
omitted from the table. A blank line separates file rows from overall totals.

The summary shows the number of skipped entries and entries without saved
statistics. These counts overlap: **Without stats includes skipped entries** that
have no recorded output size. It is not strictly an unprocessed count; it can
also include missing files, errors, or older outputs without recorded sizes.
Totals include all entries with recorded original and output byte sizes, even
when their file row is hidden due to a manual skip. A missing source does not
erase recorded savings. The overall percentage is `(total original - total output) / total
original * 100`, not an average of individual percentages. Dry runs show zero
new transcodes and the previously recorded queue totals. Repeated runs do not
count earlier transcodes again in the current run's totals.

To print saved per-file and overall statistics without transcoding:

```bash
python3 video_transcode.py stats q.json
```

On Windows use `py -3 video_transcode.py stats q.json`. This command needs only
Python and the JSON file: it does not require FFmpeg or a GPU, inspect media paths,
update statuses, move logs, or modify the queue. The totals reflect saved records,
not a live audit of existing output files.

Queue updates use an atomic replacement to avoid partial JSON on interruption.
If saving fails, the batch reports an error and stops, preserving the previous
queue file. Do not edit the queue or run another batch against it while processing.

To permanently delete each original after successful transcoding, opt in with:

```bash
python3 video_transcode.py run queue.json --limit 5 --delete-original
```

Without `--delete-original`, originals are kept. With it, the script first requires
a smaller output with the expected codec and duration, fully decodes its video and
audio to check for errors, publishes it without overwriting, and flushes the saved
file to disk. It then checks the source identity, size, and modification time again
before deleting it. If the immediate source folder is empty after video and NFO
handling, the script removes it. This can include the input root for a video
directly inside it. The extra decode adds processing time and does not assess
visual quality. Deletion bypasses the Recycle Bin and Trash, so keep a backup if
you may need the original quality or metadata.

Dry runs never delete files. Skipped/existing outputs, encoding/validation failures,
and no-saving attempts keep their originals. An error flushing the output or
deleting the source is logged and returns a failure. An already published output
is kept. Folder cleanup errors are reported in the console and per-file log, and
the transcode's savings are still recorded. Reruns skip existing outputs and
missing sources. If cleanup removed the input root, recreate it before rescanning
that path.

For HEVC, add `--codec hevc` to the **scan** command. Use a new queue name when
switching codecs. GPU encoding prioritizes speed and may compress
less efficiently than slow CPU encoding.

`--quality` sets the NVENC constant quality (CQ) target and accepts integers from
0 to 51 for both AV1 and HEVC. The script defaults to 28. Use 0 to let the encoder
choose automatically. From 1 to 51, lower values preserve more detail and usually
produce larger files. Try 24 for more detail or 32 for smaller files, then inspect
a few outputs. The same CQ value can give different results in AV1 and HEVC.
Run `python3 video_transcode.py run --help` to see the options.

## NFO sidecars

On a successful transcode, an associated `.nfo` is saved beside the new video as
`movie.mp4.av1.nfo` for `movie.mp4.av1.mkv`. The script updates the video codec,
duration, dimensions when available, and any existing file and path fields in
standard movie, episode, and music-video XML. Other metadata is preserved.
Plain-text NFOs and unsupported XML are copied byte for byte.
[Kodi NFO naming and metadata fields](https://kodi.wiki/view/NFO_files/Movies)

The script looks for a `.nfo` with the same basename as the source video, matching
the extension case-insensitively. In a single-video folder it also recognizes
`movie.nfo` or a lone NFO with no other files. Folder-level `tvshow.nfo` and
`season.nfo` are excluded from the lone-file fallback. A sidecar shared by source
videos with the same basename stays in the source folder while another still
uses it.

`--delete-original` moves the sidecar by removing the source copy after the
updated copy has been saved. When the source video is kept, the script copies
the sidecar and leaves the original in place. Use `--delete-nfo` to discard the
associated NFO after a successful transcode. Combine the flags to delete both:

```bash
python3 video_transcode.py run queue.json --delete-original --delete-nfo
```

If the destination NFO already exists, the attempt fails without overwriting it.
Resolve the conflict and rerun. Dry runs preview sidecar actions based on the
files currently present. Each attempt records its NFO actions in the per-file log.

## Behavior, safety, and limits

- Folder structure is retained: `nested/movie.mp4` becomes
  `nested/movie.mp4.av1.mkv`. The original extension stays in the filename to
  avoid collisions between similarly named inputs.
- Input videos are never overwritten. Their deletion requires `--delete-original`.
  Existing outputs are skipped,
  without being revalidated; rerunning resumes remaining files. If an encode fails or
  produces an equal-size or larger file, newly created destination folders are removed
  if empty. Pre-existing folders and diagnostics in `OUTPUT/_logs` are kept.
  Force termination or power loss may leave
  `.transcode-*` directories to remove manually.
- Audio, subtitles, attachments, chapters, and ordinary container metadata are
  copied where Matroska supports them. Unsupported streams, such as MP4 `mov_text`
  subtitles, cause a logged failure; they are not silently dropped. Reencoding
  cannot preserve every codec-specific metadata field.
- HEVC/AV1 sources, detected HDR/Dolby Vision, multiple video streams (including
  cover images), missing durations, symlinks, and unknown extensions are skipped
  or reported. This is a conservative SDR workflow, not an HDR archival tool.
- Scanning reads metadata with ffprobe; it does not decode complete inputs.
  Output checks require a successful FFmpeg exit, the intended video codec,
  and duration within two seconds or 1% of the source, whichever is larger.
  These checks do not prove perceptual quality or every frame's integrity.
- Outputs without a size saving are discarded, recorded in the log, and marked
  `skip` in the saved queue with the quality setting used.
  Reencoding is lossy: watch sample outputs before processing a large library.
  Before enabling deletion, review sample outputs for quality, audio, subtitles,
  and playback support.
- Temporary encodes live beside the destination. Publication never replaces an
  existing file. On filesystems without hard links, publication uses an exclusive
  copy and can temporarily require twice the encoded file size in free space.
  A power loss during that fallback can leave a partial final file; verify it
  before resuming, since existing outputs are skipped.
- Changed source size or modification time blocks encoding. Do not modify source
  files while a batch is running. Use trusted local queues and output directories;
  the queue and logs contain local filenames. No credentials or network services
  are used by the script.

## Logs and diagnostics

Diagnostics use Python logging with UTC timestamps and `INFO`, `WARNING`, or
`ERROR` levels. Console diagnostics and skip reasons go to stderr. Statistics,
scan summaries, and dry-run commands go to stdout. For a failed attempt, the
console error identifies the source, the failure, and the per-file log path.

Each attempt appends to `OUTPUT/_logs/<relative folder>/movie.mp4.av1.log`.
Entries include the FFmpeg commands and the outcome. FFmpeg runs at error level
with progress counters disabled. When an encode or validation decode fails,
the console and per-file log show up to 20 diagnostic lines from the last
4 KiB of FFmpeg stderr. Earlier output is marked as truncated. The startup
GPU check uses the same limits and reports to the console. Retries append to
the same log. The source folder structure keeps duplicate filenames in separate logs.

Before encoding, real runs move old logs beside outputs into `_logs` for all
queue entries, including skipped and completed entries. If the destination log
already exists, the batch stops and keeps both logs. Merge or rename them before
retrying. Dry runs do not move or create logs.

A failed file does not stop the remaining queue. A scan with probe errors still
saves the queue. Inspect the error entries before continuing. Exit codes are `0`
for completion (including skips and no saving), `1` for errors, `2` for invalid
CLI arguments, `124` for strict runtime cutoff, and `130` for interruption.

## Development and verification

```bash
uv venv .venv
uv pip install --python .venv/bin/python ruff==0.17.6
.venv/bin/python -m unittest discover -s tests
.venv/bin/ruff check .
.venv/bin/ruff format --check .
```

On Windows, replace `.venv/bin/python` with `.venv\Scripts\python.exe` and
`.venv/bin/ruff` with `.venv\Scripts\ruff.exe`. Ruff includes security rules;
subprocess argument lists deliberately use PATH binaries without a shell.

Validation here: Linux automated tests, lint/security rules, formatting, real
NVENC AV1/HEVC synthetic video encoding, output metadata checks, and full decode
of the resulting synthetic outputs. Windows runtime validation is still needed.

In the current Linux environment FFmpeg was installed under `~/.local/opt/ffmpeg`,
with `ffmpeg`/`ffprobe` links in `~/.local/bin`, using a BtbN build linked from the
FFmpeg download page and checked against the release API's SHA-256 digest.
Add `~/.local/bin` to PATH if it is not already there.
