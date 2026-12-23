"""Exercise settings inspection and Options.txt edits with disposable Live files."""

import json
import os
import stat
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from lib import setup


class PreferencesTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cfg = self.root / "Preferences.cfg"
        self.options = self.root / "Options.txt"

    def test_read_options_preserves_raw_lines_and_prefers_explicit_directory(self):
        original = b"\xef\xbb\xbf# heading\r\n -_PluginAutoPopulateThreshold=-1 \r\n\r\n; note\r\n // note\r\n-NoFoo"
        self.options.write_bytes(original)
        self.assertEqual(setup.read_options_txt(self.root, cfg_path=self.root / "other/Preferences.cfg"), {
            "path": str(self.options), "exists": True,
            "entries": ["-_PluginAutoPopulateThreshold=-1", "-NoFoo"],
            "raw_lines": ["# heading", " -_PluginAutoPopulateThreshold=-1 ", "", "; note", " // note", "-NoFoo"],
        })
        self.assertEqual(setup.read_options_txt(cfg_path=str(self.cfg))["path"], str(self.options))
        self.assertEqual(self.options.read_bytes(), original)

    def test_platform_discovery_and_no_preferences(self):
        prefix = self.root / "wine"
        roaming = self.root / "AppData/Roaming"
        cases = {
            "linux": prefix / "drive_c/users/example/AppData/Roaming/Ableton/Live 12.1/Preferences",
            "darwin": self.root / "Library/Preferences/Ableton/Live 12.1",
            "win32": roaming / "Ableton/Live 12.1/Preferences",
        }
        with patch.dict(os.environ, {"APPDATA": str(roaming)}, clear=True), patch.object(Path, "home", return_value=self.root):
            for platform, directory in cases.items():
                with self.subTest(platform=platform), patch.object(sys, "platform", platform):
                    wine = prefix if platform == "linux" else self.root / "empty-wine"
                    self.assertEqual(setup.read_options_txt(wine_prefix=wine), {
                        "path": None, "exists": False, "entries": [], "raw_lines": [],
                    })
                    self.assertEqual(setup.configure_options_txt(remove="-Absent", wine_prefix=wine)["status"],
                                     "unchanged")
                    with self.assertRaisesRegex(ValueError, "No Live Preferences directory"):
                        setup.configure_options_txt(add="-New", wine_prefix=wine)
                    directory.mkdir(parents=True)
                    (directory / "Preferences.cfg").touch()
                    (directory / "Options.txt").write_bytes(b"-Discovered\n")
                    self.assertEqual(setup.read_options_txt(wine_prefix=wine)["entries"], ["-Discovered"])
                    report = setup.configure_options_txt(add="-New", wine_prefix=wine, dry_run=True)
                    self.assertEqual(report["path"], str(directory / "Options.txt"))
                    self.assertEqual(report["entries"], ["-Discovered", "-New"])

    def test_create_dry_run_apply_and_no_op(self):
        self.assertEqual(setup.read_options_txt(cfg_path=self.cfg), {
            "path": str(self.options), "exists": False, "entries": [], "raw_lines": [],
        })
        self.assertEqual(setup.configure_options_txt(remove=["-Absent"], cfg_path=self.cfg)["status"], "unchanged")
        preview = setup.configure_options_txt(add="-New", cfg_path=self.cfg, dry_run=True)
        self.assertEqual(preview, {"path": str(self.options), "status": "would_update", "added": ["-New"],
                                   "removed": [], "entries": ["-New"], "backup": None})
        self.assertEqual(list(self.root.iterdir()), [])
        self.assertEqual(setup.configure_options_txt(add="-New", cfg_path=self.cfg), {**preview, "status": "updated"})
        self.assertEqual(self.options.read_bytes(), b"-New\n")
        with patch.object(setup.os, "replace", side_effect=AssertionError("must not replace an unchanged file")):
            self.assertEqual(setup.configure_options_txt(add="-New", cfg_path=self.cfg), {
                **preview, "added": [], "status": "unchanged",
            })
        self.assertEqual(list(self.root.iterdir()), [self.options])

    def test_update_remove_and_append_preserving_comments_format_and_original_backup(self):
        original = (b"\xef\xbb\xbf# -Flag=comment\r\n\r\n  -Flag=old \r\n-Flag=duplicate\r\n"
                    b"-Drop=value\r\n-DropMeToo\r\n; keep \xff\r\n-Retain=some=thing")
        self.options.write_bytes(original)
        self.options.chmod(0o600)
        mode = stat.S_IMODE(self.options.stat().st_mode)
        args = {"add": ["-Flag=old request", "-Flag=new=value", "-Next"],
                "remove": ["-Drop=different value", "-DropMeToo", "-Flag"], "preferences_dir": self.root}
        preview = setup.configure_options_txt(**args, dry_run=True)
        self.assertEqual(preview, {
            "path": str(self.options), "status": "would_update", "added": ["-Flag=new=value", "-Next"],
            "removed": ["-Flag=old", "-Flag=duplicate", "-Drop=value", "-DropMeToo"],
            "entries": ["-Flag=new=value", "-Retain=some=thing", "-Next"], "backup": None,
        })
        self.assertEqual(self.options.read_bytes(), original)
        self.assertEqual(list(self.root.iterdir()), [self.options])

        actual = setup.configure_options_txt(**args)
        backup = Path(actual["backup"])
        self.assertEqual(actual, {**preview, "status": "updated", "backup": str(backup)})
        self.assertRegex(backup.name, r"^Options\.txt\.\d{8}T\d{6}\.\d{6}Z\.bak$")
        self.assertEqual(backup.read_bytes(), original)
        self.assertEqual(self.options.read_bytes(), b"\xef\xbb\xbf# -Flag=comment\r\n\r\n  -Flag=new=value \r\n"
                                                   b"; keep \xff\r\n-Retain=some=thing\r\n-Next\r\n")
        self.assertEqual(stat.S_IMODE(self.options.stat().st_mode), mode)
        self.assertEqual(setup.configure_options_txt(**args)["status"], "unchanged")
        self.assertEqual(set(self.root.iterdir()), {self.options, backup})

    def test_removal_only_and_no_final_newline(self):
        self.options.write_bytes(b"-KeepExactSuffix\r-Remove\r-Value=before")
        report = setup.configure_options_txt(add="-Value=after", remove=["-KeepExact", "-Remove"], cfg_path=self.cfg)
        self.assertEqual(report["entries"], ["-KeepExactSuffix", "-Value=after"])
        self.assertEqual(self.options.read_bytes(), b"-KeepExactSuffix\r-Value=after")
        report = setup.configure_options_txt(remove=["-KeepExactSuffix", "-Value"], cfg_path=self.cfg)
        self.assertEqual(report["entries"], [])
        self.assertEqual(self.options.read_bytes(), b"")

    def test_invalid_options_never_write(self):
        for invalid in ("-One\n-Two", "-One\r", "-One\0", "\ufeff-One", "# note", "   ", "=value", [False]):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                setup.configure_options_txt(add=invalid, cfg_path=self.cfg)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_replace_failure_preserves_original_backup_and_cleans_staging_file(self):
        self.options.write_bytes(b"-Old\n")
        with patch.object(setup.os, "replace", side_effect=PermissionError("file in use")):
            with self.assertRaisesRegex(OSError, "backup is at.*file in use"):
                setup.configure_options_txt(add="-New", cfg_path=self.cfg)
        backup, = self.root.glob("Options.txt.*.bak")
        self.assertEqual(self.options.read_bytes(), b"-Old\n")
        self.assertEqual(backup.read_bytes(), b"-Old\n")
        self.assertEqual(set(self.root.iterdir()), {self.options, backup})

    def test_backup_failure_keeps_original_and_does_not_replace(self):
        self.options.write_bytes(b"-Old\n")
        # TemporaryDirectory cleanup also uses os.open, so let that through.
        real_open = os.open

        def reject_backup(path, *args, **kwargs):
            if str(path).endswith(".bak"):
                raise PermissionError("cannot create backup")
            return real_open(path, *args, **kwargs)

        with (patch.object(setup.os, "open", side_effect=reject_backup),
              patch.object(setup.os, "replace", side_effect=AssertionError("must not replace without a backup")),
              self.assertRaisesRegex(OSError, "create backup")):
            setup.configure_options_txt(add="-New", cfg_path=self.cfg)
        self.assertEqual(self.options.read_bytes(), b"-Old\n")
        self.assertEqual(list(self.root.iterdir()), [self.options])

    def test_concurrent_edit_is_not_replaced(self):
        self.options.write_bytes(b"-Original\n")
        read = setup._read_optional_bytes

        def concurrent_read(path):
            if current_read.call_count == 2:
                path.write_bytes(b"-Concurrent\n")
            return read(path)

        with patch.object(setup, "_read_optional_bytes", side_effect=concurrent_read) as current_read:
            with self.assertRaisesRegex(ValueError, "changed during setup"):
                setup.configure_options_txt(add="-New", cfg_path=self.cfg)
        backup, = self.root.glob("Options.txt.*.bak")
        self.assertEqual(backup.read_bytes(), b"-Original\n")
        self.assertEqual(self.options.read_bytes(), b"-Concurrent\n")

    def test_inspect_settings_includes_recent_audio_and_vst3_scan_lines_without_writing(self):
        slots = [(setup.SCRIPT_NAME, "MIDI In", "MIDI Out")] + [("None", "None", "None")] * 6
        self.cfg.write_bytes(b"\0\x01" + setup.MARKER + b"\x88\0" + b"".join(
            struct.pack("<I", len(value)) + value.encode("utf-16le") for slot in slots for value in slot
        ) + b"\x02\0\0\0")
        self.options.write_bytes(b"# settings\n-Enabled\n")
        log = self.root / "Log.txt"
        audio = ["2026-01-01T01:02:03: info: Audio In Out: Driver Type: ASIO",
                 "2026-01-01T01:02:03: info: Audio In Out: Sample Rate: 48000",
                 "2026-01-01T01:02:03: info: Audio In Out: Output Buffer Size: 512 samples"]
        plugins = ["info: scanning VST3 system folder", "info: VST3: custom scan path disabled"]
        log.write_bytes("\n".join(["Sample Rate: 44100"] * 12 + ["VST3 folder: old"] * 12 +
                                  audio + plugins + ["Loading Example.vst3", "VST2 folder: ignored", "ordinary line"])
                        .encode("utf-8"))
        scripts = self.root / "Remote Scripts"
        with patch.object(setup, "is_live_running", return_value=False), \
                patch.object(setup, "_bridge_ping", side_effect=AssertionError("must not contact bridge")):
            result = setup.inspect_settings(cfg_path=self.cfg, remote_scripts_dirs=[scripts])
        self.assertEqual(result["paths"]["log_txt"], str(log))
        self.assertEqual(result["paths"]["preferences_cfg"], str(self.cfg))
        self.assertIs(result["live_running"], False)
        self.assertEqual(result["control_surface"]["status"], "parsed")
        self.assertEqual(len(result["control_surface"]["slots"]), 7)
        self.assertEqual(result["control_surface"]["slots"][0], {
            "slot": 0, "script_name": setup.SCRIPT_NAME, "input_port": "MIDI In", "output_port": "MIDI Out",
        })
        self.assertEqual(result["symlinks"], [{"path": str(scripts / setup.SCRIPT_NAME),
                                              "status": "missing", "target": None}])
        self.assertEqual(result["options_txt"], setup.read_options_txt(cfg_path=self.cfg))
        self.assertEqual(result["log"], {"audio_lines": ["Sample Rate: 44100"] * 7 + audio,
                                         "plugin_lines": ["VST3 folder: old"] * 8 + plugins})
        self.assertEqual(set(self.root.iterdir()), {self.cfg, self.options, log})
        json.dumps(result)

    def test_inspect_settings_reports_unavailable_files_separately(self):
        self.cfg.write_bytes(b"unrecognized settings")
        log = self.root / "missing.log"
        self.options.mkdir()
        with patch.object(setup, "is_live_running", return_value=None):
            report = setup.inspect_settings(cfg_path=self.cfg, log_path=log, remote_scripts_dirs=[])
        self.assertEqual(report["control_surface"]["status"], "error")
        self.assertIsNone(report["live_running"])
        self.assertEqual(report["options_txt"]["path"], str(self.options))
        self.assertIn("error", report["options_txt"])
        self.assertEqual(report["log"]["audio_lines"], [])
        self.assertEqual(report["log"]["plugin_lines"], [])
        self.assertIn("error", report["log"])
