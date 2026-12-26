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
        # Výchozí invertovaný rozsah: 180° (Zavřeno / 0 %) až 0° (Otevřeno / 100 %)
        self.assertEqual(ServoControl.percent_to_angle(0), 180.0)
        self.assertEqual(ServoControl.percent_to_angle(25), 135.0)
        self.assertEqual(ServoControl.percent_to_angle(50), 90.0)
        self.assertEqual(ServoControl.percent_to_angle(100), 0.0)
        self.assertEqual(ServoControl.percent_to_angle(-10), 180.0)
        self.assertEqual(ServoControl.percent_to_angle(150), 0.0)

        # Normální rozsah (0° = zavřeno, 180° = otevřeno)
        self.assertEqual(ServoControl.percent_to_angle(0, 0.0, 180.0), 0.0)
        self.assertEqual(ServoControl.percent_to_angle(25, 0.0, 180.0), 45.0)
        self.assertEqual(ServoControl.percent_to_angle(50, 0.0, 180.0), 90.0)
        self.assertEqual(ServoControl.percent_to_angle(100, 0.0, 180.0), 180.0)

        # Bezpečný rozsah duty cycle pro MG996R (4.0 % = 800 µs / 0°, 7.5 % = 1500 µs / 90°, 11.0 % = 2200 µs / 180°)
        self.assertAlmostEqual(ServoControl.angle_to_duty_cycle(0.0), 4.0, places=3)
        self.assertAlmostEqual(ServoControl.angle_to_duty_cycle(45.0), 5.75, places=3)
        self.assertAlmostEqual(ServoControl.angle_to_duty_cycle(90.0), 7.5, places=3)
        self.assertAlmostEqual(ServoControl.angle_to_duty_cycle(135.0), 9.25, places=3)
        self.assertAlmostEqual(ServoControl.angle_to_duty_cycle(180.0), 11.0, places=3)
        self.assertAlmostEqual(ServoControl.angle_to_duty_cycle(-5.0), 4.0, places=3)
        self.assertAlmostEqual(ServoControl.angle_to_duty_cycle(200.0), 11.0, places=3)
        self.assertEqual(ServoControl.DEFAULT_SETTLE_TIME, 1.2)

    def test_save_and_load_servo_settings_and_validation(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            settings_path = os.path.join(tmpdir, "servo_settings.json")

            loaded, resolved = ServoControl.load_servo_settings(settings_path=settings_path)
            self.assertEqual(resolved, settings_path)
            self.assertEqual(
                loaded,
                {
                    "temp_50": 65.0,
                    "temp_25": 75.0,
                    "temp_closed": 83.0,
                    "angle_closed": 180.0,
                    "angle_open": 0.0,
                },
            )

            saved, _ = ServoControl.save_servo_settings(
                60.0,
                72.5,
                81.0,
                angle_closed=165.0,
                angle_open=15.0,
                settings_path=settings_path,
            )
            self.assertEqual(
                saved,
                {
                    "temp_50": 60.0,
                    "temp_25": 72.5,
                    "temp_closed": 81.0,
                    "angle_closed": 165.0,
                    "angle_open": 15.0,
                },
            )

            reloaded, _ = ServoControl.load_servo_settings(settings_path=settings_path)
            self.assertEqual(reloaded, saved)

            # Zpětná kompatibilita se starým 3-klíčovým JSON bez úhlů
            legacy_path = os.path.join(tmpdir, "legacy_servo.json")
            with open(legacy_path, "w", encoding="utf-8") as fh:
                json.dump({"temp_50": 64.0, "temp_25": 74.0, "temp_closed": 82.0}, fh)
            legacy_loaded, _ = ServoControl.load_servo_settings(settings_path=legacy_path)
            self.assertEqual(
                legacy_loaded,
                {
                    "temp_50": 64.0,
                    "temp_25": 74.0,
                    "temp_closed": 82.0,
                    "angle_closed": 180.0,
                    "angle_open": 0.0,
                },
            )

            with self.assertRaises(ValueError):
                ServoControl.save_servo_settings(70.0, 70.0, 83.0, settings_path=settings_path)
            with self.assertRaises(ValueError):
                ServoControl.save_servo_settings(65.0, 85.0, 83.0, settings_path=settings_path)
            with self.assertRaises(ValueError):
                ServoControl.save_servo_settings(-1.0, 75.0, 83.0, settings_path=settings_path)
            with self.assertRaises(ValueError):
                ServoControl.save_servo_settings(65.0, 75.0, 125.0, settings_path=settings_path)
            with self.assertRaises(ValueError):
                ServoControl.save_servo_settings(65.0, 75.0, 83.0, angle_closed=90.0, angle_open=90.0, settings_path=settings_path)
            with self.assertRaises(ValueError):
                ServoControl.save_servo_settings(65.0, 75.0, 83.0, angle_closed=185.0, angle_open=0.0, settings_path=settings_path)
            with self.assertRaises(ValueError):
                ServoControl.save_servo_settings(65.0, 75.0, 83.0, angle_closed=180.0, angle_open=-5.0, settings_path=settings_path)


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

        # Pod 65 °C -> 100 % otevřeno (0°)
        self.assertEqual(ctrl.update_for_temperature(40.0), ServoControl.STATE_OPEN_100)
        self.assertEqual(ctrl.current_percent, 100)
        self.assertEqual(ctrl.current_angle, 0.0)
        self.assertEqual(fake_pwm.ChangeDutyCycle.call_count, 2)  # target + detach 0

        # Stejná zóna -> bez nového PWM pohybu
        fake_pwm.ChangeDutyCycle.reset_mock()
        self.assertEqual(ctrl.update_for_temperature(64.9), ServoControl.STATE_OPEN_100)
        fake_pwm.ChangeDutyCycle.assert_not_called()

        # Okamžitý přechod při růstu teploty: 50 % -> 35 % -> Zavřeno
        self.assertEqual(ctrl.update_for_temperature(65.0), ServoControl.STATE_OPEN_50)
        self.assertEqual(ctrl.current_percent, 50)
        self.assertEqual(ctrl.current_angle, 90.0)

        self.assertEqual(ctrl.update_for_temperature(75.0), ServoControl.STATE_OPEN_25)
        self.assertEqual(ctrl.current_percent, 35)
        self.assertEqual(ctrl.current_angle, 117.0)

        self.assertEqual(ctrl.update_for_temperature(83.0), ServoControl.STATE_CLOSED)
        self.assertEqual(ctrl.current_percent, 0)
        self.assertEqual(ctrl.current_angle, 180.0)

        # Hystereze při chladnutí: při 82.6 °C (> 83.0 - 0.5) zůstává zavřeno
        self.assertEqual(ctrl.update_for_temperature(82.6), ServoControl.STATE_CLOSED)
        # Při 82.5 °C (<= 83.0 - 0.5) se plynule pootevře na 2 %
        self.assertEqual(ctrl.update_for_temperature(82.5), ServoControl.STATE_OPEN_25)
        self.assertEqual(ctrl.current_percent, 2)
        # Při 74.6 °C zůstává v zóně 35 % (plynule otevřeno na 35 %), při 74.5 °C přejde na 50 %
        self.assertEqual(ctrl.update_for_temperature(74.6), ServoControl.STATE_OPEN_25)
        self.assertEqual(ctrl.current_percent, 35)
        self.assertEqual(ctrl.update_for_temperature(74.5), ServoControl.STATE_OPEN_50)
        # Skokové ochlazení pod 64.5 °C přejde rovnou na 100 %
        self.assertEqual(ctrl.update_for_temperature(50.0), ServoControl.STATE_OPEN_100)

    def test_smooth_closing_between_25_and_0(self):
        expected = {
            75.0: 35,
            76.0: 32,
            77.0: 26,
            78.0: 23,
            79.0: 18,
            80.0: 14,
            81.0: 9,
            82.0: 5,
            82.5: 2,
            82.9: 2,
            83.0: 0,
        }
        for temp, exp_pct in expected.items():
            self.assertEqual(
                ServoControl.compute_ramp_percent(temp, 75.0, 83.0),
                exp_pct,
                f"Chybné plynulé procento pro {temp} °C",
            )

        # Ověření, že rampa 35 % -> 0 % má přesně 20 diskrétních nenulových kroků
        unique_steps = {
            ServoControl.compute_ramp_percent(75.0 + i * 0.01, 75.0, 83.0)
            for i in range(0, 800)
        }
        self.assertEqual(len(unique_steps), 20)
        self.assertEqual(min(unique_steps), 2)
        self.assertEqual(max(unique_steps), 35)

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

        # Plynulé přivírání při růstu teploty 75 -> 77 -> 79 -> 81 -> 83 °C
        self.assertEqual(ctrl.update_for_temperature(75.0), ServoControl.STATE_OPEN_25)
        self.assertEqual(ctrl.current_percent, 35)
        self.assertEqual(ctrl.get_status()["label"], "Otevřeno 35 %")

        self.assertEqual(ctrl.update_for_temperature(77.0), ServoControl.STATE_OPEN_25)
        self.assertEqual(ctrl.current_percent, 26)
        self.assertEqual(ctrl.get_status()["label"], "Otevřeno 26 %")

        self.assertEqual(ctrl.update_for_temperature(79.0), ServoControl.STATE_OPEN_25)
        self.assertEqual(ctrl.current_percent, 18)
        self.assertEqual(ctrl.get_status()["label"], "Otevřeno 18 %")

        # Malý pokles teploty o 0.2 °C (v rámci hystereze 0.5 °C) nesmí pootevřít ani pohnout PWM
        fake_pwm.ChangeDutyCycle.reset_mock()
        self.assertEqual(ctrl.update_for_temperature(78.8), ServoControl.STATE_OPEN_25)
        self.assertEqual(ctrl.current_percent, 18)
        fake_pwm.ChangeDutyCycle.assert_not_called()

        # Větší ochlazení (78.0 °C, hystereze 78.5 -> 19 % > 18 %) plynule pootevře
        self.assertEqual(ctrl.update_for_temperature(78.0), ServoControl.STATE_OPEN_25)
        self.assertEqual(ctrl.current_percent, 19)

        # Další růst teploty plynule zavře na 9 % -> 0 % (Zavřeno)
        self.assertEqual(ctrl.update_for_temperature(81.0), ServoControl.STATE_OPEN_25)
        self.assertEqual(ctrl.current_percent, 9)
        self.assertEqual(ctrl.get_status()["label"], "Otevřeno 9 %")

        self.assertEqual(ctrl.update_for_temperature(83.0), ServoControl.STATE_CLOSED)
        self.assertEqual(ctrl.current_percent, 0)
        self.assertEqual(ctrl.get_status()["label"], "Zavřeno")

        # Hystereze ze zavřeno: při 82.6 drží 0 %, při 82.5 plynule pootevře na 2 %
        self.assertEqual(ctrl.update_for_temperature(82.6), ServoControl.STATE_CLOSED)
        self.assertEqual(ctrl.current_percent, 0)
        self.assertEqual(ctrl.update_for_temperature(82.5), ServoControl.STATE_OPEN_25)
        self.assertEqual(ctrl.current_percent, 2)

        # Ochladí se pod 74.5 -> skok na 50 %
        self.assertEqual(ctrl.update_for_temperature(74.5), ServoControl.STATE_OPEN_50)
        self.assertEqual(ctrl.current_percent, 50)

    def test_pwm_sequence_detach_and_cleanup(self):
        fake_gpio, fake_pwm = _make_fake_gpio()
        sleeps = []
        ctrl = ServoControl.ServoDoorController(
            pin=18,
            settle_time=1.2,
            gpio_module=fake_gpio,
        )

        with mock.patch.object(ServoControl.time, "sleep", side_effect=sleeps.append):
            ctrl.update_for_temperature(75.0)  # 35 % -> 117° -> duty 8.55 %

        fake_gpio.setmode.assert_called_with("BCM")
        fake_gpio.setup.assert_called_with(18, "OUT")
        fake_gpio.PWM.assert_called_once_with(18, 50)
        fake_pwm.start.assert_called_once_with(0)
        self.assertEqual(
            fake_pwm.ChangeDutyCycle.call_args_list,
            [mock.call(8.55), mock.call(0)],
        )
        self.assertEqual(sleeps, [1.2])

        ctrl.cleanup()
        fake_pwm.stop.assert_called_once()

    def test_sysfs_hardware_pwm_backend(self):
        with tempfile.TemporaryDirectory() as sysfs_base:
            pwm_dir = os.path.join(sysfs_base, "pwmchip0", "pwm0")
            os.makedirs(pwm_dir, exist_ok=True)
            for fname in ("enable", "period", "duty_cycle"):
                with open(os.path.join(pwm_dir, fname), "w", encoding="utf-8") as fh:
                    fh.write("0")

            written_events = []
            orig_write = ServoControl.SysfsHardwarePWM._write

            def spy_write(self_pwm, filename, value):
                written_events.append((filename, value))
                return orig_write(self_pwm, filename, value)

            sleeps = []

            def spy_sleep(seconds):
                written_events.append(("sleep", round(seconds, 4)))
                sleeps.append(round(seconds, 4))

            ctrl = ServoControl.ServoDoorController(
                pin=18,
                settle_time=0.0,
                use_hardware_pwm=True,
                pwm_sysfs_base=sysfs_base,
                pwm_chip=0,
                pwm_channel=0,
            )

            with mock.patch.object(ServoControl.SysfsHardwarePWM, "_write", spy_write), \
                 mock.patch.object(ServoControl.time, "sleep", side_effect=spy_sleep):
                # 100 % -> 0° -> 4.0 % -> 800000 ns
                ctrl.update_for_temperature(40.0)
                self.assertEqual(ctrl.get_status()["pwm_backend"], "hardware")
                self.assertEqual(
                    written_events,
                    [
                        ("enable", "0"),
                        ("period", "20000000"),
                        ("duty_cycle", "0"),
                        ("duty_cycle", "800000"),
                        ("enable", "1"),
                        ("duty_cycle", "0"),
                        ("sleep", 0.03),
                        ("enable", "0"),
                    ],
                )

                # 50 % -> 90° -> 7.5 % -> 1500000 ns
                written_events.clear()
                ctrl.update_for_temperature(70.0)
                self.assertEqual(
                    written_events,
                    [
                        ("duty_cycle", "1500000"),
                        ("enable", "1"),
                        ("duty_cycle", "0"),
                        ("sleep", 0.03),
                        ("enable", "0"),
                    ],
                )

                # 35 % -> 117° -> 8.55 % -> 1710000 ns
                written_events.clear()
                ctrl.update_for_temperature(75.0)
                self.assertEqual(
                    written_events,
                    [
                        ("duty_cycle", "1710000"),
                        ("enable", "1"),
                        ("duty_cycle", "0"),
                        ("sleep", 0.03),
                        ("enable", "0"),
                    ],
                )

                # 0 % -> 180° -> 11.0 % -> 2200000 ns
                written_events.clear()
                ctrl.update_for_temperature(85.0)
                self.assertEqual(
                    written_events,
                    [
                        ("duty_cycle", "2200000"),
                        ("enable", "1"),
                        ("duty_cycle", "0"),
                        ("sleep", 0.03),
                        ("enable", "0"),
                    ],
                )

                # Cleanup při již vypnutém PWM zbytečně nečeká
                sleeps.clear()
                ctrl.cleanup()
                self.assertEqual(sleeps, [])
                self.assertEqual(ctrl.get_status()["pwm_backend"], "uninitialized")
                with open(os.path.join(pwm_dir, "enable"), "r", encoding="utf-8") as fh:
                    self.assertEqual(fh.read(), "0")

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

    def test_prikladani_closes_disables_and_resumes_by_current_temp(self):
        fake_gpio, fake_pwm = _make_fake_gpio()
        ctrl = ServoControl.ServoDoorController(
            pin=18,
            temp_50=65.0,
            temp_25=75.0,
            temp_closed=83.0,
            settle_time=0.0,
            gpio_module=fake_gpio,
        )

        # Výchozí poloha 50 % (90°) při teplotě 68 °C
        self.assertEqual(ctrl.update_for_temperature(68.0), ServoControl.STATE_OPEN_50)
        self.assertEqual(ctrl.current_percent, 50)
        self.assertEqual(ctrl.current_angle, 90.0)

        # První stisk: aktivace přikládání -> zavře na 180° a vypne řízení teplotou
        self.assertTrue(ctrl.toggle_prikladani(last_temperature=68.0))
        self.assertTrue(ctrl.prikladani_active)
        self.assertFalse(ctrl.enabled)
        self.assertEqual(ctrl.current_percent, 0)
        self.assertEqual(ctrl.current_angle, 180.0)
        self.assertEqual(ctrl.get_status()["mode"], "prikladani")

        # Během přikládání teplota servo vůbec neovládá
        fake_pwm.ChangeDutyCycle.reset_mock()
        self.assertIsNone(ctrl.update_for_temperature(40.0))
        self.assertIsNone(ctrl.update_for_temperature(90.0))
        fake_pwm.ChangeDutyCycle.assert_not_called()
        self.assertEqual(ctrl.current_percent, 0)

        # Druhý stisk bez známé teploty: pouze obnoví řízení teplotou, neobnovuje starých 50 %
        self.assertFalse(ctrl.toggle_prikladani())
        self.assertFalse(ctrl.prikladani_active)
        self.assertTrue(ctrl.enabled)
        self.assertEqual(ctrl.current_percent, 0)
        self.assertEqual(ctrl.current_angle, 180.0)
        self.assertEqual(ctrl.get_status()["mode"], "auto")

        # Následné čtení teploty nastaví servo podle aktuální teploty (plynule 23 % / 138.6°, ne starých 50 %)
        self.assertEqual(ctrl.update_for_temperature(78.0), ServoControl.STATE_OPEN_25)
        self.assertEqual(ctrl.current_percent, 23)
        self.assertEqual(ctrl.current_angle, 138.6)

        # Ukončení přikládání při teplotě těsně pod prahem (64.7 °C) nemá falešnou hysterezi ze zavřeno
        self.assertTrue(ctrl.toggle_prikladani())
        self.assertEqual(ctrl.current_percent, 0)
        self.assertFalse(ctrl.toggle_prikladani(last_temperature=64.7))
        self.assertEqual(ctrl.current_state, ServoControl.STATE_OPEN_100)
        self.assertEqual(ctrl.current_percent, 100)
        self.assertEqual(ctrl.current_angle, 0.0)

        # Ukončení přikládání při přehřátí (>= 83 °C) zůstane zavřené bez zbytečného PWM impulzu
        self.assertTrue(ctrl.toggle_prikladani())
        fake_pwm.ChangeDutyCycle.reset_mock()
        self.assertFalse(ctrl.toggle_prikladani(last_temperature=85.0))
        fake_pwm.ChangeDutyCycle.assert_not_called()
        self.assertEqual(ctrl.current_state, ServoControl.STATE_CLOSED)
        self.assertEqual(ctrl.current_percent, 0)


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
                    self.assertIn('id="servo-visual"', html)
                    self.assertIn('id="servo-door-flap"', html)
                    self.assertIn('id="servo-gauge-fill"', html)
                    self.assertIn('id="servo-toggle-input"', html)
                    self.assertIn('id="servo-temp-50-input"', html)
                    self.assertIn('id="servo-temp-25-input"', html)
                    self.assertIn('id="servo-temp-closed-input"', html)
                    self.assertIn('id="servo-angle-closed-input"', html)
                    self.assertIn('id="servo-angle-open-input"', html)
                    self.assertIn('id="servo-auto-btn"', html)
                    self.assertIn('id="servo-custom-percent-input"', html)
                    self.assertIn('id="servo-custom-set-btn"', html)
                    self.assertIn('data-percent="35"', html)

                    # 2) Výchozí JSON stav přes /api/servo
                    resp_api = client.get("/api/servo")
                    self.assertEqual(resp_api.status_code, 200)
                    payload = resp_api.get_json()
                    self.assertTrue(payload["enabled"])
                    self.assertEqual(payload["mode"], "auto")
                    self.assertEqual(payload["temp_50"], 65.0)
                    self.assertEqual(payload["temp_25"], 75.0)
                    self.assertEqual(payload["temp_closed"], 83.0)
                    self.assertEqual(payload["angle_closed"], 180.0)
                    self.assertEqual(payload["angle_open"], 0.0)
                    self.assertEqual(payload["gpio_pin"], 18)

                    # 3) Ruční nastavení polohy přes web a synchronizace do Main.servo_controller
                    resp_pos = client.post("/api/servo/position", json={"percent": 35})
                    self.assertEqual(resp_pos.status_code, 200)
                    self.assertEqual(resp_pos.get_json()["mode"], "manual")
                    self.assertEqual(resp_pos.get_json()["manual_percent"], 35)
                    self.assertEqual(resp_pos.get_json()["current_angle"], 117.0)
                    Main.sync_servo_state(last_temperature=62.0)
                    self.assertEqual(Main.servo_controller.manual_percent, 35)
                    self.assertEqual(Main.servo_controller.current_percent, 35)
                    self.assertEqual(Main.servo_state["current_angle"], 117.0)

                    # Vlastní ruční procento (0–100 %) přes web a synchronizace do Main.servo_controller
                    resp_pos_custom = client.post("/api/servo/position", json={"percent": 37})
                    self.assertEqual(resp_pos_custom.status_code, 200)
                    custom_data = resp_pos_custom.get_json()
                    self.assertEqual(custom_data["mode"], "manual")
                    self.assertEqual(custom_data["manual_percent"], 37)
                    self.assertEqual(custom_data["current_percent"], 37)
                    self.assertEqual(custom_data["label"], "Otevřeno 37 %")
                    Main.sync_servo_state(last_temperature=62.0)
                    self.assertEqual(Main.servo_controller.manual_percent, 37)
                    self.assertEqual(Main.servo_controller.current_percent, 37)
                    self.assertEqual(Main.servo_state["current_percent"], 37)

                    # Neplatná procenta (mimo 0–100 nebo necelé číslo / bool) -> HTTP 400 / ValueError
                    resp_pos_bad_low = client.post("/api/servo/position", json={"percent": -1})
                    self.assertEqual(resp_pos_bad_low.status_code, 400)
                    resp_pos_bad_high = client.post("/api/servo/position", json={"percent": 101})
                    self.assertEqual(resp_pos_bad_high.status_code, 400)
                    resp_pos_bad_float = client.post("/api/servo/position", json={"percent": 33.5})
                    self.assertEqual(resp_pos_bad_float.status_code, 400)
                    with self.assertRaises(ValueError):
                        Main.servo_controller.set_manual_percent(101)
                    with self.assertRaises(ValueError):
                        Main.servo_controller.set_manual_percent(-5)
                    with self.assertRaises(ValueError):
                        Main.servo_controller.set_manual_percent(True)
                    with self.assertRaises(ValueError):
                        Main.servo_controller.set_manual_percent(12.5)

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

                    # Uložení platných prahů i úhlů -> zápis na disk i do řadiče
                    resp_thr_ok = client.post(
                        "/api/servo/thresholds",
                        json={
                            "temp_50": 62.0,
                            "temp_25": 72.0,
                            "temp_closed": 82.0,
                            "angle_closed": 170.0,
                            "angle_open": 10.0,
                        },
                    )
                    self.assertEqual(resp_thr_ok.status_code, 200)
                    Main.sync_servo_state(last_temperature=62.0)
                    self.assertEqual(Main.servo_controller.temp_50, 62.0)
                    self.assertEqual(Main.servo_controller.temp_25, 72.0)
                    self.assertEqual(Main.servo_controller.temp_closed, 82.0)
                    self.assertEqual(Main.servo_controller.angle_closed, 170.0)
                    self.assertEqual(Main.servo_controller.angle_open, 10.0)
                    self.assertEqual(Main.servo_controller.current_angle, 10.0)

                    with open(servo_settings_path, "r", encoding="utf-8") as fh:
                        saved_disk = json.load(fh)
                    self.assertEqual(
                        saved_disk,
                        {
                            "temp_50": 62.0,
                            "temp_25": 72.0,
                            "temp_closed": 82.0,
                            "angle_closed": 170.0,
                            "angle_open": 10.0,
                        },
                    )
                finally:
                    Server.server_kasa_state = None
                    Server.server_kasa_settings_path = None
                    Server.server_servo_state = None
                    Server.server_servo_settings_path = None
                    Main.cleanup_system()

                # 6) Simulace restartu: prahy i úhly zůstávají, automatika je po startu opět ZAPNUTO
                Main._stop_event.clear()
                Main.init_shared_state()
                try:
                    self.assertTrue(Main.servo_controller.enabled)
                    self.assertTrue(Main.servo_state["enabled"])
                    self.assertEqual(Main.servo_controller.temp_50, 62.0)
                    self.assertEqual(Main.servo_controller.temp_25, 72.0)
                    self.assertEqual(Main.servo_controller.temp_closed, 82.0)
                    self.assertEqual(Main.servo_controller.angle_closed, 170.0)
                    self.assertEqual(Main.servo_controller.angle_open, 10.0)
                finally:
                    Main.cleanup_system()


class TestServoPrikladaniButtonAndWeb(unittest.TestCase):
    def test_button_short_press_prikladani_and_long_press_shutdown(self):
        fake_gpio, _ = _make_fake_gpio()
        with tempfile.TemporaryDirectory() as tmpdir:
            kasa_settings_path = os.path.join(tmpdir, "kasa_settings.json")
            servo_settings_path = os.path.join(tmpdir, "servo_settings.json")
            with mock.patch.object(Main, "GPIO", fake_gpio), \
                 mock.patch.object(ServoControl, "GPIO", fake_gpio), \
                 mock.patch.object(Main, "KASA_CONFIG_PATH", "/nonexistent/kasa.json"), \
                 mock.patch.object(Main, "KASA_SETTINGS_PATH", kasa_settings_path), \
                 mock.patch.object(Main, "SERVO_SETTINGS_PATH", servo_settings_path), \
                 mock.patch.object(Main, "Stop_alarm"), \
                 mock.patch.object(Main, "ShutDown") as shutdown_mock:
                Main._stop_event.clear()
                Main.init_shared_state()
                Main.servo_controller.settle_time = 0.0
                Main.siren_ontime = 0
                try:
                    # Výchozí poloha 100 % (0°) při 55 °C
                    Main.servo_controller.update_for_temperature(55.0)
                    Main._publish_servo_state()
                    self.assertEqual(Main.servo_controller.current_percent, 100)

                    # Krátký stisk (3 ticky drženo, poté puštěno) -> aktivuje přikládání (180°)
                    pressed_for = 0
                    for _ in range(3):
                        pressed_for, should_exit = Main.process_button_tick(True, pressed_for, last_temperature=55.0)
                        self.assertFalse(should_exit)
                    self.assertEqual(pressed_for, 3)

                    pressed_for, should_exit = Main.process_button_tick(False, pressed_for, last_temperature=55.0)
                    self.assertFalse(should_exit)
                    self.assertEqual(pressed_for, 0)
                    self.assertTrue(Main.servo_controller.prikladani_active)
                    self.assertFalse(Main.servo_controller.enabled)
                    self.assertEqual(Main.servo_controller.current_percent, 0)
                    self.assertEqual(Main.servo_controller.current_angle, 180.0)
                    self.assertEqual(Main.servo_state["mode"], "prikladani")
                    self.assertTrue(Main.servo_state["prikladani_active"])

                    # Během přikládání teplota nic nepřestaví
                    self.assertIsNone(Main.servo_controller.update_for_temperature(45.0))
                    self.assertEqual(Main.servo_controller.current_percent, 0)

                    # Druhý krátký stisk při změněné teplotě 70 °C -> obnoví řízení a nastaví podle aktuální teploty (50 % / 90°, ne starých 100 %)
                    for _ in range(2):
                        pressed_for, should_exit = Main.process_button_tick(True, pressed_for, last_temperature=70.0)
                        self.assertFalse(should_exit)
                    pressed_for, should_exit = Main.process_button_tick(False, pressed_for, last_temperature=70.0)
                    self.assertFalse(should_exit)
                    self.assertEqual(pressed_for, 0)
                    self.assertFalse(Main.servo_controller.prikladani_active)
                    self.assertTrue(Main.servo_controller.enabled)
                    self.assertEqual(Main.servo_controller.current_percent, 50)
                    self.assertEqual(Main.servo_controller.current_angle, 90.0)
                    self.assertEqual(Main.servo_state["mode"], "auto")
                    shutdown_mock.assert_not_called()

                    # Střední stisk (25 ticků > 20, < 50) po puštění nepřepne přikládání ani nevypne
                    pressed_for, should_exit = Main.process_button_tick(False, 25, last_temperature=55.0)
                    self.assertFalse(should_exit)
                    self.assertEqual(pressed_for, 0)
                    self.assertFalse(Main.servo_controller.prikladani_active)
                    shutdown_mock.assert_not_called()

                    # Dlouhý stisk (>= 50 ticků) spustí ShutDown bez přepnutí přikládání
                    pressed_for, should_exit = Main.process_button_tick(True, Main.press_for_turnoff - 1, last_temperature=55.0)
                    self.assertTrue(should_exit)
                    self.assertEqual(pressed_for, Main.press_for_turnoff)
                    shutdown_mock.assert_called_once()
                    self.assertFalse(Main.servo_controller.prikladani_active)
                finally:
                    Main.cleanup_system()

    def test_siren_deactivation_suppresses_and_deactivates_prikladani(self):
        fake_gpio, _ = _make_fake_gpio()
        with tempfile.TemporaryDirectory() as tmpdir:
            kasa_settings_path = os.path.join(tmpdir, "kasa_settings.json")
            servo_settings_path = os.path.join(tmpdir, "servo_settings.json")
            with mock.patch.object(Main, "GPIO", fake_gpio), \
                 mock.patch.object(ServoControl, "GPIO", fake_gpio), \
                 mock.patch.object(Main, "KASA_CONFIG_PATH", "/nonexistent/kasa.json"), \
                 mock.patch.object(Main, "KASA_SETTINGS_PATH", kasa_settings_path), \
                 mock.patch.object(Main, "SERVO_SETTINGS_PATH", servo_settings_path), \
                 mock.patch.object(Main, "sirena", mock.MagicMock()), \
                 mock.patch.object(Main, "Stop_alarm", wraps=Main.Stop_alarm) as stop_alarm_mock, \
                 mock.patch.object(Main, "ShutDown") as shutdown_mock:
                Main._stop_event.clear()
                Main.init_shared_state()
                Main.servo_controller.settle_time = 0.0
                Main.siren_ontime = 0
                try:
                    # 1) Běžná teplota (55 °C, alarm neaktivní): krátký stisk přepne přikládání BEZ pauzy sirény
                    Main.servo_controller.update_for_temperature(55.0)
                    Main._publish_servo_state()
                    pressed_for, should_exit = Main.process_button_tick(True, 0, last_temperature=55.0)
                    self.assertFalse(should_exit)
                    pressed_for, should_exit = Main.process_button_tick(False, pressed_for, last_temperature=55.0)
                    self.assertFalse(should_exit)
                    self.assertEqual(Main.siren_ontime, 0)
                    stop_alarm_mock.assert_not_called()
                    self.assertTrue(Main.servo_controller.prikladani_active)

                    # 2) Přikládání je aktivní a sepne alarm (86 °C): stisk vypne sirénu A deaktivuje přikládání
                    Main.Start_alarm()
                    self.assertTrue(Main.alarm_active)
                    for _ in range(3):
                        pressed_for, should_exit = Main.process_button_tick(True, pressed_for, last_temperature=86.0)
                        self.assertFalse(should_exit)
                    # Po uvolnění se přikládání nesmí znovu aktivovat
                    pressed_for, should_exit = Main.process_button_tick(False, pressed_for, last_temperature=86.0)
                    self.assertFalse(should_exit)
                    self.assertEqual(pressed_for, 0)
                    stop_alarm_mock.assert_called_once()
                    self.assertGreater(Main.siren_ontime, Main.time.time())
                    self.assertFalse(Main.alarm_active)
                    self.assertFalse(Main.servo_controller.prikladani_active)
                    self.assertTrue(Main.servo_controller.enabled)
                    self.assertEqual(Main.servo_state["mode"], "auto")
                    self.assertFalse(Main.servo_state["prikladani_active"])

                    # 3) Siréna zní při deaktivovaném přikládání: stisk + puštění sirénu ztiší a přikládání NEZAPNE
                    stop_alarm_mock.reset_mock()
                    Main.siren_ontime = 0
                    Main.Start_alarm()
                    self.assertTrue(Main.alarm_active)
                    for _ in range(5):
                        pressed_for, should_exit = Main.process_button_tick(True, pressed_for, last_temperature=86.0)
                        self.assertFalse(should_exit)
                    pressed_for, should_exit = Main.process_button_tick(False, pressed_for, last_temperature=86.0)
                    self.assertFalse(should_exit)
                    stop_alarm_mock.assert_called_once()
                    self.assertFalse(Main.alarm_active)
                    self.assertFalse(Main.servo_controller.prikladani_active)
                    self.assertTrue(Main.servo_controller.enabled)
                    shutdown_mock.assert_not_called()
                finally:
                    Main.cleanup_system()

    def test_web_api_prikladani_sync_roundtrip(self):
        fake_gpio, _ = _make_fake_gpio()
        with tempfile.TemporaryDirectory() as tmpdir:
            kasa_settings_path = os.path.join(tmpdir, "kasa_settings.json")
            servo_settings_path = os.path.join(tmpdir, "servo_settings.json")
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
                    fake_sensor.get_temperature.return_value = 70.0
                    Server.sensor = fake_sensor
                    Server.server_history = Main.history
                    Server.server_maxTemp = Main.maxTemp
                    Server.server_averageTemp = Main.averageTemp
                    Server.server_temp_warn = Main.temp_warn
                    Server.server_kasa_state = Main.kasa_state
                    Server.server_kasa_settings_path = kasa_settings_path
                    Server.server_servo_state = Main.servo_state
                    Server.server_servo_settings_path = servo_settings_path

                    Main.servo_controller.update_for_temperature(70.0)
                    Main._publish_servo_state()
                    self.assertEqual(Main.servo_controller.current_percent, 50)

                    client = Server.app.test_client()
                    html = client.get("/").get_data(as_text=True)
                    self.assertIn('id="servo-prikladani-btn"', html)

                    # Aktivace přes web API
                    resp_on = client.post("/api/servo/prikladani", json={"active": True})
                    self.assertEqual(resp_on.status_code, 200)
                    data_on = resp_on.get_json()
                    self.assertTrue(data_on["prikladani_active"])
                    self.assertEqual(data_on["mode"], "prikladani")
                    self.assertEqual(data_on["current_percent"], 0)

                    Main.sync_servo_state(last_temperature=70.0)
                    self.assertTrue(Main.servo_controller.prikladani_active)
                    self.assertFalse(Main.servo_controller.enabled)
                    self.assertEqual(Main.servo_controller.current_percent, 0)
                    self.assertEqual(Main.servo_controller.current_angle, 180.0)

                    # Deaktivace přes web API (toggle bez těla)
                    resp_off = client.post("/api/servo/prikladani", json={})
                    self.assertEqual(resp_off.status_code, 200)
                    data_off = resp_off.get_json()
                    self.assertFalse(data_off["prikladani_active"])
                    self.assertTrue(data_off["enabled"])
                    self.assertEqual(data_off["mode"], "auto")

                    Main.sync_servo_state(last_temperature=78.0)
                    self.assertFalse(Main.servo_controller.prikladani_active)
                    self.assertTrue(Main.servo_controller.enabled)
                    self.assertEqual(Main.servo_controller.current_percent, 23)
                    self.assertEqual(Main.servo_controller.current_angle, 138.6)
                finally:
                    Server.server_kasa_state = None
                    Server.server_kasa_settings_path = None
                    Server.server_servo_state = None
                    Server.server_servo_settings_path = None
                    Main.cleanup_system()


class TestServoShutdownAndReboot(unittest.TestCase):
    def test_shutdown_closes_door_before_cleanup_and_poweroff(self):
        fake_gpio, _ = _make_fake_gpio()
        with tempfile.TemporaryDirectory() as tmpdir:
            kasa_settings_path = os.path.join(tmpdir, "kasa_settings.json")
            servo_settings_path = os.path.join(tmpdir, "servo_settings.json")
            call_order = []

            with mock.patch.object(Main, "GPIO", fake_gpio), \
                 mock.patch.object(ServoControl, "GPIO", fake_gpio), \
                 mock.patch.object(Main, "KASA_CONFIG_PATH", "/nonexistent/kasa.json"), \
                 mock.patch.object(Main, "KASA_SETTINGS_PATH", kasa_settings_path), \
                 mock.patch.object(Main, "SERVO_SETTINGS_PATH", servo_settings_path), \
                 mock.patch.object(Main, "bar", mock.MagicMock()), \
                 mock.patch.object(Main, "_run_power_action", side_effect=lambda a: call_order.append(("power", a))):
                Main._stop_event.clear()
                Main.init_shared_state()
                Main.servo_controller.settle_time = 0.0
                Main.servo_controller.update_for_temperature(50.0)
                Main._publish_servo_state()
                self.assertEqual(Main.servo_controller.current_percent, 100)

                orig_close = Main.servo_controller.close_door
                orig_cleanup = Main.cleanup_system

                def tracked_close():
                    res = orig_close()
                    call_order.append(("close", Main.servo_controller.current_percent))
                    return res

                def tracked_cleanup():
                    call_order.append(("cleanup", None))
                    return orig_cleanup()

                with mock.patch.object(Main.servo_controller, "close_door", side_effect=tracked_close), \
                     mock.patch.object(Main, "cleanup_system", side_effect=tracked_cleanup):
                    Main.ShutDown()

                self.assertEqual(Main.servo_controller.current_percent, 0)
                self.assertEqual(Main.servo_controller.current_angle, 180.0)
                self.assertFalse(Main.servo_controller.enabled)
                self.assertEqual(
                    call_order,
                    [("close", 0), ("cleanup", None), ("power", "poweroff")],
                )

    def test_hw_button_long_press_closes_door_via_shutdown(self):
        fake_gpio, _ = _make_fake_gpio()
        with tempfile.TemporaryDirectory() as tmpdir:
            kasa_settings_path = os.path.join(tmpdir, "kasa_settings.json")
            servo_settings_path = os.path.join(tmpdir, "servo_settings.json")
            with mock.patch.object(Main, "GPIO", fake_gpio), \
                 mock.patch.object(ServoControl, "GPIO", fake_gpio), \
                 mock.patch.object(Main, "KASA_CONFIG_PATH", "/nonexistent/kasa.json"), \
                 mock.patch.object(Main, "KASA_SETTINGS_PATH", kasa_settings_path), \
                 mock.patch.object(Main, "SERVO_SETTINGS_PATH", servo_settings_path), \
                 mock.patch.object(Main, "Stop_alarm"), \
                 mock.patch.object(Main, "bar", mock.MagicMock()), \
                 mock.patch.object(Main, "_run_power_action") as power_mock:
                Main._stop_event.clear()
                Main.init_shared_state()
                Main.servo_controller.settle_time = 0.0
                Main.siren_ontime = 0
                Main.servo_controller.update_for_temperature(50.0)
                self.assertEqual(Main.servo_controller.current_percent, 100)

                pressed_for, should_exit = Main.process_button_tick(
                    True, Main.press_for_turnoff - 1, last_temperature=50.0
                )
                self.assertTrue(should_exit)
                self.assertEqual(pressed_for, Main.press_for_turnoff)
                self.assertEqual(Main.servo_controller.current_percent, 0)
                self.assertEqual(Main.servo_controller.current_angle, 180.0)
                power_mock.assert_called_once_with("poweroff")

    def test_web_shutdown_requests_close_with_fallback_delay(self):
        fake_gpio, _ = _make_fake_gpio()
        with tempfile.TemporaryDirectory() as tmpdir:
            kasa_settings_path = os.path.join(tmpdir, "kasa_settings.json")
            servo_settings_path = os.path.join(tmpdir, "servo_settings.json")
            with mock.patch.object(Main, "GPIO", fake_gpio), \
                 mock.patch.object(ServoControl, "GPIO", fake_gpio), \
                 mock.patch.object(Main, "KASA_CONFIG_PATH", "/nonexistent/kasa.json"), \
                 mock.patch.object(Main, "KASA_SETTINGS_PATH", kasa_settings_path), \
                 mock.patch.object(Main, "SERVO_SETTINGS_PATH", servo_settings_path), \
                 mock.patch.object(Main, "bar", mock.MagicMock()), \
                 mock.patch.object(Main, "_run_power_action") as power_mock:
                Main._stop_event.clear()
                Main.init_shared_state()
                Main.servo_controller.settle_time = 0.0
                try:
                    Server.server_servo_state = Main.servo_state
                    Server.server_servo_settings_path = servo_settings_path
                    Main.servo_controller.update_for_temperature(50.0)
                    Main._publish_servo_state()
                    self.assertFalse(Main.is_shutdown_requested())

                    client = Server.app.test_client()
                    with mock.patch.object(Server, "_schedule_power_action") as sched_mock:
                        resp = client.get("/shutdown")
                        self.assertEqual(resp.status_code, 302)
                        sched_mock.assert_called_once_with("poweroff", delay=8)

                    self.assertTrue(Main.is_shutdown_requested())
                    self.assertEqual(Main.servo_state["current_percent"], 0)
                    self.assertEqual(Main.servo_state["current_angle"], 180.0)

                    Main.ShutDown()
                    self.assertEqual(Main.servo_controller.current_percent, 0)
                    power_mock.assert_called_once_with("poweroff")
                finally:
                    Server.server_servo_state = None
                    Server.server_servo_settings_path = None
                    Main.cleanup_system()

    def test_reboot_and_web_reboot_preserve_door_state(self):
        fake_gpio, fake_pwm = _make_fake_gpio()
        with tempfile.TemporaryDirectory() as tmpdir:
            kasa_settings_path = os.path.join(tmpdir, "kasa_settings.json")
            servo_settings_path = os.path.join(tmpdir, "servo_settings.json")
            with mock.patch.object(Main, "GPIO", fake_gpio), \
                 mock.patch.object(ServoControl, "GPIO", fake_gpio), \
                 mock.patch.object(Main, "KASA_CONFIG_PATH", "/nonexistent/kasa.json"), \
                 mock.patch.object(Main, "KASA_SETTINGS_PATH", kasa_settings_path), \
                 mock.patch.object(Main, "SERVO_SETTINGS_PATH", servo_settings_path), \
                 mock.patch.object(Main, "bar", mock.MagicMock()), \
                 mock.patch.object(Main, "_run_power_action") as power_mock:
                Main._stop_event.clear()
                Main.init_shared_state()
                Main.servo_controller.settle_time = 0.0
                try:
                    Server.server_servo_state = Main.servo_state
                    Server.server_servo_settings_path = servo_settings_path
                    Main.servo_controller.update_for_temperature(50.0)
                    Main._publish_servo_state()
                    self.assertEqual(Main.servo_controller.current_percent, 100)

                    # Web /reboot nesmí nastavit shutdown_requested ani pohnout servem
                    client = Server.app.test_client()
                    fake_pwm.ChangeDutyCycle.reset_mock()
                    with mock.patch.object(Server, "_schedule_power_action") as sched_mock:
                        resp = client.get("/reboot")
                        self.assertEqual(resp.status_code, 200)
                        sched_mock.assert_called_once_with("reboot")

                    self.assertFalse(Main.is_shutdown_requested())
                    self.assertEqual(Main.servo_state["current_percent"], 100)
                    fake_pwm.ChangeDutyCycle.assert_not_called()

                    # Main.Reboot() nesmí zavřít dvířka (může jen uvolnit PWM přes cleanup_system)
                    with mock.patch.object(Main.servo_controller, "close_door") as close_mock:
                        Main.Reboot()
                        close_mock.assert_not_called()

                    self.assertEqual(Main.servo_controller.current_percent, 100)
                    self.assertTrue(Main.servo_controller.enabled)
                    power_mock.assert_called_once_with("reboot")
                finally:
                    Server.server_servo_state = None
                    Server.server_servo_settings_path = None
                    Main.cleanup_system()


if __name__ == "__main__":
    unittest.main()
