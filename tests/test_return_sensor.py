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
from Temperature import find_secondary_w1_sensor


class TestSecondaryReturnSensor(unittest.TestCase):
    def test_find_secondary_w1_sensor(self):
        with tempfile.TemporaryDirectory() as base_dir:
            main_dir = os.path.join(base_dir, "28-00000a10a10f")
            extra_dir = os.path.join(base_dir, "28-00000bbbbbbb")
            other_dir = os.path.join(base_dir, "w1_bus_master1")
            os.makedirs(main_dir)
            os.makedirs(other_dir)

            # Pouze hlavní čidlo -> None
            self.assertIsNone(find_secondary_w1_sensor("28-00000a10a10f", base_path=base_dir))
            # Chybějící adresář -> None
            self.assertIsNone(find_secondary_w1_sensor("28-00000a10a10f", base_path=os.path.join(base_dir, "missing")))

            # Přidáno druhé čidlo -> vrátí jeho sériové číslo
            os.makedirs(extra_dir)
            self.assertEqual(
                find_secondary_w1_sensor("28-00000a10a10f", base_path=base_dir),
                "28-00000bbbbbbb",
            )
            # Case-insensitive přeskočení hlavního čidla
            self.assertEqual(
                find_secondary_w1_sensor("28-00000A10A10F", base_path=base_dir),
                "28-00000bbbbbbb",
            )

    def test_main_read_return_temperature_and_disconnect(self):
        fake_gpio = mock.MagicMock()
        with tempfile.TemporaryDirectory() as base_dir:
            extra_serial = "28-00000bbbbbbb"
            extra_dir = os.path.join(base_dir, extra_serial)
            os.makedirs(extra_dir)
            slave_path = os.path.join(extra_dir, "w1_slave")
            with open(slave_path, "w", encoding="utf-8") as fh:
                fh.write("aa bb cc : crc=00 YES\nt=49375\n")

            with mock.patch.object(Main, "GPIO", fake_gpio), \
                 mock.patch.object(Main, "KASA_CONFIG_PATH", "/nonexistent/kasa.json"), \
                 mock.patch.object(Main, "return_tmp_sensor", None):
                Main._stop_event.clear()
                Main.init_shared_state()
                try:
                    # Začíná bez druhého čidla (na hostu není /sys/bus/w1/devices)
                    Main.tmp_sensor_return = None
                    val = Main.read_return_temperature(base_path=base_dir)
                    self.assertAlmostEqual(val, 49.375, places=3)
                    self.assertEqual(Main.tmp_sensor_return.serial, extra_serial)
                    self.assertEqual(Main.return_temp_state["serial"], extra_serial)
                    self.assertEqual(Main.return_temp_state["temperature"], 49.4)
                    self.assertTrue(Main.return_temp_state["connected"])

                    # Odpojení čidla -> vrátí None a odregistruje ho
                    os.remove(slave_path)
                    os.rmdir(extra_dir)
                    val_off = Main.read_return_temperature(base_path=base_dir)
                    self.assertIsNone(val_off)
                    self.assertIsNone(Main.tmp_sensor_return)
                    self.assertFalse(Main.return_temp_state["connected"])
                    self.assertIsNone(Main.return_temp_state["temperature"])
                finally:
                    Main.cleanup_system()

    def test_server_return_temp_api_and_html(self):
        fake_gpio = mock.MagicMock()
        with mock.patch.object(Main, "GPIO", fake_gpio), \
             mock.patch.object(Main, "KASA_CONFIG_PATH", "/nonexistent/kasa.json"):
            Main._stop_event.clear()
            Main.init_shared_state()
            try:
                fake_sensor = mock.MagicMock()
                fake_sensor.get_temperature.return_value = 68.5
                Server.sensor = fake_sensor
                Server.server_history = [60.0, 65.0, 68.5]
                Server.server_maxTemp = Main.maxTemp
                Server.server_averageTemp = Main.averageTemp
                Server.server_temp_warn = Main.temp_warn
                Server.server_kasa_state = Main.kasa_state
                Server.server_servo_state = Main.servo_state
                Server.server_sound_state = Main.sound_state
                Server.server_return_sensor = None
                Server.server_return_history = []
                Server.server_return_temp_state = None

                client = Server.app.test_client()

                # 1) Bez druhého čidla: API HTTP 200, Legenda skrytá
                api_none = client.get("/api/return_temp")
                self.assertEqual(api_none.status_code, 200)
                self.assertEqual(
                    api_none.get_json(),
                    {"serial": None, "connected": False, "temperature": None, "history": []},
                )
                html_none = client.get("/").get_data(as_text=True)
                self.assertIn('id="graph-legend" class="graph-legend hidden"', html_none)

                # 2) S druhým čidlem: API vrací teplotu i historii, Legenda viditelná
                fake_ret_sensor = mock.MagicMock()
                fake_ret_sensor.serial = "28-00000bbbbbbb"
                fake_ret_sensor.get_temperature.return_value = 51.4
                Server.server_return_sensor = fake_ret_sensor
                Server.server_return_history = [44.0, 48.5, 51.4]
                Server.server_return_temp_state = {
                    "serial": "28-00000bbbbbbb",
                    "temperature": 51.4,
                    "connected": True,
                }

                api_ok = client.get("/api/return_temp")
                self.assertEqual(api_ok.status_code, 200)
                self.assertEqual(
                    api_ok.get_json(),
                    {
                        "serial": "28-00000bbbbbbb",
                        "connected": True,
                        "temperature": 51.4,
                        "history": [44.0, 48.5, 51.4],
                    },
                )
                html_ok = client.get("/").get_data(as_text=True)
                self.assertIn('id="graph-legend" class="graph-legend "', html_ok)
                self.assertIn("Přívod:", html_ok)
                self.assertNotIn("2. čidlo (zpátečka)", html_ok)
                self.assertIn("51.4 °C", html_ok)
                self.assertIn("var historie_return = [44.0, 48.5, 51.4];", html_ok)
                self.assertIn("col-delta-label", html_ok)
            finally:
                Server.server_return_sensor = None
                Server.server_return_history = None
                Server.server_return_temp_state = None
                Server.server_kasa_state = None
                Server.server_servo_state = None
                Server.server_sound_state = None
                Main.cleanup_system()


if __name__ == "__main__":
    unittest.main()
