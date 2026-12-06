#!/usr/bin/env python3
# Purpose: transcode videos with NVIDIA NVENC from paths or an editable JSON queue.
# Usage: python video_transcode.py transcode INPUT [INPUT ...] --output OUTPUT --dry-run
#        python video_transcode.py transcode movie.mp4 "more videos" --output OUTPUT --quality 28
#        python video_transcode.py scan INPUT OUTPUT --queue queue.json
#        python video_transcode.py run --help
#        python video_transcode.py run queue.json --dry-run
#        python video_transcode.py run queue.json --quality 28
#        python video_transcode.py run queue.json --quality 32  # retry no-saving skips at 28
#        python video_transcode.py run queue.json --limit 5
#        python video_transcode.py run queue.json --delete-original
#        python video_transcode.py run queue.json --delete-original --delete-nfo
#        python video_transcode.py run queue.json --max-runtime 8h
#        python video_transcode.py run queue.json --max-runtime 35m --stop-current
#        python video_transcode.py stats queue.json
# Requires: Python 3.10+; encoding needs ffmpeg/ffprobe and NVIDIA NVENC GPU/driver.
# Inputs/outputs: file/folder paths or JSON queue -> MKV videos and _logs/ logs.
# Folder discovery considers files with supported video extensions only.
# Side effects: writes outputs, temporary files and logs. Empty destination folders
# created for an attempt are cleaned up. Queued runs also move old logs under OUTPUT/_logs/.
# Bounded FFmpeg failure diagnostics go to stderr and per-file logs.
# Skip reasons go to stderr. Batch statistics and dry-run commands use stdout.
# Rescans update matching queues and keep history for unchanged or missing sources.
# Runs save reduction statistics and no-size-saving/missing statuses in the queue.
# --delete-original permanently deletes sources after a smaller validated output is saved.
# It moves any matching .nfo sidecar and removes the source folder if empty.
# Otherwise the sidecar is copied. --delete-nfo discards the sidecar instead.
# Existing outputs are never replaced.
# No required environment variables.
# Limits: NVIDIA only; skips HEVC/AV1, HDR, and files with multiple video streams.
# GPU speed does not guarantee size savings. See README.md for installation and safety.

import argparse
import errno
import json
import logging
import math
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from collections import Counter
from contextlib import contextmanager
from pathlib import Path
from stat import S_ISDIR, S_ISLNK, S_ISREG

EXTENSIONS = {
    ".mp4",
    ".mkv",
    ".mov",
    ".avi",
    ".m4v",
    ".webm",
    ".mpg",
    ".mpeg",
    ".ts",
    ".mts",
    ".m2ts",
    ".wmv",
    ".flv",
    ".vob",
    ".3gp",
}
ENCODERS = {"av1": "av1_nvenc", "hevc": "hevc_nvenc"}
NO_SIZE_SAVING_PREFIX = "No size saving at quality "
MISSING_SOURCE_REASON = "Source file not found"
FFMPEG_DIAGNOSTIC_BYTES = 4096
FFMPEG_DIAGNOSTIC_LINES = 20
LOGGER = logging.getLogger(__name__)
ATTEMPT_LOGGER = logging.getLogger(f"{__name__}.attempt")
ATTEMPT_LOGGER.setLevel(logging.INFO)
ATTEMPT_LOGGER.propagate = False
LOG_FORMATTER = logging.Formatter(
    "%(asctime)s %(levelname)-7s %(message)s", datefmt="%Y-%m-%dT%H:%M:%SZ"
)
LOG_FORMATTER.converter = time.gmtime


class RuntimeLimitExceeded(Exception):
    """The configured processing time budget has expired."""


def remaining_time(deadline):
    if deadline is None:
        return None
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise RuntimeLimitExceeded("Maximum runtime reached")
    return seconds


def run_subprocess(cmd, deadline=None, **kwargs):
    runtime_limited = False
    if deadline is not None:
        seconds = remaining_time(deadline)
        if kwargs.get("timeout") is None or seconds <= kwargs["timeout"]:
            kwargs["timeout"] = seconds
            runtime_limited = True
    try:
        # subprocess.run kills and waits for its child when its timeout expires.
        return subprocess.run(cmd, **kwargs)
    except subprocess.TimeoutExpired as error:
        if runtime_limited:
            raise RuntimeLimitExceeded("Maximum runtime reached") from error
        raise


