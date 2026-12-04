import asyncio
import json
import os
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

# Přidáme kořen projektu do sys.path
PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

import KasaControl
from Temperature import TemperatureSensor


class FakeFeature:
    def __init__(self, value, minimum_value=5, maximum_value=30, fail_exc=None):
        self.value = value
        self.minimum_value = minimum_value
        self.maximum_value = maximum_value
        self.fail_exc = fail_exc
        self.set_calls = []

    async def set_value(self, value):
        if self.fail_exc is not None:
            raise self.fail_exc
        self.set_calls.append(value)
        self.value = value


class FakeKE100:
    def __init__(
        self,
        alias,
        device_id,
        target_temp=20.0,
        current_temp=19.5,
        frost_protection_on=False,
        online=True,
        fail_exc=None,
    ):
        self.alias = alias
        self.device_id = device_id
        self.model = "KE100"
        self.is_available = online
        self.sys_info = {
            "status": "online" if online else "offline",
            "target_temp": target_temp,
            "current_temp": current_temp,
            "frost_protection_on": frost_protection_on,
        }
        self.target_feature = FakeFeature(target_temp, fail_exc=fail_exc)
        self.temp_feature = FakeFeature(current_temp, minimum_value=-20, maximum_value=60)
        self.features = {
            "target_temperature": self.target_feature,
            "temperature": self.temp_feature,
            "state": FakeFeature(not frost_protection_on),
        }
        self.modules = {}


class FakeKH100Hub:
    def __init__(self, host, children, alias="Kasa Hub"):
        self.host = host
        self.alias = alias
        self.model = "KH100"
        self.device_type = "SMART.KASAHUB"
        self.children = children
        self.updated = False
        self.disconnected = False

    async def update(self):
        self.updated = True

    async def disconnect(self):
        self.disconnected = True


def make_fake_kasa_module(hub_factory, discover_map_factory=None):
    fake_kasa = types.ModuleType("kasa")

    class FakeCredentials:
        def __init__(self, username, password):
            self.username = username
            self.password = password

    class FakeDiscover:
        last_call = None

        @staticmethod
        async def discover_single(host, *, credentials=None, timeout=None, discovery_timeout=None):
            FakeDiscover.last_call = {
                "method": "discover_single",
                "host": host,
                "credentials": credentials,
                "timeout": timeout,
                "discovery_timeout": discovery_timeout,
            }
            return hub_factory(host, credentials)

        @staticmethod
        async def discover(*, credentials=None, timeout=None, discovery_timeout=None):
            FakeDiscover.last_call = {
                "method": "discover",
                "credentials": credentials,
                "timeout": timeout,
                "discovery_timeout": discovery_timeout,
            }
            if discover_map_factory is not None:
                return discover_map_factory(credentials)
            hub = hub_factory("192.168.1.50", credentials)
            return {"192.168.1.50": hub}

    fake_kasa.Credentials = FakeCredentials
    fake_kasa.Discover = FakeDiscover
    return fake_kasa


