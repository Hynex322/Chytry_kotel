import json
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
import ServoControl


def _make_fake_gpio():
    fake_gpio = mock.MagicMock()
    fake_gpio.BCM = "BCM"
    fake_gpio.OUT = "OUT"
    fake_gpio.IN = "IN"
    fake_gpio.HIGH = 1
    fake_gpio.LOW = 0
    fake_gpio.PUD_DOWN = "PUD_DOWN"
    fake_gpio.getmode.return_value = None
    fake_pwm = mock.MagicMock()
    fake_gpio.PWM.return_value = fake_pwm
    return fake_gpio, fake_pwm


class TestServoMathAndPersistence(unittest.TestCase):
    def test_percent_to_angle_and_duty_cycle(self):
        # Výchozí rozsah 0° (Zavřeno) až 180° (100 % otevřeno)
        self.assertEqual(ServoControl.percent_to_angle(0), 0.0)
        self.assertEqual(ServoControl.percent_to_angle(25), 45.0)
        self.assertEqual(ServoControl.percent_to_angle(50), 90.0)
        self.assertEqual(ServoControl.percent_to_angle(100), 180.0)
        self.assertEqual(ServoControl.percent_to_angle(-10), 0.0)
        self.assertEqual(ServoControl.percent_to_angle(150), 180.0)

        # Obrácený rozsah (180° = zavřeno, 0° = otevřeno)
        self.assertEqual(ServoControl.percent_to_angle(0, 180.0, 0.0), 180.0)
        self.assertEqual(ServoControl.percent_to_angle(25, 180.0, 0.0), 135.0)
        self.assertEqual(ServoControl.percent_to_angle(50, 180.0, 0.0), 90.0)
        self.assertEqual(ServoControl.percent_to_angle(100, 180.0, 0.0), 0.0)

        # Duty cycle pro MG996R (2.5 % = 0°, 12.5 % = 180°)
        self.assertAlmostEqual(ServoControl.angle_to_duty_cycle(0.0), 2.5, places=3)
        self.assertAlmostEqual(ServoControl.angle_to_duty_cycle(45.0), 5.0, places=3)
        self.assertAlmostEqual(ServoControl.angle_to_duty_cycle(90.0), 7.5, places=3)
        self.assertAlmostEqual(ServoControl.angle_to_duty_cycle(180.0), 12.5, places=3)
        self.assertAlmostEqual(ServoControl.angle_to_duty_cycle(-5.0), 2.5, places=3)
        self.assertAlmostEqual(ServoControl.angle_to_duty_cycle(200.0), 12.5, places=3)

    def test_save_and_load_servo_settings_and_validation(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            settings_path = os.path.join(tmpdir, "servo_settings.json")

            loaded, resolved = ServoControl.load_servo_settings(settings_path=settings_path)
            self.assertEqual(resolved, settings_path)
            self.assertEqual(loaded, {"temp_50": 65.0, "temp_25": 75.0, "temp_closed": 83.0})

            saved, _ = ServoControl.save_servo_settings(60.0, 72.5, 81.0, settings_path=settings_path)
            self.assertEqual(saved, {"temp_50": 60.0, "temp_25": 72.5, "temp_closed": 81.0})

            reloaded, _ = ServoControl.load_servo_settings(settings_path=settings_path)
            self.assertEqual(reloaded, saved)

            with self.assertRaises(ValueError):
                ServoControl.save_servo_settings(70.0, 70.0, 83.0, settings_path=settings_path)
            with self.assertRaises(ValueError):
                ServoControl.save_servo_settings(65.0, 85.0, 83.0, settings_path=settings_path)
            with self.assertRaises(ValueError):
                ServoControl.save_servo_settings(-1.0, 75.0, 83.0, settings_path=settings_path)
            with self.assertRaises(ValueError):
                ServoControl.save_servo_settings(65.0, 75.0, 125.0, settings_path=settings_path)


class TestServoDoorController(unittest.TestCase):
    def test_four_states_hysteresis_and_no_redundant_pwm(self):
        fake_gpio, fake_pwm = _make_fake_gpio()
        ctrl = ServoControl.ServoDoorController(
            pin=18,
            temp_50=65.0,
            temp_25=75.0,
            temp_closed=83.0,
            hysteresis=0.5,
            settle_time=0.0,
            gpio_module=fake_gpio,
        )

        # Pod 65 °C -> 100 % otevřeno (180°)
        self.assertEqual(ctrl.update_for_temperature(40.0), ServoControl.STATE_OPEN_100)
        self.assertEqual(ctrl.current_percent, 100)
        self.assertEqual(ctrl.current_angle, 180.0)
        self.assertEqual(fake_pwm.ChangeDutyCycle.call_count, 2)  # target + detach 0

        # Stejná zóna -> bez nového PWM pohybu
        fake_pwm.ChangeDutyCycle.reset_mock()
        self.assertEqual(ctrl.update_for_temperature(64.9), ServoControl.STATE_OPEN_100)
        fake_pwm.ChangeDutyCycle.assert_not_called()

        # Okamžitý přechod při růstu teploty: 50 % -> 25 % -> Zavřeno
        self.assertEqual(ctrl.update_for_temperature(65.0), ServoControl.STATE_OPEN_50)
        self.assertEqual(ctrl.current_percent, 50)
        self.assertEqual(ctrl.current_angle, 90.0)

        self.assertEqual(ctrl.update_for_temperature(75.0), ServoControl.STATE_OPEN_25)
        self.assertEqual(ctrl.current_percent, 25)
        self.assertEqual(ctrl.current_angle, 45.0)

        self.assertEqual(ctrl.update_for_temperature(83.0), ServoControl.STATE_CLOSED)
        self.assertEqual(ctrl.current_percent, 0)
        self.assertEqual(ctrl.current_angle, 0.0)

        # Hystereze při chladnutí: při 82.6 °C (> 83.0 - 0.5) zůstává zavřeno
        self.assertEqual(ctrl.update_for_temperature(82.6), ServoControl.STATE_CLOSED)
        # Při 82.5 °C (<= 83.0 - 0.5) povolí na 25 %
        self.assertEqual(ctrl.update_for_temperature(82.5), ServoControl.STATE_OPEN_25)
        # Při 74.6 °C zůstává 25 %, při 74.5 °C přejde na 50 %
        self.assertEqual(ctrl.update_for_temperature(74.6), ServoControl.STATE_OPEN_25)
        self.assertEqual(ctrl.update_for_temperature(74.5), ServoControl.STATE_OPEN_50)
        # Skokové ochlazení pod 64.5 °C přejde rovnou na 100 %
        self.assertEqual(ctrl.update_for_temperature(50.0), ServoControl.STATE_OPEN_100)

    def test_pwm_sequence_detach_and_cleanup(self):
        fake_gpio, fake_pwm = _make_fake_gpio()
        sleeps = []
        ctrl = ServoControl.ServoDoorController(
            pin=18,
            settle_time=0.7,
            gpio_module=fake_gpio,
        )

        with mock.patch.object(ServoControl.time, "sleep", side_effect=sleeps.append):
            ctrl.update_for_temperature(76.0)  # 25 % -> 45° -> duty 5.0 %

        fake_gpio.setmode.assert_called_with("BCM")
        fake_gpio.setup.assert_called_with(18, "OUT")
        fake_gpio.PWM.assert_called_once_with(18, 50)
        fake_pwm.start.assert_called_once_with(0)
        self.assertEqual(
            fake_pwm.ChangeDutyCycle.call_args_list,
            [mock.call(5.0), mock.call(0)],
        )
        self.assertEqual(sleeps, [0.7])

        ctrl.cleanup()
        fake_pwm.stop.assert_called_once()

    def test_manual_override_disabled_mode_and_safety_overheat_close(self):
        fake_gpio, _ = _make_fake_gpio()
        ctrl = ServoControl.ServoDoorController(
            pin=18,
            temp_50=65.0,
            temp_25=75.0,
            temp_closed=83.0,
            settle_time=0.0,
            gpio_module=fake_gpio,
        )

        # Ruční nastavení na 50 % při nízké teplotě drží polohu
        self.assertEqual(ctrl.set_manual_percent(50), ServoControl.STATE_OPEN_50)
        self.assertEqual(ctrl.update_for_temperature(40.0), ServoControl.STATE_OPEN_50)
        self.assertEqual(ctrl.manual_percent, 50)

        # Bezpečnostní pojistka: při dosažení TEMP_SOS_WARN (83 °C) zruší ruční polohu a zavře
        self.assertEqual(ctrl.update_for_temperature(83.0), ServoControl.STATE_CLOSED)
        self.assertIsNone(ctrl.manual_percent)
        self.assertEqual(ctrl.current_percent, 0)

        # Vypnutí automatiky: teplota nic nepřestaví, ale ruční test funguje
        ctrl.set_enabled(False)
        self.assertIsNone(ctrl.update_for_temperature(30.0))
        self.assertEqual(ctrl.current_percent, 0)

        self.assertEqual(ctrl.set_manual_percent(100), ServoControl.STATE_OPEN_100)
        self.assertEqual(ctrl.current_percent, 100)

        # Návrat do automatiky po zapnutí
        ctrl.set_enabled(True)
        self.assertIsNone(ctrl.manual_percent)
        self.assertEqual(ctrl.set_manual_percent(None, last_temperature=70.0), ServoControl.STATE_OPEN_50)


class TestServoWebAPIAndMainSync(unittest.TestCase):
    def test_web_api_sync_and_restart_persistence(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            kasa_settings_path = os.path.join(tmpdir, "kasa_settings.json")
            servo_settings_path = os.path.join(tmpdir, "servo_settings.json")
            fake_gpio, _ = _make_fake_gpio()

            with mock.patch.object(Main, "GPIO", fake_gpio), \
                 mock.patch.object(ServoControl, "GPIO", fake_gpio), \
                 mock.patch.object(Main, "KASA_CONFIG_PATH", "/nonexistent/kasa.json"), \
                 mock.patch.object(Main, "KASA_SETTINGS_PATH", kasa_settings_path), \
                 mock.patch.object(Main, "SERVO_SETTINGS_PATH", servo_settings_path):
                Main._stop_event.clear()
                Main.init_shared_state()
                Main.servo_controller.settle_time = 0.0
                try:
                    fake_sensor = mock.MagicMock()
                    fake_sensor.get_temperature.return_value = 62.0
                    Server.sensor = fake_sensor
                    Server.server_history = Main.history
                    Server.server_maxTemp = Main.maxTemp
                    Server.server_averageTemp = Main.averageTemp
                    Server.server_temp_warn = Main.temp_warn
                    Server.server_kasa_state = Main.kasa_state
                    Server.server_kasa_settings_path = kasa_settings_path
                    Server.server_servo_state = Main.servo_state
                    Server.server_servo_settings_path = servo_settings_path

                    client = Server.app.test_client()

                    # 1) HTML obsahuje stav dvířek a ovládací prvky v Nastavení
                    resp_home = client.get("/")
                    self.assertEqual(resp_home.status_code, 200)
                    html = resp_home.get_data(as_text=True)
                    self.assertIn('id="servo-status-label"', html)
                    self.assertIn('id="servo-toggle-input"', html)
                    self.assertIn('id="servo-temp-50-input"', html)
                    self.assertIn('id="servo-temp-25-input"', html)
                    self.assertIn('id="servo-temp-closed-input"', html)
                    self.assertIn('id="servo-auto-btn"', html)

                    # 2) Výchozí JSON stav přes /api/servo
                    resp_api = client.get("/api/servo")
                    self.assertEqual(resp_api.status_code, 200)
                    payload = resp_api.get_json()
                    self.assertTrue(payload["enabled"])
                    self.assertEqual(payload["mode"], "auto")
                    self.assertEqual(payload["temp_50"], 65.0)
                    self.assertEqual(payload["temp_25"], 75.0)
                    self.assertEqual(payload["temp_closed"], 83.0)
                    self.assertEqual(payload["gpio_pin"], 18)

                    # 3) Ruční nastavení polohy přes web a synchronizace do Main.servo_controller
                    resp_pos = client.post("/api/servo/position", json={"percent": 25})
                    self.assertEqual(resp_pos.status_code, 200)
                    self.assertEqual(resp_pos.get_json()["mode"], "manual")
                    self.assertEqual(resp_pos.get_json()["manual_percent"], 25)
                    Main.sync_servo_state(last_temperature=62.0)
                    self.assertEqual(Main.servo_controller.manual_percent, 25)
                    self.assertEqual(Main.servo_controller.current_percent, 25)
                    self.assertEqual(Main.servo_state["current_angle"], 45.0)

                    # Neplatné procento -> HTTP 400
                    resp_pos_bad = client.post("/api/servo/position", json={"percent": 33})
                    self.assertEqual(resp_pos_bad.status_code, 400)

                    # Návrat do Auto
                    resp_auto = client.post("/api/servo/position", json={"mode": "auto"})
                    self.assertEqual(resp_auto.status_code, 200)
                    self.assertEqual(resp_auto.get_json()["mode"], "auto")
                    Main.sync_servo_state(last_temperature=62.0)
                    self.assertIsNone(Main.servo_controller.manual_percent)
                    self.assertEqual(Main.servo_controller.current_percent, 100)

                    # 4) Vypnutí a opětovné zapnutí automatiky
                    resp_off = client.post("/api/servo/toggle", json={"enabled": False})
                    self.assertEqual(resp_off.status_code, 200)
                    self.assertFalse(resp_off.get_json()["enabled"])
                    Main.sync_servo_state(last_temperature=62.0)
                    self.assertFalse(Main.servo_controller.enabled)

                    # 5) Uložení neplatných prahů -> HTTP 400
                    resp_thr_bad = client.post(
                        "/api/servo/thresholds",
                        json={"temp_50": 75, "temp_25": 70, "temp_closed": 83},
                    )
                    self.assertEqual(resp_thr_bad.status_code, 400)

                    # Uložení platných prahů -> zápis na disk i do řadiče
                    resp_thr_ok = client.post(
                        "/api/servo/thresholds",
                        json={"temp_50": 62.0, "temp_25": 72.0, "temp_closed": 82.0},
                    )
                    self.assertEqual(resp_thr_ok.status_code, 200)
                    Main.sync_servo_state(last_temperature=62.0)
                    self.assertEqual(Main.servo_controller.temp_50, 62.0)
                    self.assertEqual(Main.servo_controller.temp_25, 72.0)
                    self.assertEqual(Main.servo_controller.temp_closed, 82.0)

                    with open(servo_settings_path, "r", encoding="utf-8") as fh:
                        saved_disk = json.load(fh)
                    self.assertEqual(saved_disk, {"temp_50": 62.0, "temp_25": 72.0, "temp_closed": 82.0})
                finally:
                    Server.server_kasa_state = None
                    Server.server_kasa_settings_path = None
                    Server.server_servo_state = None
                    Server.server_servo_settings_path = None
                    Main.cleanup_system()

                # 6) Simulace restartu: prahy zůstávají, automatika je po startu opět ZAPNUTO
                Main._stop_event.clear()
                Main.init_shared_state()
                try:
                    self.assertTrue(Main.servo_controller.enabled)
                    self.assertTrue(Main.servo_state["enabled"])
                    self.assertEqual(Main.servo_controller.temp_50, 62.0)
                    self.assertEqual(Main.servo_controller.temp_25, 72.0)
                    self.assertEqual(Main.servo_controller.temp_closed, 82.0)
                finally:
                    Main.cleanup_system()


if __name__ == "__main__":
    unittest.main()