def probe(path, deadline=None):
    result = run_subprocess(
        ["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        deadline=deadline,
    )
    if result.returncode:
        raise ValueError(f"ffprobe failed: {result.stderr.strip()}")
    return json.loads(result.stdout)


def skip_reason(info):
    videos = [s for s in info.get("streams", []) if s.get("codec_type") == "video"]
    if len(videos) != 1:
        return "requires exactly one video stream (including cover images)"
    video = videos[0]
    if video.get("codec_name") in ("hevc", "av1"):
        return "already HEVC/AV1; savings from another lossy encode are uncertain"
    if video.get("color_transfer") in ("smpte2084", "arib-std-b67") or any(
        marker in json.dumps(video.get("side_data_list", [])).lower()
        for marker in ("dovi", "dolby", "hdr", "mastering display", "content light")
    ):
        return "HDR/Dolby Vision requires a dedicated metadata-preserving workflow"
    return None


def duration(info):
    value = float(info.get("format", {}).get("duration", 0))
    if not math.isfinite(value) or value <= 0:
        raise ValueError("missing or invalid duration")
    return value


def walk_error(error):
    raise error


def walk_files(root, output, *, onerror=walk_error, on_skip=None):
    for folder, dirs, names in os.walk(root, onerror=onerror):
        base = Path(folder)
        children = sorted(dirs)
        dirs.clear()
        for name in children:
            child = base / name
            if child.is_symlink():
                if on_skip is not None:
                    on_skip(child, "symbolic link")
                continue
            if child.resolve() == output:
                continue
            if on_skip is not None and (
                child == output / "_logs" or name.startswith(".transcode-")
            ):
                continue
            dirs.append(name)
        for name in sorted(names):
            yield base / name


def inspect_video(source, row, stat, *, direct=False):
    LOGGER.info("Inspecting %s", source if direct else row["source"])
    info = probe(source)
    videos = [stream for stream in info.get("streams", []) if stream.get("codec_type") == "video"]
    reason = skip_reason(info)
    if direct and not any(not video.get("disposition", {}).get("attached_pic") for video in videos):
        reason = "no video stream (cover art does not count)"
    row.update(bytes=stat.st_size, mtime_ns=stat.st_mtime_ns)
    row["codec"] = videos[0].get("codec_name") if videos else None
    if reason:
        row.update(status="skip", reason=reason)
    else:
        row.update(status="ready", duration=duration(info))


def scan(root, output, codec, *, existing=None):
    root, output = root.resolve(), output.resolve()
    if not root.is_dir():
        raise ValueError(f"Input is not a directory: {root}")
    if root == output:
        raise ValueError("Output must be a different folder from input")
    queue = {"version": 1, "input": str(root), "output": str(output), "codec": codec, "files": []}
    files = {}
    if existing is not None:
        if existing.get("version") != queue["version"]:
            raise ValueError("Unsupported queue version")
        if any(existing.get(key) != queue[key] for key in ("input", "output", "codec")):
            raise ValueError("Use the same input, output, and codec or choose a new --queue path")
        if not isinstance(existing.get("files"), list):
            raise ValueError("Invalid queue: expected a files list")
        for row in existing["files"]:
            name = row.get("source") if isinstance(row, dict) else None
            relative = Path(name) if isinstance(name, str) else None
            if (
                relative is None
                or not relative.parts
                or relative.anchor
                or ".." in relative.parts
                or name in files
                or row.get("status") not in ("ready", "skip", "missing", "error")
            ):
                raise ValueError(
                    "Invalid queue entry: expected a unique relative source and status"
                )
            files[name] = row

    unseen = set(files)
    for source in walk_files(root, output):
        if source.is_symlink() or source.suffix.lower() not in EXTENSIONS:
            continue
        relative = source.relative_to(root).as_posix()
        unseen.discard(relative)
        previous = files.get(relative)
        row = {"source": relative, "status": "error"}
        try:
            stat = source.stat()
            if previous and (previous.get("bytes"), previous.get("mtime_ns")) == (
                stat.st_size,
                stat.st_mtime_ns,
            ):
                if previous["status"] in ("ready", "skip"):
                    continue
                row = {**previous, **row}
                row.pop("reason", None)
            inspect_video(source, row, stat)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            row["reason"] = str(error)
            LOGGER.error("Could not inspect %s: %s", relative, error)
        files[relative] = row
    for relative in unseen:
        files[relative] = {**files[relative], "status": "missing", "reason": MISSING_SOURCE_REASON}
    return {**(existing or queue), "files": list(files.values())}


def direct_input_files(inputs, output, onerror, on_skip):
    generated = tuple(f".{codec}.mkv" for codec in ENCODERS)
    for path in inputs:
        try:
            mode = path.lstat().st_mode
            if S_ISLNK(mode):
                on_skip(path, "symbolic link")
            elif S_ISDIR(mode):
                root = path.resolve()
                for source in walk_files(root, output, onerror=onerror, on_skip=on_skip):
                    if source.suffix.lower() in EXTENSIONS and not source.name.lower().endswith(
                        generated
                    ):
                        yield source, source.relative_to(root)
            else:
                yield path.parent.resolve() / path.name, Path(path.name)
        except (OSError, RuntimeError) as error:
            onerror(error)


def prepare_direct(inputs, output, codec, outcomes):
    output = output.resolve()
    queue = {"version": 1, "output": str(output), "codec": codec, "files": []}
    seen = set()
    verified = []

    def report_walk_error(error):
        outcomes["failed"] += 1
        LOGGER.error("Could not read input: %s", error)

    def report_skip(source, reason):
        outcomes["skipped"] += 1
        LOGGER.warning("Skipped %s: %s", source, reason)

    for source, relative in direct_input_files(inputs, output, report_walk_error, report_skip):
        if source in seen:
            continue
        seen.add(source)
        row = {"source": relative.as_posix(), "status": "error"}
        try:
            stat = source.lstat()
            if not S_ISREG(stat.st_mode):
                report_skip(source, "not a regular file")
                continue
            if source.suffix.lower() not in EXTENSIONS:
                report_skip(source, "unsupported video extension")
                continue
            inspect_video(source, row, stat, direct=True)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            outcomes["failed"] += 1
            LOGGER.error("Could not inspect %s: %s", source, error)
        else:
            if row["status"] == "skip":
                report_skip(source, row["reason"])
            else:
                verified.append((source, row))

    direct_sources = {}
    destinations = {}
    for source, row in verified:
        _, dest = paths(queue, row, check_source=False, direct_source=source)
        if dest in destinations:
            raise ValueError(f"Output collision at {dest}: {destinations[dest]} and {source}")
        destinations[dest] = source
        direct_sources[row["source"]] = source
        queue["files"].append(row)
    for dest, source in destinations.items():
        for parent in dest.parents:
            if parent in destinations:
                raise ValueError(
                    f"Output collision at {parent}: {destinations[parent]} and {source}"
                )
    return queue, direct_sources


def paths(queue, row, check_source=True, *, direct_source=None):
    output = Path(queue["output"]).resolve()
    relative = Path(row["source"])
    if relative.anchor or ".." in relative.parts:
        raise ValueError("Queue path is outside the input/output folders")
    dest = (output / relative.parent / f"{relative.name}.{queue['codec']}.mkv").resolve()
    if not dest.is_relative_to(output):
        raise ValueError("Queue path is outside the input/output folders")
    source = direct_source
    if source is None:
        root = Path(queue["input"]).resolve()
        source = (root / relative).resolve()
        if root == output or not source.is_relative_to(root):
            raise ValueError("Queue path is outside the input/output folders")
    if check_source:
        stat = source.stat() if direct_source is None else source.lstat()
        if direct_source is not None and (not S_ISREG(stat.st_mode) or source.resolve() != source):
            raise ValueError(f"Source path changed since verification: {source}")
        if stat.st_size != row["bytes"] or stat.st_mtime_ns != row["mtime_ns"]:
            if direct_source is not None:
                raise ValueError(f"Source changed since verification: {source}")
            raise ValueError(f"Source changed since scan; scan again: {source}")
    return source, dest


def command(source, dest, codec, quality):
    return [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostats",
        "-nostdin",
        "-n",
        "-i",
        str(source),
        "-map",
        "0",
        "-map_metadata",
        "0",
        "-map_chapters",
        "0",
        "-c",
        "copy",
        "-c:v:0",
        ENCODERS[codec],
        "-preset:v:0",
        "p6",
        "-tune:v:0",
        "hq",
        "-rc:v:0",
        "vbr",
        "-cq:v:0",
        str(quality),
        "-b:v:0",
        "0",
        str(dest),
    ]


def format_command(cmd):
    return subprocess.list2cmdline(cmd) if os.name == "nt" else shlex.join(cmd)


@contextmanager
def attempt_log(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    handler = logging.FileHandler(path, encoding="utf-8", errors="backslashreplace")
    handler.setFormatter(LOG_FORMATTER)
    attempt = object()
    handler.addFilter(lambda record: getattr(record, "attempt", None) is attempt)
    logger = logging.LoggerAdapter(ATTEMPT_LOGGER, {"attempt": attempt})
    ATTEMPT_LOGGER.addHandler(handler)
    try:
        yield logger
    except KeyboardInterrupt:
        logger.warning("Interrupted by user")
        raise
    except RuntimeLimitExceeded as error:
        logger.warning("%s", error)
        raise
    except Exception as error:
        logger.error("%s", error)
        raise
    finally:
        ATTEMPT_LOGGER.removeHandler(handler)
        handler.close()


def run_ffmpeg(stage, cmd, *, log=None, source=None, deadline=None, timeout=None):
    if log is not None:
        log.info("FFmpeg %s command: %s", stage, format_command(cmd))
    # Spool stderr so a noisy encode cannot fill memory or the persistent attempt log.
    with tempfile.TemporaryFile() as diagnostics:
        try:
            run_subprocess(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=diagnostics,
                check=True,
                deadline=deadline,
                timeout=timeout,
            )
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
            size = diagnostics.seek(0, os.SEEK_END)
            start = max(0, size - FFMPEG_DIAGNOSTIC_BYTES)
            diagnostics.seek(start)
            lines = (
                diagnostics.read(FFMPEG_DIAGNOSTIC_BYTES).decode("utf-8", "replace").splitlines()
            )
            details = [line for line in lines if line.strip()]
            tail = details[-FFMPEG_DIAGNOSTIC_LINES:]
            if start or len(details) > len(tail):
                tail.insert(0, "Earlier diagnostics truncated")
            context = stage if source is None else f"{stage} for {source}"
            for line in tail:
                LOGGER.error("FFmpeg %s: %s", context, line)
                if log is not None:
                    log.error("FFmpeg %s: %s", stage, line)
            if isinstance(error, subprocess.CalledProcessError):
                raise ValueError(f"FFmpeg {stage} failed (exit code {error.returncode})") from error
            raise


def publish(temp, dest):
    try:
        os.link(temp, dest)  # Atomic publication without overwriting on NTFS/ext4.
    except FileExistsError:
        raise
    except OSError:
        # USB/network filesystems may not support hard links.
        with dest.open("xb") as target:
            try:
                with temp.open("rb") as source:
                    shutil.copyfileobj(source, target)
            except BaseException:
                target.close()
                dest.unlink()
                raise


def check_unchanged(source, before):
    after = source.lstat()
    if not os.path.samestat(before, after) or (before.st_size, before.st_mtime_ns) != (
        after.st_size,
        after.st_mtime_ns,
    ):
        raise ValueError(f"Source changed during encoding/validation; scan again: {source}")


def find_nfo(source, queue_path):
    entries = list(source.parent.iterdir())
    if queue_path is not None and queue_path.suffix.lower() == ".nfo":
        queue_path = queue_path.resolve()
    sidecars = [
        entry
        for entry in entries
        if entry.suffix.lower() == ".nfo"
        and entry != queue_path
        and not entry.is_symlink()
        and entry.is_file()
    ]
    siblings = [
        entry for entry in entries if entry != source and entry.suffix.lower() in EXTENSIONS
    ]
    name = source.with_suffix(".nfo")
    matches = [entry for entry in sidecars if entry.with_suffix(".nfo") == name]
    if len(matches) == 1:
        return matches[0], any(entry.with_suffix(".nfo") == name for entry in siblings)
    if matches:
        LOGGER.warning("Multiple NFO files match %s. Leaving them in place.", source)
    elif not siblings:
        movies = [entry for entry in sidecars if entry.name.lower() == "movie.nfo"]
        if len(movies) == 1:
            return movies[0], False
        if len(sidecars) == 1:
            sidecar = sidecars[0]
            if sidecar.name.lower() not in {"tvshow.nfo", "season.nfo"} and all(
                entry.is_dir() for entry in entries if entry not in (source, sidecar)
            ):
                return sidecar, False
    return None, False


class NfoTreeBuilder(ET.TreeBuilder):
    def doctype(self, name, public_id, system_id):
        raise ET.ParseError("DTD declarations are unsupported in NFO metadata")


def stage_nfo(source, staged, dest, video, seconds, log):
    contents = source.read_bytes()
    # This parser rejects DTDs before entities can expand.
    parser = ET.XMLParser(target=NfoTreeBuilder(insert_comments=True, insert_pis=True))  # noqa: S314
    try:
        root = ET.fromstring(contents, parser=parser)  # noqa: S314
    except (ET.ParseError, LookupError, ValueError):
        root = None
    if root is not None and root.tag in {"movie", "episodedetails", "musicvideo"}:
        for tag, value in {
            "filename": dest.name,
            "filenameandpath": str(dest),
            "path": str(dest.parent) + os.sep,
            "basepath": str(dest.parent) + os.sep,
        }.items():
            field = root.find(tag)
            if field is not None:
                field.text = value
        stream = root
        for tag in ("fileinfo", "streamdetails", "video"):
            child = stream.find(tag)
            stream = ET.SubElement(stream, tag) if child is None else child
        for tag, value in {
            "codec": video["codec_name"],
            "width": video.get("width"),
            "height": video.get("height"),
            "durationinseconds": round(seconds),
        }.items():
            if value is not None:
                field = stream.find(tag)
                if field is None:
                    field = ET.SubElement(stream, tag)
                field.text = str(value)
        contents = ET.tostring(root, encoding="utf-8", xml_declaration=True) + b"\n"
    else:
        log.info("Preserved NFO contents as supplied: %s", source)
    staged.write_bytes(contents)


def cleanup_source_folder(folder, log):
    try:
        folder.rmdir()
    except FileNotFoundError:
        return
    except OSError as error:
        if error.errno not in (errno.ENOTEMPTY, errno.EEXIST):
            message = f"Could not remove source folder {folder}: {error}"
            log.warning(message)
            LOGGER.warning(message)
        return

    log.info("Deleted source folder: %s", folder)
    LOGGER.info("Deleted source folder: %s", folder)


def log_path_for(queue, dest):
    output = Path(queue["output"]).resolve()
    log = (output / "_logs" / dest.relative_to(output)).with_suffix(".log").resolve()
    if not log.is_relative_to(output / "_logs"):
        raise ValueError("Log path is outside the output folder's _logs directory")
    return log


def relocate_logs(queue, deadline=None):
    for row in queue["files"]:
        remaining_time(deadline)
        _, dest = paths(queue, row, check_source=False)
        old = dest.with_suffix(".log")
        if old.is_file():
            log = log_path_for(queue, dest)
            log.parent.mkdir(parents=True, exist_ok=True)
            publish(old, log)
            old.unlink()
            LOGGER.info("Moved log: %s -> %s", old, log)


@contextmanager
def output_directory(path):
    missing = []
    for directory in (path, *path.parents):
        if directory.exists():
            break
        missing.append(directory)

    created = []
    try:
        for directory in reversed(missing):
            try:
                directory.mkdir()
            except FileExistsError:
                if not directory.is_dir():
                    raise
            else:
                created.append(directory)
        yield
    finally:
        for directory in reversed(created):
            try:
                directory.rmdir()
            except FileNotFoundError:
                continue
            except OSError as error:
                if error.errno not in (errno.ENOTEMPTY, errno.EEXIST):
                    LOGGER.warning("Could not remove output folder %s: %s", directory, error)
                break


def encode_one(
    source,
    dest,
    codec,
    quality,
    expected_duration,
    delete_original=False,
    log_path=None,
    deadline=None,
    *,
    delete_nfo=False,
    queue_path=None,
):
    before = source.stat()
    path = (
        log_path if log_path is not None else dest.parent / "_logs" / dest.with_suffix(".log").name
    )
    with attempt_log(path) as log:
        log.info("Transcoding %s -> %s", source, dest)
        with (
            output_directory(dest.parent),
            tempfile.TemporaryDirectory(prefix=".transcode-", dir=dest.parent) as folder,
        ):
            temp = Path(folder) / "video.mkv"
            nfo, shared = find_nfo(source, queue_path)
            nfo_before = nfo.lstat() if nfo is not None else None
            if nfo_before is not None and not S_ISREG(nfo_before.st_mode):
                raise ValueError(f"NFO sidecar changed during processing: {nfo}")
            nfo_dest = dest.with_suffix(".nfo") if nfo is not None and not delete_nfo else None
            if nfo_dest is not None and os.path.lexists(nfo_dest):
                raise FileExistsError(f"Destination NFO already exists: {nfo_dest}")
            run_ffmpeg(
                "encode",
                command(source, temp, codec, quality),
                log=log,
                source=source,
                deadline=deadline,
            )
            info = probe(temp, deadline=deadline)
            videos = [s for s in info["streams"] if s.get("codec_type") == "video"]
            if len(videos) != 1 or videos[0].get("codec_name") != codec:
                raise ValueError("Output codec validation failed")
            seconds = duration(info)
            if abs(seconds - expected_duration) > max(2, expected_duration * 0.01):
                raise ValueError("Output duration differs from source")
            check_unchanged(source, before)
            output_bytes = temp.stat().st_size
            if output_bytes >= source.stat().st_size:
                log.info("No size saving. Discarded encoded output (%s)", format_size(output_bytes))
                LOGGER.info("Skipped %s: no size saving at quality %s", source, quality)
                return "no_size_saving"
            if delete_original:
                # Full video/audio decoding is required before discarding the source.
                run_ffmpeg(
                    "validation decode",
                    [
                        "ffmpeg",
                        "-hide_banner",
                        "-loglevel",
                        "error",
                        "-nostats",
                        "-xerror",
                        "-nostdin",
                        "-i",
                        str(temp),
                        "-map",
                        "0:v:0",
                        "-map",
                        "0:a?",
                        "-f",
                        "null",
                        "-",
                    ],
                    log=log,
                    source=source,
                    deadline=deadline,
                )
            if nfo_dest is not None:
                staged = Path(folder) / "video.nfo"
                stage_nfo(nfo, staged, dest, videos[0], seconds, log)
                check_unchanged(nfo, nfo_before)
            remaining_time(deadline)
            publish(temp, dest)
            if nfo_dest is not None:
                dest_before = dest.lstat()
                try:
                    publish(staged, nfo_dest)
                except BaseException:
                    check_unchanged(dest, dest_before)
                    dest.unlink()
                    raise
                log.info("Published NFO sidecar: %s", nfo_dest)
            log.info(
                "Published output (%s -> %s)",
                format_size(before.st_size),
                format_size(output_bytes),
            )
            remove_nfo = nfo is not None and (delete_original or delete_nfo) and not shared
            if delete_original:
                with dest.open("r+b") as saved:
                    os.fsync(saved.fileno())
                if nfo_dest is not None:
                    with nfo_dest.open("r+b") as saved:
                        os.fsync(saved.fileno())
                if remove_nfo:
                    check_unchanged(nfo, nfo_before)
                check_unchanged(source, before)
                source.unlink()
                log.info("Deleted original: %s", source)
                LOGGER.info("Deleted original: %s", source)
            if shared and (delete_original or delete_nfo):
                log.info("Kept NFO sidecar shared by multiple source videos: %s", nfo)
                if delete_nfo:
                    LOGGER.info("Kept NFO sidecar shared by multiple source videos: %s", nfo)
            if remove_nfo:
                if not delete_original:
                    check_unchanged(source, before)
                check_unchanged(nfo, nfo_before)
                nfo.unlink()
                if delete_nfo:
                    log.info("Deleted NFO sidecar: %s", nfo)
                    LOGGER.info("Deleted NFO sidecar: %s", nfo)
                else:
                    log.info("Moved NFO sidecar: %s -> %s", nfo, nfo_dest)
            if delete_original:
                cleanup_source_folder(source.parent, log)
            reduction_bytes = before.st_size - output_bytes
            return {
                "output_bytes": output_bytes,
                "reduction_gb": round(reduction_bytes / 1_000_000_000, 9),
                "reduction_percent": round(reduction_bytes / before.st_size * 100, 2),
            }


def queue_file_state(path):
    try:
        stat = path.lstat()
    except FileNotFoundError:
        return ()
    if not S_ISREG(stat.st_mode):
        raise ValueError(f"Queue path must be a regular file: {path}")
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def save_queue(path, queue, *, expected_state=None):
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temp_path = Path(handle.name)
            json.dump(queue, handle, indent=2, ensure_ascii=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        if expected_state is not None and queue_file_state(path) != expected_state:
            raise ValueError(f"Queue changed during scan: {path}. Run scan again.")
        os.replace(temp_path, path)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def scan_to_queue(path, root, output, codec):
    state = queue_file_state(path)
    existing = None
    if state:
        with path.open(encoding="utf-8") as handle:
            existing = json.load(handle)
        if not isinstance(existing, dict):
            raise ValueError(f"Invalid queue: expected a JSON object in {path}")
    queue = scan(root, output, codec, existing=existing)
    save_queue(path, queue, expected_state=state)
    return queue


def format_size(size):
    for scale, unit in ((1e9, "GB"), (1e6, "MB"), (1e3, "KB")):
        if abs(size) >= scale:
            return f"{size / scale:.2f} {unit}"
    return f"{size} B"


def print_stats(files, label="Compression statistics", show_files=True, *, show_status_counts=True):
    print(f"\n{label}:", flush=True)
    original_total = output_total = count = 0
    header_printed = False
    for row in files:
        if row.get("output_bytes") is None:
            continue
        original, output = row["bytes"], row["output_bytes"]
        if (
            not isinstance(original, int)
            or not isinstance(output, int)
            or original <= 0
            or output < 0
        ):
            raise ValueError(f"Invalid saved byte sizes for {row['source']}")
        saved = original - output
        if show_files and row["status"] != "skip":
            if not header_printed:
                print(f"{'File':36}  {'Original':>9}  {'Output':>9}  {'Saved':>9}  {'Saved %':>7}")
                print(f"{'-' * 36}  {'-' * 9}  {'-' * 9}  {'-' * 9}  {'-' * 7}")
                header_printed = True
            name = row["source"].replace("\\", "/").rsplit("/", 1)[-1]
            if len(name) > 36:
                name = name[:22] + "..." + name[-11:]
            percent_text = f"{saved / original * 100:.2f}%"
            print(
                f"{name:36}  {format_size(original):>9}  {format_size(output):>9}  "
                f"{format_size(saved):>9}  {percent_text:>7}"
            )
        original_total += original
        output_total += output
        count += 1
    saved_total = original_total - output_total
    percent = saved_total / original_total * 100 if original_total else 0
    print(f"\nTotal: {count} file{'s' if count != 1 else ''}")
    print(f"Size:  {format_size(original_total)} -> {format_size(output_total)}")
    print(f"Saved: {format_size(saved_total)} ({percent:.2f}%)", flush=True)
    if show_files and show_status_counts:
        skipped = sum(row["status"] == "skip" for row in files)
        print(
            f"Skipped: {skipped} | Without stats: {len(files) - count} (includes skipped)",
            flush=True,
        )


def print_outcomes(outcomes, completed, dry_run):
    preview = f" | Previewed: {outcomes['previewed']}" if dry_run else ""
    print(
        f"Transcoded: {completed} | Skipped: {outcomes['skipped']} | "
        f"Failed: {outcomes['failed']}{preview}",
        flush=True,
    )


def mark_missing_sources(queue, dry_run, queue_path, outcomes, deadline=None):
    missing = set()
    changed = False
    try:
        for row in queue["files"]:
            remaining_time(deadline)
            source, _ = paths(queue, row, check_source=False)
            try:
                source.stat()
            except FileNotFoundError:
                missing.add(row["source"])
                outcomes["skipped"] += 1
                LOGGER.info("Skipped %s: %s", row["source"], MISSING_SOURCE_REASON)
                if not dry_run and row["status"] != "missing":
                    row.update(status="missing", reason=MISSING_SOURCE_REASON)
                    changed = True
    finally:
        if changed and queue_path is not None:
            save_queue(queue_path, queue)
    return missing


def run(
    queue,
    quality,
    dry_run,
    limit=None,
    delete_original=False,
    queue_path=None,
    max_runtime=None,
    stop_current=False,
    *,
    delete_nfo=False,
    direct_sources=None,
    outcomes=None,
):
    if outcomes is None:
        outcomes = Counter()
    completed = []
    deadline = time.monotonic() + max_runtime if max_runtime is not None else None
    try:
        return process_queue(
            queue,
            quality,
            dry_run,
            limit,
            delete_original,
            queue_path,
            completed,
            deadline,
            stop_current,
            outcomes=outcomes,
            delete_nfo=delete_nfo,
            direct_sources=direct_sources,
        )
    except RuntimeLimitExceeded:
        LOGGER.log(
            logging.WARNING if stop_current else logging.INFO,
            "Maximum runtime reached; stopped. Completed outputs kept; unfinished source retained.",
        )
        return 124 if stop_current else 0
    finally:
        if direct_sources is None:
            print_stats(completed, label="This run", show_files=False)
            print_stats(queue.get("files", []), label="Overall queue")
        else:
            print_stats(queue["files"], label="This run", show_status_counts=False)
        print_outcomes(outcomes, len(completed), dry_run)


def is_encode_candidate(row, quality):
    if row["status"] == "ready":
        return True
    reason = row.get("reason")
    if row["status"] != "skip" or not isinstance(reason, str):
        return False
    match = re.fullmatch(rf"{NO_SIZE_SAVING_PREFIX}([1-9][0-9]?)", reason)
    return match is not None and int(match[1]) < quality


def process_queue(
    queue,
    quality,
    dry_run,
    limit,
    delete_original,
    queue_path,
    completed,
    deadline=None,
    stop_current=False,
    *,
    outcomes,
    delete_nfo=False,
    direct_sources=None,
):
    if queue.get("version") != 1 or queue.get("codec") not in ENCODERS:
        raise ValueError("Unsupported queue version or codec")
    missing = set()
    if direct_sources is None:
        try:
            missing = mark_missing_sources(queue, dry_run, queue_path, outcomes, deadline=deadline)
        except (OSError, ValueError) as error:
            LOGGER.error("Could not check or save missing sources. Stopping batch: %s", error)
            return 1
        if not dry_run:
            try:
                relocate_logs(queue, deadline=deadline)
            except (OSError, ValueError) as error:
                LOGGER.error("Could not move old logs. Stopping batch: %s", error)
                return 1
    attempted = 0
    for row in queue["files"]:
        if deadline is not None and time.monotonic() >= deadline:
            if stop_current:
                raise RuntimeLimitExceeded("Maximum runtime reached")
            LOGGER.info("Maximum runtime reached. No further files will be started.")
            break
        if limit is not None and attempted >= limit:
            LOGGER.info(
                "File limit reached (%d attempts). No further files will be started.", limit
            )
            break
        if row["source"] in missing:
            continue
        if not is_encode_candidate(row, quality):
            reason = row.get("reason") or f"marked {row['status']} in queue"
            LOGGER.info("Skipped %s: %s", row["source"], reason)
            outcomes["skipped"] += 1
            continue
        path_options = {}
        if direct_sources is not None:
            path_options["direct_source"] = direct_sources[row["source"]]
        log_path = None
        try:
            source, dest = paths(queue, row, check_source=False, **path_options)
            if dest.exists():
                LOGGER.info("Skipped %s: output already exists at %s", source, dest)
                outcomes["skipped"] += 1
                continue
            source, dest = paths(queue, row, **path_options)
            # Path checks on network drives can consume the remaining time budget.
            if not stop_current and deadline is not None and time.monotonic() >= deadline:
                LOGGER.info("Maximum runtime reached. No further files will be started.")
                break
            attempted += 1
            if dry_run:
                cmd = command(source, dest, queue["codec"], quality)
                print(f"{source} -> {dest}")
                print(format_command(cmd))
                if delete_original:
                    print(f"Would delete original after successful validation: {source}")
                nfo, shared = find_nfo(source, queue_path)
                if nfo is not None:
                    if delete_nfo and not shared:
                        print(f"Would delete NFO sidecar: {nfo}")
                    elif not delete_nfo:
                        action = "move" if delete_original and not shared else "copy"
                        print(f"Would {action} NFO sidecar: {nfo} -> {dest.with_suffix('.nfo')}")
                outcomes["previewed"] += 1
            else:
                log_path = log_path_for(queue, dest)
                LOGGER.info("Transcoding %s", row["source"])
                result = encode_one(
                    source,
                    dest,
                    queue["codec"],
                    quality,
                    row["duration"],
                    delete_original=delete_original,
                    log_path=log_path,
                    deadline=deadline if stop_current else None,
                    delete_nfo=delete_nfo,
                    queue_path=queue_path,
                )
                if result == "no_size_saving":
                    row.update(status="skip", reason=f"{NO_SIZE_SAVING_PREFIX}{quality}")
                    outcomes["skipped"] += 1
                elif isinstance(result, dict):
                    if row["status"] == "skip":
                        row["status"] = "ready"
                        row.pop("reason")
                    row.update(result)
                    completed.append(row.copy())
                else:
                    continue
                if queue_path is not None:
                    try:
                        save_queue(queue_path, queue)
                    except OSError as error:
                        LOGGER.error(
                            "Could not save queue %s. Stopping batch: %s", queue_path, error
                        )
                        return 1
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            outcomes["failed"] += 1
            log_detail = f" (log: {log_path})" if log_path is not None else ""
            LOGGER.error("%s: %s%s", row["source"], error, log_detail)
    return int(outcomes["failed"] > 0)


def positive_int(value):
    try:
        number = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("must be a positive integer") from error
    if number < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return number


def runtime_seconds(value):
    match = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)([smh])", value.strip().lower())
    if match:
        seconds = float(match[1]) * {"s": 1, "m": 60, "h": 3600}[match[2]]
        if math.isfinite(seconds) and seconds > 0:
            return seconds
    raise argparse.ArgumentTypeError("use a positive duration such as 8h, 35m, or 90s")


def add_batch_options(parser, *, queued):
    parser.add_argument("--dry-run", action="store_true", help="verify inputs and preview encodes")
    parser.add_argument(
        "--max-runtime",
        type=runtime_seconds,
        metavar="DURATION",
        help="stop starting files after this duration, e.g. 8h or 35m; finish current file",
    )
    parser.add_argument(
        "--stop-current",
        action="store_true",
        help="interrupt the current encode/validation when --max-runtime is reached",
    )
    parser.add_argument(
        "--delete-original",
        action="store_true",
        help=(
            "permanently delete source after a smaller output is validated and saved, "
            "move its .nfo sidecar, and remove the source folder if empty"
        ),
    )
    parser.add_argument(
        "--delete-nfo",
        action="store_true",
        help="permanently delete the associated .nfo file instead of saving it with the output",
    )
    quality_help = (
        "NVENC constant quality (CQ) target (default: %(default)s). "
        "0 lets the encoder choose automatically. For 1-51, lower values preserve more "
        "detail and usually produce larger files. Try 24 for more detail or 32 for smaller files."
    )
    if queued:
        quality_help += (
            " A higher explicit CQ retries entries skipped for no size saving at a lower CQ."
        )
    parser.add_argument(
        "--quality",
        type=int,
        default=28,
        choices=range(0, 52),
        metavar="0-51",
        help=quality_help,
    )
    parser.add_argument(
        "--limit",
        type=positive_int,
        metavar="N",
        help="attempt at most N encodes; skipped/existing outputs do not count (default: unlimited)",
    )


def require_tool(tool):
    if not shutil.which(tool):
        raise ValueError(f"{tool} is missing from PATH; see README.md for installation")


def check_gpu_encoder(encoder):
    try:
        run_ffmpeg(
            "GPU check",
            [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-nostats",
                "-nostdin",
                "-f",
                "lavfi",
                "-i",
                "color=size=640x360:rate=1",
                "-frames:v",
                "1",
                "-c:v",
                encoder,
                "-f",
                "null",
                "-",
            ],
            timeout=60,
        )
    except (ValueError, subprocess.TimeoutExpired) as error:
        raise ValueError(
            f"GPU encoder {encoder} is unavailable. Check your NVIDIA GPU/driver and FFmpeg build. "
            f"{error}"
        ) from error


def main():
    parser = argparse.ArgumentParser(
        description=__doc__ or "Scan and GPU-transcode videos; originals are kept by default."
    )
    sub = parser.add_subparsers(dest="action", required=True)
    scan_parser = sub.add_parser(
        "scan", help="recursively inspect videos and create or update a JSON queue"
    )
    scan_parser.add_argument("input", type=Path)
    scan_parser.add_argument("output", type=Path)
    scan_parser.add_argument("--queue", type=Path, default=Path("queue.json"))
    scan_parser.add_argument("--codec", choices=ENCODERS, default="av1")
    run_parser = sub.add_parser("run", help="encode eligible queue entries; NVIDIA GPU required")
    run_parser.add_argument("queue", type=Path)
    add_batch_options(run_parser, queued=True)
    direct_parser = sub.add_parser("transcode", help="encode files or folders without a JSON queue")
    direct_parser.add_argument("inputs", metavar="INPUT", nargs="+", type=Path)
    direct_parser.add_argument("--output", required=True, type=Path, help="target folder")
    direct_parser.add_argument(
        "--codec", choices=ENCODERS, default="av1", help="output codec (default: %(default)s)"
    )
    add_batch_options(direct_parser, queued=False)
    stats_parser = sub.add_parser(
        "stats", help="print saved per-file and overall compression statistics"
    )
    stats_parser.add_argument("queue", type=Path)
    args = parser.parse_args()
    if args.action in ("run", "transcode") and args.stop_current and args.max_runtime is None:
        parser.error("--stop-current requires --max-runtime")
    outcomes = Counter()
    batch_started = False
    try:
        if args.action == "stats":
            with args.queue.open(encoding="utf-8") as handle:
                queue = json.load(handle)
            if queue.get("version") != 1:
                raise ValueError("Unsupported queue version")
            print_stats(queue["files"])
            return 0
        require_tool("ffprobe")
        if args.action == "run" and not args.dry_run:
            require_tool("ffmpeg")
        if args.action == "scan":
            queue = scan_to_queue(args.queue, args.input, args.output, args.codec)
            print(f"Queue: {args.queue}; {dict(Counter(r['status'] for r in queue['files']))}")
            return int(any(r["status"] == "error" for r in queue["files"]))
        direct_options = {}
        if args.action == "transcode":
            queue, direct_sources = prepare_direct(args.inputs, args.output, args.codec, outcomes)
            direct_options["direct_sources"] = direct_sources
            direct_options["outcomes"] = outcomes
            if direct_sources and not args.dry_run:
                require_tool("ffmpeg")
        else:
            with args.queue.open(encoding="utf-8") as handle:
                queue = json.load(handle)
        if not args.dry_run and (args.action == "run" or queue["files"]):
            check_gpu_encoder(ENCODERS[queue["codec"]])
        batch_started = True
        return run(
            queue,
            args.quality,
            args.dry_run,
            limit=args.limit,
            delete_original=args.delete_original,
            queue_path=getattr(args, "queue", None),
            max_runtime=args.max_runtime,
            stop_current=args.stop_current,
            delete_nfo=args.delete_nfo,
            **direct_options,
        )
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        LOGGER.error("%s", error)
        return 1
    except KeyboardInterrupt:
        LOGGER.warning("Interrupted. Unfinished temporary output removed. Completed outputs kept.")
        return 130
    finally:
        if args.action in ("run", "transcode") and not batch_started:
            print_stats([], label="This run", show_files=False)
            print_outcomes(outcomes, 0, args.dry_run)


if __name__ == "__main__":
    console = logging.StreamHandler()
    console.setFormatter(LOG_FORMATTER)
    logging.basicConfig(level=logging.INFO, handlers=[console])
    sys.exit(main())