class TestKasaConfig(unittest.TestCase):
    def test_load_config_from_explicit_path_outside_repo(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = os.path.join(tmpdir, "kasa_config.json")
            with open(cfg_path, "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "hub_host": "192.168.1.55",
                        "username": "user@example.com",
                        "password": "secret-password",
                        "devices": ["Obývák"],
                        "timeout": 12,
                    },
                    fh,
                )

            cfg, resolved = KasaControl.load_kasa_config(config_path=cfg_path)
            self.assertEqual(resolved, cfg_path)
            self.assertEqual(cfg["hub_host"], "192.168.1.55")
            self.assertEqual(cfg["username"], "user@example.com")
            self.assertEqual(cfg["password"], "secret-password")
            self.assertEqual(cfg["devices"], ["Obývák"])
            self.assertEqual(cfg["timeout"], 12)

    def test_load_config_via_env_var(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = os.path.join(tmpdir, "external.json")
            with open(cfg_path, "w", encoding="utf-8") as fh:
                json.dump({"username": "u@e.cz", "password": "pw"}, fh)

            with mock.patch.dict(os.environ, {KasaControl.CONFIG_ENV_VAR: cfg_path}):
                cfg, resolved = KasaControl.load_kasa_config()
                self.assertEqual(resolved, cfg_path)
                self.assertIsNone(cfg["hub_host"])
                self.assertEqual(cfg["devices"], [])
                self.assertEqual(cfg["timeout"], KasaControl.DEFAULT_TIMEOUT)

    def test_missing_credentials_raises(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = os.path.join(tmpdir, "bad.json")
            with open(cfg_path, "w", encoding="utf-8") as fh:
                json.dump({"hub_host": "192.168.1.50", "username": "only@user.cz"}, fh)

            with self.assertRaises(ValueError):
                KasaControl.load_kasa_config(config_path=cfg_path)


class TestKasaThermostatLogic(unittest.TestCase):
    def test_hysteresis_thresholds(self):
        ctrl = KasaControl.KasaThermostatController(
            config_path="/nonexistent/file.json",
            high_temp_threshold=80,
            low_temp_threshold=70,
            high_target_temp=30,
            low_target_temp=5,
            start_worker=False,
        )
        # Překročení 80 °C -> 30 °C
        self.assertEqual(ctrl.compute_target_temperature(80.1), 30.0)
        self.assertEqual(ctrl.compute_target_temperature(95.0), 30.0)
        # Hranice a pásmo hystereze 70..80 °C -> beze změny (None)
        self.assertIsNone(ctrl.compute_target_temperature(80.0))
        self.assertIsNone(ctrl.compute_target_temperature(75.0))
        self.assertIsNone(ctrl.compute_target_temperature(70.0))
        # Pod 70 °C -> 5 °C
        self.assertEqual(ctrl.compute_target_temperature(69.9), 5.0)
        self.assertEqual(ctrl.compute_target_temperature(25.0), 5.0)
        # Neplatné čtení -> None
        self.assertIsNone(ctrl.compute_target_temperature(None))

    def test_set_all_thermostats_via_hub_and_disconnect(self):
        head1 = FakeKE100("Obývák", "id-1", target_temp=20.0)
        head2 = FakeKE100("Kuchyně", "id-2", target_temp=30.0, frost_protection_on=True)
        head3 = FakeKE100("Chodba", "id-3", target_temp=30.0, frost_protection_on=False)
        non_trv = types.SimpleNamespace(alias="Senzor", device_id="id-s", model="T310", features={})
        hub = FakeKH100Hub("192.168.1.50", [head1, head2, head3, non_trv])

        fake_kasa = make_fake_kasa_module(lambda host, creds: hub)
        config = {
            "hub_host": "192.168.1.50",
            "username": "user@example.com",
            "password": "secret",
            "devices": [],
            "timeout": 8,
        }

        with mock.patch.dict(sys.modules, {"kasa": fake_kasa}):
            result = asyncio.run(KasaControl.set_all_thermostats_temperature(config, 30.0))

        self.assertTrue(result["all_ok"])
        self.assertEqual(result["total"], 3)
        # head1 (20 -> 30) a head2 (frost_protection_on=True -> musí nastavit 30)
        self.assertEqual(head1.target_feature.set_calls, [30])
        self.assertEqual(head2.target_feature.set_calls, [30])
        # head3 už má 30 °C a frost_protection_on=False -> přeskočeno (šetří baterie)
        self.assertEqual(head3.target_feature.set_calls, [])
        self.assertTrue(hub.updated)
        self.assertTrue(hub.disconnected)
        self.assertEqual(fake_kasa.Discover.last_call["host"], "192.168.1.50")
        self.assertEqual(fake_kasa.Discover.last_call["credentials"].username, "user@example.com")

    def test_device_filter_and_offline_child(self):
        head1 = FakeKE100("Obývák", "id-1", target_temp=20.0, online=True)
        head2 = FakeKE100("Ložnice", "id-2", target_temp=20.0, online=False)
        head3 = FakeKE100("Sklep", "id-3", target_temp=20.0, online=True)
        hub = FakeKH100Hub("192.168.1.50", [head1, head2, head3])

        fake_kasa = make_fake_kasa_module(lambda host, creds: hub)
        config = {
            "hub_host": "192.168.1.50",
            "username": "user@example.com",
            "password": "secret",
            "devices": ["obývák", "id-2"],
            "timeout": 10,
        }

        with mock.patch.dict(sys.modules, {"kasa": fake_kasa}):
            result = asyncio.run(KasaControl.set_all_thermostats_temperature(config, 5.0))

        self.assertFalse(result["all_ok"])
        self.assertEqual(result["total"], 2)
        self.assertEqual(head1.target_feature.set_calls, [5])
        self.assertEqual(head2.target_feature.set_calls, [])
        self.assertEqual(head3.target_feature.set_calls, [])
        self.assertEqual(len(result["failed"]), 1)
        self.assertTrue(hub.disconnected)

    def test_background_worker_end_to_end_with_temperature_sensor(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            # Připravíme externí konfiguraci a simulované 1-wire čidlo
            cfg_path = os.path.join(tmpdir, "kasa_config.json")
            with open(cfg_path, "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "hub_host": "192.168.1.50",
                        "username": "user@example.com",
                        "password": "secret",
                    },
                    fh,
                )

            sensor_dir = os.path.join(tmpdir, "28-test")
            os.makedirs(sensor_dir)
            w1_file = os.path.join(sensor_dir, "w1_slave")

            def write_temp(temp_c):
                millideg = int(round(temp_c * 1000))
                with open(w1_file, "w", encoding="utf-8") as fh:
                    fh.write(f"aa 01 4b 46 7f ff 0c 10 87 : crc=87 YES\n")
                    fh.write(f"aa 01 4b 46 7f ff 0c 10 87 t={millideg}\n")

            sensor = TemperatureSensor("28-test", "Test sensor", base_path=tmpdir)
            head = FakeKE100("Radiátor", "ke-1", target_temp=21.0)
            applied_events = []

            def make_hub(host, creds):
                return FakeKH100Hub(host, [head])

            fake_kasa = make_fake_kasa_module(make_hub)

            orig_set = KasaControl.set_all_thermostats_temperature

            async def wrapped_set(cfg, target_temp):
                res = await orig_set(cfg, target_temp)
                applied_events.append(target_temp)
                return res

            with mock.patch.dict(sys.modules, {"kasa": fake_kasa}):
                with mock.patch.object(
                    KasaControl, "set_all_thermostats_temperature", side_effect=wrapped_set
                ):
                    ctrl = KasaControl.KasaThermostatController(
                        config_path=cfg_path,
                        high_temp_threshold=80,
                        low_temp_threshold=70,
                        high_target_temp=30,
                        low_target_temp=5,
                        retry_interval=0.2,
                        start_worker=True,
                    )
                    try:
                        # 1) 65 °C -> nastaví 5 °C
                        write_temp(65.0)
                        ctrl.update_for_temperature(sensor.get_temperature())
                        deadline = time.time() + 3.0
                        while ctrl.applied_target != 5.0 and time.time() < deadline:
                            time.sleep(0.05)
                        self.assertEqual(ctrl.applied_target, 5.0)
                        self.assertEqual(head.target_feature.set_calls, [5])

                        # 2) 75 °C (hystereze) -> nesmí poslat žádný nový příkaz
                        write_temp(75.0)
                        ctrl.update_for_temperature(sensor.get_temperature())
                        time.sleep(0.3)
                        self.assertEqual(ctrl.applied_target, 5.0)
                        self.assertEqual(head.target_feature.set_calls, [5])

                        # 3) 80.5 °C -> překročení 80 °C -> nastaví 30 °C
                        write_temp(80.5)
                        ctrl.update_for_temperature(sensor.get_temperature())
                        deadline = time.time() + 3.0
                        while ctrl.applied_target != 30.0 and time.time() < deadline:
                            time.sleep(0.05)
                        self.assertEqual(ctrl.applied_target, 30.0)
                        self.assertEqual(head.target_feature.set_calls, [5, 30])

                        # 4) 72 °C (hystereze při chladnutí) -> stále zůstává 30 °C
                        write_temp(72.0)
                        ctrl.update_for_temperature(sensor.get_temperature())
                        time.sleep(0.3)
                        self.assertEqual(ctrl.applied_target, 30.0)
                        self.assertEqual(head.target_feature.set_calls, [5, 30])

                        # 5) 69.5 °C -> pod 70 °C -> nastaví zpět 5 °C
                        write_temp(69.5)
                        ctrl.update_for_temperature(sensor.get_temperature())
                        deadline = time.time() + 3.0
                        while ctrl.applied_target != 5.0 and time.time() < deadline:
                            time.sleep(0.05)
                        self.assertEqual(ctrl.applied_target, 5.0)
                        self.assertEqual(head.target_feature.set_calls, [5, 30, 5])
                    finally:
                        ctrl.stop()

    def test_partial_failure_transition_still_updates_back_to_low(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = os.path.join(tmpdir, "kasa_config.json")
            with open(cfg_path, "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "hub_host": "192.168.1.50",
                        "username": "user@example.com",
                        "password": "secret",
                    },
                    fh,
                )

            head1 = FakeKE100("Hlavice1", "id-1", target_temp=20.0, online=True)
            head2 = FakeKE100("Hlavice2", "id-2", target_temp=20.0, online=True)
            fake_kasa = make_fake_kasa_module(lambda host, creds: FakeKH100Hub(host, [head1, head2]))

            with mock.patch.dict(sys.modules, {"kasa": fake_kasa}):
                ctrl = KasaControl.KasaThermostatController(
                    config_path=cfg_path,
                    retry_interval=0.2,
                    start_worker=False,
                )
                # Nejdříve obě na 5 °C
                ctrl.update_for_temperature(60.0)
                self.assertTrue(ctrl._run_apply_once(5.0))
                self.assertEqual(ctrl.applied_target, 5.0)

                # Pak head2 spadne offline a teplota stoupne nad 80 °C -> head1 dostane 30, head2 selže
                head2.is_available = False
                head2.sys_info["status"] = "offline"
                ctrl.update_for_temperature(82.0)
                self.assertIsNone(ctrl.applied_target)
                self.assertFalse(ctrl._run_apply_once(30.0))
                self.assertEqual(head1.target_feature.value, 30)

                # Nyní head2 zpět online a teplota klesne pod 70 °C -> head1 nesmí zůstat na 30 °C!
                head2.is_available = True
                head2.sys_info["status"] = "online"
                ctrl.update_for_temperature(65.0)
                self.assertIsNone(ctrl.applied_target)
                self.assertTrue(ctrl._run_apply_once(5.0))
                self.assertEqual(head1.target_feature.value, 5)
                self.assertEqual(head2.target_feature.value, 5)


if __name__ == "__main__":
    unittest.main()
