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


class _MainStateTestCase(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.tmpdir = self._tmpdir.name
        self.kasa_settings_path = os.path.join(self.tmpdir, "kasa_settings.json")
        self.servo_settings_path = os.path.join(self.tmpdir, "servo_settings.json")
        self.fake_gpio = mock.MagicMock()

        self._orig_sirena = Main.sirena
        self._orig_siren_ontime = Main.siren_ontime
        self._orig_alarm_active = Main.alarm_active
        self._orig_history_60 = list(Main.history_60)
        self._orig_history = Main.history
        self._orig_sos_counter = Main.sos_omezeni_counter
        self._orig_sound_state = Main.sound_state

        self._orig_server_sensor = Server.sensor
        self._orig_server_history = Server.server_history
        self._orig_server_maxTemp = Server.server_maxTemp
        self._orig_server_averageTemp = Server.server_averageTemp
        self._orig_server_temp_warn = Server.server_temp_warn
        self._orig_server_kasa_state = Server.server_kasa_state
        self._orig_server_kasa_settings_path = Server.server_kasa_settings_path
        self._orig_server_servo_state = Server.server_servo_state
        self._orig_server_servo_settings_path = Server.server_servo_settings_path
        self._orig_server_sound_state = Server.server_sound_state

        self._patches = [
            mock.patch.object(Main, "GPIO", self.fake_gpio),
            mock.patch.object(Main, "KASA_CONFIG_PATH", "/nonexistent/kasa.json"),
            mock.patch.object(Main, "KASA_SETTINGS_PATH", self.kasa_settings_path),
            mock.patch.object(Main, "SERVO_SETTINGS_PATH", self.servo_settings_path),
        ]
        for p in self._patches:
            p.start()

        Main._stop_event.clear()
        Main.init_shared_state()
        Main.sirena = mock.MagicMock()
        Main.siren_ontime = 0
        Main.alarm_active = False
        Main.history_60 = []
        Main.sos_omezeni_counter = False

    def tearDown(self):
        try:
            Server.sensor = self._orig_server_sensor
            Server.server_history = self._orig_server_history
            Server.server_maxTemp = self._orig_server_maxTemp
            Server.server_averageTemp = self._orig_server_averageTemp
            Server.server_temp_warn = self._orig_server_temp_warn
            Server.server_kasa_state = self._orig_server_kasa_state
            Server.server_kasa_settings_path = self._orig_server_kasa_settings_path
            Server.server_servo_state = self._orig_server_servo_state
            Server.server_servo_settings_path = self._orig_server_servo_settings_path
            Server.server_sound_state = self._orig_server_sound_state

            Main.cleanup_system()
            Main.sirena = self._orig_sirena
            Main.siren_ontime = self._orig_siren_ontime
            Main.alarm_active = self._orig_alarm_active
            Main.history_60 = self._orig_history_60
            Main.history = self._orig_history
            Main.sos_omezeni_counter = self._orig_sos_counter
            Main.sound_state = self._orig_sound_state
        finally:
            for p in reversed(self._patches):
                p.stop()
            self._tmpdir.cleanup()

    def _bind_server_state(self, temp_value=62.0):
        fake_sensor = mock.MagicMock()
        fake_sensor.get_temperature.return_value = temp_value
        Server.sensor = fake_sensor
        Server.server_history = Main.history
        Server.server_maxTemp = Main.maxTemp
        Server.server_averageTemp = Main.averageTemp
        Server.server_temp_warn = Main.temp_warn
        Server.server_kasa_state = Main.kasa_state
        Server.server_kasa_settings_path = self.kasa_settings_path
        Server.server_servo_state = Main.servo_state
        Server.server_servo_settings_path = self.servo_settings_path
        Server.server_sound_state = Main.sound_state
        return Server.app.test_client()


class TestDeclineAlertMute(_MainStateTestCase):
    def test_default_state_after_init_and_when_uninitialized(self):
        self.assertIsNotNone(Main.sound_state)
        self.assertTrue(Main.sound_state["decline_alert_enabled"])
        self.assertTrue(Main.is_decline_alert_enabled())

        # Bezpečný výchozí stav pokud sound_state není inicializován
        saved = Main.sound_state
        try:
            Main.sound_state = None
            self.assertTrue(Main.is_decline_alert_enabled())
        finally:
            Main.sound_state = saved

    def test_decline_alert_rings_when_enabled_and_silent_when_muted(self):
        events = []
        Main.sirena.high.side_effect = lambda: events.append("high")
        Main.sirena.low.side_effect = lambda: events.append("low")

        with mock.patch.object(Main.time, "sleep", side_effect=lambda s: events.append(("sleep", s))):
            Main.Decline_alert()

        self.assertEqual(events, ["high", ("sleep", 0.3), "low"])

        # Ztlumení: Decline_alert() se sirény vůbec nedotkne
        Main.sirena.reset_mock()
        events.clear()
        Main.sound_state["decline_alert_enabled"] = False
        self.assertFalse(Main.is_decline_alert_enabled())

        with mock.patch.object(Main.time, "sleep", side_effect=lambda s: events.append(("sleep", s))):
            Main.Decline_alert()

        Main.sirena.high.assert_not_called()
        Main.sirena.low.assert_not_called()
        self.assertEqual(events, [])

    def test_safety_isolation_start_alarm_and_sos_still_sound_when_muted(self):
        Main.sound_state["decline_alert_enabled"] = False
        self.assertFalse(Main.is_decline_alert_enabled())

        # 1) Alarm přehřátí musí fungovat normálně
        Main.siren_ontime = 0
        Main.Start_alarm()
        Main.sirena.high.assert_called_once()
        self.assertTrue(Main.alarm_active)

        # 2) SOS upozornění musí fungovat normálně (standardní SOS i trend)
        Main.sirena.reset_mock()
        Main.history_60 = [84.0, 84.0, 84.0, 84.0]
        with mock.patch.object(Main, "Sos_omezeni", return_value=True), \
             mock.patch.object(Main.time, "sleep"):
            Main.Sos(84.0)

        # Standardní SOS: 3x alert_short + 2x alert_long = 5x high/low
        self.assertEqual(Main.sirena.high.call_count, 5)
        self.assertEqual(Main.sirena.low.call_count, 5)

        # SOS s rostoucím trendem
        Main.sirena.reset_mock()
        Main.history_60 = [79.0, 81.0, 82.0, 83.0, 84.5]
        with mock.patch.object(Main, "Sos_omezeni", return_value=True), \
             mock.patch.object(Main.time, "sleep"):
            Main.Sos(84.5)

        expected_beeps = len(Main.SOS_RISING_PAUSES) + 1
        self.assertEqual(Main.sirena.high.call_count, expected_beeps)
        self.assertEqual(Main.sirena.low.call_count, expected_beeps)

    def test_web_api_and_html_toggle_and_explicit_payloads(self):
        client = self._bind_server_state()

        # Výchozí HTML render
        resp_home = client.get("/")
        self.assertEqual(resp_home.status_code, 200)
        html = resp_home.get_data(as_text=True)
        self.assertIn('id="decline-mute-btn"', html)
        self.assertIn("is-unmuted", html)
        self.assertIn('aria-pressed="false"', html)
        self.assertIn("Zvuk poklesu", html)

        # Výchozí API stav
        resp_get = client.get("/api/sound")
        self.assertEqual(resp_get.status_code, 200)
        self.assertEqual(
            resp_get.get_json(),
            {"decline_alert_enabled": True, "muted": False},
        )

        # Toggle {} -> ztlumeno
        resp_toggle_on = client.post("/api/sound/mute", json={})
        self.assertEqual(resp_toggle_on.status_code, 200)
        self.assertEqual(
            resp_toggle_on.get_json(),
            {"decline_alert_enabled": False, "muted": True},
        )
        self.assertFalse(Main.is_decline_alert_enabled())

        html_muted = client.get("/").get_data(as_text=True)
        self.assertIn('id="decline-mute-btn"', html_muted)
        self.assertIn("is-muted", html_muted)
        self.assertIn('aria-pressed="true"', html_muted)
        self.assertIn("Ztlumeno", html_muted)

        # Explicitní {"muted": False} -> znovu zapnuto
        resp_unmute = client.post("/api/sound/mute", json={"muted": False})
        self.assertEqual(resp_unmute.status_code, 200)
        self.assertEqual(
            resp_unmute.get_json(),
            {"decline_alert_enabled": True, "muted": False},
        )
        self.assertTrue(Main.is_decline_alert_enabled())

        # Explicitní {"decline_alert_enabled": False} -> ztlumeno
        resp_disable = client.post("/api/sound/mute", json={"decline_alert_enabled": False})
        self.assertEqual(resp_disable.status_code, 200)
        self.assertEqual(
            resp_disable.get_json(),
            {"decline_alert_enabled": False, "muted": True},
        )
        self.assertFalse(Main.is_decline_alert_enabled())

        # Explicitní {"muted": True} zůstává ztlumeno
        resp_mute_explicit = client.post("/api/sound/mute", json={"muted": True})
        self.assertEqual(resp_mute_explicit.status_code, 200)
        self.assertEqual(
            resp_mute_explicit.get_json(),
            {"decline_alert_enabled": False, "muted": True},
        )
        self.assertFalse(Main.is_decline_alert_enabled())

        # Explicitní {"decline_alert_enabled": True} -> znovu zapnuto
        resp_enable = client.post("/api/sound/mute", json={"decline_alert_enabled": True})
        self.assertEqual(resp_enable.status_code, 200)
        self.assertEqual(
            resp_enable.get_json(),
            {"decline_alert_enabled": True, "muted": False},
        )
        self.assertTrue(Main.is_decline_alert_enabled())

    def test_mute_state_is_not_persisted_across_restart(self):
        client = self._bind_server_state()
        files_before = set(os.listdir(self.tmpdir))

        resp = client.post("/api/sound/mute", json={})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            resp.get_json(),
            {"decline_alert_enabled": False, "muted": True},
        )
        self.assertFalse(Main.is_decline_alert_enabled())

        # Žádný soubor pro nastavení zvuku nesmí vzniknout
        self.assertEqual(set(os.listdir(self.tmpdir)), files_before)

        # Simulace restartu: cleanup_system() + init_shared_state()
        Server.server_sound_state = None
        Main.cleanup_system()
        self.assertIsNone(Main.sound_state)

        Main._stop_event.clear()
        Main.init_shared_state()
        self.assertTrue(Main.is_decline_alert_enabled())
        self.assertTrue(Main.sound_state["decline_alert_enabled"])

        client_after = self._bind_server_state()
        self.assertEqual(
            client_after.get("/api/sound").get_json(),
            {"decline_alert_enabled": True, "muted": False},
        )
        self.assertEqual(set(os.listdir(self.tmpdir)), files_before)


if __name__ == "__main__":
    unittest.main()
