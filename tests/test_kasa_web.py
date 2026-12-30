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
    def test_save_and_load_four_thresholds_and_device_switches(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            settings_path = os.path.join(tmpdir, "kasa_settings.json")

            # Neexistující soubor -> vrátí 4 výchozí prahy a všech 5 přepínačů zapnutých
            loaded, resolved = KasaControl.load_kasa_settings(settings_path=settings_path)
            self.assertEqual(resolved, settings_path)
            self.assertEqual(loaded["low_temp_threshold"], 50.0)
            self.assertEqual(loaded["low_middle_temp_threshold"], 60.0)
            self.assertEqual(loaded["high_middle_temp_threshold"], 70.0)
            self.assertEqual(loaded["high_temp_threshold"], 80.0)
            self.assertEqual(
                loaded["device_switches"],
                {
                    "Termostat u Kuby": True,
                    "Termostat ložnice": True,
                    "Termostat koupelna patro": True,
                    "Term.pracovna": True,
                    "Hynkův pokoj": True,
                },
            )

            # Uložení nových prahů i vypnutí vybraných hlavic a znovunačtení
            switches = {
                "Termostat u Kuby": False,
                "Termostat ložnice": False,
                "Termostat koupelna patro": True,
                "Term.pracovna": True,
                "Hynkův pokoj": False,
            }
            saved, _ = KasaControl.save_kasa_settings(
                48.0,
                58.5,
                69.5,
                82.0,
                device_switches=switches,
                settings_path=settings_path,
            )
            self.assertEqual(saved["low_temp_threshold"], 48.0)
            self.assertEqual(saved["low_middle_temp_threshold"], 58.5)
            self.assertEqual(saved["high_middle_temp_threshold"], 69.5)
            self.assertEqual(saved["high_temp_threshold"], 82.0)
            self.assertEqual(saved["device_switches"], switches)

            reloaded, _ = KasaControl.load_kasa_settings(settings_path=settings_path)
            self.assertEqual(reloaded, saved)

            # Zpětná kompatibilita se starším 2prahovým JSON souborem
            legacy_path = os.path.join(tmpdir, "legacy.json")
            with open(legacy_path, "w", encoding="utf-8") as fh:
                json.dump({"low_temp_threshold": 55.0, "high_temp_threshold": 85.0}, fh)
            migrated, _ = KasaControl.load_kasa_settings(settings_path=legacy_path)
            self.assertTrue(
                migrated["low_temp_threshold"]
                < migrated["low_middle_temp_threshold"]
                < migrated["high_middle_temp_threshold"]
                < migrated["high_temp_threshold"]
            )
            self.assertTrue(all(migrated["device_switches"].values()))

            # Neplatné pořadí prahů musí selhat
            with self.assertRaises(ValueError):
                KasaControl.save_kasa_settings(60, 60, 70, 80, settings_path=settings_path)
            with self.assertRaises(ValueError):
                KasaControl.save_kasa_settings(50, 72, 70, 80, settings_path=settings_path)
            with self.assertRaises(ValueError):
                KasaControl.save_kasa_settings(50, 60, 70, 150, settings_path=settings_path)

    def test_controller_enable_disable_and_live_threshold_updates(self):
        ctrl = KasaControl.KasaThermostatController(
            config_path="/nonexistent/kasa.json",
            low_temp_threshold=50.0,
            low_middle_temp_threshold=60.0,
            high_middle_temp_threshold=70.0,
            high_temp_threshold=80.0,
            start_worker=False,
            enabled=True,
        )
        self.assertTrue(ctrl.enabled)
        self.assertEqual(ctrl.update_for_temperature(85.0), KasaControl.ZONE_OVERHEAT)

        # Deaktivace zabrání dalším změnám
        ctrl.set_enabled(False)
        self.assertFalse(ctrl.enabled)
        self.assertIsNone(ctrl.update_for_temperature(40.0))
        self.assertIsNone(ctrl.update_for_temperature(90.0))

        # Změna prahů za běhu + opětovná aktivace
        ctrl.set_thresholds(45.0, 55.0, 65.0, 75.0)
        ctrl.set_enabled(True)
        self.assertEqual(ctrl.update_for_temperature(76.0), KasaControl.ZONE_OVERHEAT)
        self.assertEqual(ctrl.update_for_temperature(40.0), KasaControl.ZONE_OFF)

    def test_web_api_four_thresholds_device_switches_and_restart_behavior(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            settings_path = os.path.join(tmpdir, "kasa_settings.json")
            fake_gpio = mock.MagicMock()

            with mock.patch.object(Main, "GPIO", fake_gpio):
                with mock.patch.object(Main, "KASA_CONFIG_PATH", "/nonexistent/kasa.json"):
                    with mock.patch.object(Main, "KASA_SETTINGS_PATH", settings_path):
                        Main._stop_event.clear()
                        Main.init_shared_state()
                        try:
                            fake_sensor = mock.MagicMock()
                            fake_sensor.get_temperature.return_value = 65.0
                            Server.sensor = fake_sensor
                            Server.server_history = Main.history
                            Server.server_maxTemp = Main.maxTemp
                            Server.server_averageTemp = Main.averageTemp
                            Server.server_temp_warn = Main.temp_warn
                            Server.server_kasa_state = Main.kasa_state
                            Server.server_kasa_settings_path = settings_path

                            client = Server.app.test_client()

                            # 1) Výchozí stav po startu: Kasa ZAPNUTO, 4 prahy (50/60/70/80) a 4 switche hlavic
                            resp_home = client.get("/")
                            self.assertEqual(resp_home.status_code, 200)
                            html = resp_home.get_data(as_text=True)
                            self.assertIn("Nastaveni", html)
                            self.assertIn('class="kasa-panel hidden" id="kasa-panel"', html)
                            self.assertIn('id="kasa-toggle-input"', html)
                            self.assertIn('id="kasa-low-input"', html)
                            self.assertIn('id="kasa-low-middle-input"', html)
                            self.assertIn('id="kasa-high-middle-input"', html)
                            self.assertIn('id="kasa-high-input"', html)
                            self.assertIn('id="kasa-profiles-toggle-btn"', html)
                            self.assertIn('id="kasa-profiles-panel"', html)
                            self.assertIn('class="kasa-profile-input"', html)
                            for alias in KasaControl.TOGGLEABLE_THERMOSTATS:
                                self.assertIn(f'data-alias="{alias}"', html)
                            for label in ("Kubův pokoj", "Ložnice", "Koupelna patro", "Pracovna", "Hynkův pokoj"):
                                self.assertIn(f">{label}<", html)
                            self.assertNotIn("Aktuálně nastaveno", html)
                            self.assertIn(
                                "Vypnuté hlavice se neovládají, dokud teplota nepřesáhne HIGH (po ochlazení se vrátí jejich původní nastavení).",
                                html,
                            )

                            resp_api = client.get("/api/kasa")
                            self.assertEqual(resp_api.status_code, 200)
                            self.assertEqual(
                                resp_api.get_json(),
                                {
                                    "enabled": True,
                                    "low_temp_threshold": 50.0,
                                    "low_middle_temp_threshold": 60.0,
                                    "high_middle_temp_threshold": 70.0,
                                    "high_temp_threshold": 80.0,
                                    "device_switches": {
                                        "Termostat u Kuby": True,
                                        "Termostat ložnice": True,
                                        "Termostat koupelna patro": True,
                                        "Term.pracovna": True,
                                        "Hynkův pokoj": True,
                                    },
                                    "zone_profiles": KasaControl.get_default_zone_profiles(),
                                    "hub_connected": False,
                                    "hub_error": mock.ANY,
                                    "devices_overview": [],
                                    "devices_updated_at": None,
                                },
                            )

                            # 2) Hlavní přepínač -> VYPNUTO
                            resp_toggle = client.post("/api/kasa/toggle", json={})
                            self.assertEqual(resp_toggle.status_code, 200)
                            self.assertFalse(resp_toggle.get_json()["enabled"])
                            Main.sync_kasa_state(last_temperature=85.0)
                            self.assertFalse(Main.kasa_controller.enabled)

                            # 3) Přepnutí jednotlivých hlavic ("Termostat u Kuby" a "Termostat ložnice" -> vypnuto)
                            resp_dev = client.post(
                                "/api/kasa/device-toggle",
                                json={"alias": "Termostat u Kuby", "enabled": False},
                            )
                            self.assertEqual(resp_dev.status_code, 200)
                            self.assertFalse(resp_dev.get_json()["device_switches"]["Termostat u Kuby"])

                            resp_dev_loz = client.post(
                                "/api/kasa/device-toggle",
                                json={"alias": "Termostat ložnice", "enabled": False},
                            )
                            self.assertEqual(resp_dev_loz.status_code, 200)
                            self.assertFalse(resp_dev_loz.get_json()["device_switches"]["Termostat ložnice"])

                            # Neznámá hlavice -> HTTP 400
                            resp_dev_bad = client.post(
                                "/api/kasa/device-toggle",
                                json={"alias": "Neznámá hlavice", "enabled": False},
                            )
                            self.assertEqual(resp_dev_bad.status_code, 400)

                            Main.sync_kasa_state()
                            self.assertFalse(Main.kasa_controller.device_switches["Termostat u Kuby"])
                            self.assertFalse(Main.kasa_controller.device_switches["Termostat ložnice"])
                            self.assertTrue(Main.kasa_controller.device_switches["Hynkův pokoj"])

                            # 4) Neplatné pořadí prahů -> HTTP 400
                            resp_bad = client.post(
                                "/api/kasa/thresholds",
                                json={
                                    "low_temp_threshold": 55,
                                    "low_middle_temp_threshold": 65,
                                    "high_middle_temp_threshold": 62,
                                    "high_temp_threshold": 80,
                                },
                            )
                            self.assertEqual(resp_bad.status_code, 400)

                            # 5) Uložení 4 platných prahů -> soubor i řadič
                            resp_save = client.post(
                                "/api/kasa/thresholds",
                                json={
                                    "low_temp_threshold": 48.0,
                                    "low_middle_temp_threshold": 58.0,
                                    "high_middle_temp_threshold": 72.0,
                                    "high_temp_threshold": 82.5,
                                },
                            )
                            self.assertEqual(resp_save.status_code, 200)
                            Main.sync_kasa_state()
                            self.assertEqual(Main.kasa_controller.low_temp_threshold, 48.0)
                            self.assertEqual(Main.kasa_controller.low_middle_temp_threshold, 58.0)
                            self.assertEqual(Main.kasa_controller.high_middle_temp_threshold, 72.0)
                            self.assertEqual(Main.kasa_controller.high_temp_threshold, 82.5)

                            # 5b) Neplatný profil -> HTTP 400
                            resp_prof_bad = client.post(
                                "/api/kasa/profiles",
                                json={"zone_profiles": {"low_middle": {"Termostat u Kuby": 35.0}}},
                            )
                            self.assertEqual(resp_prof_bad.status_code, 400)

                            # 5c) Uložení platných profilů -> disk i řadič
                            custom_profiles = KasaControl.get_default_zone_profiles()
                            custom_profiles["low_middle"]["Termostat u Kuby"] = 17.5
                            custom_profiles["middle"]["Hynkův pokoj"] = 23.0
                            custom_profiles["high_middle"]["Term.pracovna"] = 25.5
                            resp_prof_ok = client.post(
                                "/api/kasa/profiles",
                                json={"zone_profiles": custom_profiles},
                            )
                            self.assertEqual(resp_prof_ok.status_code, 200)
                            Main.sync_kasa_state()
                            self.assertEqual(Main.kasa_controller.zone_profiles, custom_profiles)

                            # Změna prahů nesmí přepsat uložené profily
                            resp_save_again = client.post(
                                "/api/kasa/thresholds",
                                json={
                                    "low_temp_threshold": 48.0,
                                    "low_middle_temp_threshold": 58.0,
                                    "high_middle_temp_threshold": 72.0,
                                    "high_temp_threshold": 82.5,
                                },
                            )
                            self.assertEqual(resp_save_again.status_code, 200)
                            self.assertEqual(resp_save_again.get_json()["zone_profiles"], custom_profiles)

                            with open(settings_path, "r", encoding="utf-8") as fh:
                                saved_disk = json.load(fh)
                            self.assertEqual(saved_disk["low_temp_threshold"], 48.0)
                            self.assertEqual(saved_disk["low_middle_temp_threshold"], 58.0)
                            self.assertEqual(saved_disk["high_middle_temp_threshold"], 72.0)
                            self.assertEqual(saved_disk["high_temp_threshold"], 82.5)
                            self.assertFalse(saved_disk["device_switches"]["Termostat u Kuby"])
                            self.assertEqual(saved_disk["zone_profiles"], custom_profiles)
                        finally:
                            Server.server_kasa_state = None
                            Server.server_kasa_settings_path = None
                            Main.cleanup_system()

                        # 6) Simulace restartu zařízení:
                        #    - 4 uložené prahy, přepínače hlavic i profily zůstávají zachovány
                        #    - hlavní automatické ovládání Kasa je po restartu opět ZAPNUTO!
                        Main._stop_event.clear()
                        Main.init_shared_state()
                        try:
                            self.assertTrue(Main.kasa_controller.enabled)
                            self.assertTrue(Main.kasa_state["enabled"])
                            self.assertEqual(Main.kasa_controller.low_temp_threshold, 48.0)
                            self.assertEqual(Main.kasa_controller.low_middle_temp_threshold, 58.0)
                            self.assertEqual(Main.kasa_controller.high_middle_temp_threshold, 72.0)
                            self.assertEqual(Main.kasa_controller.high_temp_threshold, 82.5)
                            self.assertFalse(Main.kasa_controller.device_switches["Termostat u Kuby"])
                            self.assertTrue(Main.kasa_controller.device_switches["Hynkův pokoj"])
                            self.assertEqual(Main.kasa_controller.zone_profiles, custom_profiles)
                        finally:
                            Server.server_kasa_state = None
                            Server.server_kasa_settings_path = None
                            Main.cleanup_system()

    def test_hub_connection_indicator_states_and_api(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            settings_path = os.path.join(tmpdir, "kasa_settings.json")
            fake_gpio = mock.MagicMock()

            with mock.patch.object(Main, "GPIO", fake_gpio):
                with mock.patch.object(Main, "KASA_CONFIG_PATH", "/nonexistent/kasa.json"):
                    with mock.patch.object(Main, "KASA_SETTINGS_PATH", settings_path):
                        Main._stop_event.clear()
                        Main.init_shared_state()
                        try:
                            fake_sensor = mock.MagicMock()
                            fake_sensor.get_temperature.return_value = 60.0
                            Server.sensor = fake_sensor
                            Server.server_history = Main.history
                            Server.server_maxTemp = Main.maxTemp
                            Server.server_averageTemp = Main.averageTemp
                            Server.server_temp_warn = Main.temp_warn
                            Server.server_kasa_state = Main.kasa_state
                            Server.server_kasa_settings_path = settings_path

                            client = Server.app.test_client()

                            # 1) Chybějící konfigurace -> odpojeno (nápadná chyba)
                            resp_home_err = client.get("/")
                            self.assertEqual(resp_home_err.status_code, 200)
                            html_err = resp_home_err.get_data(as_text=True)
                            self.assertIn('id="kasa-hub-indicator"', html_err)
                            self.assertIn('class="kasa-hub-indicator is-disconnected"', html_err)
                            self.assertIn('>⚠ CHYBA: Kasa Hub nepřipojen<', html_err)

                            api_err = client.get("/api/kasa").get_json()
                            self.assertFalse(api_err["hub_connected"])
                            self.assertTrue(api_err["hub_error"])

                            # 2) Simulace úspěšného připojení přes controller + sync_kasa_state
                            with Main.kasa_controller._lock:
                                Main.kasa_controller._hub_connected = True
                                Main.kasa_controller._hub_error = None
                            Main.sync_kasa_state()

                            api_ok = client.get("/api/kasa").get_json()
                            self.assertTrue(api_ok["hub_connected"])
                            self.assertIsNone(api_ok["hub_error"])

                            html_ok = client.get("/").get_data(as_text=True)
                            self.assertIn('class="kasa-hub-indicator is-connected"', html_ok)
                            self.assertNotIn('class="kasa-hub-indicator is-disconnected"', html_ok)
                            self.assertNotIn('>⚠ CHYBA: Kasa Hub nepřipojen<', html_ok)

                            # 3) Neznámý stav (ověřování) -> nenápadný is-unknown
                            Main.kasa_state["hub_connected"] = None
                            Main.kasa_state["hub_error"] = None
                            html_unknown = client.get("/").get_data(as_text=True)
                            self.assertIn('class="kasa-hub-indicator is-unknown"', html_unknown)
                            self.assertNotIn('class="kasa-hub-indicator is-disconnected"', html_unknown)
                        finally:
                            Server.server_kasa_state = None
                            Server.server_kasa_settings_path = None
                            Main.cleanup_system()

    def test_devices_overview_api_and_html_table(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            settings_path = os.path.join(tmpdir, "kasa_settings.json")
            fake_gpio = mock.MagicMock()

            with mock.patch.object(Main, "GPIO", fake_gpio):
                with mock.patch.object(Main, "KASA_CONFIG_PATH", "/nonexistent/kasa.json"):
                    with mock.patch.object(Main, "KASA_SETTINGS_PATH", settings_path):
                        Main._stop_event.clear()
                        Main.init_shared_state()
                        try:
                            fake_sensor = mock.MagicMock()
                            fake_sensor.get_temperature.return_value = 61.5
                            Server.sensor = fake_sensor
                            Server.server_history = Main.history
                            Server.server_maxTemp = Main.maxTemp
                            Server.server_averageTemp = Main.averageTemp
                            Server.server_temp_warn = Main.temp_warn
                            Server.server_kasa_state = Main.kasa_state
                            Server.server_kasa_settings_path = settings_path

                            overview = [
                                {
                                    "alias": "Termostat ložnice",
                                    "device_id": "ID_LOZ",
                                    "kind": "thermostat",
                                    "model": "KE100",
                                    "online": True,
                                    "current_temperature": 19.6,
                                    "target_temperature": 20.5,
                                    "frost_protection_on": False,
                                    "humidity": None,
                                },
                                {
                                    "alias": "Termostat u Kuby",
                                    "device_id": "ID_KUBA",
                                    "kind": "thermostat",
                                    "model": "KE100",
                                    "online": True,
                                    "current_temperature": 17.2,
                                    "target_temperature": 16.0,
                                    "frost_protection_on": True,
                                    "humidity": None,
                                },
                                {
                                    "alias": "Teploměr chodba",
                                    "device_id": "ID_T310",
                                    "kind": "thermometer",
                                    "model": "T310",
                                    "online": True,
                                    "current_temperature": 21.8,
                                    "target_temperature": None,
                                    "frost_protection_on": False,
                                    "humidity": 46.0,
                                },
                            ]
                            Main.kasa_state["devices_overview"] = overview

                            client = Server.app.test_client()
                            api_data = client.get("/api/kasa").get_json()
                            self.assertEqual(len(api_data["devices_overview"]), 3)
                            self.assertEqual(api_data["devices_overview"][0]["current_temperature"], 19.6)
                            self.assertEqual(api_data["devices_overview"][0]["target_temperature"], 20.5)

                            html = client.get("/").get_data(as_text=True)
                            self.assertIn('id="devices-overview-table"', html)
                            self.assertIn('id="thermometers-overview-table"', html)
                            self.assertIn("<h3>Hlavice</h3>", html)
                            self.assertIn("<h3>Teploměry</h3>", html)
                            self.assertIn("Přehled teplot hlavic a teploměrů", html)
                            self.assertIn("Ložnice", html)
                            self.assertIn("19.6 °C", html)
                            self.assertIn("20.5 °C", html)
                            self.assertIn("Kubův pokoj", html)
                            self.assertIn("Vypnuto", html)
                            self.assertIn("Teploměr chodba", html)
                            self.assertIn("21.8 °C", html)
                            self.assertIn("46 %", html)
                        finally:
                            Server.server_kasa_state = None
                            Server.server_kasa_settings_path = None
                            Main.cleanup_system()


if __name__ == "__main__":
    unittest.main()
