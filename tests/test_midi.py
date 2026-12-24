import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from lib import midi

LAUNCH = "2026-01-01T10:00:00.000001: info: Started: Live 12.0.1 Build: example"
LIVE_PORTS = [
    " Port    Client name                      Port name",
    " 23:0    Ableton Push                     Ableton Push Live Port",
    " 23:1    Ableton Push                     Ableton Push User Port",
    " 51:0    Other Controller                Not an Ableton Push Live Port",
]


def row(number, script="None", input_port="None", output_port="None"):
    return f'  MidiRemoteScript {number} [Control Surface="{script}" Input="{input_port}" Output="{output_port}"]'


class MidiDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.log = Path(directory) / "Log.txt"

    def write_log(self, *lines):
        self.log.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def test_duplicate_push_slots_and_recovery(self):
        primary = row(4, "Push", "Ableton Push", "Ableton Push")
        for user_in, user_out in [("MIDIIN2 (Ableton Push) #2", "MIDIOUT2 (Ableton Push) #2"),
                                  ("Ableton Push User Port", "Ableton Push User Port")]:
            with self.subTest(user_in=user_in):
                self.write_log(LAUNCH, row(1), row(2), row(3, "Push", user_in, user_out), primary,
                               row(5), row(6), row(7), primary)
                with patch.object(midi.sys, "platform", "darwin"):
                    report = midi.diagnose_midi(log_path=self.log)
                    warning, = report["warnings"]
                    self.assertEqual(warning["slots"], [2, 3])
                    self.assertIn("User Port", warning["message"])
                    self.assertIn("clear the duplicate User Port row(s) (3)", warning["next_step"])
                    self.assertIn("Live Port row (4) to None and back to Push", warning["next_step"])
                    self.assertEqual(len(report["log"]["slots"]), 7)
                    self.assertEqual(report["log"]["slots"][2], {
                        "slot": 2, "script_name": "Push", "input_port": user_in, "output_port": user_out,
                    })
                    with self.log.open("a", encoding="utf-8") as stream:
                        stream.write(row(3) + "\n")
                    self.assertEqual(midi.diagnose_midi(log_path=self.log)["warnings"], [])

    def test_generic_duplicate_surface_warns_without_presuming_a_collision(self):
        self.write_log(row(1, "Controller", "Port A", "Port A"), row(2, "Controller", "Port B", "Port B"))
        with patch.object(midi.sys, "platform", "win32"):
            warning, = midi.diagnose_midi(log_path=self.log)["warnings"]
        self.assertEqual(warning["slots"], [0, 1])
        self.assertNotIn("collide", warning["message"])

    def test_latest_launch_and_timestamped_handshake_events(self):
        def event(second, message):
            return f"2026-01-01T10:00:{second:02}.123456: info: Python: INFO:Push.push:12 - {message}"

        messages = ["Push script loaded", "Handshake succeded with firmware version 1.16!",
                    "Handshake failed, performing harakiri!", "Performing harakiri!", "Push script unloaded",
                    "Handshake succeeded"]
        self.write_log(row(2, "Push"), event(0, "Handshake failed"), LAUNCH, row(1, "Push"),
                       *(event(i, text) for i, text in enumerate(messages, 1)),
                       "2026-01-01T10:00:07.123456: info: Network: Handshake failed")
        with patch.object(midi.sys, "platform", "darwin"):
            report = midi.diagnose_midi(log_path=self.log)
        self.assertEqual([row["slot"] for row in report["log"]["slots"]], [0])
        self.assertEqual(report["warnings"], [])
        events = report["log"]["events"]
        self.assertEqual([event["type"] for event in events], [
            "script_loaded", "handshake_succeeded", "handshake_failed", "handshake_failed", "script_unloaded",
            "handshake_succeeded",
        ])
        self.assertEqual(events[2]["timestamp"], "2026-01-01T10:00:03.123456")
        self.assertIn("harakiri", events[2]["message"])

    def test_missing_log_and_non_linux_skip_alsa(self):
        for platform in ("darwin", "win32"):
            with self.subTest(platform=platform), patch.object(midi.sys, "platform", platform), \
                    patch.object(midi, "_run_alsa") as alsa:
                report = midi.diagnose_midi(0, log_path=self.log)
                alsa.assert_not_called()
                self.assertEqual(report["log"]["status"], "missing")
                self.assertEqual(report["alsa"]["status"], "skipped")
                self.assertEqual(report["brightness"]["status"], "skipped")

    def test_linux_midi_summaries_and_brightness_sysex(self):
        def run(args, **kwargs):
            output = {"aconnect": "client 23: 'Ableton Push'\n", "amidi": "Dir Device Name\n"}
            stdout = "\n".join(LIVE_PORTS) if args == ["aseqsend", "-l"] else output.get(args[0], "")
            return subprocess.CompletedProcess(args, 0, stdout=stdout, stderr="")

        with patch.object(midi.sys, "platform", "linux"), patch.object(midi.shutil, "which", side_effect=str), \
                patch.object(midi.subprocess, "run", side_effect=run) as runner:
            for brightness, byte in [(0, "00"), (10, "0A"), (127, "7F")]:
                with self.subTest(brightness=brightness):
                    report = midi.diagnose_midi(brightness, log_path=self.log)
                    self.assertEqual(report["alsa"]["aconnect"]["lines"], ["client 23: 'Ableton Push'"])
                    self.assertEqual(report["alsa"]["amidi"]["lines"], ["Dir Device Name"])
                    sysex = f"F0 47 7F 15 7C 00 01 {byte} F7"
                    self.assertEqual(report["brightness"], {"status": "sent", "value": brightness,
                                                           "port": "23:0", "sysex": sysex})
                    runner.assert_called_with(["aseqsend", "-p", "23:0", sysex], capture_output=True, text=True,
                                              errors="replace", timeout=5, check=False)

    def test_missing_or_ambiguous_live_port_does_not_send(self):
        for lines in (LIVE_PORTS[2:], LIVE_PORTS + [" 30:0    Ableton Push    Ableton Push Live Port"]):
            with self.subTest(lines=lines), patch.object(midi.sys, "platform", "linux"), \
                    patch.object(midi, "_run_alsa", return_value={"status": "ok", "lines": lines}) as alsa:
                report = midi.diagnose_midi(64, log_path=self.log)
                self.assertEqual(alsa.call_count, 3)
                alsa.assert_called_with("aseqsend", "-l")
                self.assertEqual(report["brightness"]["status"], "skipped")

    def test_linux_missing_command_and_timeout_do_not_hide_log_diagnostics(self):
        self.write_log(row(5, "Controller"))
        timeout = subprocess.TimeoutExpired(["amidi", "-l"], 5)
        which = Mock(side_effect=lambda command: "amidi" if command == "amidi" else None)
        with patch.object(midi.sys, "platform", "linux"), patch.object(midi.shutil, "which", which), \
                patch.object(midi.subprocess, "run", side_effect=timeout) as runner:
            report = midi.diagnose_midi(64, log_path=self.log)
        runner.assert_called_once()
        self.assertEqual(report["log"]["status"], "parsed")
        self.assertEqual(report["alsa"]["aconnect"]["status"], "unavailable")
        self.assertEqual(report["alsa"]["amidi"]["status"], "error")
        self.assertEqual(report["brightness"]["status"], "unavailable")

    def test_failed_send_does_not_claim_brightness_changed(self):
        outcomes = [{"status": "ok", "lines": []}] * 2 + [{"status": "ok", "lines": LIVE_PORTS},
                                                        {"status": "error", "error": "Port disconnected"}]
        with patch.object(midi.sys, "platform", "linux"), patch.object(midi, "_run_alsa", side_effect=outcomes):
            report = midi.diagnose_midi(64, log_path=self.log)
        self.assertEqual(report["brightness"]["status"], "error")
        self.assertEqual(report["brightness"]["error"], "Port disconnected")

    def test_invalid_brightness_is_rejected_before_probing(self):
        with patch.object(midi, "discover_paths") as discover:
            for value in (-1, 128, True, "64", 64.0):
                with self.subTest(value=value), self.assertRaisesRegex(ValueError, "must be an integer"):
                    midi.diagnose_midi(value)
        discover.assert_not_called()
