"""Test queue selection, path safety, and failure handling without a GPU."""

import argparse
import io
import json
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import call, patch

import video_transcode as vt


def metadata(codec="h264", **extra):
    return {
        "streams": [{"codec_type": "video", "codec_name": codec, **extra}],
        "format": {"duration": "10"},
    }


def fake_ffmpeg(cmd, **kwargs):
    if cmd[-1] != "-":
        Path(cmd[-1]).write_bytes(b"encoded")


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "input"
        self.root.mkdir()
        self.output = self.root / "converted"

    def source(self, name="nested/movie name.mp4"):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"source" * 100)
        return path

    def queue(self):
        with patch.object(vt, "probe", return_value=metadata()):
            return vt.scan(self.root, self.output, "av1")

    def scan_cli(self, queue_path, *options):
        argv = ["video_transcode.py", "scan", str(self.root), str(self.output)]
        with (
            patch.object(vt.sys, "argv", [*argv, "--queue", str(queue_path), *options]),
            patch.object(vt.shutil, "which", return_value="ffprobe"),
        ):
            return vt.main()

    def direct_cli(self, *inputs, output=None, options=()):
        argv = ["video_transcode.py", "transcode", *map(str, inputs)]
        argv.extend(("--output", str(self.output if output is None else output), *options))
        with (
            patch.object(vt.sys, "argv", argv),
            patch.object(vt.shutil, "which", return_value="ffprobe") as which,
        ):
            status = vt.main()
            if "--dry-run" in options:
                which.assert_called_once_with("ffprobe")
            return status

    def test_direct_dry_run_verifies_mixed_inputs_and_preserves_layout(self):
        explicit = self.source("another/movie name.MP4")
        nested = self.source("nested/show/episode.mp4")
        notes = self.source("nested/notes.txt")
        sidecar = self.source("nested/show/episode.nfo")
        audio = self.source("nested/audio.mp4")
        cover = self.source("nested/cover.mp4")
        extra = self.source("nested/extra.mp4")
        before = sorted(self.root.rglob("*"))
        output = io.StringIO()

        def probe(path):
            if path == audio:
                return {"streams": [{"codec_type": "audio"}]}
            if path == cover:
                return metadata(disposition={"attached_pic": 1})
            return metadata()

        with (
            patch.object(vt, "probe", side_effect=probe) as inspect,
            patch.object(vt.subprocess, "run", side_effect=AssertionError("no encoding")),
            self.assertLogs(vt.LOGGER, level="WARNING") as logs,
            redirect_stdout(output),
        ):
            self.assertEqual(
                self.direct_cli(
                    explicit,
                    self.root / "nested",
                    nested,
                    options=("--dry-run", "--codec", "hevc", "--quality", "31", "--limit", "2"),
                ),
                0,
            )
        self.assertEqual(
            inspect.call_args_list,
            [call(path) for path in (explicit, audio, cover, extra, nested)],
        )
        for path in (audio, cover):
            self.assertTrue(any(str(path) in item for item in logs.output))
        for path in (notes, sidecar):
            self.assertNotIn(str(path), "\n".join(logs.output))
        preview = output.getvalue()
        self.assertIn("Transcoded: 0 | Skipped: 2 | Failed: 0 | Previewed: 2", preview)
        for name in ("movie name.MP4", "extra.mp4"):
            self.assertIn(f"-> {self.output / (name + '.hevc.mkv')}", preview)
        self.assertNotIn("episode.mp4", preview)
        self.assertIn("-cq:v:0 31", preview)
        self.assertEqual(sorted(self.root.rglob("*")), before)

    def test_direct_recursive_same_and_nested_output_excludes_generated_files(self):
        source = self.source("nested/movie.mp4")
        self.source("nested/previous.mp4.hevc.mkv")
        self.source("nested/.transcode-abandoned/video.mkv")
        self.source("_logs/video.mkv")
        before = sorted(self.root.rglob("*"))
        output = io.StringIO()
        with patch.object(vt, "probe", return_value=metadata()) as inspect, redirect_stdout(output):
            self.assertEqual(
                self.direct_cli(self.root, output=self.root, options=("--dry-run",)), 0
            )
        inspect.assert_called_once_with(source)
        self.assertIn(f"-> {self.root / 'nested/movie.mp4.av1.mkv'}", output.getvalue())
        self.assertEqual(sorted(self.root.rglob("*")), before)

        self.source("converted/previous.mp4")
        with (
            patch.object(vt, "probe", return_value=metadata()) as inspect,
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(self.direct_cli(self.root, options=("--dry-run",)), 0)
        self.assertNotIn(call(self.output / "previous.mp4"), inspect.call_args_list)

    def test_direct_rejects_destination_collisions_before_encoding(self):
        left = self.source("left/video.mp4")
        right = self.source("right/video.mp4")
        with (
            patch.object(vt, "probe", return_value=metadata()),
            patch.object(vt.subprocess, "run", side_effect=AssertionError("no encoding")),
            self.assertLogs(vt.LOGGER, level="ERROR") as logs,
        ):
            self.assertEqual(self.direct_cli(left, right), 1)
        self.assertIn(str(left), logs.output[0])
        self.assertIn(str(right), logs.output[0])
        self.assertFalse(self.output.exists())

    def test_direct_rejects_output_file_and_folder_collision(self):
        first = self.source("first/video.mp4")
        second = self.source("second/video.mp4.av1.mkv/clip.mp4")
        with (
            patch.object(vt, "probe", return_value=metadata()),
            patch.object(vt.subprocess, "run", side_effect=AssertionError("no encoding")),
            self.assertLogs(vt.LOGGER, level="ERROR") as logs,
        ):
            self.assertEqual(self.direct_cli(first, self.root / "second"), 1)
        self.assertIn(str(first), logs.output[0])
        self.assertIn(str(second), logs.output[0])
        self.assertFalse(self.output.exists())

    def test_direct_only_non_video_inputs_succeeds_without_an_encoder(self):
        notes = self.source("notes.txt")
        with (
            patch.object(vt, "probe", side_effect=AssertionError("no supported inputs")),
            patch.object(vt.subprocess, "run", side_effect=AssertionError("no encoding")),
            self.assertLogs(vt.LOGGER, level="WARNING") as logs,
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(self.direct_cli(notes), 0)
        self.assertIn(f"Skipped {notes}: unsupported video extension", logs.output[0])
        self.assertFalse(self.output.exists())

    def test_direct_reports_bad_paths_and_probe_errors_and_previews_valid_files(self):
        missing = self.root / "missing.mp4"
        corrupt = self.source("corrupt.mp4")
        valid = self.source("valid.mp4")
        output = io.StringIO()
        with (
            patch.object(vt, "probe", side_effect=[ValueError("invalid media"), metadata()]),
            self.assertLogs(vt.LOGGER, level="WARNING") as logs,
            redirect_stdout(output),
        ):
            self.assertEqual(self.direct_cli(missing, corrupt, valid, options=("--dry-run",)), 1)
        self.assertIn(str(missing), "\n".join(logs.output))
        self.assertIn("invalid media", "\n".join(logs.output))
        self.assertIn(f"{valid} -> {self.output / 'valid.mp4.av1.mkv'}", output.getvalue())
        self.assertIn("Transcoded: 0 | Skipped: 0 | Failed: 2 | Previewed: 1", output.getvalue())

    def test_direct_delete_only_after_success_and_saves_no_queue(self):
        failed = self.source("failed.mp4")
        no_saving = self.source("large_output.mp4")
        successful = self.source("successful.mp4")
        output = io.StringIO()

        def ffmpeg(cmd, **kwargs):
            if str(failed) in cmd:
                raise OSError("encoder failed")
            if str(no_saving) in cmd:
                Path(cmd[-1]).write_bytes(no_saving.read_bytes())
                return subprocess.CompletedProcess(cmd, 0)
            fake_ffmpeg(cmd, **kwargs)
            return subprocess.CompletedProcess(cmd, 0)

        with (
            patch.object(vt.subprocess, "run", side_effect=ffmpeg),
            patch.object(vt, "probe", side_effect=[metadata()] * 3 + [metadata("av1")] * 2),
            patch.object(vt, "save_queue", side_effect=AssertionError("no queue")),
            self.assertLogs(vt.LOGGER, level="INFO") as logs,
            redirect_stdout(output),
        ):
            self.assertEqual(
                self.direct_cli(failed, no_saving, successful, options=("--delete-original",)), 1
            )
        self.assertIn(f"Skipped {no_saving}: no size saving at quality 28", "\n".join(logs.output))
        self.assertIn("Transcoded: 1 | Skipped: 1 | Failed: 1", output.getvalue())
        self.assertIn("Saved: 593 B (98.83%)", output.getvalue())
        self.assertTrue(failed.exists())
        self.assertTrue(no_saving.exists())
        self.assertFalse(successful.exists())
        self.assertEqual(
            sorted(path.name for path in self.output.iterdir()),
            ["_logs", "successful.mp4.av1.mkv"],
        )

    def test_direct_gpu_check_failure_logs_diagnostics_and_prints_summary(self):
        source = self.source()
        output = io.StringIO()

        def fail_gpu_check(cmd, **kwargs):
            kwargs["stderr"].write(b"Cannot load libcuda\nDriver unavailable\n")
            raise subprocess.CalledProcessError(1, cmd)

        with (
            patch.object(vt, "probe", return_value=metadata()),
            patch.object(vt.subprocess, "run", side_effect=fail_gpu_check),
            self.assertLogs(vt.LOGGER, level="ERROR") as console,
            redirect_stdout(output),
        ):
            self.assertEqual(self.direct_cli(source), 1)
        self.assertIn("ERROR:video_transcode:FFmpeg GPU check: Cannot load libcuda", console.output)
        self.assertIn("ERROR:video_transcode:FFmpeg GPU check: Driver unavailable", console.output)
        self.assertIn("GPU encoder av1_nvenc is unavailable", "\n".join(console.output))
        self.assertIn("Transcoded: 0 | Skipped: 0 | Failed: 0", output.getvalue())

    def test_recursive_scan_excludes_outputs_and_handles_spaces(self):
        self.source("nested/a ü.MP4")
        self.source("converted/previous.mp4")
        self.source("ignore.txt")
        queue = self.queue()
        self.assertEqual([r["source"] for r in queue["files"]], ["nested/a ü.MP4"])
        self.assertEqual(queue["files"][0]["status"], "ready")
        self.assertNotIn("reduction_gb", queue["files"][0])

    def test_scan_updates_existing_queue_and_keeps_history(self):
        changed = self.source("changed.mp4")
        missing = self.source("missing.mp4")
        self.source("manual.mp4")
        self.source("no-saving.mp4")
        self.source("encoded.mp4")
        self.source("retry.mp4")
        queue_path = Path(self.temp.name) / "queue.json"
        with patch.object(vt, "probe", return_value=metadata()):
            self.assertEqual(self.scan_cli(queue_path), 0)
        queue = json.loads(queue_path.read_text(encoding="utf-8"))
        originals = {row["source"]: row for row in queue["files"]}
        originals["manual.mp4"].update(status="skip", reason="manual exclusion")
        originals["no-saving.mp4"].update(status="skip", reason="No size saving at quality 28")
        for name in ("changed.mp4", "encoded.mp4", "missing.mp4"):
            originals[name].update(output_bytes=100, reduction_percent=83.33)
        originals["retry.mp4"].update(status="error", reason="old probe error")
        queue["files"].reverse()
        queue_path.write_text(json.dumps(queue), encoding="utf-8")

        changed.write_bytes(b"replacement")
        held = missing.rename(self.root / "held")
        new = self.source("a-new.mp4")
        with patch.object(vt, "probe", return_value=metadata()) as probe:
            self.assertEqual(self.scan_cli(queue_path), 0)
        self.assertEqual(
            [c.args[0] for c in probe.call_args_list],
            [new.resolve(), changed.resolve(), (self.root / "retry.mp4").resolve()],
        )

        rows = json.loads(queue_path.read_text(encoding="utf-8"))["files"]
        self.assertEqual([row["source"] for row in rows], [*reversed(originals), "a-new.mp4"])
        updated = {row["source"]: row for row in rows}
        for name in ("manual.mp4", "no-saving.mp4", "encoded.mp4"):
            self.assertEqual(updated[name], originals[name])
        self.assertEqual(updated["missing.mp4"]["status"], "missing")
        self.assertEqual(updated["missing.mp4"]["output_bytes"], 100)
        self.assertEqual(updated["changed.mp4"]["bytes"], len(b"replacement"))
        self.assertNotIn("output_bytes", updated["changed.mp4"])
        self.assertEqual(updated["retry.mp4"]["status"], "ready")
        self.assertNotIn("reason", updated["retry.mp4"])
        self.assertEqual(updated["a-new.mp4"]["status"], "ready")

        held.rename(missing)
        with patch.object(vt, "probe", return_value=metadata()) as probe:
            self.assertEqual(self.scan_cli(queue_path), 0)
        probe.assert_called_once_with(missing.resolve())
        restored = next(
            row
            for row in json.loads(queue_path.read_text(encoding="utf-8"))["files"]
            if row["source"] == "missing.mp4"
        )
        self.assertEqual(restored, originals["missing.mp4"])

    def test_scan_rejects_incompatible_or_invalid_queue(self):
        self.source()
        queue = self.queue()
        queue_path = Path(self.temp.name) / "queue.json"
        for content, options, message in (
            (json.dumps(queue), ["--codec", "hevc"], "same input, output, and codec"),
            (json.dumps({**queue, "version": 2}), [], "Unsupported queue version"),
            (json.dumps({**queue, "files": [None]}), [], "Invalid queue entry"),
            ("{", [], "Expecting property name"),
        ):
            with self.subTest(content=content, options=options):
                queue_path.write_text(content, encoding="utf-8")
                with (
                    patch.object(vt, "probe") as probe,
                    self.assertLogs(vt.__name__, "ERROR") as log,
                ):
                    self.assertEqual(self.scan_cli(queue_path, *options), 1)
                probe.assert_not_called()
                self.assertIn(message, log.records[0].getMessage())
                self.assertEqual(queue_path.read_text(encoding="utf-8"), content)

    def test_scan_does_not_overwrite_queue_changed_during_probe(self):
        queue_path = Path(self.temp.name) / "queue.json"
        self.source("unchanged.mp4")
        queue = self.queue()
        queue_path.write_text(json.dumps(queue), encoding="utf-8")
        self.source("new.mp4")

        def edit_queue(source):
            queue["files"][0].update(status="skip", reason="edited during scan")
            vt.save_queue(queue_path, queue)
            return metadata()

        with (
            patch.object(vt, "probe", side_effect=edit_queue),
            self.assertLogs(vt.__name__, "ERROR") as log,
        ):
            self.assertEqual(self.scan_cli(queue_path), 1)
        self.assertIn("Queue changed during scan", log.records[0].getMessage())
        self.assertEqual(json.loads(queue_path.read_text(encoding="utf-8")), queue)

    def test_scan_save_failure_preserves_existing_queue(self):
        self.source()
        queue_path = Path(self.temp.name) / "queue.json"
        original = json.dumps(self.queue())
        queue_path.write_text(original, encoding="utf-8")
        with (
            patch.object(vt.os, "replace", side_effect=OSError("disk full")),
            patch.object(vt, "probe", return_value=metadata()),
            self.assertLogs(vt.__name__, "ERROR") as log,
        ):
            self.assertEqual(self.scan_cli(queue_path), 1)
        self.assertIn("disk full", log.records[0].getMessage())
        self.assertEqual(queue_path.read_text(encoding="utf-8"), original)
        self.assertFalse(list(queue_path.parent.glob("*.tmp")))

    def test_efficient_codecs_hdr_and_multiple_video_are_skipped(self):
        for info in (
            metadata("hevc"),
            metadata("av1"),
            metadata(color_transfer="smpte2084"),
            metadata(side_data_list=[{"side_data_type": "DOVI configuration record"}]),
            {"streams": metadata()["streams"] * 2},
        ):
            with self.subTest(info=info):
                self.assertIsNotNone(vt.skip_reason(info))

    def test_probe_failure_recorded_and_other_files_scanned(self):
        self.source("a.mp4")
        self.source("b.mp4")
        with patch.object(vt, "probe", side_effect=[ValueError("bad video"), metadata()]):
            queue = vt.scan(self.root, self.output, "av1")
        self.assertEqual([r["status"] for r in queue["files"]], ["error", "ready"])

    def test_command_uses_gpu_and_copies_other_streams(self):
        cmd = vt.command(Path("a b.mp4"), Path("out.mkv"), "av1", 30)
        self.assertIn("av1_nvenc", cmd)
        self.assertIn("copy", cmd)
        self.assertIn("a b.mp4", cmd)
        self.assertNotIn("libsvtav1", cmd)
        self.assertIn("-n", cmd)
        self.assertIn("-nostats", cmd)
        self.assertEqual(cmd[cmd.index("-loglevel") + 1], "error")

    def test_path_escape_and_modified_source_rejected(self):
        source = self.source()
        queue = self.queue()
        row = queue["files"][0]
        source.write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "changed"):
            vt.paths(queue, row)
        row["source"] = "../escape.mp4"
        with self.assertRaisesRegex(ValueError, "outside"):
            vt.paths(queue, row)

    def test_same_output_as_input_rejected(self):
        with self.assertRaises(ValueError):
            vt.scan(self.root, self.root, "av1")

    def test_dry_run_does_not_write_or_encode(self):
        self.source()
        queue = self.queue()
        with patch.object(vt, "encode_one") as encode:
            self.assertEqual(vt.run(queue, 30, True), 0)
        encode.assert_not_called()
        self.assertFalse(self.output.exists())

    def test_failed_encode_does_not_publish_or_remove_original(self):
        source = self.source("nested/deep/movie name.mp4")
        queue = self.queue()
        with patch.object(
            vt.subprocess, "run", side_effect=subprocess.CalledProcessError(1, "ffmpeg")
        ):
            self.assertEqual(vt.run(queue, 30, False), 1)
        self.assertEqual(source.read_bytes(), b"source" * 100)
        self.assertFalse(list(self.output.rglob("*.mkv")))
        self.assertEqual(queue["files"][0]["status"], "ready")
        log = self.output / "_logs/nested/deep/movie name.mp4.av1.log"
        self.assertTrue(log.is_file())
        self.assertFalse((self.output / "nested").exists())

    def test_failed_encode_keeps_preexisting_directory(self):
        self.source("nested/deep/movie.mp4")
        queue = self.queue()
        existing = self.output / "nested"
        existing.mkdir(parents=True)
        with patch.object(vt.subprocess, "run", side_effect=OSError("encoder failed")):
            self.assertEqual(vt.run(queue, 30, False), 1)
        self.assertTrue(existing.is_dir())
        self.assertFalse((existing / "deep").exists())

    def test_failed_encode_keeps_files_added_to_new_directory(self):
        self.source()
        queue = self.queue()
        added = self.output / "nested/keep.txt"

        def fail_encode(cmd, **kwargs):
            added.write_text("keep", encoding="utf-8")
            raise subprocess.CalledProcessError(1, cmd)

        with patch.object(vt.subprocess, "run", side_effect=fail_encode):
            self.assertEqual(vt.run(queue, 30, False), 1)
        self.assertEqual(added.read_text(encoding="utf-8"), "keep")
        self.assertFalse(list(added.parent.glob(".transcode-*")))

    def test_success_validates_and_publishes_smaller_output(self):
        source = self.source()
        queue = self.queue()

        def fake_encode(cmd, **kwargs):
            Path(cmd[-1]).write_bytes(b"encoded")

        with (
            patch.object(vt.subprocess, "run", side_effect=fake_encode),
            patch.object(vt, "probe", return_value=metadata("av1")),
        ):
            self.assertEqual(vt.run(queue, 30, False), 0)
        self.assertEqual(len(list(self.output.rglob("*.mkv"))), 1)
        self.assertTrue(source.exists())
        self.assertEqual(queue["files"][0]["output_bytes"], 7)
        self.assertEqual(queue["files"][0]["reduction_gb"], 0.000000593)
        self.assertEqual(queue["files"][0]["reduction_percent"], 98.83)

    def test_existing_output_never_overwritten(self):
        self.source()
        queue = self.queue()
        _, dest = vt.paths(queue, queue["files"][0])
        dest.parent.mkdir(parents=True)
        dest.write_bytes(b"existing")
        with patch.object(vt, "encode_one") as encode:
            self.assertEqual(vt.run(queue, 30, False), 0)
        encode.assert_not_called()
        self.assertEqual(dest.read_bytes(), b"existing")

    def test_queue_is_json_serializable(self):
        self.source()
        json.dumps(self.queue())

    def test_larger_output_is_discarded(self):
        source = self.source()
        for size in (source.stat().st_size, source.stat().st_size + 1):
            with self.subTest(size=size):
                queue = self.queue()

                def fake_encode(cmd, **kwargs):
                    Path(cmd[-1]).write_bytes(b"x" * size)

                with (
                    patch.object(vt.subprocess, "run", side_effect=fake_encode),
                    patch.object(vt, "probe", return_value=metadata("av1")),
                ):
                    self.assertEqual(vt.run(queue, 30, False), 0)
                self.assertFalse(list(self.output.rglob("*.mkv")))
                self.assertFalse((self.output / "nested").exists())
                self.assertTrue((self.output / "_logs/nested/movie name.mp4.av1.log").is_file())
                self.assertEqual(queue["files"][0]["status"], "skip")
                self.assertIn("No size saving", queue["files"][0]["reason"])

    def test_truncated_output_is_rejected(self):
        self.source()
        queue = self.queue()

        def fake_encode(cmd, **kwargs):
            Path(cmd[-1]).write_bytes(b"encoded")

        bad = metadata("av1")
        bad["format"]["duration"] = "1"
        with (
            patch.object(vt.subprocess, "run", side_effect=fake_encode),
            patch.object(vt, "probe", return_value=bad),
        ):
            self.assertEqual(vt.run(queue, 30, False), 1)
        self.assertFalse(list(self.output.rglob("*.mkv")))

    def test_publication_without_hardlink_support(self):
        source = self.source()
        dest = source.with_suffix(".mkv")
        with patch.object(vt.os, "link", side_effect=OSError("not supported")):
            vt.publish(source, dest)
            self.assertEqual(dest.read_bytes(), source.read_bytes())
            with self.assertRaises(FileExistsError):
                vt.publish(source, dest)

    def test_edited_queue_can_skip_files(self):
        self.source("manual.mp4")
        self.source("recorded.mp4")
        queue = self.queue()
        queue["files"][0]["status"] = "skip"
        queue["files"][1].update(status="skip", reason="No size saving at quality 28")
        output = io.StringIO()
        with (
            patch.object(vt, "encode_one") as encode,
            self.assertLogs(vt.LOGGER, level="INFO") as logs,
            redirect_stdout(output),
        ):
            self.assertEqual(vt.run(queue, 28, False), 0)
        encode.assert_not_called()
        self.assertIn("Skipped manual.mp4: marked skip in queue", "\n".join(logs.output))
        self.assertIn("Skipped recorded.mp4: No size saving at quality 28", "\n".join(logs.output))
        self.assertIn("Transcoded: 0 | Skipped: 2 | Failed: 0", output.getvalue())

    def test_symlink_escape_rejected(self):
        self.source()
        queue = self.queue()
        self.output.mkdir()
        outside = Path(self.temp.name) / "elsewhere"
        outside.mkdir()
        try:
            (self.output / "nested").symlink_to(outside, target_is_directory=True)
        except OSError:
            self.skipTest("Symlink creation requires permission on this platform")
        with self.assertRaisesRegex(ValueError, "outside"):
            vt.paths(queue, queue["files"][0])

    def test_limit_counts_attempts_excluding_skips_and_existing_outputs(self):
        for number in range(8):
            self.source(f"{number}.mp4")
        queue = self.queue()
        queue["files"][0]["status"] = "skip"
        _, dest = vt.paths(queue, queue["files"][1])
        dest.parent.mkdir(parents=True)
        dest.write_bytes(b"existing")
        with patch.object(vt, "encode_one") as encode:
            self.assertEqual(vt.run(queue, 28, False, limit=5), 0)
        self.assertEqual(encode.call_count, 5)
        self.assertEqual(
            [call.args[0].name for call in encode.call_args_list],
            [f"{number}.mp4" for number in range(2, 7)],
        )

    def test_failed_encodes_count_toward_limit(self):
        for number in range(4):
            self.source(f"{number}.mp4")
        queue = self.queue()
        with patch.object(vt, "encode_one", side_effect=ValueError("encode failed")) as encode:
            self.assertEqual(vt.run(queue, 28, False, limit=2), 1)
        self.assertEqual(encode.call_count, 2)

    def test_dry_run_respects_limit_without_writing(self):
        for number in range(4):
            self.source(f"{number}.mp4")
        queue = self.queue()
        with patch.object(vt, "command", wraps=vt.command) as command:
            self.assertEqual(vt.run(queue, 28, True, limit=2), 0)
        self.assertEqual(command.call_count, 2)
        self.assertFalse(self.output.exists())

    def test_limit_accepts_only_positive_integers(self):
        self.assertEqual(vt.positive_int("5"), 5)
        for value in ("0", "-1", "five", "1.5"):
            with self.subTest(value=value), self.assertRaises(argparse.ArgumentTypeError):
                vt.positive_int(value)

    def test_cli_forwards_limit(self):
        self.source()
        queue = self.queue()
        queue_file = Path(self.temp.name) / "queue.json"
        queue_file.write_text(json.dumps(queue), encoding="utf-8")
        with (
            patch.object(
                vt.sys,
                "argv",
                ["video_transcode.py", "run", str(queue_file), "--dry-run", "--limit", "5"],
            ),
            patch.object(vt.shutil, "which", return_value="ffprobe"),
            patch.object(vt, "run", return_value=0) as run,
        ):
            self.assertEqual(vt.main(), 0)
        run.assert_called_once_with(
            queue,
            28,
            True,
            limit=5,
            delete_original=False,
            delete_nfo=False,
            queue_path=queue_file,
            max_runtime=None,
            stop_current=False,
        )

    def test_delete_original_after_publishing_and_decoding(self):
        source = self.source()
        queue = self.queue()
        with (
            patch.object(vt.subprocess, "run", side_effect=fake_ffmpeg) as ffmpeg,
            patch.object(vt, "probe", return_value=metadata("av1")),
        ):
            self.assertEqual(vt.run(queue, 28, False, delete_original=True), 0)
        self.assertFalse(source.exists())
        self.assertFalse(source.parent.exists())
        self.assertEqual(queue["files"][0]["reduction_gb"], 0.000000593)
        self.assertEqual(queue["files"][0]["reduction_percent"], 98.83)
        self.assertEqual(len(list(self.output.rglob("*.mkv"))), 1)
        self.assertEqual(ffmpeg.call_count, 2)
        self.assertIn("-xerror", ffmpeg.call_args.args[0])
        self.assertIn("Deleted original", next(self.output.rglob("*.log")).read_text())
        # A queue can be resumed even though its completed source no longer exists.
        self.assertEqual(vt.run(queue, 28, False, delete_original=True), 0)

    def test_delete_original_updates_and_moves_nfo(self):
        source = self.source("nested/deep/movie.mp4")
        source.with_suffix(".NFO").write_text(
            "<movie><title>Keep this title</title><filename>movie.mp4</filename>"
            "<fileinfo><streamdetails><video><codec>h264</codec><width>640</width>"
            "</video><audio><codec>aac</codec></audio></streamdetails></fileinfo></movie>",
            encoding="utf-8",
        )
        queue = self.queue()
        with (
            patch.object(vt.subprocess, "run", side_effect=fake_ffmpeg),
            patch.object(vt, "probe", return_value=metadata("av1", width=1280, height=720)),
        ):
            self.assertEqual(vt.run(queue, 28, False, delete_original=True), 0)
        self.assertFalse(source.parent.exists())
        self.assertTrue(source.parent.parent.is_dir())
        sidecar = (self.output / "nested/deep/movie.mp4.av1.nfo").read_text(encoding="utf-8")
        for field in (
            "<title>Keep this title</title>",
            "<filename>movie.mp4.av1.mkv</filename>",
            "<codec>av1</codec>",
            "<width>1280</width>",
            "<height>720</height>",
            "<durationinseconds>10</durationinseconds>",
            "<audio><codec>aac</codec></audio>",
        ):
            self.assertIn(field, sidecar)
        log = next(self.output.rglob("*.log"))
        entries = log.read_text(encoding="utf-8")
        self.assertIn("Moved NFO sidecar", entries)
        self.assertIn("Deleted source folder", entries)

    def test_default_copies_plain_text_nfo_when_video_is_kept(self):
        source = self.source()
        sidecar = source.with_name("release.nfo")
        content = b"Plain-text release metadata\xff\n"
        sidecar.write_bytes(content)
        queue = self.queue()
        with (
            patch.object(vt.subprocess, "run", side_effect=fake_ffmpeg),
            patch.object(vt, "probe", return_value=metadata("av1")),
        ):
            self.assertEqual(vt.run(queue, 28, False), 0)
        self.assertTrue(source.is_file())
        self.assertEqual(sidecar.read_bytes(), content)
        self.assertEqual((self.output / "nested/movie name.mp4.av1.nfo").read_bytes(), content)

    def test_delete_nfo_flag_discards_sidecar_and_removes_empty_folder(self):
        source = self.source()
        source.with_name("release.nfo").touch()
        queue = self.queue()
        with (
            patch.object(vt.subprocess, "run", side_effect=fake_ffmpeg),
            patch.object(vt, "probe", return_value=metadata("av1")),
        ):
            self.assertEqual(vt.run(queue, 28, False, delete_original=True, delete_nfo=True), 0)
        self.assertFalse(source.parent.exists())
        self.assertFalse(list(self.output.rglob("*.nfo")))
        log = next(self.output.rglob("*.log"))
        self.assertIn("Deleted NFO sidecar", log.read_text(encoding="utf-8"))

    def test_delete_nfo_can_keep_the_original_video(self):
        source = self.source()
        sidecar = source.with_suffix(".nfo")
        sidecar.touch()
        queue = self.queue()
        with (
            patch.object(vt.subprocess, "run", side_effect=fake_ffmpeg),
            patch.object(vt, "probe", return_value=metadata("av1")),
        ):
            self.assertEqual(vt.run(queue, 28, False, delete_nfo=True), 0)
        self.assertTrue(source.is_file())
        self.assertFalse(sidecar.exists())
        self.assertFalse(list(self.output.rglob("*.nfo")))

    def test_delete_nfo_leaves_active_queue_with_nfo_extension(self):
        source = self.source()
        queue_path = source.with_suffix(".nfo")
        queue = self.queue()
        vt.save_queue(queue_path, queue)
        with (
            patch.object(vt.subprocess, "run", side_effect=fake_ffmpeg),
            patch.object(vt, "probe", return_value=metadata("av1")),
        ):
            self.assertEqual(
                vt.run(
                    queue, 28, False, delete_original=True, delete_nfo=True, queue_path=queue_path
                ),
                0,
            )
        self.assertFalse(source.exists())
        saved = json.loads(queue_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["files"][0]["output_bytes"], 7)

    def test_nfo_with_dtd_is_preserved_without_rewriting(self):
        source = self.source()
        nfo = source.with_suffix(".nfo")
        original = b'<!DOCTYPE movie [<!ENTITY label "test">]><movie><title>&label;</title></movie>'
        nfo.write_bytes(original)
        queue = self.queue()
        with (
            patch.object(vt.subprocess, "run", side_effect=fake_ffmpeg),
            patch.object(vt, "probe", return_value=metadata("av1")),
        ):
            self.assertEqual(vt.run(queue, 28, False, delete_original=True), 0)
        self.assertFalse(nfo.exists())
        self.assertEqual(next(self.output.rglob("*.nfo")).read_bytes(), original)

    def test_shared_nfo_is_available_for_both_source_videos(self):
        first = self.source("shared/movie.avi")
        second = self.source("shared/movie.mp4")
        sidecar = first.with_suffix(".nfo")
        sidecar.write_bytes(b"shared metadata")
        queue = self.queue()
        with (
            patch.object(vt.subprocess, "run", side_effect=fake_ffmpeg),
            patch.object(vt, "probe", return_value=metadata("av1")),
        ):
            self.assertEqual(vt.run(queue, 28, False, limit=1, delete_original=True), 0)
            self.assertTrue(sidecar.exists())
            self.assertTrue(second.exists())
            self.assertEqual(vt.run(queue, 28, False, delete_original=True), 0)
        self.assertFalse(sidecar.parent.exists())
        self.assertEqual(
            sorted(nfo.name for nfo in self.output.rglob("*.nfo")),
            ["movie.avi.av1.nfo", "movie.mp4.av1.nfo"],
        )

    def test_nfo_publication_failure_keeps_sources_and_allows_retry(self):
        source = self.source()
        sidecar = source.with_suffix(".nfo")
        sidecar.write_bytes(b"source metadata")
        queue = self.queue()
        _, dest = vt.paths(queue, queue["files"][0])
        target = dest.with_suffix(".nfo")
        publish = vt.publish

        def competing_publish(temp, path):
            if path == target:
                target.write_bytes(b"existing destination metadata")
            publish(temp, path)

        with (
            patch.object(vt.subprocess, "run", side_effect=fake_ffmpeg),
            patch.object(vt, "probe", return_value=metadata("av1")),
            patch.object(vt, "publish", side_effect=competing_publish),
        ):
            self.assertEqual(vt.run(queue, 28, False, delete_original=True), 1)
        self.assertTrue(source.is_file())
        self.assertEqual(sidecar.read_bytes(), b"source metadata")
        self.assertEqual(target.read_bytes(), b"existing destination metadata")
        self.assertFalse(dest.exists())
        target.unlink()
        with (
            patch.object(vt.subprocess, "run", side_effect=fake_ffmpeg),
            patch.object(vt, "probe", return_value=metadata("av1")),
        ):
            self.assertEqual(vt.run(queue, 28, False, delete_original=True), 0)
        self.assertFalse(source.exists())
        self.assertFalse(sidecar.exists())
        self.assertEqual(target.read_bytes(), b"source metadata")

    def test_delete_original_can_remove_empty_input_folder(self):
        self.output = self.root.with_name("converted")
        self.source("movie.mp4")
        queue = self.queue()
        with (
            patch.object(vt.subprocess, "run", side_effect=fake_ffmpeg),
            patch.object(vt, "probe", return_value=metadata("av1")),
        ):
            self.assertEqual(vt.run(queue, 28, False, delete_original=True), 0)
        self.assertFalse(self.root.exists())
        self.assertEqual(vt.run(queue, 28, False, delete_original=True), 0)

    def test_delete_original_keeps_folders_with_other_entries(self):
        with_subtitle = self.source("subtitle/movie.mp4")
        with_two_nfos = self.source("two-nfos/movie.mp4")
        with_subfolder = self.source("subfolder/movie.mp4")
        sidecars = [with_subtitle.with_suffix(".nfo"), with_two_nfos.with_suffix(".nfo")]
        other_files = [
            with_subtitle.with_suffix(".srt"),
            with_two_nfos.with_name("other.nfo"),
        ]
        for entry in [*sidecars, *other_files]:
            entry.touch()
        subfolder = with_subfolder.with_suffix(".nfo")
        subfolder.mkdir()
        queue = self.queue()
        with (
            patch.object(vt.subprocess, "run", side_effect=fake_ffmpeg),
            patch.object(vt, "probe", return_value=metadata("av1")),
        ):
            self.assertEqual(vt.run(queue, 28, False, delete_original=True), 0)
        for source in (with_subtitle, with_two_nfos, with_subfolder):
            self.assertFalse(source.exists())
        for entry in sidecars:
            self.assertFalse(entry.exists())
        for entry in other_files:
            self.assertTrue(entry.is_file())
        self.assertTrue(subfolder.is_dir())

    def test_source_folder_cleanup_failure_is_reported_and_stats_are_saved(self):
        source = self.source()
        queue = self.queue()
        queue_path = Path(self.temp.name) / "queue.json"
        original_rmdir = Path.rmdir

        def rmdir(path):
            if path == source.parent:
                raise PermissionError("cannot remove folder")
            return original_rmdir(path)

        with (
            patch.object(vt.subprocess, "run", side_effect=fake_ffmpeg),
            patch.object(vt, "probe", return_value=metadata("av1")),
            patch.object(Path, "rmdir", autospec=True, side_effect=rmdir),
            self.assertLogs(vt.__name__, "WARNING") as console,
        ):
            self.assertEqual(
                vt.run(queue, 28, False, delete_original=True, queue_path=queue_path), 0
            )
        self.assertFalse(source.exists())
        self.assertTrue(source.parent.is_dir())
        self.assertEqual(console.records[0].levelname, "WARNING")
        self.assertIn("cannot remove folder", console.records[0].getMessage())
        log = next(self.output.rglob("*.log"))
        self.assertIn("cannot remove folder", log.read_text(encoding="utf-8"))
        saved = json.loads(queue_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["files"][0]["output_bytes"], 7)

    def test_delete_flag_dry_run_keeps_source(self):
        source = self.source()
        sidecar = source.with_suffix(".nfo")
        sidecar.touch()
        queue = self.queue()
        output = io.StringIO()
        with patch.object(vt, "encode_one") as encode, redirect_stdout(output):
            self.assertEqual(vt.run(queue, 28, True, delete_original=True), 0)
            self.assertEqual(vt.run(queue, 28, True, delete_original=True, delete_nfo=True), 0)
        self.assertTrue(source.exists())
        self.assertTrue(sidecar.is_file())
        self.assertIn("Would move NFO sidecar", output.getvalue())
        self.assertIn("Would delete NFO sidecar", output.getvalue())
        encode.assert_not_called()

    def test_delete_flag_keeps_source_when_output_exists(self):
        source = self.source()
        queue = self.queue()
        _, dest = vt.paths(queue, queue["files"][0])
        dest.parent.mkdir(parents=True)
        dest.write_bytes(b"existing")
        with patch.object(vt, "encode_one") as encode:
            self.assertEqual(vt.run(queue, 28, False, delete_original=True), 0)
        self.assertTrue(source.exists())
        encode.assert_not_called()

    def test_decode_failure_preserves_source(self):
        source = self.source()
        sidecar = source.with_suffix(".nfo")
        sidecar.touch()

        def fail_decode(cmd, **kwargs):
            if cmd[-1] == "-":
                kwargs["stderr"].write(b"Invalid frame data\n")
                raise subprocess.CalledProcessError(1, cmd)
            fake_ffmpeg(cmd, **kwargs)

        with (
            patch.object(vt.subprocess, "run", side_effect=fail_decode),
            patch.object(vt, "probe", return_value=metadata("av1")),
            self.assertLogs(vt.LOGGER, "ERROR") as console,
        ):
            self.assertEqual(
                vt.run(self.queue(), 28, False, delete_original=True, delete_nfo=True), 1
            )
        self.assertTrue(source.exists())
        self.assertTrue(sidecar.is_file())
        self.assertIn(
            f"FFmpeg validation decode for {source}: Invalid frame data", console.output[0]
        )
        log = next(self.output.rglob("*.log"))
        self.assertIn(
            "ERROR   FFmpeg validation decode: Invalid frame data", log.read_text(encoding="utf-8")
        )

    def test_delete_flag_keeps_source_on_no_saving_or_invalid_output(self):
        source = self.source()
        queue = self.queue()
        for info, data in ((metadata("h264"), b"bad"), (metadata("av1"), b"large" * 1000)):
            with self.subTest(info=info, size=len(data)):

                def encode(cmd, **kwargs):
                    Path(cmd[-1]).write_bytes(data)

                with (
                    patch.object(vt.subprocess, "run", side_effect=encode),
                    patch.object(vt, "probe", return_value=info),
                ):
                    vt.run(queue, 28, False, delete_original=True)
                self.assertTrue(source.exists())
                self.assertFalse(list(self.output.rglob("*.mkv")))

    def test_source_changed_during_decode_is_not_deleted(self):
        source = self.source()
        queue = self.queue()

        def mutate_source(cmd, **kwargs):
            fake_ffmpeg(cmd, **kwargs)
            if cmd[-1] == "-":
                source.write_bytes(b"new source contents")

        with (
            patch.object(vt.subprocess, "run", side_effect=mutate_source),
            patch.object(vt, "probe", return_value=metadata("av1")),
        ):
            self.assertEqual(vt.run(queue, 28, False, delete_original=True), 1)
        self.assertEqual(source.read_bytes(), b"new source contents")

    def test_publication_failure_keeps_source(self):
        source = self.source()
        queue = self.queue()
        with (
            patch.object(vt.subprocess, "run", side_effect=fake_ffmpeg),
            patch.object(vt, "probe", return_value=metadata("av1")),
            patch.object(vt, "publish", side_effect=OSError("disk full")),
        ):
            self.assertEqual(vt.run(queue, 28, False, delete_original=True), 1)
        self.assertTrue(source.exists())
        self.assertFalse((self.output / "nested").exists())

    def test_flush_failure_keeps_source_and_published_output(self):
        source = self.source()
        queue = self.queue()
        with (
            patch.object(vt.subprocess, "run", side_effect=fake_ffmpeg),
            patch.object(vt, "probe", return_value=metadata("av1")),
            patch.object(vt.os, "fsync", side_effect=OSError("flush failed")),
        ):
            self.assertEqual(vt.run(queue, 28, False, delete_original=True), 1)
        self.assertTrue(source.exists())
        self.assertEqual(len(list(self.output.rglob("*.mkv"))), 1)

    def test_unlink_failure_is_reported_and_output_kept(self):
        source = self.source()
        queue = self.queue()
        original_unlink = Path.unlink

        def unlink(path, *args, **kwargs):
            if path == source:
                raise PermissionError("cannot delete source")
            return original_unlink(path, *args, **kwargs)

        with (
            patch.object(vt.subprocess, "run", side_effect=fake_ffmpeg),
            patch.object(vt, "probe", return_value=metadata("av1")),
            patch.object(Path, "unlink", autospec=True, side_effect=unlink),
        ):
            self.assertEqual(vt.run(queue, 28, False, delete_original=True), 1)
        self.assertTrue(source.exists())
        self.assertEqual(len(list(self.output.rglob("*.mkv"))), 1)

    def test_cli_forwards_delete_flag(self):
        self.source()
        queue = self.queue()
        queue_file = Path(self.temp.name) / "queue.json"
        queue_file.write_text(json.dumps(queue), encoding="utf-8")
        with (
            patch.object(
                vt.sys,
                "argv",
                [
                    "video_transcode.py",
                    "run",
                    str(queue_file),
                    "--dry-run",
                    "--delete-original",
                    "--delete-nfo",
                ],
            ),
            patch.object(vt.shutil, "which", return_value="ffprobe"),
            patch.object(vt, "run", return_value=0) as run,
        ):
            self.assertEqual(vt.main(), 0)
        run.assert_called_once_with(
            queue,
            28,
            True,
            limit=None,
            delete_original=True,
            delete_nfo=True,
            queue_path=queue_file,
            max_runtime=None,
            stop_current=False,
        )

    def test_no_saving_persisted_before_next_file_and_skipped_on_reload(self):
        source = self.source("a.mp4")
        self.source("b.mp4")
        self.source("c.mp4")
        queue = self.queue()
        queue["files"][2].update(status="skip", reason="manual skip")
        queue_file = Path(self.temp.name) / "queue.json"
        queue_file.write_text(json.dumps(queue), encoding="utf-8")
        with patch.object(vt, "encode_one", side_effect=["no_size_saving", KeyboardInterrupt]):
            with self.assertRaises(KeyboardInterrupt):
                vt.run(queue, 28, False, queue_path=queue_file)
        saved = json.loads(queue_file.read_text(encoding="utf-8"))
        self.assertEqual(saved["files"][0]["status"], "skip")
        self.assertIn("No size saving", saved["files"][0]["reason"])
        self.assertEqual(saved["files"][1]["status"], "ready")
        self.assertEqual(saved["files"][2], queue["files"][2])
        self.assertTrue(source.exists())
        with patch.object(vt, "encode_one") as encode:
            self.assertEqual(vt.run(saved, 28, False, queue_path=queue_file), 0)
        self.assertEqual(encode.call_count, 1)
        self.assertEqual(encode.call_args.args[0].name, "b.mp4")

    def test_higher_quality_retries_saved_no_saving_and_records_success(self):
        source = self.source()
        queue = self.queue()
        queue_file = Path(self.temp.name) / "queue.json"
        with patch.object(vt, "encode_one", return_value="no_size_saving"):
            self.assertEqual(vt.run(queue, 28, False, queue_path=queue_file), 0)
        saved = json.loads(queue_file.read_text(encoding="utf-8"))
        self.assertEqual(saved["files"][0]["reason"], "No size saving at quality 28")

        with (
            patch.object(vt.subprocess, "run", side_effect=fake_ffmpeg) as ffmpeg,
            patch.object(vt, "probe", return_value=metadata("av1")),
        ):
            self.assertEqual(vt.run(saved, 32, False, queue_path=queue_file), 0)
        ffmpeg.assert_called_once()
        cmd = ffmpeg.call_args.args[0]
        self.assertEqual(cmd[cmd.index("-cq:v:0") + 1], "32")
        row = json.loads(queue_file.read_text(encoding="utf-8"))["files"][0]
        _, dest = vt.paths(saved, row)
        self.assertEqual(dest.read_bytes(), b"encoded")
        self.assertTrue(source.exists())
        self.assertEqual(row["status"], "ready")
        self.assertNotIn("reason", row)
        self.assertEqual(row["output_bytes"], 7)

    def test_dry_run_previews_only_eligible_retries_without_writing(self):
        reasons = {
            "auto.mp4": "No size saving at quality 0",
            "codec-skip.mp4": "already HEVC/AV1; savings from another lossy encode are uncertain",
            "equal.mp4": "No size saving at quality 32",
            "existing.mp4": "No size saving at quality 28",
            "higher.mp4": "No size saving at quality 36",
            "manual.mp4": None,
            "retry.mp4": "No size saving at quality 28",
        }
        for name in reasons:
            self.source(name)
        queue = self.queue()
        for row in queue["files"]:
            row["status"] = "skip"
            reason = reasons[row["source"]]
            if reason is not None:
                row["reason"] = reason
            if row["source"] == "existing.mp4":
                _, dest = vt.paths(queue, row)
                dest.parent.mkdir()
                dest.write_bytes(b"existing")
        queue_file = Path(self.temp.name) / "queue.json"
        original = json.dumps(queue)
        queue_file.write_text(original, encoding="utf-8")
        with (
            patch.object(vt, "command", wraps=vt.command) as command,
            patch.object(vt, "encode_one") as encode,
        ):
            self.assertEqual(vt.run(queue, 0, True, queue_path=queue_file), 0)
            command.assert_not_called()
            self.assertEqual(vt.run(queue, 32, True, limit=1, queue_path=queue_file), 0)
        command.assert_called_once()
        self.assertEqual(command.call_args.args[0].name, "retry.mp4")
        encode.assert_not_called()
        self.assertEqual(json.dumps(queue), original)
        self.assertEqual(queue_file.read_text(encoding="utf-8"), original)
        self.assertFalse((self.output / "_logs").exists())

    def test_unsuccessful_retry_saves_only_confirmed_no_saving_quality(self):
        self.source()
        queue = self.queue()
        row = queue["files"][0]
        row.update(status="skip", reason="No size saving at quality 28")
        queue_file = Path(self.temp.name) / "queue.json"
        original = json.dumps(queue)
        queue_file.write_text(original, encoding="utf-8")

        with patch.object(vt, "encode_one", side_effect=ValueError("encode failed")):
            self.assertEqual(vt.run(queue, 32, False, queue_path=queue_file), 1)
        self.assertEqual(json.dumps(queue), original)
        self.assertEqual(queue_file.read_text(encoding="utf-8"), original)

        with patch.object(vt, "encode_one", return_value="no_size_saving") as encode:
            self.assertEqual(vt.run(queue, 32, False, queue_path=queue_file), 0)
            saved = json.loads(queue_file.read_text(encoding="utf-8"))
            self.assertEqual(saved["files"][0]["reason"], "No size saving at quality 32")
            self.assertEqual(vt.run(saved, 32, False, queue_path=queue_file), 0)
        encode.assert_called_once()

    def test_dry_run_does_not_modify_queue_file(self):
        self.source()
        queue = self.queue()
        queue_file = Path(self.temp.name) / "queue.json"
        original = json.dumps(queue)
        queue_file.write_text(original, encoding="utf-8")
        with patch.object(vt, "save_queue") as save:
            self.assertEqual(vt.run(queue, 28, True, queue_path=queue_file), 0)
        save.assert_not_called()
        self.assertEqual(queue_file.read_text(encoding="utf-8"), original)
        self.assertEqual(queue["files"][0]["status"], "ready")

    def test_queue_save_failure_preserves_old_queue_and_stops_batch(self):
        self.source("a.mp4")
        self.source("b.mp4")
        queue = self.queue()
        queue_file = Path(self.temp.name) / "queue.json"
        original = json.dumps(queue)
        queue_file.write_text(original, encoding="utf-8")
        with (
            patch.object(vt, "encode_one", return_value="no_size_saving") as encode,
            patch.object(vt.os, "replace", side_effect=OSError("disk full")),
        ):
            self.assertEqual(vt.run(queue, 28, False, queue_path=queue_file), 1)
        self.assertEqual(encode.call_count, 1)
        self.assertEqual(queue_file.read_text(encoding="utf-8"), original)
        self.assertFalse(list(queue_file.parent.glob("*.tmp")))

    def test_success_savings_saved_to_queue(self):
        self.source()
        queue = self.queue()
        queue_file = Path(self.temp.name) / "q.json"
        queue_file.write_text(json.dumps(queue), encoding="utf-8")
        with (
            patch.object(vt.subprocess, "run", side_effect=fake_ffmpeg),
            patch.object(vt, "probe", return_value=metadata("av1")),
        ):
            self.assertEqual(vt.run(queue, 28, False, queue_path=queue_file), 0)
        row = json.loads(queue_file.read_text(encoding="utf-8"))["files"][0]
        self.assertEqual(row["bytes"], 600)
        self.assertEqual(row["output_bytes"], 7)
        self.assertEqual(row["reduction_gb"], 0.000000593)
        self.assertEqual(row["reduction_percent"], 98.83)

    def test_success_savings_persist_before_interruption(self):
        self.source("a.mp4")
        self.source("b.mp4")
        queue = self.queue()
        queue_file = Path(self.temp.name) / "q.json"
        queue_file.write_text(json.dumps(queue), encoding="utf-8")
        stats = {"output_bytes": 7, "reduction_gb": 0.000000593, "reduction_percent": 98.83}
        with patch.object(vt, "encode_one", side_effect=[stats, KeyboardInterrupt]):
            with self.assertRaises(KeyboardInterrupt):
                vt.run(queue, 28, False, queue_path=queue_file)
        saved = json.loads(queue_file.read_text(encoding="utf-8"))
        self.assertEqual(saved["files"][0]["reduction_percent"], 98.83)
        self.assertNotIn("reduction_percent", saved["files"][1])

    def test_logs_preserve_subfolders_for_duplicate_filenames(self):
        self.source("first/movie.mp4")
        self.source("second/movie.mp4")
        queue = self.queue()
        with (
            patch.object(vt.subprocess, "run", side_effect=fake_ffmpeg),
            patch.object(vt, "probe", return_value=metadata("av1")),
        ):
            self.assertEqual(vt.run(queue, 28, False), 0)
        self.assertEqual(
            sorted(p.relative_to(self.output).as_posix() for p in self.output.rglob("*.log")),
            ["_logs/first/movie.mp4.av1.log", "_logs/second/movie.mp4.av1.log"],
        )

    def test_success_keeps_ffmpeg_diagnostics_quiet(self):
        source = self.source()
        queue = self.queue()

        def encode(cmd, **kwargs):
            kwargs["stderr"].write(b"Recoverable diagnostic\n")
            fake_ffmpeg(cmd, **kwargs)

        with (
            patch.object(vt.subprocess, "run", side_effect=encode),
            patch.object(vt, "probe", return_value=metadata("av1")),
            self.assertLogs(vt.LOGGER, "INFO") as console,
        ):
            self.assertEqual(vt.run(queue, 28, False), 0)
        self.assertTrue(source.exists())
        log = next(self.output.rglob("*.log"))
        self.assertIn("Published output", log.read_text(encoding="utf-8"))
        self.assertNotIn("Recoverable diagnostic", log.read_text(encoding="utf-8"))
        self.assertNotIn("Recoverable diagnostic", "\n".join(console.output))

    def test_logs_append_existing_diagnostics_on_retry(self):
        self.source()
        queue = self.queue()
        log = self.output / "_logs/nested/movie name.mp4.av1.log"
        log.parent.mkdir(parents=True)
        log.write_text("previous attempt\n", encoding="utf-8")

        def fail_encode(cmd, **kwargs):
            kwargs["stderr"].write(b"old repeated detail\n" * 1000)
            kwargs["stderr"].write(b"FFmpeg diagnostic detail\nFinal diagnostic\n")
            raise subprocess.CalledProcessError(7, cmd)

        with (
            patch.object(vt.subprocess, "run", side_effect=fail_encode),
            self.assertLogs(vt.__name__, "ERROR") as console,
        ):
            self.assertEqual(vt.run(queue, 28, False), 1)
        lines = log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(lines[0], "previous attempt")
        self.assertRegex(lines[1], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ INFO\s+Transcoding ")
        self.assertIn("FFmpeg encode command: ffmpeg ", lines[2])
        self.assertIn("movie name.mp4", lines[2])
        self.assertRegex(lines[3], r"Z ERROR\s+FFmpeg encode: .*truncated")
        self.assertRegex(lines[-3], r"Z ERROR\s+FFmpeg encode: FFmpeg diagnostic detail$")
        self.assertRegex(lines[-2], r"Z ERROR\s+FFmpeg encode: Final diagnostic$")
        self.assertRegex(lines[-1], r" ERROR\s+FFmpeg encode failed \(exit code 7\)$")
        self.assertLessEqual(len(console.records), 22)
        self.assertIn(str(log), console.records[-1].getMessage())
        self.assertIn("FFmpeg diagnostic detail", console.records[-3].getMessage())
        self.assertIn("movie name.mp4", console.records[-3].getMessage())

    def test_overlapping_attempt_logs_only_receive_their_own_records(self):
        first = self.output / "_logs/first.log"
        second = self.output / "_logs/second.log"
        with vt.attempt_log(first) as first_log, vt.attempt_log(second) as second_log:
            first_log.info("first attempt")
            second_log.warning("second attempt")
        self.assertNotIn("second attempt", first.read_text(encoding="utf-8"))
        self.assertNotIn("first attempt", second.read_text(encoding="utf-8"))

    def test_existing_logs_moved_even_for_skipped_entries(self):
        self.source()
        queue = self.queue()
        queue["files"][0]["status"] = "skip"
        _, dest = vt.paths(queue, queue["files"][0])
        old = dest.with_suffix(".log")
        old.parent.mkdir(parents=True)
        old.write_bytes(b"previous diagnostics\n")
        with patch.object(vt, "encode_one") as encode:
            self.assertEqual(vt.run(queue, 28, False), 0)
        encode.assert_not_called()
        self.assertFalse(old.exists())
        self.assertEqual(
            (self.output / "_logs/nested/movie name.mp4.av1.log").read_bytes(),
            b"previous diagnostics\n",
        )

    def test_log_move_does_not_overwrite_existing_log(self):
        self.source()
        queue = self.queue()
        _, dest = vt.paths(queue, queue["files"][0])
        old = dest.with_suffix(".log")
        old.parent.mkdir(parents=True)
        old.write_bytes(b"old")
        new = self.output / "_logs/nested/movie name.mp4.av1.log"
        new.parent.mkdir(parents=True)
        new.write_bytes(b"new")
        with patch.object(vt, "encode_one") as encode:
            self.assertEqual(vt.run(queue, 28, False), 1)
        encode.assert_not_called()
        self.assertEqual(old.read_bytes(), b"old")
        self.assertEqual(new.read_bytes(), b"new")

    def test_dry_run_does_not_move_existing_logs(self):
        self.source()
        queue = self.queue()
        _, dest = vt.paths(queue, queue["files"][0])
        old = dest.with_suffix(".log")
        old.parent.mkdir(parents=True)
        old.write_bytes(b"previous diagnostics")
        self.assertEqual(vt.run(queue, 28, True), 0)
        self.assertTrue(old.is_file())
        self.assertFalse((self.output / "_logs").exists())

    def test_missing_sources_saved_and_do_not_count_toward_limit(self):
        missing = self.source("a.mp4")
        self.source("b.mp4")
        queue = self.queue()
        missing.unlink()
        queue_file = Path(self.temp.name) / "q.json"
        queue_file.write_text(json.dumps(queue), encoding="utf-8")
        with patch.object(vt, "encode_one") as encode:
            self.assertEqual(vt.run(queue, 28, False, limit=1, queue_path=queue_file), 0)
        encode.assert_called_once()
        self.assertEqual(encode.call_args.args[0].name, "b.mp4")
        saved = json.loads(queue_file.read_text(encoding="utf-8"))
        self.assertEqual(saved["files"][0]["status"], "missing")
        self.assertIn("Source file not found", saved["files"][0]["reason"])

    def test_missing_original_with_output_keeps_compression_statistics(self):
        source = self.source()
        queue = self.queue()
        row = queue["files"][0]
        row.update(output_bytes=300, reduction_gb=0.0000003, reduction_percent=50.0)
        _, dest = vt.paths(queue, row)
        dest.parent.mkdir(parents=True)
        dest.write_bytes(b"encoded")
        source.unlink()
        self.assertEqual(vt.run(queue, 28, False), 0)
        self.assertEqual(row["status"], "missing")
        self.assertEqual(row["output_bytes"], 300)

    def test_dry_run_missing_source_keeps_queue_unchanged(self):
        source = self.source()
        queue = self.queue()
        source.unlink()
        with patch.object(vt, "save_queue") as save:
            self.assertEqual(vt.run(queue, 28, True), 0)
        self.assertEqual(queue["files"][0]["status"], "ready")
        save.assert_not_called()

    def test_statistics_weight_totals_by_bytes_and_show_each_file(self):
        files = [
            {
                "source": "a.mp4",
                "status": "ready",
                "bytes": 1_000_000_000,
                "output_bytes": 500_000_000,
            },
            {
                "source": "b.mp4",
                "status": "missing",
                "bytes": 9_000_000_000,
                "output_bytes": 8_100_000_000,
            },
            {"source": "c.mp4", "status": "skip", "bytes": 200},
        ]
        output = io.StringIO()
        with redirect_stdout(output):
            vt.print_stats(files)
        report = output.getvalue()
        self.assertIn("a.mp4", report)
        self.assertIn("b.mp4", report)
        self.assertNotIn("c.mp4", report)
        self.assertIn("14.00%", report)
        self.assertIn("1.40 GB", report)
        self.assertIn("2 files", report)

    def test_empty_statistics_do_not_divide_by_zero(self):
        output = io.StringIO()
        with redirect_stdout(output):
            vt.print_stats([])
        self.assertIn("0 files", output.getvalue())
        self.assertIn("0.00%", output.getvalue())

    def test_stats_command_uses_only_json_without_tools_or_mutations(self):
        queue = {
            "version": 1,
            "files": [
                {
                    "source": "gone.mp4",
                    "status": "missing",
                    "bytes": 1_000_000_000,
                    "output_bytes": 500_000_000,
                }
            ],
        }
        queue_file = Path(self.temp.name) / "q.json"
        original = json.dumps(queue)
        queue_file.write_text(original, encoding="utf-8")
        output = io.StringIO()
        with (
            patch.object(vt.sys, "argv", ["video_transcode.py", "stats", str(queue_file)]),
            patch.object(vt.shutil, "which", side_effect=AssertionError("no external tools")),
            patch.object(vt.subprocess, "run", side_effect=AssertionError("no subprocesses")),
            patch.object(vt, "paths", side_effect=AssertionError("no media path inspection")),
            redirect_stdout(output),
        ):
            self.assertEqual(vt.main(), 0)
        self.assertIn("50.00%", output.getvalue())
        self.assertEqual(queue_file.read_text(encoding="utf-8"), original)

    def test_run_prints_summary_after_interruption(self):
        self.source()
        queue = self.queue()
        output = io.StringIO()
        with (
            patch.object(vt, "encode_one", side_effect=KeyboardInterrupt),
            redirect_stdout(output),
        ):
            with self.assertRaises(KeyboardInterrupt):
                vt.run(queue, 28, False)
        self.assertIn("This run", output.getvalue())
        self.assertIn("Overall queue", output.getvalue())

    def test_run_summary_separates_new_and_previous_compression(self):
        self.source("a.mp4")
        self.source("b.mp4")
        queue = self.queue()
        queue["files"][0].update(output_bytes=300, reduction_percent=50.0)
        _, dest = vt.paths(queue, queue["files"][0])
        dest.parent.mkdir(parents=True)
        dest.write_bytes(b"previous output")
        output = io.StringIO()
        with (
            patch.object(vt.subprocess, "run", side_effect=fake_ffmpeg),
            patch.object(vt, "probe", return_value=metadata("av1")),
            redirect_stdout(output),
        ):
            self.assertEqual(vt.run(queue, 28, False), 0)
        current, overall = output.getvalue().split("This run:")[1].split("Overall queue:")
        self.assertIn("Total: 1 file", current)
        self.assertIn("98.83%", current)
        self.assertIn("Total: 2 files", overall)
        self.assertIn("74.42%", overall)

    def test_missing_status_save_failure_stops_without_damaging_queue(self):
        source = self.source()
        queue = self.queue()
        source.unlink()
        queue_file = Path(self.temp.name) / "q.json"
        original = json.dumps(queue)
        queue_file.write_text(original, encoding="utf-8")
        with (
            patch.object(vt.os, "replace", side_effect=OSError("disk full")),
            patch.object(vt, "encode_one") as encode,
        ):
            self.assertEqual(vt.run(queue, 28, False, queue_path=queue_file), 1)
        encode.assert_not_called()
        self.assertEqual(queue_file.read_text(encoding="utf-8"), original)

    def test_invalid_saved_statistics_are_rejected(self):
        for size in (0, -1, "100"):
            with self.subTest(size=size), self.assertRaises(ValueError):
                vt.print_stats(
                    [{"source": "bad.mp4", "status": "ready", "bytes": size, "output_bytes": 7}]
                )

    def test_runtime_duration_parser(self):
        for value, expected in (
            ("8h", 28800),
            ("35m", 2100),
            ("90s", 90),
            ("1.5h", 5400),
            ("0.5M", 30),
        ):
            self.assertEqual(vt.runtime_seconds(value), expected)
        for value in ("", "0h", "-1m", "8", "nan", "infh", "1h30m", "1d"):
            with self.subTest(value=value), self.assertRaises(argparse.ArgumentTypeError):
                vt.runtime_seconds(value)

    def test_default_runtime_finishes_file_and_saves_before_stopping(self):
        self.source("a.mp4")
        self.source("b.mp4")
        queue = self.queue()
        queue_file = Path(self.temp.name) / "q.json"
        queue_file.write_text(json.dumps(queue), encoding="utf-8")
        clock = [0.0]

        def finish_current(*args, **kwargs):
            self.assertIsNone(kwargs["deadline"])
            clock[0] = 11.0
            return {"output_bytes": 7, "reduction_gb": 0.000000593, "reduction_percent": 98.83}

        with (
            patch.object(vt.time, "monotonic", side_effect=lambda: clock[0]),
            patch.object(vt, "encode_one", side_effect=finish_current) as encode,
        ):
            self.assertEqual(vt.run(queue, 28, False, max_runtime=10, queue_path=queue_file), 0)
        encode.assert_called_once()
        self.assertIn("output_bytes", json.loads(queue_file.read_text())["files"][0])
        self.assertNotIn("output_bytes", queue["files"][1])

    def test_runtime_exhausted_before_file_does_not_encode(self):
        self.source()
        queue = self.queue()
        with (
            patch.object(vt.time, "monotonic", side_effect=[0, 2]),
            patch.object(vt, "encode_one") as encode,
        ):
            self.assertEqual(vt.run(queue, 28, False, max_runtime=1), 0)
        encode.assert_not_called()

    def test_runtime_exhausted_during_path_check_does_not_start_file(self):
        self.source()
        queue = self.queue()
        clock = [0.0]
        original_paths = vt.paths

        def slow_paths(queue, row, check_source=True):
            result = original_paths(queue, row, check_source=check_source)
            if check_source:
                clock[0] = 11.0
            return result

        with (
            patch.object(vt.time, "monotonic", side_effect=lambda: clock[0]),
            patch.object(vt, "paths", side_effect=slow_paths),
            patch.object(vt, "encode_one") as encode,
        ):
            self.assertEqual(vt.run(queue, 28, False, max_runtime=10), 0)
        encode.assert_not_called()

    def test_stop_current_timeout_preserves_source_and_ready_status(self):
        source = self.source()
        queue = self.queue()
        with (
            patch.object(vt.time, "monotonic", return_value=0),
            patch.object(
                vt.subprocess, "run", side_effect=subprocess.TimeoutExpired("ffmpeg", 10)
            ) as cmd,
        ):
            self.assertEqual(vt.run(queue, 28, False, max_runtime=10, stop_current=True), 124)
        self.assertEqual(cmd.call_args.kwargs["timeout"], 10)
        self.assertTrue(source.exists())
        self.assertEqual(queue["files"][0]["status"], "ready")
        self.assertFalse(list(self.output.rglob("*.mkv")))
        self.assertFalse(list(self.output.rglob(".transcode-*")))
        self.assertFalse((self.output / "nested").exists())
        log = next(self.output.rglob("*.log"))
        self.assertIn("WARNING Maximum runtime reached", log.read_text(encoding="utf-8"))

    def test_stop_current_during_full_decode_keeps_original(self):
        source = self.source()
        queue = self.queue()

        def timeout_decode(cmd, **kwargs):
            if cmd[-1] == "-":
                raise subprocess.TimeoutExpired(cmd, 10)
            fake_ffmpeg(cmd, **kwargs)

        with (
            patch.object(vt.time, "monotonic", return_value=0),
            patch.object(vt.subprocess, "run", side_effect=timeout_decode),
            patch.object(vt, "probe", return_value=metadata("av1")),
        ):
            self.assertEqual(
                vt.run(queue, 28, False, delete_original=True, max_runtime=10, stop_current=True),
                124,
            )
        self.assertTrue(source.exists())
        self.assertFalse(list(self.output.rglob("*.mkv")))

    def test_probe_timeout_respects_remaining_runtime(self):
        result = subprocess.CompletedProcess("ffprobe", 0, json.dumps(metadata()), "")
        with (
            patch.object(vt.time, "monotonic", return_value=5),
            patch.object(vt.subprocess, "run", return_value=result) as cmd,
        ):
            vt.probe(Path("source.mp4"), deadline=10)
        self.assertEqual(cmd.call_args.kwargs["timeout"], 5)

    def test_cli_forwards_runtime_and_stop_current(self):
        self.source()
        queue_file = Path(self.temp.name) / "q.json"
        queue_file.write_text(json.dumps(self.queue()), encoding="utf-8")
        with (
            patch.object(
                vt.sys,
                "argv",
                [
                    "video_transcode.py",
                    "run",
                    str(queue_file),
                    "--dry-run",
                    "--max-runtime",
                    "35m",
                    "--stop-current",
                ],
            ),
            patch.object(vt.shutil, "which", return_value="ffprobe"),
            patch.object(vt, "run", return_value=0) as run,
        ):
            self.assertEqual(vt.main(), 0)
        self.assertEqual(run.call_args.kwargs["max_runtime"], 2100)
        self.assertTrue(run.call_args.kwargs["stop_current"])

    def test_stop_current_requires_max_runtime(self):
        with patch.object(
            vt.sys, "argv", ["video_transcode.py", "run", "q.json", "--stop-current"]
        ):
            with self.assertRaises(SystemExit) as error:
                vt.main()
        self.assertEqual(error.exception.code, 2)

    def test_statistics_hide_skips_and_unprocessed_but_count_them(self):
        files = [
            {
                "source": "shown.mp4",
                "status": "missing",
                "bytes": 1_000_000_000,
                "output_bytes": 500_000_000,
            },
            {
                "source": "hidden-skip.mp4",
                "status": "skip",
                "bytes": 1_000_000_000,
                "output_bytes": 500_000_000,
            },
            {"source": "hidden-ready.mp4", "status": "ready", "bytes": 600},
            {"source": "hidden-no-saving.mp4", "status": "skip", "bytes": 600},
        ]
        output = io.StringIO()
        with redirect_stdout(output):
            vt.print_stats(files)
        report = output.getvalue()
        self.assertIn("shown.mp4", report)
        self.assertNotIn("hidden-", report)
        self.assertIn("Total: 2 files", report)
        self.assertIn("Skipped: 2", report)
        self.assertIn("Without stats: 2", report)
        self.assertIn("\n\nTotal:", report)
        self.assertNotIn("Statuses:", report)

    def test_statistics_shorten_basename_and_preserve_extension(self):
        name = "a" * 70 + "-ending.mp4"
        files = [
            {
                "source": "deep\\folder\\" + name,
                "status": "ready",
                "bytes": 1_000_000_000,
                "output_bytes": 500_000_000,
            }
        ]
        output = io.StringIO()
        with redirect_stdout(output):
            vt.print_stats(files)
        report = output.getvalue()
        self.assertNotIn("deep", report)
        self.assertNotIn(name, report)
        self.assertIn("...", report)
        self.assertIn("ending.mp4", report)
        self.assertTrue(all(len(line) <= 80 for line in report.splitlines()))

    def test_statistics_small_sizes_use_readable_units(self):
        files = [
            {"source": "small.mp4", "status": "ready", "bytes": 1_000_000, "output_bytes": 500_000}
        ]
        output = io.StringIO()
        with redirect_stdout(output):
            vt.print_stats(files)
        self.assertIn("1.00 MB", output.getvalue())
        self.assertIn("500.00 KB", output.getvalue())


if __name__ == "__main__":
    unittest.main()
