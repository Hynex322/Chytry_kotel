import importlib
import os
import sys
import tempfile
import unittest
from unittest import mock

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

import Main
import Server


class TestTrixieCompatibility(unittest.TestCase):
    def test_shell_scripts_and_systemd_have_lf_and_no_legacy_paths(self):
        for name in ("kotel.sh", "start.sh", "setup_trixie.sh", "kotel.service"):
            path = os.path.join(PROJECT_DIR, name)
            with open(path, "rb") as fh:
                raw = fh.read()
            self.assertNotIn(b"\r\n", raw, f"{name} nesmí obsahovat Windows CRLF konce řádků")
            text = raw.decode("utf-8")
            self.assertNotIn("/home/pi/Desktop", text, f"{name} nesmí odkazovat na Desktop (Lite OS)")
            if name.endswith(".sh"):
                self.assertTrue(text.startswith("#!/usr/bin/env bash\n"), f"{name} musí mít shebang")

        with open(os.path.join(PROJECT_DIR, "setup_trixie.sh"), "r", encoding="utf-8") as fh:
            setup_text = fh.read()
        for expected in (
            "python3-rpi-lgpio",
            "--system-site-packages",
            "python-kasa",
            "safe.directory",
            "dtoverlay=w1-gpio",
            "dtoverlay=pwm,pin=18,func=2",
            "/etc/kotel/kasa_config.json",
            "/etc/systemd/system/kotel.service",
            "systemctl enable kotel.service",
        ):
            self.assertIn(expected, setup_text, f"setup_trixie.sh musí obsahovat '{expected}'")

    def test_reboot_template_has_no_hardcoded_ip(self):
        path = os.path.join(PROJECT_DIR, "templates", "reboot.html")
        with open(path, "r", encoding="utf-8") as fh:
            text = fh.read()
        self.assertNotIn("192.168.", text)
        self.assertIn('fetch("/"', text)

    def test_gpio_modules_do_not_call_setmode_on_import_and_support_reinit(self):
        fake_gpio = mock.MagicMock()
        fake_gpio.BCM = "BCM"
        fake_gpio.OUT = "OUT"
        fake_gpio.IN = "IN"
        fake_gpio.HIGH = 1
        fake_gpio.LOW = 0
        fake_gpio.PUD_DOWN = "PUD_DOWN"
        fake_gpio.getmode.return_value = None

        with mock.patch.dict(sys.modules, {"RPi": mock.MagicMock(GPIO=fake_gpio), "RPi.GPIO": fake_gpio}):
            import Button
            import LedBar
            import Pin
            import Relay
            import ServoControl

            importlib.reload(Pin)
            importlib.reload(Relay)
            importlib.reload(Button)
            importlib.reload(LedBar)
            importlib.reload(ServoControl)

            # Samotný import nesmí sahat na hardware
            fake_gpio.setmode.assert_not_called()
            fake_gpio.PWM.assert_not_called()

            # Po inicializaci se nastaví BCM mód
            p = Pin.Pin(22)
            p.high()
            p.low()
            fake_gpio.setmode.assert_called_with("BCM")

            # Po cleanup() se getmode() vrátí na None a další objekt mód znovu nastaví
            fake_gpio.setmode.reset_mock()
            fake_gpio.getmode.return_value = None
            Relay.Relay(26)
            fake_gpio.setmode.assert_called_with("BCM")

    def test_main_shared_state_does_not_start_worker_before_fork_and_cleans_up(self):
        fake_gpio = mock.MagicMock()
        fake_gpio.BCM = "BCM"
        fake_gpio.OUT = "OUT"
        fake_gpio.IN = "IN"
        fake_gpio.HIGH = 1
        fake_gpio.LOW = 0
        fake_gpio.PUD_DOWN = "PUD_DOWN"
        fake_gpio.getmode.return_value = None

        with mock.patch.object(Main, "GPIO", fake_gpio):
            with mock.patch.object(Main, "KASA_CONFIG_PATH", "/nonexistent/kasa.json"):
                Main._stop_event.clear()
                Main.init_shared_state()
                try:
                    # Kasa worker nesmí běžet před forkováním Flask serveru
                    self.assertIsNotNone(Main.kasa_controller)
                    self.assertIsNone(Main.kasa_controller._worker_thread)
                finally:
                    Main.cleanup_system()
                    fake_gpio.cleanup.assert_called_once()

    def test_server_works_from_different_cwd_and_update_handles_errors(self):
        orig_cwd = os.getcwd()
        with tempfile.TemporaryDirectory() as tmpdir:
            os.chdir(tmpdir)
            try:
                fake_sensor = mock.MagicMock()
                fake_sensor.get_temperature.return_value = 62.34

                Server.sensor = fake_sensor
                Server.server_history = [55.0, 60.0]
                Server.server_maxTemp = mock.MagicMock(value=72.5)
                Server.server_averageTemp = mock.MagicMock(value=58.1)
                Server.server_temp_warn = 85

                client = Server.app.test_client()

                resp = client.get("/")
                self.assertEqual(resp.status_code, 200)
                self.assertIn("62.3", resp.get_data(as_text=True))

                resp_temp = client.get("/temp")
                self.assertEqual(resp_temp.status_code, 200)
                self.assertEqual(resp_temp.get_data(as_text=True), "62.3")

                # /update musí použít safe.directory a nesmí spadnout s HTTP 500 ani při chybě gitu
                fake_proc = mock.MagicMock(returncode=1, stdout="", stderr="fatal: network unreachable")
                with mock.patch.object(Server.subprocess, "run", return_value=fake_proc) as run_mock:
                    resp_upd = client.get("/update")
                    self.assertEqual(resp_upd.status_code, 200)
                    self.assertIn("network unreachable", resp_upd.get_data(as_text=True))
                    called_cmd = run_mock.call_args[0][0]
                    self.assertEqual(called_cmd[0], "git")
                    self.assertTrue(any(arg.startswith("safe.directory=") for arg in called_cmd))
            finally:
                os.chdir(orig_cwd)


if __name__ == "__main__":
    unittest.main()
