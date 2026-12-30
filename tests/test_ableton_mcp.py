"""Exercise the real transport and executable against an in-process fake Live LOM."""

import ast
import json
import math
import os
import py_compile
import random
import select
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
import wave
import zlib
from array import array
from contextlib import closing, nullcontext
from copy import deepcopy
from pathlib import Path
from types import ModuleType, SimpleNamespace as NS
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
REMOTE_SCRIPT = ROOT / "remote_script"
MCP = ROOT / "bin/ableton-mcp"
sys.path[:0] = [str(REMOTE_SCRIPT), str(ROOT)]

from Ableton_MCP import create_instance  # noqa: E402
from Ableton_MCP.operations import NOTE_FIELDS, Operations  # noqa: E402
from Ableton_MCP.transport import Bridge  # noqa: E402
from Ableton_MCP.wire import MAX_FRAME, read_frame, write_frame  # noqa: E402
from lib import audio, setup  # noqa: E402


PREFS_HEADER = b"\x00\x01synthetic-schema\x00MidiRemoteScriptPreferences\x88\x00\xfe"
PREFS_TRAILER = b"\x02\x00\x00\x00"
EMPTY_SLOT = ("None", "None", "None")


def synthetic_preferences(slots):
    return PREFS_HEADER + b"".join(
        struct.pack("<I", len(name)) + name.encode("utf-16le") for row in slots for name in row
    ) + PREFS_TRAILER


class SetupTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cfg = self.root / "Preferences.cfg"
        self.slots = [("Existing_Surface", "Clavier MIDI é", "MIDI Out")] + [EMPTY_SLOT] * 6
        self.original = synthetic_preferences(self.slots)
        self.cfg.write_bytes(self.original)

    def backups(self):
        return list(self.root.glob("Preferences.cfg.*.bak"))

    def test_patch_first_free_slot_and_preserve_bytes(self):
        self.assertEqual(setup.parse_control_surface_slots(self.original), self.slots)
        self.cfg.chmod(0o600)
        report = setup.enable_control_surface(self.cfg)
        self.assertEqual((report["status"], report["slot"]), ("enabled", 1))
        backup = Path(report["backup"])
        self.assertRegex(backup.name, r"^Preferences\.cfg\.\d{8}T\d{6}\.\d{6}Z\.bak$")
        self.assertEqual(backup.read_bytes(), self.original)
        self.assertEqual(self.backups(), [backup])
        expected = self.slots.copy()
        expected[1] = ("Ableton_MCP", "None", "None")
        patched = self.cfg.read_bytes()
        self.assertEqual(patched, synthetic_preferences(expected))
        self.assertEqual(setup.parse_control_surface_slots(patched), expected)
        self.assertEqual(self.cfg.stat().st_mode & 0o777, 0o600)
        stable_file = self.cfg.stat()
        self.assertEqual(setup.enable_control_surface(self.cfg, slot=5),
                         {"status": "already_enabled", "slot": 1, "backup": None})
        self.assertEqual(self.backups(), [backup])
        self.assertEqual(self.cfg.read_bytes(), patched)
        self.assertEqual(self.cfg.stat().st_mtime_ns, stable_file.st_mtime_ns)

    def test_explicit_slot_dry_run_and_full_configuration(self):
        full = [(f"Script_{i}", "Input", "Output") for i in range(7)]
        original = synthetic_preferences(full)
        self.cfg.write_bytes(original)
        with self.assertRaisesRegex(ValueError, "No free"):
            setup.enable_control_surface(self.cfg)
        for invalid in (-1, 7, True):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "slot must be"):
                setup.enable_control_surface(self.cfg, slot=invalid)
        self.assertEqual(setup.enable_control_surface(self.cfg, slot=6, dry_run=True),
                         {"status": "would_enable", "slot": 6, "backup": None})
        self.assertEqual(self.cfg.read_bytes(), original)
        self.assertEqual(self.backups(), [])
        setup.enable_control_surface(self.cfg, slot=6)
        full[6] = ("Ableton_MCP", "None", "None")
        self.assertEqual(self.cfg.read_bytes(), synthetic_preferences(full))

    def test_refuses_malformed_preferences_without_writes(self):
        malformed = {
            "schema missing": self.original.replace(setup.MARKER, b"Unknown"),
            "truncated": self.original[:-1],
            "extra data": self.original + b"XX",
            "only six slots": synthetic_preferences(self.slots[:-1]),
            "non-printable": synthetic_preferences(self.slots[:-1] + [("None", "None", "Bad\x00")]),
            "unpaired surrogate": self.original[:-6] + b"\x00\xd8" + PREFS_TRAILER,
            "overrun": self.original[:-16] + b"\xff" * 4 + self.original[-12:],
        }
        for name, content in malformed.items():
            with self.subTest(case=name):
                self.cfg.write_bytes(content)
                with self.assertRaises(ValueError):
                    setup.parse_control_surface_slots(content)
                with self.assertRaises(ValueError):
                    setup.enable_control_surface(self.cfg)
                self.assertEqual(self.cfg.read_bytes(), content)
                self.assertEqual(self.backups(), [])

    def test_replace_failure_keeps_original_and_backup(self):
        with patch.object(setup.os, "replace", side_effect=PermissionError("file in use")):
            with self.assertRaisesRegex(OSError, "backup is at.*file in use"):
                setup.enable_control_surface(self.cfg)
        self.assertEqual(self.cfg.read_bytes(), self.original)
        backup, = self.backups()
        self.assertEqual(backup.read_bytes(), self.original)
        self.assertEqual(set(self.root.iterdir()), {self.cfg, backup})

    def test_run_setup_skips_running_unless_overridden(self):
        directory = self.root / "Custom Remote Scripts"
        args = {"cfg_path": self.cfg, "remote_scripts_dirs": [directory], "slot": 4}
        result = setup.run_setup(live_running=True, **args)
        surface = result["control_surface"]
        self.assertEqual(surface["status"], "skipped")
        self.assertIn("overwrites Preferences.cfg on exit", surface["message"])
        self.assertIn("Quit Live completely, then run `ableton-mcp setup --slot 4", surface["next_step"])
        self.assertIn(str(directory), surface["next_step"])
        self.assertEqual(self.cfg.read_bytes(), self.original)
        self.assertEqual(self.backups(), [])
        link = directory / "Ableton_MCP"
        self.assertTrue(link.is_symlink())
        self.assertEqual(link.resolve(), setup.SCRIPT_PATH)
        result = setup.run_setup(live_running=True, apply_running=True, **args)
        self.assertEqual((result["control_surface"]["status"], result["control_surface"]["slot"]), ("enabled", 4))
        self.assertEqual(setup.run_setup(live_running=True, **args)["control_surface"]["status"], "already_enabled")

    def test_dry_run_stale_link_recovery_and_conflict(self):
        missing, stale, blocked = [self.root / name for name in ("missing", "stale", "blocked")]
        stale.mkdir()
        stale_link = stale / "Ableton_MCP"
        stale_link.symlink_to(self.root / "removed-checkout", target_is_directory=True)
        blocked_dir = blocked / "Ableton_MCP"
        blocked_dir.mkdir(parents=True)
        local_script = blocked_dir / "__init__.py"
        local_script.write_text("# user's copy\n")
        args = {"cfg_path": self.cfg, "remote_scripts_dirs": [missing, stale, blocked], "live_running": False}
        result = setup.run_setup(dry_run=True, **args)
        self.assertEqual(result["control_surface"]["status"], "would_enable")
        self.assertEqual([link["status"] for link in result["symlinks"]], ["would_link", "would_link", "conflict"])
        self.assertFalse(missing.exists())
        self.assertEqual(stale_link.readlink(), self.root / "removed-checkout")
        self.assertEqual(self.cfg.read_bytes(), self.original)
        self.assertEqual(self.backups(), [])
        result = setup.run_setup(**args)
        self.assertEqual([link["status"] for link in result["symlinks"]], ["linked", "linked", "conflict"])
        self.assertEqual(stale_link.resolve(), setup.SCRIPT_PATH)
        self.assertEqual((missing / "Ableton_MCP").resolve(), setup.SCRIPT_PATH)
        self.assertEqual(local_script.read_text(), "# user's copy\n")

    def test_wine_discovery_and_override_precedence(self):
        prefix = self.root / ".wine-ableton"
        roaming = prefix / "drive_c/users/alice/AppData/Roaming/Ableton"
        older, newer = [roaming / f"Live {version}/Preferences" for version in ("12.4.16", "12.4.17")]
        install = prefix / "drive_c/ProgramData/Ableton/Live 12 Suite/Resources/MIDI Remote Scripts"
        user_lib = prefix / "drive_c/users/alice/Documents/Ableton/User Library/Remote Scripts"
        custom_lib = self.root / "custom-user-library"
        custom_scripts = custom_lib / "Remote Scripts"
        for directory in (older, newer, install, user_lib, custom_scripts):
            directory.mkdir(parents=True)
        for i, directory in enumerate((older, newer)):
            (directory / "Preferences.cfg").write_bytes(self.original)
            os.utime(directory / "Preferences.cfg", (i, i))
            (directory / "Log.txt").touch()
        with patch.object(Path, "home", return_value=self.root), patch.dict(os.environ, {}, clear=True):
            paths = setup.discover_paths()
            self.assertEqual(paths["preferences_cfg"], newer / "Preferences.cfg")
            self.assertEqual(paths["log_txt"], newer / "Log.txt")
            self.assertEqual(paths["remote_scripts_dirs"], [install, user_lib])
            with patch.dict(os.environ, {"ABLETON_USER_LIBRARY": str(custom_lib)}):
                self.assertEqual(setup.discover_paths()["remote_scripts_dirs"], [install, user_lib, custom_scripts])
            with patch.dict(os.environ, {"ABLETON_MCP_PREFERENCES": str(self.cfg),
                                         "ABLETON_MCP_LOG": str(older / "Log.txt"),
                                         "ABLETON_MCP_REMOTE_SCRIPTS": str(install)}):
                paths = setup.discover_paths(cfg_path=older / "Preferences.cfg", remote_scripts_dirs=[user_lib])
                self.assertEqual(paths["preferences_cfg"], older / "Preferences.cfg")
                self.assertEqual(paths["log_txt"], older / "Log.txt")
                self.assertEqual(paths["remote_scripts_dirs"], [user_lib])
                paths = setup.discover_paths()
                self.assertEqual(paths["preferences_cfg"], self.cfg)
                self.assertEqual(paths["remote_scripts_dirs"], [install])

    def test_proc_detection_ignores_ableton_in_arguments(self):
        proc = self.root / "123"
        proc.mkdir()
        (proc / "comm").write_text("MainThread\n")
        with patch("lib.setup.Path", return_value=self.root), patch.object(sys, "platform", "linux"):
            (proc / "cmdline").write_bytes(b"msedgewebview2.exe\0--webview-exe-name=Ableton Live 12 Suite.exe\0")
            self.assertIs(setup.is_live_running(), False)
            (proc / "cmdline").write_bytes(rb"C:\ProgramData\Ableton\Live 12 Suite\Program\Ableton Live 12 Suite.exe" + b"\0")
            self.assertIs(setup.is_live_running(), True)

    def test_native_discovery_fallback_and_process_detection(self):
        fixtures = [
            ("darwin", "Library/Preferences/Ableton/Live 12.4.17", "Music",
             "/Applications/Ableton Live 12 Suite.app/Contents/MacOS/Live\n", {}),
            ("win32", "AppData/Roaming/Ableton/Live 12.4.17/Preferences", "Documents",
             '"Ableton Live 12 Suite.exe","123","Console","1","42 K"\n',
             {"APPDATA": str(self.root / "AppData/Roaming"), "PROGRAMDATA": str(self.root / "ProgramData")}),
        ]
        for platform, prefs, library, list_output, env in fixtures:
            with self.subTest(platform=platform), patch.object(Path, "home", return_value=self.root), \
                    patch.object(sys, "platform", platform), patch.dict(os.environ, env, clear=True):
                cfg = self.root / prefs / "Preferences.cfg"
                cfg.parent.mkdir(parents=True)
                cfg.write_bytes(self.original)
                scripts = self.root / library / "Ableton/User Library/Remote Scripts"
                scripts.parent.mkdir(parents=True)
                paths = setup.discover_paths()
                self.assertEqual(paths["preferences_cfg"], cfg)
                self.assertIn(scripts, paths["remote_scripts_dirs"])
                with patch.object(setup.subprocess, "check_output", return_value=list_output):
                    self.assertIs(setup.is_live_running(), True)
                with patch.object(setup.subprocess, "check_output", side_effect=OSError):
                    self.assertIsNone(setup.is_live_running())
                    result = setup.run_setup(cfg_path=cfg, remote_scripts_dirs=[scripts])
                self.assertEqual(result["control_surface"]["status"], "skipped")
                self.assertEqual(cfg.read_bytes(), self.original)

    def test_cli_dry_run_then_doctor_on_fixture(self):
        log = self.root / "Log.txt"
        log.write_text("unrelated\n" + "".join(f"Ableton_MCP line {i}\n" for i in range(8)))
        directory = self.root / "fixture" / "Remote Scripts"
        flags = ["--json", "--preferences", str(self.cfg), "--log", str(log), "--remote-scripts", str(directory)]
        result = subprocess.run([MCP, "setup", "--slot", "5", "--apply-running", "--dry-run", *flags],
                                text=True, capture_output=True, check=True, timeout=5)
        self.assertEqual(json.loads(result.stdout)["control_surface"]["slot"], 5)
        self.assertEqual(self.cfg.read_bytes(), self.original)
        self.assertFalse(directory.exists())
        with socket.socket() as offline:
            offline.bind(("127.0.0.1", 0))  # Reserved, deliberately not listening.
            result = subprocess.run([MCP, "doctor", "--port", str(offline.getsockname()[1]), *flags],
                                    text=True, capture_output=True, check=True, timeout=5)
        report = json.loads(result.stdout)
        self.assertFalse(report["bridge"]["ok"])
        self.assertEqual(report["log"]["lines"], [f"Ableton_MCP line {i}" for i in range(3, 8)])
        self.assertEqual(report["control_surface"]["slots"][0]["script_name"], "Existing_Surface")
        self.assertEqual(report["symlinks"][0]["status"], "missing")
        result = subprocess.run([MCP, "setup", "--slot", "5", "--apply-running", *flags],
                                text=True, capture_output=True, check=True, timeout=5)
        report = json.loads(result.stdout)
        self.assertEqual(report["control_surface"]["status"], "enabled")
        self.assertEqual(Path(report["control_surface"]["backup"]).read_bytes(), self.original)
        self.assertEqual(setup.parse_control_surface_slots(self.cfg.read_bytes())[5], ("Ableton_MCP", "None", "None"))
        self.assertTrue((directory / "Ableton_MCP").is_symlink())


class OpenSetTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / "A Demo.ALS"
        self.path.touch()
        self.runner = Mock()
        self.detached = dict(start_new_session=True, stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def test_linux_detaches_resolved_set_and_supports_launcher_override(self):
        alias = self.root / "link.als"
        alias.symlink_to(self.path)
        with patch.object(sys, "platform", "linux"), patch.object(setup.shutil, "which", return_value="/bin/ableton-live") as which:
            result = setup.open_set(alias, runner=self.runner)
            self.assertEqual(result, {"launched": True, "path": str(self.path.resolve()), "launcher": "/bin/ableton-live"})
            which.assert_called_once_with("ableton-live")
            self.runner.assert_called_once_with(["/bin/ableton-live", str(self.path.resolve())], **self.detached)
            self.runner.reset_mock()
            setup.open_set(self.path, launcher="/test/live", runner=self.runner)
            self.runner.assert_called_once_with(["/test/live", str(self.path.resolve())], **self.detached)

    def test_native_apple_and_windows_launchers(self):
        with patch.object(sys, "platform", "darwin"), patch.object(setup.subprocess, "Popen", self.runner):
            self.assertEqual(setup.open_set(self.path)["launcher"], "open")
            self.runner.assert_called_once_with(["open", "-a", "Ableton Live 12 Suite", str(self.path.resolve())],
                                                **self.detached)
        startfile = Mock()
        with patch.object(setup, "os", NS(name="nt", startfile=startfile)):
            self.assertEqual(setup.open_set(self.path)["launcher"], "os.startfile")
            startfile.assert_called_once_with(str(self.path.resolve()))

    def test_rejects_other_files_missing_files_and_directories_before_launch(self):
        text_file = self.root / "notes.txt"
        text_file.touch()
        directory = self.root / "folder.als"
        directory.mkdir()
        alias = self.root / "wrong-target.als"
        alias.symlink_to(text_file)
        for path in (text_file, self.root / "missing.als", directory, alias):
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, r".als"):
                setup.open_set(path, runner=self.runner)
        self.runner.assert_not_called()
        with patch.object(sys, "platform", "linux"), patch.object(setup.shutil, "which", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "Cannot find ableton-live"):
                setup.open_set(self.path, runner=self.runner)
        self.runner.assert_not_called()


