import asyncio
import json
import os
import sys
import tempfile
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
    def __init__(self, value, minimum_value=5, maximum_value=30, fail_exc=None, on_set=None):
        self.value = value
        self.minimum_value = minimum_value
        self.maximum_value = maximum_value
        self.fail_exc = fail_exc
        self.on_set = on_set
        self.set_calls = []

    async def set_value(self, value):
        if self.fail_exc is not None:
            raise self.fail_exc
        self.set_calls.append(value)
        self.value = value
        if self.on_set is not None:
            self.on_set(value)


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

        def _on_target_set(val):
            self.sys_info["target_temp"] = val
            self.sys_info["frost_protection_on"] = False
            self.state_feature.value = True

        def _on_state_set(val):
            self.sys_info["frost_protection_on"] = not bool(val)

        self.target_feature = FakeFeature(target_temp, fail_exc=fail_exc, on_set=_on_target_set)
        self.temp_feature = FakeFeature(current_temp, minimum_value=-20, maximum_value=60)
        self.state_feature = FakeFeature(not frost_protection_on, fail_exc=fail_exc, on_set=_on_state_set)
        self.features = {
            "target_temperature": self.target_feature,
            "temperature": self.temp_feature,
            "state": self.state_feature,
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


def make_five_real_heads():
    return [
        FakeKE100("Termostat koupelna patro", "80357753F54958D1054925105DCEA503235AEFC3", target_temp=30.0),
        FakeKE100("Termostat u Kuby", "8035A968888CD1EFB7F1774C172464CB20848FC5", target_temp=30.0),
        FakeKE100("Termostat ložnice", "8035148B26AC7189EDAFF6ADED75DBDD20AFF999", target_temp=30.0),
        FakeKE100("Term.pracovna", "8035A0BD268ED07CDFE9A82DA86007842359B109", target_temp=30.0),
        FakeKE100("Hynkův pokoj", "8035ED0FEA97BB275594B59A71F2B1D4225FCA1D", target_temp=30.0),
    ]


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
                        "devices": ["Termostat u Kuby"],
                        "timeout": 12,
                    },
                    fh,
                )

            cfg, resolved = KasaControl.load_kasa_config(config_path=cfg_path)
            self.assertEqual(resolved, cfg_path)
            self.assertEqual(cfg["hub_host"], "192.168.1.55")
            self.assertEqual(cfg["extra_hub_hosts"], [])
            self.assertEqual(cfg["username"], "user@example.com")
            self.assertEqual(cfg["password"], "secret-password")
            self.assertEqual(cfg["devices"], ["Termostat u Kuby"])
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
                self.assertEqual(cfg["extra_hub_hosts"], [])
                self.assertEqual(cfg["devices"], [])
                self.assertEqual(cfg["timeout"], KasaControl.DEFAULT_TIMEOUT)

    def test_load_config_extra_hub_hosts_variants_and_dedup(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            # 1) Seznam extra_hub_hosts včetně duplicit, mezer a kolize s hub_host
            cfg_list = os.path.join(tmpdir, "list.json")
            with open(cfg_list, "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "hub_host": "192.168.1.50",
                        "extra_hub_hosts": [
                            " 192.168.1.51 ",
                            "192.168.1.50",
                            "",
                            "192.168.1.51",
                            "192.168.1.52",
                        ],
                        "username": "u@e.cz",
                        "password": "pw",
                    },
                    fh,
                )
            cfg, _ = KasaControl.load_kasa_config(config_path=cfg_list)
            self.assertEqual(cfg["hub_host"], "192.168.1.50")
            self.assertEqual(cfg["extra_hub_hosts"], ["192.168.1.51", "192.168.1.52"])

            # 2) Jediný řetězec extra_hub_hosts
            cfg_str = os.path.join(tmpdir, "str.json")
            with open(cfg_str, "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "hub_host": "192.168.1.50",
                        "extra_hub_hosts": " 192.168.1.51 ",
                        "username": "u@e.cz",
                        "password": "pw",
                    },
                    fh,
                )
            cfg, _ = KasaControl.load_kasa_config(config_path=cfg_str)
            self.assertEqual(cfg["hub_host"], "192.168.1.50")
            self.assertEqual(cfg["extra_hub_hosts"], ["192.168.1.51"])

            # 3) hub_hosts fallback když hub_host chybí
            cfg_hosts = os.path.join(tmpdir, "hosts.json")
            with open(cfg_hosts, "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "hub_hosts": ["192.168.1.50", "192.168.1.51", "192.168.1.50"],
                        "username": "u@e.cz",
                        "password": "pw",
                    },
                    fh,
                )
            cfg, _ = KasaControl.load_kasa_config(config_path=cfg_hosts)
            self.assertEqual(cfg["hub_host"], "192.168.1.50")
            self.assertEqual(cfg["extra_hub_hosts"], ["192.168.1.51"])

    def test_load_config_invalid_extra_hub_hosts_raises(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            for idx, payload in enumerate(
                [
                    {"username": "u@e.cz", "password": "pw", "extra_hub_hosts": 123},
                    {"username": "u@e.cz", "password": "pw", "extra_hub_hosts": True},
                    {"username": "u@e.cz", "password": "pw", "extra_hub_hosts": {"host": "1.2.3.4"}},
                    {"username": "u@e.cz", "password": "pw", "extra_hub_hosts": ["192.168.1.51", 42]},
                    {"username": "u@e.cz", "password": "pw", "hub_hosts": "192.168.1.50"},
                ]
            ):
                cfg_path = os.path.join(tmpdir, f"invalid_{idx}.json")
                with open(cfg_path, "w", encoding="utf-8") as fh:
                    json.dump(payload, fh)
                with self.assertRaises(ValueError):
                    KasaControl.load_kasa_config(config_path=cfg_path)

    def test_missing_credentials_raises(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = os.path.join(tmpdir, "bad.json")
            with open(cfg_path, "w", encoding="utf-8") as fh:
                json.dump({"hub_host": "192.168.1.50", "username": "only@user.cz"}, fh)

            with self.assertRaises(ValueError):
                KasaControl.load_kasa_config(config_path=cfg_path)


class TestKasaThermostatZones(unittest.TestCase):
    def test_compute_five_zones_and_downward_hysteresis(self):
        ctrl = KasaControl.KasaThermostatController(
            config_path="/nonexistent/file.json",
            low_temp_threshold=50,
            low_middle_temp_threshold=60,
            high_middle_temp_threshold=70,
            high_temp_threshold=80,
            hysteresis=0.5,
            start_worker=False,
        )
        # Přímé vyhodnocení všech 5 zón bez předchozí zóny
        self.assertEqual(ctrl.compute_zone(45.0), KasaControl.ZONE_OFF)
        self.assertEqual(ctrl.compute_zone(50.0), KasaControl.ZONE_LOW_MIDDLE)
        self.assertEqual(ctrl.compute_zone(59.9), KasaControl.ZONE_LOW_MIDDLE)
        self.assertEqual(ctrl.compute_zone(60.0), KasaControl.ZONE_MIDDLE)
        self.assertEqual(ctrl.compute_zone(69.9), KasaControl.ZONE_MIDDLE)
        self.assertEqual(ctrl.compute_zone(70.0), KasaControl.ZONE_HIGH_MIDDLE)
        self.assertEqual(ctrl.compute_zone(80.0), KasaControl.ZONE_HIGH_MIDDLE)
        self.assertEqual(ctrl.compute_zone(80.1), KasaControl.ZONE_OVERHEAT)
        self.assertIsNone(ctrl.compute_zone(None))

        # Sestupná hystereze 0.5 °C zabrání kmitání těsně pod hranicí
        self.assertEqual(ctrl.compute_zone(79.7, KasaControl.ZONE_OVERHEAT), KasaControl.ZONE_OVERHEAT)
        self.assertEqual(ctrl.compute_zone(79.4, KasaControl.ZONE_OVERHEAT), KasaControl.ZONE_HIGH_MIDDLE)
        self.assertEqual(ctrl.compute_zone(69.7, KasaControl.ZONE_HIGH_MIDDLE), KasaControl.ZONE_HIGH_MIDDLE)
        self.assertEqual(ctrl.compute_zone(69.4, KasaControl.ZONE_HIGH_MIDDLE), KasaControl.ZONE_MIDDLE)
        self.assertEqual(ctrl.compute_zone(49.7, KasaControl.ZONE_LOW_MIDDLE), KasaControl.ZONE_LOW_MIDDLE)
        self.assertEqual(ctrl.compute_zone(49.4, KasaControl.ZONE_LOW_MIDDLE), KasaControl.ZONE_OFF)

    def test_all_five_zones_profiles_and_disabled_head_behavior(self):
        heads = make_five_real_heads()
        by_alias = {h.alias: h for h in heads}
        hub = FakeKH100Hub("192.168.1.50", heads)
        fake_kasa = make_fake_kasa_module(lambda host, creds: hub)
        config = {
            "hub_host": "192.168.1.50",
            "username": "user@example.com",
            "password": "secret",
            "devices": [],
            "timeout": 8,
        }

        # Vypneme "Termostat u Kuby" a "Term.pracovna" v nastavení
        switches = {
            "Termostat u Kuby": False,
            "Termostat koupelna patro": True,
            "Term.pracovna": False,
            "Hynkův pokoj": True,
        }
        # Nastavíme jim odlišnou výchozí hodnotu, abychom ověřili, že na ně zóny 1–4 nesahají
        by_alias["Termostat u Kuby"].target_feature.value = 19.0
        by_alias["Termostat u Kuby"].sys_info["target_temp"] = 19.0
        by_alias["Term.pracovna"].target_feature.value = 21.0
        by_alias["Term.pracovna"].sys_info["target_temp"] = 21.0

        with mock.patch.dict(sys.modules, {"kasa": fake_kasa}):
            # Zóna 1 (OFF): aktivní hlavice se vypnou (frost_protection_on=True), vypnuté v nastavení se neovládají
            res1 = asyncio.run(KasaControl.apply_zone_profile(config, KasaControl.ZONE_OFF, device_switches=switches))
            self.assertTrue(res1["all_ok"])
            self.assertTrue(by_alias["Termostat ložnice"].sys_info["frost_protection_on"])
            self.assertTrue(by_alias["Termostat koupelna patro"].sys_info["frost_protection_on"])
            self.assertTrue(by_alias["Hynkův pokoj"].sys_info["frost_protection_on"])
            # Vypnuté hlavice zůstaly nedotčené
            self.assertFalse(by_alias["Termostat u Kuby"].sys_info["frost_protection_on"])
            self.assertEqual(by_alias["Termostat u Kuby"].target_feature.set_calls, [])
            self.assertEqual(by_alias["Term.pracovna"].target_feature.set_calls, [])

            # Zóna 2 (LOW_MIDDLE): ložnice=16, koupelna=18, Hynkův pokoj=18; Kuba & pracovna přeskočeny
            res2 = asyncio.run(KasaControl.apply_zone_profile(config, KasaControl.ZONE_LOW_MIDDLE, device_switches=switches))
            self.assertTrue(res2["all_ok"])
            self.assertEqual(by_alias["Termostat ložnice"].target_feature.value, 16)
            self.assertEqual(by_alias["Termostat koupelna patro"].target_feature.value, 18)
            self.assertEqual(by_alias["Hynkův pokoj"].target_feature.value, 18)
            self.assertEqual(by_alias["Termostat u Kuby"].target_feature.set_calls, [])
            self.assertEqual(by_alias["Term.pracovna"].target_feature.set_calls, [])

            # Zóna 3 (MIDDLE): ložnice=20, koupelna=20, Hynkův pokoj=22; při zapnutí všech i Kuba=16, pracovna=22
            all_on = KasaControl.get_default_device_switches()
            res3 = asyncio.run(KasaControl.apply_zone_profile(config, KasaControl.ZONE_MIDDLE, device_switches=all_on))
            self.assertTrue(res3["all_ok"])
            self.assertEqual(by_alias["Termostat u Kuby"].target_feature.value, 16)
            self.assertEqual(by_alias["Termostat ložnice"].target_feature.value, 20)
            self.assertEqual(by_alias["Termostat koupelna patro"].target_feature.value, 20)
            self.assertEqual(by_alias["Term.pracovna"].target_feature.value, 22)
            self.assertEqual(by_alias["Hynkův pokoj"].target_feature.value, 22)

            # Zóna 4 (HIGH_MIDDLE): Kuba=20, ložnice=21, koupelna=21, pracovna=24, Hynkův pokoj=24
            res4 = asyncio.run(KasaControl.apply_zone_profile(config, KasaControl.ZONE_HIGH_MIDDLE, device_switches=all_on))
            self.assertTrue(res4["all_ok"])
            self.assertEqual(by_alias["Termostat u Kuby"].target_feature.value, 20)
            self.assertEqual(by_alias["Termostat ložnice"].target_feature.value, 21)
            self.assertEqual(by_alias["Termostat koupelna patro"].target_feature.value, 21)
            self.assertEqual(by_alias["Term.pracovna"].target_feature.value, 24)
            self.assertEqual(by_alias["Hynkův pokoj"].target_feature.value, 24)

            # Zóna 5 (OVERHEAT > HIGH_TEMP_THRESHOLD): VŠECHNY hlavice na 30 °C I KDYŽ jsou vypnuté v nastavení!
            res5 = asyncio.run(KasaControl.apply_zone_profile(config, KasaControl.ZONE_OVERHEAT, device_switches=switches))
            self.assertTrue(res5["all_ok"])
            for alias, head in by_alias.items():
                self.assertEqual(head.target_feature.value, 30, f"{alias} musí být v nouzové zóně na 30 °C")
                self.assertFalse(head.sys_info["frost_protection_on"])

        self.assertTrue(hub.disconnected)

    def test_background_worker_end_to_end_with_temperature_sensor(self):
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

            sensor_dir = os.path.join(tmpdir, "28-test")
            os.makedirs(sensor_dir)
            w1_file = os.path.join(sensor_dir, "w1_slave")

            def write_temp(temp_c):
                millideg = int(round(temp_c * 1000))
                with open(w1_file, "w", encoding="utf-8") as fh:
                    fh.write("aa 01 4b 46 7f ff 0c 10 87 : crc=87 YES\n")
                    fh.write(f"aa 01 4b 46 7f ff 0c 10 87 t={millideg}\n")

            sensor = TemperatureSensor("28-test", "Test sensor", base_path=tmpdir)
            heads = make_five_real_heads()
            by_alias = {h.alias: h for h in heads}
            fake_kasa = make_fake_kasa_module(lambda host, creds: FakeKH100Hub(host, heads))

            with mock.patch.dict(sys.modules, {"kasa": fake_kasa}):
                ctrl = KasaControl.KasaThermostatController(
                    config_path=cfg_path,
                    low_temp_threshold=50,
                    low_middle_temp_threshold=60,
                    high_middle_temp_threshold=70,
                    high_temp_threshold=80,
                    hysteresis=0.5,
                    retry_interval=0.2,
                    start_worker=True,
                )
                try:
                    # 45 °C -> zóna OFF (všechny hlavice vypnuté)
                    write_temp(45.0)
                    ctrl.update_for_temperature(sensor.get_temperature())
                    deadline = time.time() + 3.0
                    while ctrl.applied_zone != KasaControl.ZONE_OFF and time.time() < deadline:
                        time.sleep(0.05)
                    self.assertEqual(ctrl.applied_zone, KasaControl.ZONE_OFF)
                    self.assertTrue(by_alias["Termostat ložnice"].sys_info["frost_protection_on"])

                    # 65 °C -> zóna MIDDLE
                    write_temp(65.0)
                    ctrl.update_for_temperature(sensor.get_temperature())
                    deadline = time.time() + 3.0
                    while ctrl.applied_zone != KasaControl.ZONE_MIDDLE and time.time() < deadline:
                        time.sleep(0.05)
                    self.assertEqual(ctrl.applied_zone, KasaControl.ZONE_MIDDLE)
                    self.assertEqual(by_alias["Term.pracovna"].target_feature.value, 22)
                    self.assertEqual(by_alias["Termostat u Kuby"].target_feature.value, 16)

                    # 82 °C -> zóna OVERHEAT (vše na 30 °C)
                    write_temp(82.0)
                    ctrl.update_for_temperature(sensor.get_temperature())
                    deadline = time.time() + 3.0
                    while ctrl.applied_zone != KasaControl.ZONE_OVERHEAT and time.time() < deadline:
                        time.sleep(0.05)
                    self.assertEqual(ctrl.applied_zone, KasaControl.ZONE_OVERHEAT)
                    self.assertEqual(by_alias["Termostat u Kuby"].target_feature.value, 30)
                finally:
                    ctrl.stop()

    def test_offline_child_marks_apply_incomplete_and_recovers(self):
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

            heads = make_five_real_heads()
            by_alias = {h.alias: h for h in heads}
            fake_kasa = make_fake_kasa_module(lambda host, creds: FakeKH100Hub(host, heads))

            with mock.patch.dict(sys.modules, {"kasa": fake_kasa}):
                ctrl = KasaControl.KasaThermostatController(
                    config_path=cfg_path,
                    retry_interval=0.2,
                    start_worker=False,
                )
                by_alias["Hynkův pokoj"].is_available = False
                by_alias["Hynkův pokoj"].sys_info["status"] = "offline"

                ctrl.update_for_temperature(75.0)
                self.assertFalse(ctrl._run_apply_once(KasaControl.ZONE_HIGH_MIDDLE))
                self.assertIsNone(ctrl.applied_zone)
                self.assertEqual(by_alias["Term.pracovna"].target_feature.value, 24)

                # Hlavice se vrátí online -> zóna se dokončí
                by_alias["Hynkův pokoj"].is_available = True
                by_alias["Hynkův pokoj"].sys_info["status"] = "online"
                self.assertTrue(ctrl._run_apply_once(KasaControl.ZONE_HIGH_MIDDLE))
                self.assertEqual(ctrl.applied_zone, KasaControl.ZONE_HIGH_MIDDLE)
                self.assertEqual(by_alias["Hynkův pokoj"].target_feature.value, 24)

    def test_hub_connection_status_tracking_and_recovery(self):
        # 1) Chybějící konfigurace -> hub_connected is False + vyplněná chyba
        missing_ctrl = KasaControl.KasaThermostatController(
            config_path="/nonexistent/kasa_missing.json",
            start_worker=False,
        )
        self.assertIs(missing_ctrl.hub_connected, False)
        self.assertTrue(missing_ctrl.hub_error)
        self.assertEqual(
            missing_ctrl.get_hub_status(),
            {"hub_connected": False, "hub_error": missing_ctrl.hub_error},
        )

        # 2) Připojení -> výpadek -> obnovení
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

            should_fail = {"value": False}

            def hub_factory(host, creds):
                if should_fail["value"]:
                    raise ConnectionError("Brána KH100 neodpovídá.")
                return FakeKH100Hub(host, [])

            fake_kasa = make_fake_kasa_module(hub_factory)
            with mock.patch.dict(sys.modules, {"kasa": fake_kasa}):
                ctrl = KasaControl.KasaThermostatController(
                    config_path=cfg_path,
                    hub_check_interval=60.0,
                    start_worker=False,
                )
                self.assertIsNone(ctrl.hub_connected)

                # Úspěšná kontrola
                self.assertTrue(ctrl._check_hub_connection_once())
                self.assertIs(ctrl.hub_connected, True)
                self.assertIsNone(ctrl.hub_error)

                # Výpadek hubu
                should_fail["value"] = True
                self.assertFalse(ctrl._check_hub_connection_once())
                self.assertIs(ctrl.hub_connected, False)
                self.assertIn("KH100", ctrl.hub_error)

                # Obnovení připojení
                should_fail["value"] = False
                self.assertTrue(ctrl._check_hub_connection_once())
                self.assertIs(ctrl.hub_connected, True)
                self.assertIsNone(ctrl.hub_error)


class TestKasaZoneProfiles(unittest.TestCase):
    def test_custom_zone_profiles_applied_to_heads(self):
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

            heads = make_five_real_heads()
            heads_by_alias = {h.alias: h for h in heads}
            fake_kasa = make_fake_kasa_module(lambda host, creds: FakeKH100Hub(host, heads))

            custom_profiles = KasaControl.get_default_zone_profiles()
            custom_profiles[KasaControl.ZONE_MIDDLE]["Termostat u Kuby"] = 19.5
            custom_profiles[KasaControl.ZONE_MIDDLE]["Term.pracovna"] = 24.0

            with mock.patch.dict(sys.modules, {"kasa": fake_kasa}):
                ctrl = KasaControl.KasaThermostatController(
                    config_path=cfg_path,
                    start_worker=False,
                )
                ctrl.set_zone_profiles(custom_profiles)
                self.assertEqual(ctrl.zone_profiles, custom_profiles)
                self.assertTrue(ctrl._run_apply_once(KasaControl.ZONE_MIDDLE))

            self.assertEqual(heads_by_alias["Termostat u Kuby"].target_feature.value, 19.5)
            self.assertEqual(heads_by_alias["Term.pracovna"].target_feature.value, 24)
            # Ostatní hlavice zůstávají na výchozích hodnotách zóny middle
            self.assertEqual(heads_by_alias["Termostat ložnice"].target_feature.value, 20)


class TestKasaOverheatRestore(unittest.TestCase):
    def _make_config(self, tmpdir):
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
        config = {
            "hub_host": "192.168.1.50",
            "username": "user@example.com",
            "password": "secret",
            "devices": [],
            "timeout": 8,
        }
        return cfg_path, config

    def test_disabled_head_manual_temp_saved_restored_and_skipped_afterwards(self):
        heads = make_five_real_heads()
        by_alias = {h.alias: h for h in heads}
        kuba = by_alias["Termostat u Kuby"]
        kuba.target_feature.value = 19.5
        kuba.sys_info["target_temp"] = 19.5
        kuba.sys_info["frost_protection_on"] = False
        kuba.state_feature.value = True

        hub = FakeKH100Hub("192.168.1.50", heads)
        fake_kasa = make_fake_kasa_module(lambda host, creds: hub)
        switches = KasaControl.get_default_device_switches()
        switches["Termostat u Kuby"] = False
        backup = {}
        config = {
            "hub_host": "192.168.1.50",
            "username": "user@example.com",
            "password": "secret",
            "devices": [],
            "timeout": 8,
        }

        with mock.patch.dict(sys.modules, {"kasa": fake_kasa}):
            # Přehřátí -> vypnutá hlavice se nastaví na 30 °C a uloží původních 19.5 °C
            res_over = asyncio.run(
                KasaControl.apply_zone_profile(
                    config,
                    KasaControl.ZONE_OVERHEAT,
                    device_switches=switches,
                    overheat_temp=30.0,
                    overheat_backup=backup,
                )
            )
            self.assertTrue(res_over["all_ok"])
            self.assertEqual(kuba.target_feature.value, 30.0)
            self.assertIn("termostat u kuby", backup)
            self.assertEqual(
                backup["termostat u kuby"],
                {
                    "alias": "Termostat u Kuby",
                    "frost_protection_on": False,
                    "target_temperature": 19.5,
                },
            )

            # Ochlazení do bezpečné zóny -> hlavice se vrátí na 19.5 °C a záloha se smaže
            res_cool = asyncio.run(
                KasaControl.apply_zone_profile(
                    config,
                    KasaControl.ZONE_HIGH_MIDDLE,
                    device_switches=switches,
                    overheat_backup=backup,
                )
            )
            self.assertTrue(res_cool["all_ok"])
            self.assertEqual(kuba.target_feature.value, 19.5)
            self.assertFalse(kuba.sys_info["frost_protection_on"])
            self.assertEqual(backup, {})
            # Aktivní hlavice dostaly profil HIGH_MIDDLE
            self.assertEqual(by_alias["Termostat ložnice"].target_feature.value, 21)

            # Další změna bezpečné zóny -> vypnutá hlavice se znovu přeskočí a zůstane na 19.5 °C
            calls_before = list(kuba.target_feature.set_calls)
            res_next = asyncio.run(
                KasaControl.apply_zone_profile(
                    config,
                    KasaControl.ZONE_LOW_MIDDLE,
                    device_switches=switches,
                    overheat_backup=backup,
                )
            )
            self.assertTrue(res_next["all_ok"])
            self.assertEqual(kuba.target_feature.value, 19.5)
            self.assertEqual(kuba.target_feature.set_calls, calls_before)
            self.assertEqual(by_alias["Termostat ložnice"].target_feature.value, 16)

    def test_disabled_head_off_saved_and_restored_to_off(self):
        heads = make_five_real_heads()
        by_alias = {h.alias: h for h in heads}
        pracovna = by_alias["Term.pracovna"]
        pracovna.target_feature.value = 21.0
        pracovna.sys_info["target_temp"] = 21.0
        pracovna.sys_info["frost_protection_on"] = True
        pracovna.state_feature.value = False

        hub = FakeKH100Hub("192.168.1.50", heads)
        fake_kasa = make_fake_kasa_module(lambda host, creds: hub)
        switches = KasaControl.get_default_device_switches()
        switches["Term.pracovna"] = False
        backup = {}
        config = {
            "hub_host": "192.168.1.50",
            "username": "user@example.com",
            "password": "secret",
            "devices": [],
            "timeout": 8,
        }

        with mock.patch.dict(sys.modules, {"kasa": fake_kasa}):
            # Přehřátí -> vypnutá hlavice se otevře na 30 °C, uloží se frost_protection_on=True
            res_over = asyncio.run(
                KasaControl.apply_zone_profile(
                    config,
                    KasaControl.ZONE_OVERHEAT,
                    device_switches=switches,
                    overheat_temp=30.0,
                    overheat_backup=backup,
                )
            )
            self.assertTrue(res_over["all_ok"])
            self.assertEqual(pracovna.target_feature.value, 30.0)
            self.assertFalse(pracovna.sys_info["frost_protection_on"])
            self.assertTrue(backup["term.pracovna"]["frost_protection_on"])

            # Ochlazení -> hlavice se znovu vypne a záloha se vymaže
            res_cool = asyncio.run(
                KasaControl.apply_zone_profile(
                    config,
                    KasaControl.ZONE_MIDDLE,
                    device_switches=switches,
                    overheat_backup=backup,
                )
            )
            self.assertTrue(res_cool["all_ok"])
            self.assertTrue(pracovna.sys_info["frost_protection_on"])
            self.assertFalse(pracovna.state_feature.value)
            self.assertNotIn("term.pracovna", backup)
            self.assertEqual(by_alias["Termostat ložnice"].target_feature.value, 20)

    def test_overheat_retry_does_not_overwrite_saved_original_temp(self):
        heads = make_five_real_heads()
        by_alias = {h.alias: h for h in heads}
        kuba = by_alias["Termostat u Kuby"]
        kuba.target_feature.value = 19.5
        kuba.sys_info["target_temp"] = 19.5
        kuba.sys_info["frost_protection_on"] = False
        kuba.state_feature.value = True

        # Jiná hlavice je na prvním pokusu offline -> vyvolá opakovaný běh ZONE_OVERHEAT
        by_alias["Hynkův pokoj"].is_available = False
        by_alias["Hynkův pokoj"].sys_info["status"] = "offline"

        hub = FakeKH100Hub("192.168.1.50", heads)
        fake_kasa = make_fake_kasa_module(lambda host, creds: hub)
        switches = KasaControl.get_default_device_switches()
        switches["Termostat u Kuby"] = False
        backup = {}
        config = {
            "hub_host": "192.168.1.50",
            "username": "user@example.com",
            "password": "secret",
            "devices": [],
            "timeout": 8,
        }

        with mock.patch.dict(sys.modules, {"kasa": fake_kasa}):
            res1 = asyncio.run(
                KasaControl.apply_zone_profile(
                    config,
                    KasaControl.ZONE_OVERHEAT,
                    device_switches=switches,
                    overheat_temp=30.0,
                    overheat_backup=backup,
                )
            )
            self.assertFalse(res1["all_ok"])
            self.assertEqual(kuba.target_feature.value, 30.0)
            self.assertEqual(backup["termostat u kuby"]["target_temperature"], 19.5)

            # Druhý pokus v zóně OVERHEAT nesmí přepsat 19.5 °C na 30.0 °C
            by_alias["Hynkův pokoj"].is_available = True
            by_alias["Hynkův pokoj"].sys_info["status"] = "online"
            res2 = asyncio.run(
                KasaControl.apply_zone_profile(
                    config,
                    KasaControl.ZONE_OVERHEAT,
                    device_switches=switches,
                    overheat_temp=30.0,
                    overheat_backup=backup,
                )
            )
            self.assertTrue(res2["all_ok"])
            self.assertEqual(backup["termostat u kuby"]["target_temperature"], 19.5)

            # Ochlazení obnoví původních 19.5 °C
            res_cool = asyncio.run(
                KasaControl.apply_zone_profile(
                    config,
                    KasaControl.ZONE_MIDDLE,
                    device_switches=switches,
                    overheat_backup=backup,
                )
            )
            self.assertTrue(res_cool["all_ok"])
            self.assertEqual(kuba.target_feature.value, 19.5)
            self.assertEqual(backup, {})

    def test_offline_disabled_head_not_backed_up_during_overheat_or_failed_set(self):
        heads = make_five_real_heads()
        by_alias = {h.alias: h for h in heads}
        kuba = by_alias["Termostat u Kuby"]
        kuba.target_feature.value = 18.5
        kuba.sys_info["target_temp"] = 18.5
        kuba.is_available = False
        kuba.sys_info["status"] = "offline"

        hub = FakeKH100Hub("192.168.1.50", heads)
        fake_kasa = make_fake_kasa_module(lambda host, creds: hub)
        switches = KasaControl.get_default_device_switches()
        switches["Termostat u Kuby"] = False
        backup = {}
        config = {
            "hub_host": "192.168.1.50",
            "username": "user@example.com",
            "password": "secret",
            "devices": [],
            "timeout": 8,
        }

        with mock.patch.dict(sys.modules, {"kasa": fake_kasa}):
            # Offline během přehřátí -> nesmí se uložit falešná záloha
            res_off = asyncio.run(
                KasaControl.apply_zone_profile(
                    config,
                    KasaControl.ZONE_OVERHEAT,
                    device_switches=switches,
                    overheat_temp=30.0,
                    overheat_backup=backup,
                )
            )
            self.assertFalse(res_off["all_ok"])
            self.assertNotIn("termostat u kuby", backup)

            # Online, ale zápis selže výjimkou -> nesmí se uložit záloha
            kuba.is_available = True
            kuba.sys_info["status"] = "online"
            kuba.target_feature.fail_exc = RuntimeError("timeout")
            res_err = asyncio.run(
                KasaControl.apply_zone_profile(
                    config,
                    KasaControl.ZONE_OVERHEAT,
                    device_switches=switches,
                    overheat_temp=30.0,
                    overheat_backup=backup,
                )
            )
            self.assertFalse(res_err["all_ok"])
            self.assertNotIn("termostat u kuby", backup)

            # Nyní zápis proběhne -> uloží se skutečných 18.5 °C
            kuba.target_feature.fail_exc = None
            res_ok = asyncio.run(
                KasaControl.apply_zone_profile(
                    config,
                    KasaControl.ZONE_OVERHEAT,
                    device_switches=switches,
                    overheat_temp=30.0,
                    overheat_backup=backup,
                )
            )
            self.assertTrue(res_ok["all_ok"])
            self.assertEqual(backup["termostat u kuby"]["target_temperature"], 18.5)

    def test_disabled_head_offline_during_cooldown_preserves_backup_and_retries(self):
        heads = make_five_real_heads()
        by_alias = {h.alias: h for h in heads}
        kuba = by_alias["Termostat u Kuby"]
        kuba.target_feature.value = 19.5
        kuba.sys_info["target_temp"] = 19.5

        hub = FakeKH100Hub("192.168.1.50", heads)
        fake_kasa = make_fake_kasa_module(lambda host, creds: hub)
        switches = KasaControl.get_default_device_switches()
        switches["Termostat u Kuby"] = False
        backup = {}
        config = {
            "hub_host": "192.168.1.50",
            "username": "user@example.com",
            "password": "secret",
            "devices": [],
            "timeout": 8,
        }

        with mock.patch.dict(sys.modules, {"kasa": fake_kasa}):
            res_over = asyncio.run(
                KasaControl.apply_zone_profile(
                    config,
                    KasaControl.ZONE_OVERHEAT,
                    device_switches=switches,
                    overheat_temp=30.0,
                    overheat_backup=backup,
                )
            )
            self.assertTrue(res_over["all_ok"])
            self.assertIn("termostat u kuby", backup)

            # Během ochlazení hlavice vypadne offline -> all_ok=False a záloha zůstává
            kuba.is_available = False
            kuba.sys_info["status"] = "offline"
            res_cool_fail = asyncio.run(
                KasaControl.apply_zone_profile(
                    config,
                    KasaControl.ZONE_HIGH_MIDDLE,
                    device_switches=switches,
                    overheat_backup=backup,
                )
            )
            self.assertFalse(res_cool_fail["all_ok"])
            self.assertIn("termostat u kuby", backup)
            self.assertEqual(backup["termostat u kuby"]["target_temperature"], 19.5)

            # Po návratu online se obnoví původních 19.5 °C a záloha se vymaže
            kuba.is_available = True
            kuba.sys_info["status"] = "online"
            res_cool_ok = asyncio.run(
                KasaControl.apply_zone_profile(
                    config,
                    KasaControl.ZONE_HIGH_MIDDLE,
                    device_switches=switches,
                    overheat_backup=backup,
                )
            )
            self.assertTrue(res_cool_ok["all_ok"])
            self.assertEqual(kuba.target_feature.value, 19.5)
            self.assertEqual(backup, {})

    def test_reenabling_disabled_head_before_cooldown_clears_backup_and_applies_profile(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path, _ = self._make_config(tmpdir)
            heads = make_five_real_heads()
            by_alias = {h.alias: h for h in heads}
            kuba = by_alias["Termostat u Kuby"]
            kuba.target_feature.value = 19.5
            kuba.sys_info["target_temp"] = 19.5

            fake_kasa = make_fake_kasa_module(lambda host, creds: FakeKH100Hub(host, heads))
            with mock.patch.dict(sys.modules, {"kasa": fake_kasa}):
                switches = KasaControl.get_default_device_switches()
                switches["Termostat u Kuby"] = False
                ctrl = KasaControl.KasaThermostatController(
                    config_path=cfg_path,
                    device_switches=switches,
                    start_worker=False,
                )
                self.assertTrue(ctrl._run_apply_once(KasaControl.ZONE_OVERHEAT))
                self.assertEqual(kuba.target_feature.value, 30.0)
                self.assertIn("termostat u kuby", ctrl.overheat_backup)

                # Změna prahů ani vypnutí/zapnutí nesmí zálohu smazat
                ctrl.set_thresholds(48.0, 58.0, 68.0, 78.0)
                ctrl.set_enabled(False)
                ctrl.set_enabled(True)
                self.assertIn("termostat u kuby", ctrl.overheat_backup)

                # Kopie z vlastnosti overheat_backup nesmí ovlivnit interní stav
                snapshot = ctrl.overheat_backup
                snapshot.clear()
                self.assertIn("termostat u kuby", ctrl.overheat_backup)

                # Znovu-zapnutí hlavice před ochlazením vymaže zálohu
                all_on = KasaControl.get_default_device_switches()
                ctrl.set_device_switches(all_on)
                self.assertNotIn("termostat u kuby", ctrl.overheat_backup)

                # Po ochlazení dostane hlavice běžný profil zóny MIDDLE (16 °C), ne starých 19.5 °C
                self.assertTrue(ctrl._run_apply_once(KasaControl.ZONE_MIDDLE))
                self.assertEqual(kuba.target_feature.value, 16)
                self.assertEqual(ctrl.overheat_backup, {})

    def test_controller_end_to_end_overheat_backup_and_cooldown_restore(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path, _ = self._make_config(tmpdir)
            heads = make_five_real_heads()
            by_alias = {h.alias: h for h in heads}

            kuba = by_alias["Termostat u Kuby"]
            kuba.target_feature.value = 19.5
            kuba.sys_info["target_temp"] = 19.5
            kuba.sys_info["frost_protection_on"] = False
            kuba.state_feature.value = True

            pracovna = by_alias["Term.pracovna"]
            pracovna.target_feature.value = 21.0
            pracovna.sys_info["target_temp"] = 21.0
            pracovna.sys_info["frost_protection_on"] = True
            pracovna.state_feature.value = False

            switches = KasaControl.get_default_device_switches()
            switches["Termostat u Kuby"] = False
            switches["Term.pracovna"] = False

            fake_kasa = make_fake_kasa_module(lambda host, creds: FakeKH100Hub(host, heads))
            with mock.patch.dict(sys.modules, {"kasa": fake_kasa}):
                ctrl = KasaControl.KasaThermostatController(
                    config_path=cfg_path,
                    low_temp_threshold=50.0,
                    low_middle_temp_threshold=60.0,
                    high_middle_temp_threshold=70.0,
                    high_temp_threshold=80.0,
                    hysteresis=0.5,
                    device_switches=switches,
                    retry_interval=0.2,
                    start_worker=True,
                )
                try:
                    # 1) Překročení HIGH -> zóna OVERHEAT, obě vypnuté hlavice na 30 °C a uložené v záloze
                    self.assertEqual(ctrl.update_for_temperature(82.0), KasaControl.ZONE_OVERHEAT)
                    deadline = time.time() + 3.0
                    while ctrl.applied_zone != KasaControl.ZONE_OVERHEAT and time.time() < deadline:
                        time.sleep(0.05)
                    self.assertEqual(ctrl.applied_zone, KasaControl.ZONE_OVERHEAT)
                    self.assertEqual(kuba.target_feature.value, 30.0)
                    self.assertEqual(pracovna.target_feature.value, 30.0)
                    self.assertEqual(
                        set(ctrl.overheat_backup.keys()),
                        {"termostat u kuby", "term.pracovna"},
                    )
                    self.assertEqual(ctrl.overheat_backup["termostat u kuby"]["target_temperature"], 19.5)
                    self.assertFalse(ctrl.overheat_backup["termostat u kuby"]["frost_protection_on"])
                    self.assertTrue(ctrl.overheat_backup["term.pracovna"]["frost_protection_on"])

                    # 2) Pokles jen na 79.7 °C (v pásmu hystereze) -> stále OVERHEAT
                    self.assertEqual(ctrl.update_for_temperature(79.7), KasaControl.ZONE_OVERHEAT)
                    self.assertEqual(
                        set(ctrl.overheat_backup.keys()),
                        {"termostat u kuby", "term.pracovna"},
                    )

                    # 3) Pokles pod HIGH - hysteresis (79.4 °C) -> HIGH_MIDDLE, obnova stavu a smazání zálohy
                    self.assertEqual(ctrl.update_for_temperature(79.4), KasaControl.ZONE_HIGH_MIDDLE)
                    deadline = time.time() + 3.0
                    while ctrl.applied_zone != KasaControl.ZONE_HIGH_MIDDLE and time.time() < deadline:
                        time.sleep(0.05)
                    self.assertEqual(ctrl.applied_zone, KasaControl.ZONE_HIGH_MIDDLE)
                    self.assertEqual(kuba.target_feature.value, 19.5)
                    self.assertFalse(kuba.sys_info["frost_protection_on"])
                    self.assertTrue(pracovna.sys_info["frost_protection_on"])
                    self.assertEqual(by_alias["Termostat ložnice"].target_feature.value, 21)
                    self.assertEqual(ctrl.overheat_backup, {})
                finally:
                    ctrl.stop()


class FakeThermometer:
    def __init__(self, alias, device_id, current_temp=22.4, humidity=48.0, model="T310", online=True):
        self.alias = alias
        self.device_id = device_id
        self.model = model
        self.is_available = online
        self.sys_info = {
            "status": "online" if online else "offline",
            "current_temp": current_temp,
            "current_humidity": humidity,
        }
        self.features = {
            "temperature": FakeFeature(current_temp, minimum_value=-20, maximum_value=60),
            "humidity": FakeFeature(humidity, minimum_value=0, maximum_value=100),
        }
        self.modules = {}


class TestKasaDevicesOverview(unittest.TestCase):
    def test_hub_devices_overview_collects_heads_and_thermometer(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = os.path.join(tmpdir, "kasa_config.json")
            with open(cfg_path, "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "hub_host": "192.168.1.50",
                        "username": "user@example.com",
                        "password": "secret",
                        "devices": [
                            "Termostat ložnice",
                            "Termostat u Kuby",
                        ],
                    },
                    fh,
                )

            head_loz = FakeKE100("Termostat ložnice", "ID_LOZ", target_temp=20.0, current_temp=19.4, frost_protection_on=False)
            head_kuba = FakeKE100("Termostat u Kuby", "ID_KUBA", target_temp=18.0, current_temp=17.8, frost_protection_on=True)
            head_other = FakeKE100("Jiná hlavice", "ID_OTHER", target_temp=21.0, current_temp=21.0)
            sensor_t310 = FakeThermometer("Teploměr chodba", "ID_T310", current_temp=22.4, humidity=48.0)

            hub = FakeKH100Hub("192.168.1.50", [sensor_t310, head_loz, head_other, head_kuba])
            fake_kasa = make_fake_kasa_module(lambda host, creds: hub)

            with mock.patch.dict(sys.modules, {"kasa": fake_kasa}):
                config, _ = KasaControl.load_kasa_config(config_path=cfg_path)
                overview = KasaControl._collect_hub_devices_overview(hub, config["devices"])
                self.assertEqual(
                    [item["alias"] for item in overview],
                    ["Termostat u Kuby", "Termostat ložnice", "Teploměr chodba"],
                )
                self.assertEqual(overview[0]["kind"], "thermostat")
                self.assertEqual(overview[0]["current_temperature"], 17.8)
                self.assertEqual(overview[0]["target_temperature"], 18.0)
                self.assertTrue(overview[0]["frost_protection_on"])
                self.assertEqual(overview[1]["current_temperature"], 19.4)
                self.assertEqual(overview[1]["target_temperature"], 20.0)
                self.assertFalse(overview[1]["frost_protection_on"])
                self.assertEqual(overview[2]["kind"], "thermometer")
                self.assertEqual(overview[2]["current_temperature"], 22.4)
                self.assertIsNone(overview[2]["target_temperature"])
                self.assertEqual(overview[2]["humidity"], 48.0)

                # check_hub_connection i apply_zone_profile vracejí devices_overview a řadič ho uloží
                chk = asyncio.run(KasaControl.check_hub_connection(config))
                self.assertEqual(len(chk["devices_overview"]), 3)

                ctrl = KasaControl.KasaThermostatController(config_path=cfg_path, start_worker=False)
                self.assertTrue(ctrl._check_hub_connection_once())
                items, updated_at = ctrl.get_devices_overview()
                self.assertEqual(len(items), 3)
                self.assertIsNotNone(updated_at)

                res = asyncio.run(KasaControl.apply_zone_profile(config, KasaControl.ZONE_MIDDLE))
                self.assertEqual(len(res["devices_overview"]), 3)


class TestKasaMultiHub(unittest.TestCase):
    def _make_multihub_config(self, tmpdir, extra_hub_hosts=None):
        extra = ["192.168.1.51"] if extra_hub_hosts is None else extra_hub_hosts
        cfg_path = os.path.join(tmpdir, "kasa_config.json")
        payload = {
            "hub_host": "192.168.1.50",
            "extra_hub_hosts": extra,
            "username": "user@example.com",
            "password": "secret",
            "timeout": 8,
        }
        with open(cfg_path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)
        config, _ = KasaControl.load_kasa_config(config_path=cfg_path)
        return cfg_path, config

    def test_multihub_check_apply_controller_merge_sort_and_disconnect(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path, config = self._make_multihub_config(tmpdir)
            heads = [
                FakeKE100("Termostat ložnice", "ID_LOZ", target_temp=20.0, current_temp=19.4),
                FakeKE100("Termostat u Kuby", "ID_KUBA", target_temp=16.0, current_temp=18.2),
            ]
            thermometers = [
                FakeThermometer("Teploměr obývák", "ID_T315", current_temp=23.1, humidity=45.0, model="T315"),
                FakeThermometer("Teploměr chodba", "ID_T310", current_temp=21.0, humidity=52.0, model="T310"),
            ]

            created_hubs = []
            seen_calls = []

            def hub_factory(host, creds):
                seen_calls.append((host, creds.username, creds.password))
                if host == "192.168.1.50":
                    hub = FakeKH100Hub(host, heads, alias="Kasa KH100")
                elif host == "192.168.1.51":
                    hub = FakeKH100Hub(host, thermometers, alias="Tapo H100")
                else:
                    raise AssertionError(f"Unexpected hub host: {host}")
                created_hubs.append(hub)
                return hub

            fake_kasa = make_fake_kasa_module(hub_factory)
            with mock.patch.dict(sys.modules, {"kasa": fake_kasa}):
                # 1) check_hub_connection() sloučí oba huby a správně je seřadí i odpojí
                chk = asyncio.run(KasaControl.check_hub_connection(config))
                self.assertEqual(chk["hub_host"], "192.168.1.50")
                overview = chk["devices_overview"]
                self.assertEqual(
                    [item["alias"] for item in overview],
                    ["Termostat u Kuby", "Termostat ložnice", "Teploměr chodba", "Teploměr obývák"],
                )
                self.assertEqual(
                    [item["kind"] for item in overview],
                    ["thermostat", "thermostat", "thermometer", "thermometer"],
                )
                self.assertEqual(overview[2]["current_temperature"], 21.0)
                self.assertEqual(overview[2]["humidity"], 52.0)
                self.assertEqual(overview[3]["current_temperature"], 23.1)
                self.assertEqual(overview[3]["humidity"], 45.0)
                self.assertEqual(len(created_hubs), 2)
                self.assertTrue(all(h.disconnected for h in created_hubs))
                self.assertEqual(
                    seen_calls,
                    [
                        ("192.168.1.50", "user@example.com", "secret"),
                        ("192.168.1.51", "user@example.com", "secret"),
                    ],
                )

                # 2) apply_zone_profile() nastaví hlavice na primárním hubu a vrátí sloučený přehled
                created_hubs.clear()
                res = asyncio.run(KasaControl.apply_zone_profile(config, KasaControl.ZONE_MIDDLE))
                self.assertTrue(res["all_ok"])
                self.assertEqual(heads[0].target_feature.value, 20)
                self.assertEqual(heads[1].target_feature.value, 16)
                self.assertEqual(
                    [item["alias"] for item in res["devices_overview"]],
                    ["Termostat u Kuby", "Termostat ložnice", "Teploměr chodba", "Teploměr obývák"],
                )
                self.assertEqual(len(created_hubs), 2)
                self.assertTrue(all(h.disconnected for h in created_hubs))

                # 3) KasaThermostatController._check_hub_connection_once() a _run_apply_once()
                created_hubs.clear()
                ctrl = KasaControl.KasaThermostatController(config_path=cfg_path, start_worker=False)
                self.assertTrue(ctrl._check_hub_connection_once())
                self.assertIs(ctrl.hub_connected, True)
                items, updated_at = ctrl.get_devices_overview()
                self.assertIsNotNone(updated_at)
                self.assertEqual(
                    [item["alias"] for item in items],
                    ["Termostat u Kuby", "Termostat ložnice", "Teploměr chodba", "Teploměr obývák"],
                )
                self.assertTrue(all(h.disconnected for h in created_hubs))

                created_hubs.clear()
                self.assertTrue(ctrl._run_apply_once(KasaControl.ZONE_HIGH_MIDDLE))
                self.assertEqual(heads[0].target_feature.value, 21)
                self.assertEqual(heads[1].target_feature.value, 20)
                items_after, _ = ctrl.get_devices_overview()
                self.assertEqual(len(items_after), 4)
                self.assertTrue(all(h.disconnected for h in created_hubs))

    def test_extra_hub_failure_isolated_for_apply_and_check(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path, config = self._make_multihub_config(tmpdir)
            heads = [
                FakeKE100("Termostat ložnice", "ID_LOZ", target_temp=20.0, current_temp=19.4),
                FakeKE100("Termostat u Kuby", "ID_KUBA", target_temp=16.0, current_temp=18.2),
            ]
            primary_hubs = []

            def hub_factory(host, creds):
                if host == "192.168.1.50":
                    hub = FakeKH100Hub(host, heads, alias="Kasa KH100")
                    primary_hubs.append(hub)
                    return hub
                if host == "192.168.1.51":
                    raise ConnectionError("Druhý hub Tapo H100 neodpovídá")
                raise AssertionError(f"Unexpected hub host: {host}")

            fake_kasa = make_fake_kasa_module(hub_factory)
            with mock.patch.dict(sys.modules, {"kasa": fake_kasa}):
                # apply_zone_profile musí stále uspět (all_ok=True) a nastavit primární hlavice
                res = asyncio.run(KasaControl.apply_zone_profile(config, KasaControl.ZONE_HIGH_MIDDLE))
                self.assertTrue(res["all_ok"])
                self.assertEqual(heads[0].target_feature.value, 21)
                self.assertEqual(heads[1].target_feature.value, 20)
                self.assertEqual(
                    [item["alias"] for item in res["devices_overview"]],
                    ["Termostat u Kuby", "Termostat ložnice"],
                )

                # check_hub_connection i controller musí zůstat hub_connected=True s primárními zařízeními
                chk = asyncio.run(KasaControl.check_hub_connection(config))
                self.assertEqual(
                    [item["alias"] for item in chk["devices_overview"]],
                    ["Termostat u Kuby", "Termostat ložnice"],
                )

                ctrl = KasaControl.KasaThermostatController(config_path=cfg_path, start_worker=False)
                self.assertTrue(ctrl._check_hub_connection_once())
                self.assertIs(ctrl.hub_connected, True)
                self.assertIsNone(ctrl.hub_error)
                items, _ = ctrl.get_devices_overview()
                self.assertEqual(
                    [item["alias"] for item in items],
                    ["Termostat u Kuby", "Termostat ložnice"],
                )
                self.assertTrue(all(h.disconnected for h in primary_hubs))

    def test_read_thermostats_status_includes_extra_hub_thermometers(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            _, config = self._make_multihub_config(tmpdir)
            heads = [
                FakeKE100("Termostat ložnice", "ID_LOZ", target_temp=20.0, current_temp=19.4),
                FakeKE100("Termostat u Kuby", "ID_KUBA", target_temp=16.0, current_temp=18.2),
            ]
            thermometers = [
                FakeThermometer("Teploměr obývák", "ID_T315", current_temp=23.1, humidity=45.0, model="T315"),
                FakeThermometer("Teploměr chodba", "ID_T310", current_temp=21.0, humidity=52.0, model="T310"),
            ]
            created_hubs = []

            def hub_factory(host, creds):
                if host == "192.168.1.50":
                    hub = FakeKH100Hub(host, heads, alias="Kasa KH100")
                elif host == "192.168.1.51":
                    hub = FakeKH100Hub(host, thermometers, alias="Tapo H100")
                else:
                    raise AssertionError(f"Unexpected hub host: {host}")
                created_hubs.append(hub)
                return hub

            fake_kasa = make_fake_kasa_module(hub_factory)
            with mock.patch.dict(sys.modules, {"kasa": fake_kasa}):
                status = asyncio.run(KasaControl.read_thermostats_status(config))

            self.assertEqual(status["hub_host"], "192.168.1.50")
            self.assertEqual(
                [item["alias"] for item in status["thermostats"]],
                ["Termostat ložnice", "Termostat u Kuby"],
            )
            self.assertEqual(
                [item["alias"] for item in status["thermometers"]],
                ["Teploměr chodba", "Teploměr obývák"],
            )
            self.assertEqual(status["thermometers"][0]["current_temperature"], 21.0)
            self.assertEqual(status["thermometers"][0]["humidity"], 52.0)
            self.assertEqual(status["thermometers"][1]["current_temperature"], 23.1)
            self.assertEqual(status["thermometers"][1]["humidity"], 45.0)
            self.assertEqual(
                [item["alias"] for item in status["devices_overview"]],
                ["Termostat u Kuby", "Termostat ložnice", "Teploměr chodba", "Teploměr obývák"],
            )
            self.assertEqual(len(created_hubs), 2)
            self.assertTrue(all(h.disconnected for h in created_hubs))


if __name__ == "__main__":
    unittest.main()
