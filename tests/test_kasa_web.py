import json
import os
import sys
import tempfile
import unittest
from unittest import mock

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

import KasaControl
import Main
import Server


class TestKasaSettingsAndWebUI(unittest.TestCase):
    def test_save_and_load_kasa_settings_persistence(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            settings_path = os.path.join(tmpdir, "kasa_settings.json")

            # Neexistující soubor -> vrátí výchozí prahy
            loaded, resolved = KasaControl.load_kasa_settings(settings_path=settings_path)
            self.assertEqual(resolved, settings_path)
            self.assertEqual(loaded["high_temp_threshold"], 80.0)
            self.assertEqual(loaded["low_temp_threshold"], 70.0)

            # Uložení nových prahů a znovunačtení (simulace restartu)
            saved, _ = KasaControl.save_kasa_settings(84.5, 68.0, settings_path=settings_path)
            self.assertEqual(saved, {"high_temp_threshold": 84.5, "low_temp_threshold": 68.0})
            self.assertTrue(os.path.isfile(settings_path))

            reloaded, _ = KasaControl.load_kasa_settings(settings_path=settings_path)
            self.assertEqual(reloaded, {"high_temp_threshold": 84.5, "low_temp_threshold": 68.0})

            # Neplatné kombinace musí selhat
            with self.assertRaises(ValueError):
                KasaControl.save_kasa_settings(70.0, 70.0, settings_path=settings_path)
            with self.assertRaises(ValueError):
                KasaControl.save_kasa_settings(65.0, 75.0, settings_path=settings_path)
            with self.assertRaises(ValueError):
                KasaControl.save_kasa_settings(150.0, 70.0, settings_path=settings_path)

    def test_controller_enable_disable_and_live_thresholds(self):
        ctrl = KasaControl.KasaThermostatController(
            config_path="/nonexistent/kasa.json",
            high_temp_threshold=80.0,
            low_temp_threshold=70.0,
            start_worker=False,
            enabled=True,
        )
        self.assertTrue(ctrl.enabled)
        self.assertEqual(ctrl.update_for_temperature(85.0), 30.0)

        # Deaktivace zabrání dalším změnám
        ctrl.set_enabled(False)
        self.assertFalse(ctrl.enabled)
        self.assertIsNone(ctrl.update_for_temperature(60.0))
        self.assertIsNone(ctrl.update_for_temperature(90.0))

        # Změna prahů za běhu + opětovná aktivace
        ctrl.set_thresholds(76.0, 66.0)
        ctrl.set_enabled(True)
        self.assertEqual(ctrl.update_for_temperature(77.0), 30.0)
        self.assertEqual(ctrl.update_for_temperature(65.0), 5.0)

    def test_web_api_toggle_thresholds_and_restart_behavior(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            settings_path = os.path.join(tmpdir, "kasa_settings.json")
            fake_gpio = mock.MagicMock()

            with mock.patch.object(Main, "GPIO", fake_gpio):
                with mock.patch.object(Main, "KASA_CONFIG_PATH", "/nonexistent/kasa.json"):
                    with mock.patch.object(Main, "KASA_SETTINGS_PATH", settings_path):
                        Main._stop_event.clear()
                        Main.init_shared_state()
                        try:
                            # Napojíme Server na sdílený stav z Main
                            fake_sensor = mock.MagicMock()
                            fake_sensor.get_temperature.return_value = 72.5
                            Server.sensor = fake_sensor
                            Server.server_history = Main.history
                            Server.server_maxTemp = Main.maxTemp
                            Server.server_averageTemp = Main.averageTemp
                            Server.server_temp_warn = Main.temp_warn
                            Server.server_kasa_state = Main.kasa_state
                            Server.server_kasa_settings_path = settings_path

                            client = Server.app.test_client()

                            # 1) Výchozí stav po startu: Kasa ZAPNUTO (toggle switch), prahy 80 / 70 předvyplněny v inputech
                            resp_home = client.get("/")
                            self.assertEqual(resp_home.status_code, 200)
                            html = resp_home.get_data(as_text=True)
                            self.assertIn("Nastaveni", html)
                            self.assertIn('class="kasa-panel hidden" id="kasa-panel"', html)
                            self.assertIn('id="kasa-toggle-input"', html)
                            self.assertIn('class="kasa-switch"', html)
                            self.assertIn("kasa-high-input", html)
                            self.assertIn("kasa-low-input", html)
                            self.assertIn('value="80.0"', html)
                            self.assertIn('value="70.0"', html)
                            self.assertIn("ZAPNUTO", html)
                            self.assertNotIn("Aktuálně nastaveno", html)

                            resp_api = client.get("/api/kasa")
                            self.assertEqual(resp_api.status_code, 200)
                            self.assertEqual(
                                resp_api.get_json(),
                                {
                                    "enabled": True,
                                    "high_temp_threshold": 80.0,
                                    "low_temp_threshold": 70.0,
                                },
                            )

                            # 2) Přepnutí tlačítka na VYPNUTO -> synchronizace do Main.kasa_controller
                            resp_toggle = client.post("/api/kasa/toggle", json={})
                            self.assertEqual(resp_toggle.status_code, 200)
                            self.assertFalse(resp_toggle.get_json()["enabled"])
                            Main.sync_kasa_state(last_temperature=85.0)
                            self.assertFalse(Main.kasa_controller.enabled)

                            # 3) Neplatné prahy (low >= high) -> HTTP 400
                            resp_bad = client.post(
                                "/api/kasa/thresholds",
                                json={"high_temp_threshold": 70, "low_temp_threshold": 75},
                            )
                            self.assertEqual(resp_bad.status_code, 400)
                            self.assertIn("error", resp_bad.get_json())

                            # 4) Uložení platných prahů -> soubor i sdílený stav i řadič
                            resp_save = client.post(
                                "/api/kasa/thresholds",
                                json={"high_temp_threshold": 82.5, "low_temp_threshold": 67.5},
                            )
                            self.assertEqual(resp_save.status_code, 200)
                            self.assertEqual(resp_save.get_json()["high_temp_threshold"], 82.5)
                            self.assertEqual(resp_save.get_json()["low_temp_threshold"], 67.5)

                            Main.sync_kasa_state()
                            self.assertEqual(Main.kasa_controller.high_temp_threshold, 82.5)
                            self.assertEqual(Main.kasa_controller.low_temp_threshold, 67.5)

                            with open(settings_path, "r", encoding="utf-8") as fh:
                                saved_disk = json.load(fh)
                            self.assertEqual(saved_disk["high_temp_threshold"], 82.5)
                            self.assertEqual(saved_disk["low_temp_threshold"], 67.5)
                        finally:
                            Server.server_kasa_state = None
                            Server.server_kasa_settings_path = None
                            Main.cleanup_system()

                        # 5) Simulace restartu zařízení:
                        #    - uložené prahy (82.5 / 67.5) zůstávají zachovány
                        #    - automatické ovládání Kasa je po restartu opět ZAPNUTO!
                        Main._stop_event.clear()
                        Main.init_shared_state()
                        try:
                            self.assertTrue(Main.kasa_controller.enabled)
                            self.assertTrue(Main.kasa_state["enabled"])
                            self.assertEqual(Main.kasa_controller.high_temp_threshold, 82.5)
                            self.assertEqual(Main.kasa_controller.low_temp_threshold, 67.5)
                            self.assertEqual(Main.kasa_state["high_temp_threshold"], 82.5)
                            self.assertEqual(Main.kasa_state["low_temp_threshold"], 67.5)
                        finally:
                            Server.server_kasa_state = None
                            Server.server_kasa_settings_path = None
                            Main.cleanup_system()


if __name__ == "__main__":
    unittest.main()