class AudioTests(unittest.TestCase):
    @staticmethod
    def obj(kind, index, **props):
        return {"type": f"PipeWire:Interface:{kind}", "id": index, "info": {"props": props}}

    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.live = [self.obj("Node", 127, **{"node.name": "Ableton Live 12 Suite", "object.serial": 2492}),
                     self.obj("Port", 123, **{"node.id": 127, "port.id": 0, "port.direction": "out"}),
                     self.obj("Port", 128, **{"node.id": 127, "port.id": 1, "port.direction": "out"})]
        self.sink = [self.obj("Node", 54, **{"node.name": "Desktop", "media.class": "Audio/Sink"}),
                     self.obj("Port", 68, **{"node.id": 54, "audio.channel": "FL", "port.direction": "out", "port.monitor": True}),
                     self.obj("Port", 69, **{"node.id": 54, "audio.channel": "FR", "port.direction": "out", "port.monitor": True}),
                     {"props": {"metadata.name": "default"}, "metadata": [
                         {"subject": 0, "key": "default.audio.sink", "value": {"name": "Desktop"}},
                     ]}]

    def test_discovery_requires_live_unless_system_mix_is_explicit(self):
        def only_sink(command, **options):
            self.assertEqual(command, ["pw-dump"])
            return NS(stdout=json.dumps(self.sink).encode())

        popen = Mock()
        with self.assertRaisesRegex(RuntimeError, "system mix was not captured"):
            audio.capture_audio(run=only_sink, popen=popen)
        with self.assertRaisesRegex(ValueError, "requires allow_system_mix"):
            audio.capture_audio(target="Desktop", run=only_sink, popen=popen)
        popen.assert_not_called()
        self.assertEqual(audio.resolve_target(self.live + self.sink, None, True)[0], 127)
        self.assertEqual(audio.resolve_target(self.sink, None, True)[2], (68, 69))
        self.assertEqual(audio.resolve_target(self.live, 127, False)[2], (123, 128))
        self.live[0]["info"]["props"].update({"node.name": "Output", "application.name": "PipeASIO"})
        self.assertEqual(audio.resolve_target(self.live, None, False)[0], 127)
        with self.assertRaisesRegex(RuntimeError, "No unique"):
            audio.resolve_target(self.sink, "missing", True)

    def test_duration_uses_tempo_only_for_bars_and_is_capped(self):
        tempo = Mock(return_value=160)
        self.assertEqual(audio.duration(None, None, None, tempo), 4)
        self.assertEqual(audio.duration(None, 1, 60, tempo), 4)
        tempo.assert_not_called()
        self.assertEqual(audio.duration(None, 2, None, tempo), 3)
        self.assertEqual(audio.duration(1, None, 120, tempo), 1)
        self.assertEqual(audio.duration(None, 16, 40, tempo), 30)
        self.assertEqual(audio.duration(None, 1, None, Mock(side_effect=RuntimeError)), 2)
        for seconds, bars, bpm in ((1, 1, None), (0, None, None), (31, None, None), (None, True, None),
                                   (None, 17, None), (None, 1, -1), (1, None, float("nan"))):
            with self.subTest(seconds=seconds, bars=bars, bpm=bpm), self.assertRaises(ValueError):
                audio.duration(seconds, bars, bpm, tempo)

    def fake_recording(self, pcm, failure=None):
        graph = self.live + self.sink
        commands = []
        process = Mock(returncode=None)
        process.poll.side_effect = lambda: process.returncode

        def communicate(timeout=None):
            if timeout is not None and failure is not None:
                raise failure
            process.returncode = 1
            return None, b""

        process.communicate.side_effect = communicate

        def popen(command, **options):
            self.assertEqual(command[:3], ["pw-record", "--target", "0"])
            name = command[4].split('"')[1]
            warmup = round(audio.RATE * audio.LINK_WARMUP)
            self.assertEqual(int(command[-2]), len(pcm) // 2 + warmup)
            raw = array("h", [32767]) * (2 * warmup) + pcm
            if sys.byteorder != "little":
                raw.byteswap()
            with wave.open(command[-1], "wb") as stream:
                stream.setparams((2, 2, audio.RATE, 0, "NONE", "not compressed"))
                stream.writeframes(raw.tobytes())
            graph.extend([self.obj("Node", 142, **{"node.name": name}),
                          self.obj("Port", 144, **{"node.id": 142, "audio.channel": "FL", "port.direction": "in"}),
                          self.obj("Port", 141, **{"node.id": 142, "audio.channel": "FR", "port.direction": "in"})])
            return process

        def run(command, **options):
            if command[0] == "pw-dump":
                return NS(stdout=json.dumps(graph).encode())
            if command[0] == "pw-link":
                commands.append(command)
                output, input_port = map(int, command[-2:])
                graph.append(self.obj("Link", len(graph) + 500, **{"link.output.node": 127, "link.output.port": output,
                                                                   "link.input.port": input_port}))
                return NS(stdout=b"")
            return subprocess.run(command, **options)

        return run, popen, commands, process

    def test_record_timeout_kills_and_reaps_the_recorder(self):
        run, popen, links, process = self.fake_recording(array("h", [0, 0]) * audio.RATE,
                                                       subprocess.TimeoutExpired("pw-record", 1))
        with self.assertRaisesRegex(RuntimeError, "pw-record timed out"):
            audio.capture_audio(seconds=1, run=run, popen=popen, cache_dir=self.directory)
        self.assertEqual(len(links), 2)
        process.kill.assert_called_once_with()
        process.communicate.assert_called_with()
        self.assertEqual(list(self.directory.iterdir()), [])

    @unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg is required for audio measurements")
    def test_generated_audio_measures_loudness_stereo_and_spectrum(self):
        tones = [(45, .16, -1), (90, .08, -1), (200, .04, 1), (1000, .32, 1), (3500, .02, 1), (10000, .01, 1)]
        noise = random.Random(3)
        pcm = array("h")
        for i in range(audio.RATE * 4):
            left = right = 0.0
            for hz, amplitude, phase in tones:
                tone = amplitude * math.sin(math.tau * hz * i / audio.RATE)
                left += tone
                right += phase * tone
            pcm.extend(round((x + noise.uniform(-.001, .001)) * 32768) for x in (left, right))
        run, popen, links, _ = self.fake_recording(pcm)
        result = audio.capture_audio(artifacts=["wav", "spectrogram", "phrase_map"], run=run, popen=popen,
                                     cache_dir=self.directory)
        self.assertEqual(links, [["pw-link", "-w", "123", "144"], ["pw-link", "-w", "128", "141"]])
        self.assertEqual((result["target"], result["sample_rate"], result["duration_seconds"]),
                         ("Ableton Live 12 Suite", 48000, 4.0))
        metrics = result["metrics"]
        rms = 10 * math.log10(sum(a * a / 2 for _, a, _ in tones))
        peak = 20 * math.log10(max(map(abs, pcm)) / 32768)
        self.assertAlmostEqual(metrics["sample_peak_dbfs"], peak, places=4)
        self.assertAlmostEqual(metrics["rms_dbfs"], rms, delta=.02)
        self.assertAlmostEqual(metrics["crest_factor_db"], peak - rms, delta=.02)
        self.assertAlmostEqual(metrics["true_peak_dbtp"], peak, delta=.5)
        self.assertAlmostEqual(metrics["lufs_integrated"], -10, delta=1.5)
        self.assertAlmostEqual(metrics["lufs_short_term_max"], metrics["lufs_integrated"], delta=.2)
        stereo = sum(a * a * sign for _, a, sign in tones) / sum(a * a for _, a, _ in tones)
        self.assertAlmostEqual(metrics["stereo_correlation"], stereo, delta=.01)
        self.assertLess(metrics["sub_stereo_correlation"], -.99)
        self.assertEqual(list(metrics["bands_dbfs"]), [f"{a}-{b}" for a, b in audio.BANDS])
        for band, (_, amplitude, _) in zip(metrics["bands_dbfs"], tones):
            self.assertAlmostEqual(metrics["bands_dbfs"][band], 20 * math.log10(amplitude / math.sqrt(2)), delta=.8)
        wav, png = map(Path, (result["artifacts"]["wav"], result["artifacts"]["spectrogram"]))
        self.assertEqual(wav.stem, png.stem)
        with wave.open(str(wav), "rb") as artifact:
            self.assertEqual(artifact.getnframes(), audio.RATE * 4)
        self.assertEqual(png.read_bytes()[:8], b"\x89PNG\r\n\x1a\n")
        width, height = struct.unpack("!II", png.read_bytes()[16:24])
        self.assertGreater(width, 1024)  # FFmpeg draws the legend outside the 1024x512 plot.
        self.assertGreater(height, 512)
        phrase = Path(result["artifacts"]["phrase_map"])
        self.assertEqual(phrase.name, wav.stem + "-phrase-map.png")
        self.png_pixels(phrase, 1280, 420)
        self.assertNotIn("phrase_summary", result)

    @unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg is required for audio measurements")
    def test_silent_short_capture_returns_serializable_unavailable_metrics(self):
        run, popen, _, _ = self.fake_recording(array("h", [0, 0]) * audio.RATE)
        result = audio.capture_audio(seconds=1, bpm=120, run=run, popen=popen, cache_dir=self.directory)
        self.assertEqual(result["artifacts"], {})
        self.assertEqual(list(self.directory.iterdir()), [])
        for metric, value in result["metrics"].items():
            if metric == "bands_dbfs":
                self.assertTrue(all(level is None for level in value.values()))
            else:
                self.assertIsNone(value, metric)
        self.assertEqual(result["phrase_summary"], {"bars": 1, "bass_pulse": ["." * 16], "width_body_db": None,
                                                   "width_turn_db": None, "side_events": [], "bass_gaps": [],
                                                   "mono_loss_db": {"sub": 0.0, "bass": 0.0}})
        json.dumps(result, allow_nan=False)

    @unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg is required for audio measurements")
    def test_auto_downbeat_offset_alignment(self):
        silence = array("h", [0, 0]) * (audio.RATE * 2)

        # Mid-bar at 120 BPM (0.5 s/beat), beat 1.5 of 4 -> 2.5 beats (1.25 s) until next bar-1 downbeat.
        run, popen, _, _ = self.fake_recording(silence)
        res = audio.capture_audio(
            seconds=2, bpm=120, run=run, popen=popen, cache_dir=self.directory,
            read_transport=lambda: {"is_playing": True, "current_song_time": 5.5, "signature_numerator": 4},
        )
        self.assertAlmostEqual(res["downbeat_offset_s"], 1.25, places=4)

        # Within 0.01 beats of a downbeat snaps cleanly to 0.0.
        run, popen, _, _ = self.fake_recording(silence)
        res = audio.capture_audio(
            seconds=2, bpm=120, run=run, popen=popen, cache_dir=self.directory,
            read_transport=lambda: {"is_playing": True, "current_song_time": 8.005, "signature_numerator": 4},
        )
        self.assertEqual(res["downbeat_offset_s"], 0.0)

        # Stopped transport leaves offset at 0.0.
        run, popen, _, _ = self.fake_recording(silence)
        res = audio.capture_audio(
            seconds=2, bpm=120, run=run, popen=popen, cache_dir=self.directory,
            read_transport=lambda: {"is_playing": False, "current_song_time": 5.5, "signature_numerator": 4},
        )
        self.assertEqual(res["downbeat_offset_s"], 0.0)

        # Explicit offset_s overrides transport auto-alignment.
        run, popen, _, _ = self.fake_recording(silence)
        res = audio.capture_audio(
            seconds=2, bpm=120, offset_s=0.375, run=run, popen=popen, cache_dir=self.directory,
            read_transport=lambda: {"is_playing": True, "current_song_time": 5.5, "signature_numerator": 4},
        )
        self.assertAlmostEqual(res["downbeat_offset_s"], 0.375, places=4)

    def test_wait_for_downbeat_before_recording(self):
        playing = {"is_playing": True, "current_song_time": 6.5, "signature_numerator": 3}
        for label, state, window, offset, delay in (
            ("three beats per bar", playing, {"seconds": 1, "bpm": 120}, None, 1.25),
            ("capped, tempo from Live", playing, {"bars": 1, "read_tempo": lambda: 30}, None, 3.0),
            ("explicit offset", playing, {"seconds": 1, "bpm": 120}, 0.375, 1.25),
            ("exact downbeat", playing | {"current_song_time": 6}, {"seconds": 1, "bpm": 120}, None, 0),
            ("stopped", playing | {"is_playing": False}, {"seconds": 1, "bpm": 120}, None, 0),
            ("missing time", {"is_playing": True}, {"seconds": 1, "bpm": 120}, None, 0),
            ("bridge offline", OSError("offline"), {"seconds": 1, "bpm": 120}, None, 0),
            ("no resolved bpm", playing, {"seconds": 1}, None, 0),
        ):
            with self.subTest(label=label):
                order = Mock()
                transport = Mock(return_value=state, side_effect=state if isinstance(state, Exception) else None)
                order.record.return_value = "fixture"
                with (patch.object(audio, "record", order.record), patch.object(audio, "analyze", return_value=(1, {})),
                      patch.object(audio, "_phrase_envelopes", return_value=([], [])),
                      patch.object(audio, "_phrase_summary", return_value={})):
                    result = audio.capture_audio(**window, wait_for_downbeat=True, offset_s=offset,
                                                 read_transport=transport, sleep=order.sleep)
                self.assertEqual(result["downbeat_offset_s"], offset or 0.0)
                self.assertEqual([entry[0] for entry in order.mock_calls], ["sleep", "record"] if delay else ["record"])
                if delay:
                    order.sleep.assert_called_once_with(delay)
                if label == "no resolved bpm":
                    transport.assert_not_called()

    def png_pixels(self, path, width, height):
        png = path.read_bytes()
        self.assertEqual(png[:8], b"\x89PNG\r\n\x1a\n")
        self.assertEqual(struct.unpack("!2I5B", png[16:29]), (width, height, 8, 2, 0, 0, 0))
        streams = []
        pos = 8
        while pos < len(png):
            size = struct.unpack_from("!I", png, pos)[0]
            tag, data = png[pos + 4:pos + 8], png[pos + 8:pos + 8 + size]
            self.assertEqual(zlib.crc32(tag + data), struct.unpack_from("!I", png, pos + 8 + size)[0])
            if tag == b"IDAT":
                streams.append(data)
            pos += 12 + size
        self.assertEqual(tag, b"IEND")
        stride = 1 + 3 * width
        raw = zlib.decompress(b"".join(streams))
        self.assertEqual(len(raw), height * stride)
        self.assertEqual(raw[::stride], bytes(height))
        return lambda x, y: tuple(raw[y * stride + 1 + 3 * x:y * stride + 4 + 3 * x])

    def write_wav(self, name, pcm):
        path = self.directory / name
        if sys.byteorder != "little":
            pcm.byteswap()
        with wave.open(str(path), "wb") as stream:
            stream.setparams((2, 2, audio.RATE, 0, "NONE", "not compressed"))
            stream.writeframes(pcm.tobytes())
        return str(path)

    def phrase_fixture(self, turnaround):
        # Two bars at 120 bpm. Bar two is 12 dB softer in bass with a full-beat gap.
        pcm = array("h")
        for i in range(audio.RATE * 4):
            beat = i // (audio.RATE // 2)
            bass = .16 if beat < 4 else 0 if beat == 5 else .04
            side = .22 if turnaround and beat >= 6 else .0275
            t = math.tau * i / audio.RATE
            mid_tone = .11 * math.sin(440 * t) + bass * math.sin(60 * t)
            side_tone = side * math.sin(440 * t)
            pcm.extend((round(32768 * (mid_tone + side_tone)), round(32768 * (mid_tone - side_tone))))
        return pcm

    @unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg is required for audio measurements")
    def test_phrase_comparison_rpc_aligns_offset_and_renders_stacked_mid_side(self):
        target = self.write_wav("candidate.wav", self.phrase_fixture(True))
        reference = self.write_wav("ref.wav", array("h", [0, 0]) * (audio.RATE // 4) + self.phrase_fixture(False))
        args = {"target_path": target, "reference_path": reference, "bpm": 120,
                "reference_offset_s": .25, "target_offset_s": 0, "phrase_map": True}
        call = {"id": 1, "jsonrpc": "2.0", "method": "tools/call",
                "params": {"name": "compare_audio", "arguments": args}}
        requests = [call, {"id": 2, "jsonrpc": "2.0", "method": "tools/list"}]
        reply = subprocess.run([MCP], env=os.environ | {"HOME": str(self.directory)}, text=True,
                               input="\n".join(map(json.dumps, requests)), capture_output=True, check=True, timeout=30)
        result, listing = [json.loads(line)["result"] for line in reply.stdout.splitlines()]
        self.assertFalse(result.get("isError"), result)
        schemas = {tool["name"]: tool["inputSchema"]["properties"] for tool in listing["tools"]}
        self.assertEqual(schemas["compare_audio"]["phrase_map"]["type"], "boolean")
        self.assertIn("phrase_map", schemas["capture_audio"]["artifacts"]["items"]["enum"])
        output = json.loads(result["content"][0]["text"])
        summary = output["phrase_summary"]
        t, r = summary["target"], summary["reference"]
        for s in (t, r):
            self.assertEqual(s["bars"], 2)
            self.assertEqual(s["bass_pulse"], ["X" * 16, "xxxx....xxxxxxxx"])
            self.assertEqual(s["bass_gaps"], ["2.2"])
            self.assertAlmostEqual(s["width_body_db"], -12, delta=.15)
            self.assertAlmostEqual(s["mono_loss_db"]["sub"], 0, delta=.05)
        self.assertAlmostEqual(t["width_turn_db"], 6, delta=.15)
        self.assertAlmostEqual(r["width_turn_db"], -12, delta=.15)
        self.assertEqual(t["side_events"], ["2.3.1-2.4.4"])
        self.assertEqual(r["side_events"], [])
        self.assertTrue(any("Turnaround" in line and "wider" in line for line in summary["differences"]))
        self.assertLessEqual(len(summary["differences"]), 5)
        px = self.png_pixels(Path(output["artifacts"]["phrase_map"]), 1280, 800)
        # At 60 Hz, the same signal is cyan in both panels. At 440 Hz in the
        # turnaround, only the candidate panel gains a stronger magenta component.
        def row(freq):
            return 58 + round(math.log(12000 / freq) / math.log(12000 / 30) * 245)

        red, green, blue = px(300, row(60))
        self.assertGreater(min(green, blue), red + 70)
        self.assertGreater(px(1100, row(440) + 400)[0], px(1100, row(440))[0] + 25)
        # Bar 1 downbeat falls at the same x in both panels, not at the file start of the reference.
        downbeat_x = 112 + round(1142 * .25 / 4.25)
        for y in (70, 470):
            self.assertGreater(px(downbeat_x, y)[0], px(downbeat_x - 1, y)[0] + 50)
        # The intro is present only in Reference, and silence has no width trace.
        self.assertEqual(px(126, 355), px(126, 755))

    @unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg is required for audio measurements")
    def test_phrase_fold_down_and_failed_offset_recovery(self):
        pcm = array("h")
        for i in range(audio.RATE):
            t = math.tau * i / audio.RATE
            sub, bass = round(6000 * math.sin(60 * t)), round(6000 * math.sin(210 * t))
            pcm.extend((bass + sub, bass - sub))
        wav = self.write_wav("fold.wav", pcm)
        out = self.directory / "artifacts"
        with self.assertRaisesRegex(ValueError, "before the end"):
            audio.compare_audio(wav, wav, bpm=120, reference_offset_s=1, phrase_map=True, cache_dir=out)
        self.assertFalse(out.exists())
        result = audio.compare_audio(wav, wav, bpm=120, target_offset_s=-2, reference_offset_s=-2, cache_dir=out)
        summary = result["phrase_summary"]["target"]
        self.assertEqual((summary["first_bar"], summary["bars"]), (2, 1))
        self.assertEqual(result["phrase_summary"]["differences"], [])
        self.assertGreater(summary["mono_loss_db"]["sub"], 25)
        self.assertAlmostEqual(summary["mono_loss_db"]["bass"], 0, delta=.1)
        self.assertIsNone(summary["width_turn_db"])  # Audio stops before beats 3 and 4.
        self.assertNotIn("artifacts", result)


class Param:
    def __init__(self, name, value=0, lo=0, hi=1, quantized=False):
        self.name = self.original_name = name
        self.is_enabled = True
        self.value, self.min, self.max, self.is_quantized = value, lo, hi, quantized

    def str_for_value(self, value):
        return f"{value:.2f}"


class FakeClip:
    name = "Verse"
    is_midi_clip, is_audio_clip, is_playing, is_recording = True, False, False, False
    start_time, end_time, start_marker, end_marker = 0, 4, 0, 4
    looping, loop_start, loop_end, length = True, 0, 4, 4
    signature_numerator, signature_denominator = 4, 4
    color_index, warping = 3, False

    def __init__(self, length=4):
        self.length = self.end_time = self.end_marker = self.loop_end = length
        self.notes = []
        self.edits = []
        self.envelopes = {}
        self.serial = 0

    def add_new_notes(self, specs):
        if not isinstance(specs, tuple):
            raise AssertionError("expected tuple of MidiNoteSpecification")
        self.edits.append(("add", len(specs)))
        ids = []
        for spec in specs:
            self.serial += 1
            self.notes.append(NS(**dict(zip(NOTE_FIELDS, spec)), note_id=self.serial))
            ids.append(self.serial)
        return ids

    def get_all_notes_extended(self):
        return self.notes[:]

    def get_notes_extended(self, p, pitch_span, t, time_span):
        return [n for n in self.notes if p <= n.pitch < p + pitch_span and t <= n.start_time < t + time_span]

    def remove_notes_extended(self, p, pitch_span, t, time_span):
        self.edits.append(("remove", p, pitch_span, t, time_span))
        matching = self.get_notes_extended(p, pitch_span, t, time_span)
        self.notes = [n for n in self.notes if n not in matching]

    @property
    def has_envelopes(self):
        return bool(self.envelopes)

    def automation_envelope(self, parameter):
        return self.envelopes.get(parameter)

    def create_automation_envelope(self, parameter):
        steps = []
        envelope = NS(insert_step=lambda *step: steps.append(step),
                      value_at_time=lambda t: next((v for s, d, v in steps if s <= t < s + d), 0),
                      events_in_range=lambda start, end: [NS(time=t, value=v) for t, _, v in steps if start <= t <= end])
        self.envelopes[parameter] = envelope
        return envelope

    def clear_envelope(self, parameter):
        del self.envelopes[parameter]


class FakeClipSlot:
    is_group_slot = False

    def __init__(self, clip=None):
        self.clip = clip
        self.fire, self.stop = Mock(), Mock()

    @property
    def has_clip(self):
        return self.clip is not None

    def create_clip(self, length):
        assert type(length) is float and length > 0 and not self.has_clip
        self.clip = FakeClip(length)

    def duplicate_clip_to(self, destination):
        assert self.has_clip
        destination.clip = deepcopy(self.clip)

    def delete_clip(self):
        assert self.has_clip
        self.clip = None


class FakeTrack:
    def __init__(self, name, midi=True, devices=(), slots=()):
        self.name = name
        self.has_midi_input, self.has_audio_input = midi, not midi
        self.is_foldable = self.is_frozen = False
        self.can_be_frozen = self.can_be_armed = midi
        self.arm = self.mute = self.solo = False
        self.mixer_device = NS(volume=Param("Volume", 0.7), panning=Param("Pan", 0, -1), sends=[Param("Send A")])
        self.clip_slots, self.arrangement_clips, self.devices = list(slots), [], list(devices)
        self.output_meter_left, self.output_meter_right, self.output_meter_level = 0.0, 0.0, 0.0

    def duplicate_clip_to_arrangement(self, source, time):
        assert type(time) is float and time >= 0
        clip = deepcopy(source)
        clip.start_time, clip.end_time = time, time + clip.length
        self.arrangement_clips.append(clip)
        self.arrangement_clips.sort(key=lambda clip: clip.start_time)
        return clip

    def delete_clip(self, clip):
        self.arrangement_clips.remove(clip)

    def delete_device(self, index):
        del self.devices[index]


class FakeChain(NS):
    def delete_device(self, index):
        del self.devices[index]


class FakeSong(NS):
    def __init__(self, track, return_track, master, undo):
        super().__init__(tempo=124.0, signature_numerator=7, signature_denominator=8, is_playing=False,
                         scale_name="Dorian", root_note=2, scale_mode=True, tracks=[track],
                         return_tracks=[return_track], master_track=master,
                         scenes=[NS(name="Scene A", fire=Mock()), NS(name="Scene B", fire=Mock())],
                         current_song_time=0., loop=False, loop_start=0., loop_length=4., metronome=False,
                         back_to_arranger=0,
                         view=NS(selected_track=return_track), begin_undo_step=lambda: undo.append("begin"),
                         end_undo_step=lambda: undo.append("end"), stop_all_clips=Mock(),
                         start_playing=lambda: setattr(self, "is_playing", True),
                         stop_playing=lambda: setattr(self, "is_playing", False))
        self.create_midi_track = Mock(side_effect=lambda index: self.append_track(index, midi=True))
        self.create_audio_track = Mock(side_effect=lambda index: self.append_track(index, midi=False))

    def append_track(self, index, midi):
        assert index == -1
        self.tracks.append(FakeTrack("MIDI" if midi else "Audio", midi=midi,
                                     slots=(FakeClipSlot() for _ in self.scenes)))

    def create_scene(self, index):
        index = len(self.scenes) if index == -1 else index
        self.scenes.insert(index, NS(name="New Scene", fire=Mock(), tempo=120., tempo_enabled=False))
        for track in self.tracks:
            track.clip_slots.insert(index, FakeClipSlot())

    def duplicate_scene(self, index):
        self.scenes.insert(index + 1, NS(name=self.scenes[index].name, fire=Mock()))
        for track in self.tracks:
            slot = track.clip_slots[index]
            track.clip_slots.insert(index + 1, FakeClipSlot(deepcopy(slot.clip)))

    def delete_scene(self, index):
        del self.scenes[index]
        for track in self.tracks:
            del track.clip_slots[index]


class FakeLive:
    def __init__(self):
        self.owner = threading.get_ident()
        self.clip = FakeClip()
        self.slot = FakeClipSlot(self.clip)
        self.empty = FakeClipSlot()
        self.instrument = NS(name="Synth", class_name="Instrument", can_have_chains=False, is_active=True,
                             parameters=[Param("Device On", 1, quantized=True), Param("Color", 0.21)])
        chain = FakeChain(name="Main", devices=[self.instrument])
        ret = FakeChain(name="Room", devices=[])
        pad = NS(name="Kick", note=36, solo=False, mute=False, chains=[chain])
        rack = NS(name="Rack", class_name="DrumGroupDevice", is_active=True, can_have_chains=True,
                  can_have_drum_pads=True, chains=[chain], return_chains=[ret], drum_pads=[pad])
        self.track = FakeTrack("MIDI", devices=[rack], slots=[self.slot, self.empty])
        self.return_track = FakeTrack("Return", midi=False)
        self.master = FakeTrack("Master", midi=False)
        self.undo = []
        self.song = FakeSong(self.track, self.return_track, self.master, self.undo)
        self.preset = self.item("Kick Rack", "query:123", device=True)
        document = self.item("Kick Set.als", "file:abc")
        self.loaded = []
        self.browser = NS(hotswap_target=None,
                          user_library=self.item("User Library", "library:", children=[
                              self.item("Favorites", "folder:", children=[self.preset, document])]),
                          load_item=lambda item: self.loaded.append((self.song.view.selected_track.name, item.uri)))
        self.app = NS(get_major_version=lambda: 12, get_minor_version=lambda: 4, get_bugfix_version=lambda: 17,
                      average_process_usage=5.1, peak_process_usage=10.5, browser=self.browser)
        self.live = NS(Application=NS(get_application=lambda: self.app),
                       Clip=NS(MidiNoteSpecification=lambda *spec: spec))

    @staticmethod
    def item(name, uri, children=None, device=False):
        return NS(name=name, uri=uri, is_loadable=children is None, is_folder=children is not None,
                  is_device=device, iter_children=[] if children is None else children)

    def get_song(self):
        if threading.get_ident() != self.owner:
            raise AssertionError("Live accessed outside the main thread")
        return self.song


def note(pitch=60, start_time=0, duration=0.25):
    return {"pitch": pitch, "start_time": start_time, "duration": duration}


class OperationTests(unittest.TestCase):
    def setUp(self):
        self.live = FakeLive()
        self.ops = Operations(self.live.live, self.live.get_song)

    def call(self, method, **params):
        return self.ops.dispatch(method, params)

    def edit(self, mode, *notes, **options):
        return self.call("edit_notes", track_index=0, clip_index=0, mode=mode, notes=list(notes), **options)

    def test_pitch_and_region_replace_keep_unaffected_note_identity(self):
        self.edit("append", note(36, -2), note(36, 8), note(38, 0))
        untouched = self.live.clip.notes[-1]
        self.edit("replace_pitch", note(36, 2), note(36, 4), pitch=36)
        self.assertIs(self.live.clip.notes[0], untouched)
        self.assertEqual(self.live.clip.edits[-2], ("remove", 36, 1, -2.0, 11.0))
        region = {"pitch": 36, "pitch_span": 1, "start_time": 2, "time_span": 2}
        self.edit("replace_region", note(36, 3), region=region)
        clip = self.call("read_clip", track_index=0, clip_index=0, region=region)
        self.assertEqual([(n["pitch"], n["start_time"]) for n in clip["notes"]], [(36, 3)])
        self.assertEqual([(n.pitch, n.start_time) for n in self.live.clip.notes], [(38, 0), (36, 4), (36, 3)])
        self.edit("replace_all")
        self.assertEqual(self.live.clip.notes, [])

    def test_invalid_or_frozen_edits_do_not_remove_notes(self):
        self.edit("append", note(36))
        with self.assertRaisesRegex(ValueError, "match pitch"):
            self.edit("replace_pitch", note(38), pitch=36)
        with self.assertRaisesRegex(ValueError, "duration"):
            self.edit("replace_all", note(duration=0))
        self.live.track.is_frozen = True
        with self.assertRaisesRegex(ValueError, "frozen"):
            self.edit("replace_all")
        self.assertEqual(self.live.clip.edits, [("add", 1)])

    def test_generation_guard_blocks_stale_indices(self):
        generation = self.call("read_set")["set_generation"]
        self.assertEqual(self.call("ping")["set_generation"], generation)
        self.live.song = NS(**vars(self.live.song) | {"tempo": 100})
        with self.assertRaisesRegex(ValueError, "Live Set has changed"):
            self.call("edit_mixer", track_index=0, mute=True, set_generation=generation)
        self.assertFalse(self.live.track.mute)
        self.assertNotEqual(self.call("read_set")["set_generation"], generation)

    def test_scene_tempo(self):
        self.assertIsNone(self.call("read_set")["scenes"][0]["tempo"])
        for bad in (0, -1, True, "140"):
            with self.assertRaises(ValueError):
                self.call("edit_scene", action="create", tempo=bad)
        created = self.call("edit_scene", action="create", tempo=124)
        self.assertTrue(created["tempo_enabled"])
        self.call("edit_scene", action="create", tempo=140)
        self.assertEqual([s["tempo"] for s in self.call("read_set")["scenes"][2:]], [124, 140])
        renamed = self.call("edit_scene", action="rename", scene_index=2, name="House", tempo=124.5)
        self.assertEqual(renamed["tempo"], 124.5)
        for params in ({"tempo": None}, {"tempo_enabled": False}):
            result = self.call("edit_scene", action="tempo", scene_index=2, **params)
            self.assertFalse(result["tempo_enabled"])
            self.assertEqual(result["set_generation"], renamed["set_generation"])
            restored = self.call("edit_scene", action="tempo", scene_index=2, tempo=125)
            self.assertTrue(restored["tempo_enabled"])
            self.assertEqual(restored["tempo"], 125)

    def test_scene_colors(self):
        with self.assertRaises(ValueError):
            self.call("edit_scene", action="create", color_index=-1)
        created = self.call("edit_scene", action="create", color_index=7)
        self.assertEqual((created["scene_index"], created["color_index"]), (2, 7))
        renamed = self.call("edit_scene", action="rename", scene_index=2, name="Bridge", color_index=4)
        self.assertEqual(renamed["color_index"], 4)
        with self.assertRaises(ValueError):
            self.call("edit_scene", action="color", scene_index=2)
        colored = self.call("edit_scene", action="color", scene_index=2, color_index=0)
        self.assertEqual(colored["set_generation"], created["set_generation"])
        self.assertEqual(colored["color_index"], 0)
        self.assertEqual(self.call("read_set")["scenes"][2], {"index": 2, "name": "Bridge", "color_index": 0, "tempo": 120., "tempo_enabled": False})

    def test_edit_scene_insert_append_duplicate_rename_and_delete(self):
        old = self.call("read_set")["set_generation"]
        appended = self.call("edit_scene", action="create", name="Outro", set_generation=old)
        self.assertEqual((appended["scene_index"], appended["name"]), (2, "Outro"))
        self.assertNotEqual(appended["set_generation"], old)
        with self.assertRaisesRegex(ValueError, "Live Set has changed"):
            self.call("edit_scene", action="delete", scene_index=0, set_generation=old)
        inserted = self.call("edit_scene", action="create", scene_index=0, set_generation=appended["set_generation"])
        self.assertEqual((inserted["scene_index"], inserted["name"]), (0, "New Scene"))
        duplicate = self.call("edit_scene", action="duplicate", scene_index=1, name="Copy")
        self.assertEqual((duplicate["scene_index"], duplicate["name"]), (2, "Copy"))
        self.assertEqual(self.live.track.clip_slots[2].clip.name, "Verse")
        self.assertIs(self.live.track.clip_slots[1].clip, self.live.clip)
        renamed = self.call("edit_scene", action="rename", scene_index=2, name="New Name")
        self.assertEqual(renamed["name"], "New Name")
        self.assertEqual(renamed["set_generation"], duplicate["set_generation"])
        for index in (4, 3, 2, 0):
            before = self.call("read_set")["set_generation"]
            deleted = self.call("edit_scene", action="delete", scene_index=index)
            self.assertNotEqual(deleted["set_generation"], before)
        with self.assertRaisesRegex(ValueError, "last remaining scene"):
            self.call("edit_scene", action="delete", scene_index=0)
        with self.assertRaisesRegex(ValueError, "scene_index"):
            self.call("edit_scene", action="duplicate")
        self.assertEqual(self.call("read_set")["scenes"], [{"index": 0, "name": "Scene A", "color_index": None, "tempo": None, "tempo_enabled": None}])
        self.assertEqual(self.live.track.clip_slots, [self.live.slot])

    def test_edit_clip_lifecycle_and_invalid_slot_recovery(self):
        def edit(action, index, **args):
            return self.call("edit_clip", action=action, track_index=0, clip_index=index, **args)

        with self.assertRaisesRegex(ValueError, "already has a clip"):
            edit("create", 0, length=4)
        for action, args in [("duplicate", {"target_clip_index": 0}), ("delete", {})]:
            with self.subTest(action=action), self.assertRaisesRegex(ValueError, "has no clip"):
                edit(action, 1, **args)
        with self.assertRaisesRegex(ValueError, "target_clip_index"):
            edit("duplicate", 0, target_clip_index=2)
        for length in (0, -1, float("inf")):
            with self.subTest(length=length), self.assertRaisesRegex(ValueError, "length"):
                edit("create", 1, length=length)
        self.assertFalse(self.live.empty.has_clip)
        created = edit("create", 1, length=2, name="Bridge")
        self.assertEqual((created["name"], created["length"]), ("Bridge", 2.0))
        renamed = edit("rename", 1, name="Break")
        self.assertEqual(renamed["name"], "Break")
        self.edit("append", note())
        copied = edit("duplicate", 0, target_clip_index=1, name="Copy")
        self.assertEqual((copied["clip_index"], copied["name"], self.live.clip.name), (1, "Copy", "Verse"))
        self.assertEqual(self.live.empty.clip.notes, self.live.clip.notes)
        self.assertIsNot(self.live.empty.clip, self.live.clip)
        self.assertTrue(edit("delete", 1)["deleted"])
        self.assertFalse(self.live.empty.has_clip)

    def test_clip_settings_only_write_supported_provided_fields(self):
        class ReadOnlyColor(FakeClip):
            _loop_start = 0

            @property
            def color_index(self):
                return 3

            @property
            def loop_start(self):
                return self._loop_start

            @loop_start.setter
            def loop_start(self, value):
                if value >= self.loop_end:
                    raise ValueError("Start must be before end")
                self._loop_start = value

        self.live.slot.clip = clip = ReadOnlyColor()
        args = {"action": "settings", "track_index": 0, "clip_index": 0}
        with self.assertRaisesRegex(ValueError, "color_index"):
            self.call("edit_clip", **args, looping=False, color_index=True)
        self.assertTrue(clip.looping)
        result = self.call("edit_clip", **args, looping=False, color_index=8, loop_start=6, loop_end=9,
                           start_marker=1, end_marker=3)
        self.assertEqual(result["settings"], {"looping": False, "loop_start": 6.0, "loop_end": 9.0,
                                              "start_marker": 1.0, "end_marker": 3.0})
        self.assertEqual((clip.name, clip.color_index), ("Verse", 3))
        clip.is_audio_clip = True
        self.assertEqual(self.call("edit_clip", **args, looping=True)["settings"], {})
        self.assertFalse(clip.looping)

    def test_arrange_clip_and_read_filtered_arrangement(self):
        self.call("create_track", kind="audio")
        self.live.return_track.arrangement_clips.append(FakeClip())
        with self.assertRaisesRegex(ValueError, "has no clip"):
            self.call("arrange_clip", track_index=0, clip_index=1, time=8)
        with self.assertRaisesRegex(ValueError, "time"):
            self.call("arrange_clip", track_index=0, clip_index=0, time=-1)
        self.assertEqual(self.call("read_arrangement")["tracks"], [])
        info = self.call("arrange_clip", track_index=0, clip_index=0, time=8)
        self.assertEqual(info, {"name": "Verse", "start_time": 8.0, "end_time": 12.0, "length": 4})
        native = self.live.track.duplicate_clip_to_arrangement

        def arrange_without_return(clip, time):
            native(clip, time)

        self.live.track.duplicate_clip_to_arrangement = arrange_without_return
        self.assertEqual(self.call("arrange_clip", track_index=0, clip_index=0, time=0)["start_time"], 0.0)
        address = {"track_index": 0, "clip_index": 1, "arrangement": True}
        self.call("edit_clip", **address, action="rename", name="Arrangement Verse")
        self.call("edit_clip", **address, action="settings", color_index=10)
        self.assertEqual(self.live.track.arrangement_clips[1].color_index, 10)
        self.assertEqual(self.live.clip.name, "Verse")
        arrangement = self.call("read_arrangement")
        self.assertEqual(arrangement["tracks"], [{"track_index": 0, "name": "MIDI", "clips": [
            {"index": 0, "name": "Verse", "start_time": 0.0, "end_time": 4.0, "length": 4},
            {"index": 1, **info, "name": "Arrangement Verse"},
        ]}])
        self.assertEqual(self.call("read_arrangement", track_index=1)["tracks"],
                         [{"track_index": 1, "name": "Audio", "clips": []}])
        with self.assertRaisesRegex(ValueError, "track_index"):
            self.call("read_arrangement", track_index=2)

    def test_edit_song_validates_before_any_write_and_reports_transport(self):
        changed = {"tempo": 140.5, "root_note": 11, "scale_name": "Minor", "scale_mode": False,
                   "current_song_time": 24.0, "loop": True, "loop_start": 16.0, "loop_length": 8.0,
                   "metronome": True}
        generation = self.call("read_set")["set_generation"]
        for bad in ({"tempo": 19}, {"tempo": 1000}, {"root_note": 12}, {"loop_length": 0}, {"loop_start": -0.5},
                    {"current_song_time": -1}, {"loop": 1}, {"metronome": "on"}, {"scale_mode": 1}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.call("edit_song", **({"tempo": 200, "root_note": 3} | bad))
        self.assertEqual((self.live.song.tempo, self.live.song.root_note), (124.0, 2))
        result = self.call("edit_song", set_generation=generation, **changed)
        self.assertEqual({field: result[field] for field in changed}, changed)
        self.call("playback", action="play")
        arrangement = self.call("read_arrangement")
        self.assertEqual({field: arrangement[field] for field in ("is_playing", "current_song_time", "loop", "loop_start",
                                                                  "loop_length", "set_generation")},
                         {"is_playing": True, "current_song_time": 24.0, "loop": True, "loop_start": 16.0,
                          "loop_length": 8.0, "set_generation": generation})
        with self.assertRaisesRegex(ValueError, "Live Set has changed"):
            self.call("edit_song", tempo=142, set_generation="stale")
        self.assertEqual(self.live.song.tempo, 140.5)

    def test_create_tracks_append_and_rename_all_track_types(self):
        initial = self.call("read_set")["set_generation"]
        midi = self.call("create_track", name="Keys", set_generation=initial)
        with self.assertRaisesRegex(ValueError, "Live Set has changed"):
            self.call("rename_track", track_index=0, name="Wrong", set_generation=initial)
        audio = self.call("create_track", kind="audio", set_generation=midi["set_generation"])
        self.assertEqual((midi["track_index"], midi["name"], midi["has_midi_input"]), (1, "Keys", True))
        self.assertEqual((audio["track_index"], audio["name"], audio["has_audio_input"]), (2, "Audio", True))
        self.assertNotEqual(audio["set_generation"], midi["set_generation"])
        self.assertIs(self.live.song.tracks[0], self.live.track)
        self.live.song.create_midi_track.assert_called_once_with(-1)
        self.live.song.create_audio_track.assert_called_once_with(-1)
        for target, index, name in (("track", 2, "Vox"), ("return", 0, "Verb"), ("master", 0, "Main")):
            self.assertEqual(self.call("rename_track", track_type=target, track_index=index, name=name)["name"], name)
        self.assertEqual([self.live.song.tracks[2].name, self.live.return_track.name, self.live.master.name],
                         ["Vox", "Verb", "Main"])
        with self.assertRaisesRegex(ValueError, "track_index"):
            self.call("rename_track", track_type="master", track_index=1, name="Invalid")
        with self.assertRaisesRegex(ValueError, "kind"):
            self.call("create_track", kind="return")

    def test_edit_device_accepts_human_units_labels_and_legacy_raw_values(self):
        mode = Param("Saturator Mode", 2, 2, 4, quantized=True)
        mode.value_items = ("Digital Clip", "Analog Clip", "Soft Sine")
        mode.str_for_value = lambda value: mode.value_items[round(value) - 2]
        on = self.live.instrument.parameters[0]
        on.value = 0
        on.str_for_value = lambda value: "On" if value == 1 else "Off"
        frequency = Param("Frequency", 0)

        def frequency_label(raw):
            hz = 20 * 1000 ** raw
            return f"{hz / 1000:.4f} kHz" if hz >= 1000 else f"{hz:.1f} Hz"

        frequency.str_for_value = frequency_label
        gain = Param("Gain", .5)
        gain.str_for_value = lambda raw: "−∞ dB" if raw == 1 else f"{12 - 24 * raw:.2f} dB"
        time = Param("Time", .1)
        time.str_for_value = lambda raw: f"{raw:.3f} s" if raw >= 1 else f"{raw * 1000:.1f} ms"
        time.max = 2
        self.live.instrument.parameters.extend([mode, frequency, gain, time])
        result = self.call("edit_device", track_index=0, device_path=[0, 0, 0], changes=[
            {"parameter": "Device On", "display_value": "  oN "},
            {"parameter": 2, "display_value": " analog CLIP "},
            {"parameter": "Frequency", "display_value": "135 Hz"},
            {"parameter": 3, "display_value": "2.5 kHz"},
            {"parameter": "Gain", "display_value": "-1.5 dB"},
            {"parameter": "Time", "display_value": "1.25 s"},
            {"parameter": "Color", "value": .75},
        ])["parameters"]
        self.assertEqual(result[0], {"index": 0, "name": "Device On", "before": 0, "before_text": "Off",
                                     "value": 1.0, "text": "On", "value_string": "On", "verified": True})
        self.assertEqual(result[1], {"index": 2, "name": "Saturator Mode", "before": 2, "before_text": "Digital Clip",
                                     "value": 3.0, "text": "Analog Clip", "value_string": "Analog Clip", "verified": True})
        self.assertEqual([(r["before_text"], r["text"]) for r in result[2:]], [
            ("20.0 Hz", "135.0 Hz"), ("135.0 Hz", "2.5000 kHz"), ("0.00 dB", "-1.50 dB"),
            ("100.0 ms", "1.250 s"), ("0.21", "0.75"),
        ])
        self.assertTrue(all(r["verified"] for r in result))
        self.assertTrue(all(r["value_string"] == r["text"] for r in result))
        self.assertAlmostEqual(frequency.value, math.log(2500 / 20, 1000), places=5)
        self.assertEqual(gain.value, .5625)

    def test_edit_device_human_value_rejection_and_failed_readback(self):
        shape = Param("Shape", .5)
        shape.str_for_value = lambda raw: f"{raw + .5 * math.sin(math.tau * raw):.4f} Hz"
        self.live.instrument.parameters.append(shape)
        base = {"track_index": 0, "device_path": [0, 0, 0]}
        for change, message in [({"parameter": 2, "display_value": "0.3 Hz"}, "not monotonic"),
                                ({"parameter": 2, "display_value": "1 ms"}, "unit mismatch"),
                                ({"parameter": 1, "display_value": "2"}, "out of range"),
                                ({"parameter": 1, "display_value": "0.3", "value": .3}, "exactly one")]:
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, message):
                self.call("edit_device", **base, changes=[{"parameter": 1, "value": .5}, change])
        self.assertEqual(self.live.instrument.parameters[1].value, .21)
        self.assertEqual(shape.value, .5)

        class Clamped(Param):
            @property
            def value(self):
                return self._value

            @value.setter
            def value(self, value):
                self._value = min(float(value), .5)

        self.live.instrument.parameters[1] = Clamped("Color", .2)
        result, = self.call("edit_device", **base, changes=[{"parameter": 1, "value": .75}])["parameters"]
        self.assertEqual((result["before_text"], result["text"], result["verified"]), ("0.20", "0.50", False))
        self.assertEqual(result["value_string"], "0.50")

    def test_device_value_string_formats_units_and_falls_back_without_formatter(self):
        percent = Param("Mix", .5)
        percent.str_for_value = lambda value: f"{value:.0%}"
        raw = NS(**vars(Param("Raw", .25)))
        self.live.instrument.parameters.extend([percent, raw])
        address = {"track_index": 0, "device_path": [0, 0, 0]}
        params = self.call("read_device", **address)["parameters"]
        self.assertEqual([(p["str_for_value"], p["value_string"]) for p in params],
                         [("1.00", "1.00"), ("0.21", "0.21"), ("50%", "50%"), ("0.25", "0.25")])
        params = self.call("edit_device", **address, enabled=False, changes=[
            {"parameter": "Mix", "value": .75}, {"parameter": "Raw", "value": .5},
        ])["parameters"]
        self.assertEqual([(p["before_text"], p["value_string"], p["verified"]) for p in params],
                         [("50%", "75%", True), ("0.25", "0.5", True), ("1.00", "0.00", True)])

    def test_delete_device_updates_nested_tree_and_guards_shifted_indices(self):
        rack, = self.live.track.devices
        chain, = rack.chains
        room, = rack.return_chains
        chain.devices.append(NS(**(vars(self.live.instrument) | {"name": "Next Synth"})))
        room.devices.append(self.live.instrument)
        generation = self.call("read_set")["set_generation"]
        for path, error in (([], "alternate"), ([0, 0], "alternate"), ([-1], "device index"),
                            ([0, 2, 0], "chain index"), ([0, 0, True], "device index"),
                            ([0, 0, 2], "device index"), ([0, 0, 0, 0, 0], "not a rack")):
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, error):
                self.call("delete_device", track_index=0, device_path=path, set_generation=generation)
        self.live.track.is_frozen = True
        with self.assertRaisesRegex(ValueError, "frozen"):
            self.call("delete_device", track_index=0, device_path=[0], set_generation=generation)
        self.live.track.is_frozen = False
        with patch.object(chain, "delete_device", side_effect=RuntimeError("cannot delete")) as delete:
            with self.assertRaisesRegex(RuntimeError, "cannot delete"):
                self.call("delete_device", track_index=0, device_path=[0, 0, 0], set_generation=generation)
            delete.assert_called_once_with(0)
        self.assertIs(chain.devices[0], self.live.instrument)
        result = self.call("delete_device", track_index=0, device_path=[0, 0, 0], set_generation=generation)
        remaining = result["devices"][0]["chains"][0]["devices"]
        self.assertEqual([(d["index"], d["name"]) for d in remaining], [(0, "Next Synth")])
        self.assertNotEqual(result["set_generation"], generation)
        with self.assertRaisesRegex(ValueError, "Set has changed"):
            self.call("delete_device", track_index=0, device_path=[0, 0, 0], set_generation=generation)
        result = self.call("delete_device", track_index=0, device_path=[0, 1, 0],
                           set_generation=result["set_generation"])
        self.assertEqual(result["devices"][0]["chains"][1]["devices"], [])
        self.assertEqual(result["devices"][0]["chains"][0]["devices"], remaining)

    def test_delete_device_targets_return_and_master_tracks(self):
        for kind, track in (("return", self.live.return_track), ("master", self.live.master)):
            with self.subTest(kind=kind):
                track.devices.append(self.live.instrument)
                with self.assertRaisesRegex(ValueError, "track_index"):
                    self.call("delete_device", track_type=kind, track_index=1, device_path=[0])
                generation = self.call("read_set")["set_generation"]
                result = self.call("delete_device", track_type=kind, track_index=0, device_path=[0])
                self.assertEqual(result["devices"], [])
                self.assertEqual(result["set_generation"], self.call("read_set")["set_generation"])
                self.assertNotEqual(result["set_generation"], generation)
        self.assertEqual(self.live.track.devices[0].name, "Rack")

    def test_envelopes_and_nested_device_mixer_read_write(self):
        track = self.call("read_track", track_index=0)
        self.assertEqual(track["devices"][0]["drum_pads"][0]["chain_indices"], [0])
        self.assertEqual(track["devices"][0]["chains"][1]["name"], "Room")
        self.assertIsNone(track["clip_slots"][1]["clip"])
        self.assertIsNone(self.call("read_track", track_index=0, track_type="master")["mixer"]["mute"])
        path = [0, 0, 0]
        self.call("edit_device", track_index=0, device_path=path, enabled=False,
                  changes=[{"parameter": "Color", "value": 0.5}])
        data = self.call("read_device", track_index=0, device_path=path)
        self.assertEqual([(p["value"], p["str_for_value"]) for p in data["parameters"]], [(0, "0.00"), (0.5, "0.50")])
        self.call("edit_mixer", track_index=0, gain=0.8, pan=-0.5, mute=True, solo=True, arm=True,
                  sends=[{"index": 0, "value": 0.25}])
        self.assertEqual(self.call("read_track", track_index=0)["mixer"],
                         {"volume": 0.8, "pan": -0.5, "mute": True, "solo": True, "arm": True, "sends": [0.25]})
        env = {"parameter": 1, "device_path": path}
        target = {"track_index": 0, "clip_index": 0}
        self.assertFalse(self.call("read_clip", **target, envelope=env)["envelope_exists"])
        self.call("edit_envelopes", **target, **env, mode="replace", steps=[{"time": 0, "duration": 1, "value": 0.8}])
        with self.assertRaises(ValueError):
            self.call("edit_envelopes", **target, **env, mode="replace", steps=[{"time": 0, "duration": 1, "value": 9}])
        self.assertEqual(self.call("edit_envelopes", **target, **env, mode="read", times=[0.5])["samples"],
                         [{"time": 0.5, "value": 0.8}])
        events = self.call("edit_envelopes", **target, **env, mode="read",
                           event_range={"start_time": 0, "end_time": 1})["events"]
        self.assertEqual(events, [{"time": 0, "value": 0.8}])
        self.assertTrue(self.call("read_clip", **target, envelope=env)["envelope_exists"])
        self.call("edit_envelopes", **target, **env, mode="clear")
        self.assertFalse(self.call("read_clip", **target, envelope=env)["envelope_exists"])

    def test_playback_does_not_record_into_empty_clip(self):
        self.call("playback", action="play")
        self.assertTrue(self.live.song.is_playing)
        self.call("playback", action="stop")
        self.assertFalse(self.live.song.is_playing)
        self.call("playback", action="play_scene", scene_index=1)
        self.live.song.scenes[1].fire.assert_called_once_with()
        self.call("playback", action="play_clip", track_index=0, clip_index=0)
        self.live.slot.fire.assert_called_once_with()
        self.call("playback", action="stop_clip", track_index=0, clip_index=0)
        self.live.slot.stop.assert_called_once_with()
        self.call("playback", action="stop_all_clips", quantized=False)
        self.live.song.stop_all_clips.assert_called_once_with(False)
        with self.assertRaisesRegex(ValueError, "empty"):
            self.call("playback", action="play_clip", track_index=0, clip_index=1)
        self.live.empty.fire.assert_not_called()

    def test_envelope_ramps_expand_with_default_linear_and_cosine_easing(self):
        target = {"track_index": 0, "clip_index": 0, "parameter": "pan"}
        linear = {"start_time": 0, "end_time": 0.1875, "start_value": -1.5, "end_value": 1.5}
        ease = {"start_time": 1, "end_time": 2, "start_value": 0, "end_value": 1, "curve": "ease", "step_beats": 0.25}
        replace = self.call("edit_envelopes", **target, mode="replace", ramps=[linear])
        self.assertEqual(replace, {"exists": True, "steps": 4})
        samples = self.call("edit_envelopes", **target, mode="read", times=[0, 0.1, 0.125, 0.1875])["samples"]
        for sample, expected in zip(samples, [-1, -0.5, 0.5, 1], strict=True):
            self.assertAlmostEqual(sample["value"], expected)

        replace = self.call("edit_envelopes", **target, mode="replace", ramps=[ease],
                            steps=[{"time": 0, "duration": 0.5, "value": -0.75}])
        self.assertEqual(replace["steps"], 6)
        samples = self.call("edit_envelopes", **target, mode="read", times=[0, 1, 1.25, 1.5, 1.75, 2])["samples"]
        for sample, expected in zip(samples, [-0.75, 0, 0.1464466094, 0.5, 0.8535533906, 1], strict=True):
            self.assertAlmostEqual(sample["value"], expected)

    def test_envelope_ramps_validate_before_replacing(self):
        target = {"track_index": 0, "clip_index": 0, "parameter": "volume"}
        ramp = {"start_time": 1, "end_time": 2, "start_value": 0, "end_value": 1}
        step = {"time": 0, "duration": 0.5, "value": 0.75}
        self.call("edit_envelopes", **target, mode="replace", steps=[step])
        for mode, arguments, error in (
            ("read", {"ramps": [ramp]}, "incompatible"),
            ("clear", {"ramps": [ramp]}, "incompatible"),
            ("replace", {"ramps": []}, "at least one"),
            ("replace", {"ramps": [ramp] * 65}, "at most 64"),
            ("replace", {"ramps": [ramp | {"step_beats": 5e-324}]}, "positive, finite"),
            ("replace", {"ramps": [ramp | {"step_beats": 0.0001}]}, "at most 1024"),
            ("replace", {"ramps": [ramp], "steps": [step] * 1008}, "at most 1024"),
            ("replace", {"ramps": [ramp, ramp | {"end_time": 1}]}, "after start_time"),
            ("replace", {"ramps": [ramp | {"curve": "exponential"}]}, "linear or ease"),
            ("replace", {"ramps": [ramp | {"end_value": float("inf")}]}, "finite"),
            ("replace", {"ramps": [ramp | {"step_beats": 0}]}, "greater than zero"),
        ):
            with self.subTest(error=error), self.assertRaisesRegex(ValueError, error):
                self.call("edit_envelopes", **target, mode=mode, **arguments)
        original = self.call("edit_envelopes", **target, mode="read", times=[0.25])["samples"]
        self.assertEqual(original, [{"time": 0.25, "value": 0.75}])
        self.assertEqual(self.call("edit_envelopes", **target, mode="replace", ramps=[ramp],
                                   steps=[step] * 1007)["steps"], 1024)

    def test_library_scoping_and_load_target_recovery(self):
        scope = {"scope": "user_library"}
        self.assertEqual(self.call("library_search", **scope, query="kick", max_depth=1)["items"], [])
        results = self.call("library_search", **scope, query="kick", path=["Favorites"])["items"]
        preset, doc = results
        args = {**scope, "path": preset["path"], "uri": preset["uri"]}
        with self.assertRaisesRegex(ValueError, "track_index"):
            self.call("load_preset", **args, track_index=1)
        with self.assertRaisesRegex(ValueError, "Only loadable device/preset"):
            self.call("load_preset", **scope, track_index=0, path=doc["path"])
        self.live.browser.hotswap_target = object()
        with self.assertRaisesRegex(ValueError, "Hot-Swap"):
            self.call("load_preset", **args, track_index=0)
        self.live.browser.hotswap_target = None
        self.call("load_preset", **args, track_index=0)
        self.assertEqual(self.live.loaded, [("MIDI", "query:123")])
        self.assertIs(self.live.song.view.selected_track, self.live.return_track)
        self.live.browser.load_item = Mock(side_effect=RuntimeError("load failure"))
        with self.assertRaisesRegex(RuntimeError, "load failure"):
            self.call("load_preset", **args, track_index=0)
        self.assertIs(self.live.song.view.selected_track, self.live.return_track)
        self.live.song.create_midi_track.assert_not_called()

    def test_load_audio_effect_onto_master_and_return_tracks(self):
        limiter = self.live.item("Limiter", "device:limiter", device=True)
        self.live.browser.audio_effects = self.live.item("Audio Effects", "effects:", children=[limiter])
        self.live.browser.midi_effects = self.live.browser.audio_effects
        args = {"scope": "audio_effects", "path": ["Limiter"]}
        previous = self.live.song.view.selected_track = self.live.track
        for target in ({"track_type": "master"}, {"track_type": "master", "track_index": 0},
                       {"track_type": "return", "track_index": 0}):
            with self.subTest(target=target):
                self.assertEqual(self.call("load_preset", **args, **target)["track_index"], 0)
                self.assertIs(self.live.song.view.selected_track, previous)
        self.assertEqual(self.live.loaded, [("Master", limiter.uri), ("Master", limiter.uri), ("Return", limiter.uri)])
        for target in ({}, {"track_type": "return"}, {"track_type": "return", "track_index": 1},
                       {"track_type": "master", "track_index": 1}):
            with self.subTest(target=target), self.assertRaisesRegex(ValueError, "track_index"):
                self.call("load_preset", **args, **target)
        with self.assertRaisesRegex(ValueError, "MIDI target"):
            self.call("load_preset", scope="midi_effects", path=["Limiter"], track_type="master")
        self.assertEqual(len(self.live.loaded), 3)
        self.assertIs(self.live.song.view.selected_track, previous)


class TransportTests(unittest.TestCase):
    def test_timeout_after_dispatch_starts_does_not_claim_write_was_cancelled(self):
        with patch("Ableton_MCP.transport.TICK_TIMEOUT", 0.25):
            def dispatch(method, params):
                # While the fake native call is still running, let the I/O
                # worker report the timeout to the client.
                self.assertTrue(received.wait(2))
                return {"ok": True}

            with closing(Bridge(0, dispatch)) as bridge, socket.create_connection(("127.0.0.1", bridge.port)) as sock:
                enqueued, received = threading.Event(), threading.Event()
                replies = []
                put = bridge.pending.put_nowait

                def enqueue(item):
                    put(item)
                    enqueued.set()

                def receive():
                    try:
                        replies.append(read_frame(sock, 2))
                    finally:
                        received.set()

                reader = threading.Thread(target=receive, daemon=True)
                with patch.object(bridge.pending, "put_nowait", side_effect=enqueue):
                    write_frame(sock, {"jsonrpc": "2.0", "id": 1, "method": "edit_notes"}, 1)
                    reader.start()
                    self.assertTrue(enqueued.wait(1))
                    bridge.drain()
                reader.join(timeout=2)
                self.assertIn("outcome unknown", replies[0]["error"]["message"])

    def test_expired_edit_is_cancelled_and_bridge_recovers(self):
        dispatch = Mock(return_value={"ok": True})
        bridge = Bridge(0, dispatch)
        self.addCleanup(bridge.close)
        with patch("Ableton_MCP.transport.TICK_TIMEOUT", 0.04):
            with socket.create_connection(("127.0.0.1", bridge.port)) as sock:
                write_frame(sock, {"jsonrpc": "2.0", "id": 1, "method": "edit_notes"}, 1)
                self.assertIn("not run", read_frame(sock, 1)["error"]["message"])
        bridge.drain()
        dispatch.assert_not_called()
        with socket.create_connection(("127.0.0.1", bridge.port)) as sock:
            sock.sendall(struct.pack("!I", MAX_FRAME + 1))
            self.assertEqual(read_frame(sock, 1)["error"]["code"], -32700)
        arrived = threading.Event()
        put = bridge.pending.put_nowait

        def enqueue(request):
            put(request)
            arrived.set()

        with patch.object(bridge.pending, "put_nowait", side_effect=enqueue):
            with socket.create_connection(("127.0.0.1", bridge.port)) as sock:
                write_frame(sock, {"jsonrpc": "2.0", "id": 2, "method": "ping"}, 1)
                self.assertTrue(arrived.wait(1))
                bridge.drain()
                self.assertEqual(read_frame(sock, 1)["result"], {"ok": True})
        dispatch.assert_called_once_with("ping", {})

    def test_disconnect_releases_pending_request_and_port(self):
        bridge = Bridge(0, Mock())
        self.addCleanup(bridge.close)
        put = bridge.pending.put_nowait
        arrived = threading.Event()

        def enqueue(request):
            put(request)
            arrived.set()

        with patch.object(bridge.pending, "put_nowait", side_effect=enqueue):
            with socket.create_connection(("127.0.0.1", bridge.port)) as sock:
                write_frame(sock, {"jsonrpc": "2.0", "id": 3, "method": "edit_notes"}, 1)
                self.assertTrue(arrived.wait(1))
                bridge.close()
                self.assertFalse(bridge.thread.is_alive())
                self.assertTrue(bridge.pending.empty())
                with self.assertRaises(EOFError):
                    read_frame(sock, 1)
        bridge.dispatch.assert_not_called()
        replacement = Bridge(bridge.port, Mock())
        self.addCleanup(replacement.close)


class EndToEndTests(unittest.TestCase):
    def setUp(self):
        self.live = FakeLive()
        self.directory = self.enterContext(tempfile.TemporaryDirectory())
        self.log = Path(self.directory) / "Log.txt"
        self.cfg = Path(self.directory) / "Preferences.cfg"
        self.cfg.write_bytes(synthetic_preferences([EMPTY_SLOT] * 7))
        self.log_audio("Driver Type: MME/DirectX", "Sample Rate: 44100", "Output Buffer Size: 256 Samples")
        self.log_audio("Driver Type: ASIO", "Output Device: PipeASIO Driver", "Sample Rate: 48000",
                       "Input Buffer Size: 512 Samples", "Output Buffer Size: 512 Samples")
        with socket.socket() as reserver:
            reserver.bind(("127.0.0.1", 0))
            self.port = reserver.getsockname()[1]
        self.env = os.environ | {"ABLETON_MCP_PORT": str(self.port), "ABLETON_MCP_LOG": str(self.log),
                                 "ABLETON_MCP_PREFERENCES": str(self.cfg),
                                 "ABLETON_MCP_REMOTE_SCRIPTS": self.directory,
                                 "PYTHONDONTWRITEBYTECODE": "1", "PATH": self.directory + os.pathsep + os.environ["PATH"]}
        live = self.live

        class Framework:
            def __init__(self, instance):
                self.instance = instance
                self.logs = []
                self.updates = 0
                self.disconnected = False

            def song(self):
                return live.get_song()

            def log_message(self, message):
                self.logs.append(message)

            def update_display(self):
                self.updates += 1

            def disconnect(self):
                self.disconnected = True

        framework = ModuleType("_Framework.ControlSurface")
        framework.ControlSurface = Framework
        self.enterContext(patch.dict(sys.modules, {"Live": self.live.live, "_Framework.ControlSurface": framework}))
        self.enterContext(patch.dict(os.environ, {"ABLETON_MCP_PORT": str(self.port)}))
        self.surface = create_instance("c_instance")
        self.addCleanup(self.surface.disconnect)
        self.assertIsNotNone(self.surface.bridge, self.surface.logs)
        self.assertIn("12.4.17", self.surface.logs[0])
        self.assertIn("_ctypes_importable", self.surface.logs[0])
        self.assertEqual(self.surface.instance, "c_instance")
        # Match the install: launch via an executable symlink outside the checkout.
        launcher = Path(self.directory) / "ableton-mcp"
        launcher.symlink_to(MCP)
        self.proc = self.enterContext(subprocess.Popen([launcher], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                                       stderr=subprocess.PIPE, env=self.env))
        self.addCleanup(self.finish_process)
        self.serial = 0

    def log_audio(self, *values):
        with self.log.open("a") as f:
            for i, value in enumerate(values):
                f.write(f"2026-12-19T22:35:22.{i:06}: info: Audio In Out: {value}\n")

    def finish_process(self):
        if self.proc.poll() is None:
            self.proc.stdin.close()
            try:
                self.proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=2)
                self.fail("stdio process did not exit on EOF")
        self.assertEqual(self.proc.returncode, 0)
        self.assertEqual(self.proc.stderr.read(), b"")

    def rpc(self, method, params=None, tick=False):
        self.serial += 1
        request = {"jsonrpc": "2.0", "method": method, "id": self.serial}
        if params is not None:
            request["params"] = params
        arrived = threading.Event()
        if tick:
            queue = self.surface.bridge.pending
            put = queue.put_nowait

            def enqueue(item):
                put(item)
                arrived.set()

            context = patch.object(queue, "put_nowait", side_effect=enqueue)
        else:
            context = nullcontext()
        with context:
            self.proc.stdin.write(json.dumps(request).encode() + b"\n")
            self.proc.stdin.flush()
            for _ in range(tick):
                self.assertTrue(arrived.wait(3), f"MCP call did not reach the TCP queue: {method}")
                arrived.clear()
                self.surface.update_display()  # One main-thread tick per expected bridge request.
        self.assertTrue(select.select([self.proc.stdout], [], [], 3)[0], f"MCP did not answer {method}")
        response = json.loads(self.proc.stdout.readline())
        self.assertEqual(response["id"], self.serial)
        return response

    def call(self, name, /, tick=True, expect_error=False, **arguments):
        result = self.rpc("tools/call", {"name": name, "arguments": arguments}, tick=tick)["result"]
        self.assertEqual(result.get("isError", False), expect_error)
        text = result["content"][0]["text"]
        return text if expect_error else json.loads(text)

    def test_undo_redo(self):
        song = self.live.get_song()

        def history(can_undo):
            song.can_undo = can_undo
            song.can_redo = not can_undo

        history(True)
        song.undo = Mock(side_effect=lambda: history(False))
        song.redo = Mock(side_effect=lambda: history(True))
        generation = self.call("read_set")["set_generation"]
        for action, performed, available in [("status", False, True), ("redo", False, True),
                                             ("undo", True, False), ("undo", False, False), ("redo", True, True)]:
            result = self.call("undo_redo", action=action, set_generation=generation)
            current = self.call("read_set")["set_generation"]
            self.assertEqual(current != generation, performed)
            self.assertEqual(result, {"action": action, "performed": performed, "can_undo": available,
                                      "can_redo": not available, "set_generation": current})
            generation = current
        self.assertIn("Set has changed", self.call("undo_redo", action="undo", set_generation="stale", expect_error=True))
        self.assertIn("supported non-batch", self.call("batch", expect_error=True, ops=[
            {"method": "undo_redo", "params": {"action": "undo"}}]))
        song.undo.assert_called_once_with()
        song.redo.assert_called_once_with()

    def test_mcp_to_surface_with_ordered_batch_and_recovery(self):
        self.assertEqual(self.rpc("initialize")["result"]["serverInfo"]["name"], "ableton-mcp")
        self.assertEqual(self.rpc("ping")["result"], {})
        self.proc.stdin.write(b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
        self.proc.stdin.flush()
        tools = self.rpc("tools/list")["result"]["tools"]
        self.assertEqual({t["name"] for t in tools}, {
            "read_set", "read_track", "read_clip", "analyze_midi_clip", "read_device", "edit_notes", "edit_envelopes", "edit_device",
            "delete_device", "edit_mixer", "playback", "library_search", "load_preset", "batch", "undo_redo", "telemetry", "doctor",
            "edit_scene", "edit_clip", "arrange_clip", "arrange_scene", "build_scene", "cue_points",
            "read_arrangement", "clear_arrangement", "edit_song",
            "create_track", "rename_track", "read_meters", "meter_window", "open_set", "create_set",
            "find_tracks", "track_chain_summary", "snapshot_mixer", "color_scenes",
            "setup_live", "open_live", "close_live", "inspect_settings", "diagnose_midi", "refresh_control_surfaces",
            "configure_options_txt", "audition_scene",
            "capture_audio", "compare_audio", "analyze_audio", "mix_assert", "analyze_groove", "decompose_audio",
            "detect_masking", "reload", "app_status", "list_dialogs", "save_set",
        })
        self.assertEqual(len(tools), 55)
        self.assertTrue(next(t for t in tools if t["name"] == "doctor")["annotations"]["readOnlyHint"])
        self.assertTrue(next(t for t in tools if t["name"] == "app_status")["annotations"]["readOnlyHint"])
        self.assertTrue(next(t for t in tools if t["name"] == "list_dialogs")["annotations"]["readOnlyHint"])
        self.assertTrue(next(t for t in tools if t["name"] == "meter_window")["annotations"]["readOnlyHint"])
        self.assertTrue(next(t for t in tools if t["name"] == "compare_audio")["annotations"]["readOnlyHint"])
        batch_methods = next(t for t in tools if t["name"] == "batch")["inputSchema"]["properties"]["ops"]["items"]
        self.assertEqual(set(batch_methods["properties"]["method"]["enum"]),
                         {t["name"] for t in tools} - {"batch", "undo_redo", "doctor", "setup_live", "open_live", "close_live",
                                                       "inspect_settings", "diagnose_midi", "configure_options_txt", "audition_scene",
                                                       "open_set", "create_set", "capture_audio",
                                                       "compare_audio", "analyze_audio", "analyze_midi_clip", "mix_assert", "analyze_groove",
                                                       "decompose_audio", "detect_masking", "meter_window", "reload",
                                                       "app_status", "list_dialogs", "save_set"} | {"ping"})
        edit = self.call("edit_device", track_index=0, device_path=[0, 0, 0],
                         changes=[{"parameter": "Color", "display_value": "0.52"}])
        self.assertEqual((edit["parameters"][0]["text"], edit["parameters"][0]["verified"]), ("0.52", True))
        self.assertTrue(self.call("doctor")["bridge"]["ok"])
        data = self.call("telemetry")
        self.assertEqual((data["live_version"], data["peak_process_usage"]), ("12.4.17", 10.5))
        audio = data["audio"]
        self.assertEqual((audio["status"], audio["driver_type"], audio["output_device"], audio["sample_rate_hz"],
                          audio["output_buffer_samples"], audio["timestamp"]),
                         ("ok", "ASIO", "PipeASIO Driver", 48000, 512, "2026-12-19T22:35:22.000004"))
        live_set = self.call("read_set")
        self.assertEqual((live_set["tempo"], live_set["signature_numerator"]), (124.0, 7))
        self.assertEqual(live_set["set_generation"], data["set_generation"])
        self.assertTrue(live_set["tracks"][0]["can_be_frozen"])
        self.assertEqual(live_set["return_tracks"][0]["name"], "Return")
        address = {"track_index": 0, "clip_index": 0}
        first = self.call("edit_notes", **address, mode="append", notes=[note(38)])
        self.assertEqual(first["added"], 1)
        ticks = self.surface.updates
        result = self.call("batch", set_generation=data["set_generation"], ops=[
            {"method": "edit_notes", "params": {**address, "mode": "append", "notes": [note(36, 1)]}},
            {"method": "load_preset", "params": {"track_index": 8, "scope": "user_library", "path": ["none"]}},
            {"method": "read_clip", "params": address},
            {"method": "ping"},
        ])["results"]
        self.assertEqual(self.surface.updates, ticks + 1)
        self.assertEqual(self.live.undo, ["begin", "end"])
        self.assertEqual(result[0]["result"]["added"], 1)
        self.assertIn("track_index", result[1]["error"])
        self.assertEqual([n["pitch"] for n in result[2]["result"]["notes"]], [38, 36])
        self.assertEqual(result[3]["result"]["audio"]["driver_type"], "ASIO")
        self.assertIn("supported non-batch method", self.call("batch", expect_error=True, ops=[{"method": "batch"}]))
        self.assertEqual(self.live.undo, ["begin", "end"])
        self.surface.disconnect()
        self.assertTrue(self.surface.disconnected)
        self.assertIn("Enable it in Live Settings", self.call("read_set", tick=False, expect_error=True))
        self.assertEqual(self.rpc("ping")["result"], {})

    def test_diagnose_midi_without_bridge(self):
        self.surface.disconnect()
        for command in ("aconnect", "amidi"):
            stub = Path(self.directory) / command
            stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            stub.chmod(0o755)
        tool = next(t for t in self.rpc("tools/list")["result"]["tools"] if t["name"] == "diagnose_midi")
        brightness = tool["inputSchema"]["properties"]["set_push1_brightness"]
        self.assertEqual((brightness["type"], brightness["minimum"], brightness["maximum"]), (["integer", "null"], 0, 127))
        self.assertFalse(tool["annotations"]["readOnlyHint"])
        with self.log.open("a") as stream:
            stream.write('  MidiRemoteScript 1 [Control Surface="Push" Input="Ableton Push" Output="Ableton Push"]\n')
        for arguments in ({}, {"set_push1_brightness": None}):
            report = self.call("diagnose_midi", tick=False, **arguments)
            self.assertEqual(report["log"]["slots"][0]["script_name"], "Push")
            self.assertNotIn("brightness", report)
        self.assertIn("must be an integer", self.call("diagnose_midi", tick=False, expect_error=True, set_push1_brightness=True))
        self.assertIn("Unsupported", self.call("diagnose_midi", tick=False, expect_error=True, log_path="other.log"))

    def test_refresh_control_surfaces_schema_and_targeting(self):
        method = "refresh_control_surfaces"
        tool = next(t for t in self.rpc("tools/list")["result"]["tools"] if t["name"] == method)
        schema = tool["inputSchema"]
        props = schema["properties"]
        self.assertEqual(set(props), {"name", "slot", "rehandshake", "set_generation"})
        self.assertFalse(schema["additionalProperties"])
        self.assertFalse(schema.get("required"))
        self.assertEqual((props["name"]["type"], props["name"]["minLength"]), (["string", "null"], 1))
        self.assertEqual((props["slot"]["type"], props["slot"]["minimum"], props["slot"]["maximum"]),
                         (["integer", "null"], 0, 15))
        self.assertEqual((props["rehandshake"]["type"], props["rehandshake"]["default"]), ("boolean", True))
        self.assertFalse(tool["annotations"]["readOnlyHint"])

        class PushController(NS):
            pass

        hooks = ["port_settings_changed", "refresh_state", "request_rebuild_midi_map"]
        push = PushController(**{hook: Mock() for hook in hooks})
        other = NS(refresh_state=Mock())
        self.surface.refresh_state = Mock()
        self.live.app.control_surfaces = [other, self.surface, *([None] * 13), push]
        push_result = {"slot": 15, "class": "PushController", "actions": hooks}
        other_result = {"slot": 0, "class": type(other).__name__, "actions": ["refresh_state"]}
        self.assertEqual(self.call(method), {"count": 2, "surfaces": [other_result, push_result]})
        for hook in hooks:
            getattr(push, hook).assert_called_once_with()
        other.refresh_state.assert_called_once_with()
        self.surface.refresh_state.assert_not_called()

        self.assertEqual(self.call(method, name="pUsH", slot=15, rehandshake=False),
                         {"count": 1, "surfaces": [push_result | {"actions": hooks[1:]}]})
        push.port_settings_changed.assert_called_once_with()
        self.assertEqual(push.refresh_state.call_count, 2)
        self.assertEqual(push.request_rebuild_midi_map.call_count, 2)
        self.assertEqual(self.call(method, name=None, slot=0), {"count": 1, "surfaces": [other_result]})
        self.assertEqual(self.call(method, name="push", slot=0), {"count": 0, "surfaces": []})

    def test_refresh_control_surfaces_reports_hook_errors_and_continues_in_batch(self):
        method = "refresh_control_surfaces"
        first = NS(port_settings_changed=Mock(side_effect=RuntimeError("port unavailable")), refresh_state=Mock())
        second = NS(refresh_state=Mock())
        self.live.app.control_surfaces = [first, second]
        result = self.call("batch", ops=[{"method": method, "params": {"slot": None}}, {"method": "read_set"}])
        self.assertEqual(result["results"][0], {"method": method, "result": {"count": 2, "surfaces": [
            {"slot": 0, "class": type(first).__name__, "actions": ["refresh_state"],
             "errors": ["port_settings_changed: port unavailable"]},
            {"slot": 1, "class": type(second).__name__, "actions": ["refresh_state"]},
        ]}})
        first.refresh_state.assert_called_once_with()
        second.refresh_state.assert_called_once_with()
        self.assertEqual(result["results"][1]["result"]["tempo"], 124.0)

    def test_refresh_control_surfaces_rejects_bad_arguments_and_requires_bridge(self):
        method = "refresh_control_surfaces"
        surface = NS(port_settings_changed=Mock(), refresh_state=Mock())
        self.live.app.control_surfaces = [surface]
        for args, error in [({"name": ""}, "name must be a nonempty string"),
                            ({"slot": True}, "Invalid slot"), ({"slot": 16}, "Invalid slot"),
                            ({"rehandshake": "false"}, "rehandshake must be a boolean")]:
            with self.subTest(args=args):
                self.assertIn(error, self.call(method, expect_error=True, **args))
        surface.port_settings_changed.assert_not_called()
        surface.refresh_state.assert_not_called()

        self.surface.disconnect()
        self.assertIn("Enable it in Live Settings", self.call(method, tick=False, expect_error=True))
        self.assertEqual(self.rpc("ping")["result"], {})

    def test_mcp_master_preset_and_guarded_device_deletion(self):
        tools = {t["name"]: t["inputSchema"] for t in self.rpc("tools/list")["result"]["tools"]}
        for name in ("load_preset", "delete_device"):
            self.assertEqual(tools[name]["properties"]["track_type"]["enum"], ["track", "return", "master"])
            self.assertIn("set_generation", tools[name]["properties"])
        self.assertEqual(tools["load_preset"]["required"], ["scope", "path"])
        self.assertEqual(tools["delete_device"]["required"], ["track_index", "device_path"])
        self.call("load_preset", scope="user_library", path=["Favorites", "Kick Rack"], track_type="master")
        self.assertEqual(self.live.loaded, [("Master", "query:123")])
        old = self.call("read_set")["set_generation"]
        address = {"track_index": 0, "device_path": [0, 0, 0]}
        deleted, = self.call("batch", ops=[{"method": "delete_device", "params": {
            **address, "set_generation": old,
        }}])["results"]
        self.assertEqual(deleted["result"]["devices"][0]["chains"][0]["devices"], [])
        self.assertNotEqual(deleted["result"]["set_generation"], old)
        self.assertIn("Set has changed", self.call("delete_device", **address, set_generation=old, expect_error=True))

    def test_v2_tools_in_one_live_batch_and_host_launcher_offline(self):
        set_path = Path(self.directory) / "New Set.als"
        set_path.touch()
        self.assertIn("supported non-batch method", self.call("batch", expect_error=True, ops=[
            {"method": "open_set", "params": {"path": str(set_path)}},
        ]))
        self.assertEqual(self.live.undo, [])
        generation = self.call("read_set")["set_generation"]
        address = {"track_index": 1, "clip_index": 2}
        batch = self.call("batch", set_generation=generation, ops=[
            {"method": "create_track", "params": {"name": "Synths"}},
            {"method": "edit_scene", "params": {"action": "create", "name": "Bridge"}},
            {"method": "edit_clip", "params": {**address, "action": "create", "length": 4, "name": "Chords"}},
            {"method": "arrange_clip", "params": {**address, "time": 8}},
            {"method": "edit_song", "params": {"loop": True, "loop_start": 8, "loop_length": 4}},
            {"method": "rename_track", "params": {"track_index": 1, "name": "Pads"}},
            {"method": "read_arrangement"},
        ])
        self.assertEqual(self.live.undo, ["begin", "end"])
        self.assertFalse(any("error" in entry for entry in batch["results"]), batch)
        arrangement = batch["results"][-1]["result"]
        self.assertEqual(arrangement["tracks"], [{"track_index": 1, "name": "Pads", "clips": [
            {"index": 0, "name": "Chords", "start_time": 8.0, "end_time": 12.0, "length": 4.0},
        ]}])
        self.assertEqual((arrangement["loop"], arrangement["loop_start"], arrangement["loop_length"]), (True, 8, 4))
        self.assertEqual(arrangement["set_generation"], batch["results"][1]["result"]["set_generation"])

        self.surface.disconnect()
        self.assertIn("only a string path", self.call("open_set", tick=False, expect_error=True,
                                                      path=str(set_path), launcher="not-an-input"))
        self.assertIn("existing .als file", self.call("open_set", tick=False, expect_error=True,
                                                     path=str(set_path.with_name("Missing.als"))))
        if sys.platform == "linux":
            launcher = Path(self.directory) / "ableton-live"
            launcher.write_text("#!/bin/sh\nexit 0\n")
            launcher.chmod(0o700)
            self.assertEqual(self.call("open_set", tick=False, path=str(set_path)),
                             {"launched": True, "path": str(set_path.resolve()), "launcher": str(launcher)})

    def test_log_missing_partial_and_recovered(self):
        self.log.unlink()
        self.assertEqual(self.call("telemetry")["audio"]["status"], "unavailable")
        self.log_audio("Driver Type: ASIO", "Sample Rate: 48000", "Output Buffer Size: 512 Samples")
        self.log_audio("Driver Type: MME/DirectX")
        data = self.call("telemetry")["audio"]
        self.assertEqual(data["status"], "partial")
        self.assertNotIn("sample_rate_hz", data)
        with self.log.open("a") as f:
            f.write("2026-12-19T22:35:29.000000: info: Started: Live 12.4.17 Build: new\n")
        self.assertEqual(self.call("telemetry")["audio"]["status"], "unavailable")
        self.log_audio("Driver Type: ASIO", "Sample Rate: 48000", "Output Buffer Size: 128 Samples")
        self.assertEqual(self.call("telemetry")["audio"]["output_buffer_samples"], 128)

    def test_stdio_recovers_after_invalid_json_with_live_offline(self):
        self.surface.disconnect()
        self.proc.stdin.write(b"{invalid json}\n")
        self.proc.stdin.flush()
        self.assertTrue(select.select([self.proc.stdout], [], [], 3)[0])
        response = json.loads(self.proc.stdout.readline())
        self.assertIsNone(response["id"])
        self.assertEqual(response["error"]["code"], -32700)
        self.assertEqual(self.rpc("initialize")["result"]["protocolVersion"], "2024-11-05")
        self.assertEqual(len(self.rpc("tools/list")["result"]["tools"]), 55)
        self.assertIn("Choose either", self.call("capture_audio", tick=False, expect_error=True, seconds=1, bars=1))
        self.assertIn("Unsupported capture_audio argument", self.call("capture_audio", tick=False,
                                                                      expect_error=True, cache_dir=self.directory))
        before = self.cfg.read_bytes()
        data = self.call("doctor", tick=False)
        self.assertEqual((data["bridge"]["port"], data["bridge"]["ok"]), (self.port, False))
        self.assertEqual(len(data["control_surface"]["slots"]), 7)
        self.assertEqual(self.cfg.read_bytes(), before)

    def test_analyze_midi_clip_stdio_offline_errors_and_recovery(self):
        self.surface.disconnect()
        self.assertEqual(self.rpc("initialize")["result"]["protocolVersion"], "2024-11-05")
        tools = self.rpc("tools/list")["result"]["tools"]
        tool = next(t for t in tools if t["name"] == "analyze_midi_clip")
        self.assertTrue(tool["annotations"]["readOnlyHint"])
        schema = tool["inputSchema"]
        self.assertFalse(schema["additionalProperties"])
        self.assertEqual([mode["required"] for mode in schema["oneOf"]],
                         [["track_index", "clip_index"], ["notes", "length_beats"]])
        self.assertEqual(schema["dependentRequired"], {"root": ["scale"], "scale": ["root"]})
        self.assertEqual(schema["properties"]["notes"]["maxItems"], 8192)
        self.assertEqual(schema["properties"]["notes"]["items"]["required"], ["pitch", "start_time", "duration"])
        note = {"pitch": 61, "start_time": 0.5, "duration": 0.25, "note_id": 1}
        inline = {"notes": [note], "length_beats": 4}
        for args, message in (
            (inline | {"extra": True}, "Unsupported analyze_midi_clip argument"),
            (inline | {"track_index": 0, "clip_index": 0}, "Cannot mix"),
            (inline | {"clip_index": None}, "clip_index cannot be null"),
            (inline | {"notes": [note | {"pitch": False}]}, "pitch must be an integer"),
            (inline | {"root": "C"}, "both root and scale"),
            ({"track_index": 0, "clip_index": 0}, "Cannot connect to Ableton_MCP"),
        ):
            with self.subTest(args=args):
                error = self.call("analyze_midi_clip", tick=False, expect_error=True, **args)
                self.assertIn(message, error)
        result = self.call("analyze_midi_clip", tick=False, **inline, root="C", scale="major")
        self.assertEqual((result["source"], result["rest_ratio"], result["velocity_min"]), ("inline", 0.9375, 100))
        self.assertEqual(result["out_of_scale_notes"], [{"pitch": 61, "time": 0.5}])
        self.assertEqual(self.rpc("ping")["result"], {})

    def test_analyze_midi_clip_stdio_with_mock_live(self):
        clip = self.live.clip
        clip.loop_start, clip.loop_end = 4, 8
        specs = [(62, 4.0, 0.5, 91, False, 1.0, 0.0, 64), (61, 5.5, 0.5, 103, False, 1.0, 0.0, 64)]
        clip.notes = [NS(note_id=i, **dict(zip(NOTE_FIELDS, spec))) for i, spec in enumerate(specs, 1)]
        arrangement = FakeClip()
        arrangement.name = "Arrangement phrase"
        arrangement.notes = [clip.notes[0]]
        audio = FakeClip()
        audio.is_midi_clip, audio.is_audio_clip = False, True
        self.live.track.arrangement_clips.extend([audio, arrangement])
        generation = self.call("read_set")["set_generation"]
        target = {"track_index": 0, "clip_index": 0}

        for args, message in (
            (target | {"set_generation": "stale"}, "Set has changed"),
            (target | {"clip_index": 1}, "has no clip"),
            (target | {"arrangement": True}, "not a MIDI clip"),
        ):
            with self.subTest(args=args):
                self.assertIn(message, self.call("analyze_midi_clip", expect_error=True, **args))

        session = self.call("analyze_midi_clip", tick=2, **target, set_generation=generation)
        self.assertEqual((session["source"], session["root"], session["scale"], session["in_scale_ratio"]),
                         ("live", "D", "dorian", 0.5))
        self.assertEqual((session["clip_name"], session["arrangement"], session["rest_ratio"]), ("Verse", False, 0.75))
        self.assertEqual(session["out_of_scale_notes"], [{"pitch": 61, "time": 1.5}])

        arranged = self.call("analyze_midi_clip", track_index=0, clip_index=1, arrangement=True,
                             root="C", scale="major", set_generation=generation)
        self.assertEqual((arranged["clip_name"], arranged["arrangement"], arranged["in_scale_ratio"]),
                         ("Arrangement phrase", True, 1.0))
        self.assertEqual(arranged["active_note_count"], 1)
        self.assertEqual(self.live.undo, [])
        self.assertEqual(clip.edits, [])
        self.assertFalse(self.live.song.is_playing)

    def test_reload_returns_generation_and_preserves_unknown_method_code(self):
        reloaded = self.call("reload")
        self.assertTrue(reloaded["ok"])
        self.assertEqual(reloaded["reloaded"], "operations")
        self.assertTrue(isinstance(reloaded["set_generation"], str) and len(reloaded["set_generation"]) > 0)
        # Verify UnknownMethod still maps to JSON-RPC -32601 after importlib.reload(operations).
        with socket.create_connection(("127.0.0.1", self.port), timeout=2.0) as sock:
            import time
            write_frame(sock, {"jsonrpc": "2.0", "id": 99, "method": "no_such_op", "params": {}}, 2.0)
            deadline = time.monotonic() + 2.0
            while not select.select([sock], [], [], 0.01)[0]:
                self.surface.update_display()
                if time.monotonic() >= deadline:
                    break
            reply = read_frame(sock, 2.0)
        self.assertEqual(reply["error"]["code"], -32601)

    def test_dogfooding_tools_discover_and_accept_new_arguments(self):
        schemas = {tool["name"]: tool["inputSchema"]["properties"] for tool in self.rpc("tools/list")["result"]["tools"]}
        self.assertEqual(schemas["capture_audio"]["wait_for_downbeat"]["type"], "boolean")
        self.assertEqual(schemas["save_set"]["force"]["type"], "boolean")
        ramps = schemas["edit_envelopes"]["ramps"]
        self.assertEqual(ramps["maxItems"], 64)
        self.assertEqual(ramps["items"]["properties"]["step_beats"]["default"], 0.0625)
        result = self.call("edit_envelopes", track_index=0, clip_index=0, parameter="pan", mode="replace",
                           ramps=[{"start_time": 1, "end_time": 1.25, "start_value": 0, "end_value": 1}])
        self.assertEqual(result, {"exists": True, "steps": 5})
        self.assertIn("force must be a boolean", self.call("save_set", tick=False, expect_error=True, force="yes"))
        self.assertIn("wait_for_downbeat must be a boolean", self.call("capture_audio", tick=False, expect_error=True,
                                                                      wait_for_downbeat="yes"))


class Win32Tests(unittest.TestCase):
    def test_app_status_and_list_dialogs(self):
        from lib import win32
        fake = {
            "ok": True, "hwnd": "0x1009C", "live_pid": 476, "title": "Track* - Ableton Live 12 Suite",
            "title_recognized": True, "set_name": "Track", "dirty": True, "is_untitled": False,
            "enabled": True, "popup_blocking": False, "modal_dialogs": [], "modifiers_held": [],
            "can_save": True, "blocked_reason": None,
        }
        self.assertEqual(win32.app_status(runner=lambda args, t: fake)["set_name"], "Track")
        dialogs = win32.list_dialogs(runner=lambda args, t: fake)
        self.assertEqual((dialogs["enabled"], dialogs["modal_dialogs"]), (True, []))

    def test_save_set_outcomes_and_als_mtime_verification(self):
        from lib import win32
        with tempfile.TemporaryDirectory() as directory:
            als = Path(directory) / "MySong.als"
            als.write_bytes(b"v1")

            # Generation mismatch rejects before calling helper.
            called = []
            res = win32.save_set(set_generation="gen-a", read_generation=lambda: "gen-b",
                                 runner=lambda args, t: called.append(args))
            self.assertEqual((res["ok"], res["outcome"], res["dispatched"], called), (False, "wrong_set", False, []))

            # Clean Set returns already_clean without dispatch.
            res = win32.save_set(runner=lambda args, t: {"ok": True, "outcome": "already_clean", "dispatched": False})
            self.assertEqual((res["ok"], res["outcome"]), (True, "already_clean"))

            # Blocked by modal dialog fails closed.
            res = win32.save_set(runner=lambda args, t: {"ok": False, "outcome": "blocked_by_dialog", "dispatched": False})
            self.assertEqual((res["ok"], res["outcome"]), (False, "blocked_by_dialog"))

            # Title cleared + .als mtime did NOT advance -> timeout_outcome_unknown (ok=False).
            res = win32.save_set(als_path=str(als),
                                 runner=lambda args, t: {"ok": True, "outcome": "saved_title_cleared", "dispatched": True})
            self.assertEqual((res["ok"], res["outcome"], res["als_mtime_changed"]), (False, "timeout_outcome_unknown", False))

            # Title cleared + .als mtime advanced -> saved_verified (ok=True).
            def touch_and_save(args, t):
                self.assertEqual(args, ["save", "5000", "MySong"])
                st = als.stat()
                os.utime(als, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
                return {"ok": True, "outcome": "saved_title_cleared", "dispatched": True}

            res = win32.save_set(als_path=str(als), set_generation="gen-1", read_generation=lambda: "gen-1",
                                 runner=touch_and_save)
            self.assertEqual((res["ok"], res["outcome"], res["als_mtime_changed"]), (True, "saved_verified", True))

    def test_force_save_checks_generation_and_preserves_helper_refusals(self):
        from lib import win32
        runner = Mock()
        result = win32.save_set(force=True, set_generation="old", read_generation=lambda: "new", runner=runner)
        runner.assert_not_called()
        self.assertEqual((result["outcome"], result["dispatched"]), ("wrong_set", False))

        for outcome in ("blocked_by_dialog", "modifiers_active", "needs_save_as", "wrong_set"):
            with self.subTest(outcome=outcome):
                refusal = {"ok": False, "outcome": outcome, "dispatched": False}
                runner = Mock(return_value=refusal)
                self.assertEqual(win32.save_set(force=True, expected_set="MySong", runner=runner), refusal)
                runner.assert_called_once_with(["save-force", "5000", "MySong"], 10.0)

    def test_force_save_verifies_delayed_mtime_or_reports_uncertainty(self):
        from lib import win32
        als = Path(self.enterContext(tempfile.TemporaryDirectory())) / "MySong.als"
        als.write_bytes(b"before")
        unverified = {"ok": True, "outcome": "dispatched_unverified", "dispatched": True, "dirty_before": False}
        runner = Mock(side_effect=lambda args, timeout: unverified.copy())
        self.assertEqual(win32.save_set(force=True, runner=runner), unverified)
        runner.assert_called_once_with(["save-force", "5000"], 10.0)

        with patch.object(win32, "monotonic", side_effect=[10.0, 10.25]):
            result = win32.save_set(force=True, als_path=str(als), wait_ms=200, runner=runner)
        self.assertEqual((result["ok"], result["outcome"], result["als_mtime_changed"], result["dispatched"]),
                         (False, "timeout_outcome_unknown", False, True))
        runner.assert_called_with(["save-force", "200", "MySong"], 10.0)

        before = als.stat()
        waits = []

        def finish_save(delay):
            waits.append(delay)
            if len(waits) == 1:
                als.unlink()  # Live may replace the file rather than rewrite it in-place.
            else:
                als.write_bytes(b"after")
                os.utime(als, ns=(before.st_atime_ns, before.st_mtime_ns + 1_000_000_000))

        with (patch.object(win32, "monotonic", side_effect=[10.0, 10.01, 10.06, 10.11]),
              patch.object(win32, "sleep", side_effect=finish_save)):
            result = win32.save_set(force=True, als_path=str(als), runner=runner)
        self.assertEqual(waits, [0.05, 0.05])
        self.assertEqual((result["ok"], result["outcome"], result["als_mtime_changed"], result["dirty_before"]),
                         (True, "saved_verified", True, False))

    def test_create_set_copies_template_and_refuses_overwrite(self):
        from lib import setup as setup_lib
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            template = root / "DefaultLiveSet.als"
            template.write_bytes(b"fake-als-template")
            dest = root / "Fresh Project" / "Fresh.als"
            project_info = dest.parent / "Ableton Project Info"
            launched = []

            def launch(cmd, **kw):
                self.assertTrue((project_info / "AProject.ico").is_file())
                launched.append(cmd)

            res = setup_lib.create_set(
                str(dest), template_path=str(template), open_in_live=True,
                launcher="/bin/true", runner=launch,
            )
            self.assertEqual((res["created"], res["launched"]), (True, True))
            self.assertEqual(dest.read_bytes(), b"fake-als-template")
            self.assertEqual(launched[0][-1], str(dest.resolve()))
            icon, = project_info.iterdir()
            self.assertEqual(icon.name, "AProject.ico")
            data = icon.read_bytes()
            self.assertEqual(struct.unpack_from("<HHHBBBBHHII", data), (0, 1, 1, 1, 1, 0, 0, 1, 32, 48, 22))
            self.assertEqual(len(data), 70)
            with self.assertRaisesRegex(ValueError, "Refusing to overwrite"):
                setup_lib.create_set(str(dest), template_path=str(template), open_in_live=False)

    def test_create_set_preserves_existing_project_info_and_recovers_from_conflict(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        template = root / "DefaultLiveSet.als"
        template.write_bytes(b"template")
        dest = root / "Existing Project" / "New.als"
        dest.parent.mkdir()
        project_info = dest.parent / "Ableton Project Info"
        project_info.write_bytes(b"unrelated file")
        runner = Mock()
        args = {"template_path": str(template), "open_in_live": False, "runner": runner}
        with self.assertRaises(FileExistsError):
            setup.create_set(str(dest), **args)
        self.assertFalse(dest.exists())
        self.assertEqual(project_info.read_bytes(), b"unrelated file")
        project_info.unlink()
        project_info.mkdir()
        icon = project_info / "AProject.ico"
        icon.write_bytes(b"existing icon")
        self.assertTrue(setup.create_set(str(dest), **args)["created"])
        self.assertEqual(list(project_info.iterdir()), [icon])
        self.assertEqual(icon.read_bytes(), b"existing icon")
        runner.assert_not_called()

    def test_find_default_template_prefers_user_library_over_builtin(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        builtin = root / "drive_c/ProgramData/Ableton/Live 12 Suite/Resources/Builtin/Templates/DefaultLiveSet.als"
        builtin.parent.mkdir(parents=True)
        builtin.write_bytes(b"builtin-12.1")
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("ABLETON_TEMPLATE_ALS", None)
            with patch.object(setup.sys, "platform", "linux"):
                self.assertEqual(setup.find_default_template(wine_prefix=root), builtin)
                user_tpl = root / "drive_c/users/fin/Documents/Ableton/User Library/Templates/DefaultLiveSet.als"
                user_tpl.parent.mkdir(parents=True)
                user_tpl.write_bytes(b"user-12.4.17")
                self.assertEqual(setup.find_default_template(wine_prefix=root), user_tpl)

    def test_compare_audio_loudness_matched_deltas_and_groove_grid(self):
        import math
        import wave
        from array import array
        from lib.audio import compare_audio

        def write_pulse_wav(path, gain):
            frames = 48_000 * 2
            buf = array("h")
            for i in range(frames):
                t = i / 48_000.0
                # 120 BPM quarter-note pulse at 55 Hz + 440 Hz
                beat_phase = (t * 2.0) % 1.0
                env = 1.0 if beat_phase < 0.25 else 0.1
                v = int(32767 * gain * env * (0.7 * math.sin(2 * math.pi * 55 * t) + 0.3 * math.sin(2 * math.pi * 440 * t)))
                buf.append(v)
                buf.append(v)
            with wave.open(str(path), "wb") as w:
                w.setparams((2, 2, 48_000, 0, "NONE", "not compressed"))
                w.writeframes(buf.tobytes())

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            wav_a = root / "target.wav"
            wav_b = root / "ref.wav"
            write_pulse_wav(wav_a, 0.25)
            write_pulse_wav(wav_b, 0.50)
            res = compare_audio(str(wav_a), str(wav_b), bpm=120)
            # target is ~6 dB quieter than ref, so loudness-matched band deltas should be ~0 dB!
            self.assertLess(res["deltas"]["lufs_integrated"], -5.0)
            self.assertAlmostEqual(res["deltas"]["loudness_matched_bands_db"]["20-60"], 0.0, delta=0.5)
            self.assertGreater(res["groove"]["correlation"], 0.99)

    def test_one_shot_clip_create_clear_arrangement_and_meters(self):
        from remote_script.Ableton_MCP.operations import Operations
        track = FakeTrack("Bass", midi=True, slots=[FakeClipSlot(), FakeClipSlot()])
        track.output_meter_left, track.output_meter_right, track.output_meter_level = 0.42, 0.38, 0.42
        ret = FakeTrack("A-Delay", midi=False)
        master = FakeTrack("Main", midi=False)
        undo = []
        song = FakeSong(track, ret, master, undo)
        ops = Operations(FakeLive().live, lambda: song)
        ops.refresh_song()

        created = ops.dispatch("edit_clip", {
            "action": "create", "track_index": 0, "clip_index": 0, "length": 8.0,
            "name": "OneShot", "color_index": 17,
            "notes": [{"pitch": 41, "start_time": 0.0, "duration": 0.5, "velocity": 100}],
        })
        self.assertEqual((created["name"], created["note_count"], track.clip_slots[0].clip.color_index), ("OneShot", 1, 17))
        ops.dispatch("arrange_clip", {"track_index": 0, "clip_index": 0, "time": 0.0})
        self.assertEqual(len(track.arrangement_clips), 1)
        cleared = ops.dispatch("clear_arrangement", {})
        self.assertEqual((cleared["deleted_clips"], len(track.arrangement_clips)), (1, 0))
        meters = ops.dispatch("read_meters", {"track_indices": [0], "include_returns": True, "include_master": True})
        self.assertEqual(len(meters["meters"]), 3)
        self.assertAlmostEqual(meters["meters"][0]["peak_left"] if "peak_left" in meters["meters"][0] else meters["meters"][0]["left"], 0.42)

    def test_open_live_and_close_live_guards(self):
        from lib.setup import close_live, open_live
        launched = []
        pings = iter([{"ok": False, "error": "booting"}, {"ok": True, "live_version": "12.4.17", "set_generation": "gen1"}])
        res = open_live(
            wait_for_bridge=True, timeout_seconds=5, launcher="/usr/bin/fake-ableton",
            runner=lambda cmd, **kw: launched.append(cmd),
            ping_fn=lambda port: next(pings),
        )
        self.assertEqual(launched, [["/usr/bin/fake-ableton"]])
        self.assertTrue(res["launched"])
        self.assertTrue(res["bridge_ready"])
        self.assertEqual(res["bridge"]["set_generation"], "gen1")

        # Already closed is a clean no-op
        self.assertEqual(close_live(running_fn=lambda: False)["outcome"], "already_closed")

        # Dirty set refuses without force or save_first
        dirty_res = close_live(
            running_fn=lambda: True,
            status_fn=lambda: {"ok": True, "dirty": True, "set_name": "Demo", "title": "Demo* - Ableton Live 12 Suite"},
            close_fn=lambda: {"dispatched": True, "method": "fake"},
        )
        self.assertFalse(dirty_res["ok"])
        self.assertEqual(dirty_res["outcome"], "dirty_unsaved")

        # save_first + clean exit succeeds
        states = iter([True, True, False])
        saved = []
        closed = []
        ok_res = close_live(
            save_first=True,
            wait_seconds=2,
            running_fn=lambda: next(states),
            save_fn=lambda **kw: saved.append(kw) or {"ok": True, "outcome": "saved_verified"},
            status_fn=lambda: {"ok": True, "dirty": False, "enabled": True, "popup_blocking": False, "modal_dialogs": []},
            close_fn=lambda: closed.append(True) or {"dispatched": True, "method": "fake"},
        )
        self.assertTrue(ok_res["ok"])
        self.assertEqual(ok_res["outcome"], "closed")
        self.assertEqual(len(saved), 1)
        self.assertEqual(len(closed), 1)


class SyntaxTests(unittest.TestCase):
    def test_python_311_syntax_and_compile(self):
        with tempfile.TemporaryDirectory() as directory:
            for i, path in enumerate([*(REMOTE_SCRIPT / "Ableton_MCP").glob("*.py"),
                                      *(ROOT / "lib").glob("*.py"), MCP, ROOT / "bin/push1-pimp", Path(__file__)]):
                with self.subTest(path=path):
                    ast.parse(path.read_text(), filename=str(path), feature_version=(3, 11))
                    py_compile.compile(str(path), cfile=str(Path(directory) / f"{i}.pyc"), doraise=True)


if __name__ == "__main__":
    unittest.main()
