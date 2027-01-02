"""Lokální náhledový emulátor webového rozhraní kotle bez Raspberry Pi a GitHubu.

Spuštění:
    python emulation/preview_server.py
    python emulation/preview_server.py --port 5050 --temp 72.5

Všechna nastavení uložená přes webové rozhraní se zapisují jen do dočasné složky,
takže se nemění produkční soubory ``kasa_settings.json`` ani ``servo_settings.json``.
"""

import argparse
import os
import sys
import tempfile
import time
from types import SimpleNamespace

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

from KasaControl import (
    DEFAULT_HIGH_MIDDLE_TEMP_THRESHOLD,
    DEFAULT_HIGH_TEMP_THRESHOLD,
    DEFAULT_LOW_MIDDLE_TEMP_THRESHOLD,
    DEFAULT_LOW_TEMP_THRESHOLD,
    get_default_device_switches,
    get_default_zone_profiles,
)
import Server
from ServoControl import (
    DEFAULT_ANGLE_CLOSED,
    DEFAULT_ANGLE_OPEN,
    DEFAULT_SERVO_PIN,
    DEFAULT_TEMP_25,
    DEFAULT_TEMP_50,
    DEFAULT_TEMP_CLOSED,
    STATE_OPEN_50,
    percent_to_angle,
)


class MockTemperatureSensor:
    """Falešné čidlo teploty kotle pro lokální náhled."""

    def __init__(self, temperature: float = 68.5) -> None:
        self._temperature = float(temperature)

    def get_temperature(self):
        return round(self._temperature, 1)


def _build_mock_devices_overview():
    return [
        {
            "alias": "Termostat u Kuby",
            "device_id": "MOCK_KUBA",
            "kind": "thermostat",
            "model": "KE100",
            "online": True,
            "current_temperature": 19.2,
            "target_temperature": 16.0,
            "frost_protection_on": False,
            "humidity": None,
        },
        {
            "alias": "Termostat ložnice",
            "device_id": "MOCK_LOZNICE",
            "kind": "thermostat",
            "model": "KE100",
            "online": True,
            "current_temperature": 20.1,
            "target_temperature": 20.0,
            "frost_protection_on": False,
            "humidity": None,
        },
        {
            "alias": "Termostat koupelna patro",
            "device_id": "MOCK_KOUPELNA",
            "kind": "thermostat",
            "model": "KE100",
            "online": True,
            "current_temperature": 21.8,
            "target_temperature": 20.0,
            "frost_protection_on": False,
            "humidity": None,
        },
        {
            "alias": "Term.pracovna",
            "device_id": "MOCK_PRACOVNA",
            "kind": "thermostat",
            "model": "KE100",
            "online": True,
            "current_temperature": 18.4,
            "target_temperature": 22.0,
            "frost_protection_on": True,
            "humidity": None,
        },
        {
            "alias": "Hynkův pokoj",
            "device_id": "MOCK_HYNEK",
            "kind": "thermostat",
            "model": "KE100",
            "online": True,
            "current_temperature": 21.3,
            "target_temperature": 22.0,
            "frost_protection_on": False,
            "humidity": None,
        },
        {
            "alias": "Teploměr chodba",
            "device_id": "MOCK_T310",
            "kind": "thermometer",
            "model": "T310",
            "online": True,
            "current_temperature": 21.6,
            "target_temperature": None,
            "frost_protection_on": False,
            "humidity": 47.0,
        },
        {
            "alias": "Teploměr obývák",
            "device_id": "MOCK_T315",
            "kind": "thermometer",
            "model": "T315",
            "online": True,
            "current_temperature": 22.3,
            "target_temperature": None,
            "frost_protection_on": False,
            "humidity": 44.0,
        },
        {
            "alias": "Teploměr kuchyň",
            "device_id": "MOCK_T310_KUCHYN",
            "kind": "thermometer",
            "model": "T310",
            "online": True,
            "current_temperature": 21.9,
            "target_temperature": None,
            "frost_protection_on": False,
            "humidity": 51.0,
        },
        {
            "alias": "Teploměr sklep",
            "device_id": "MOCK_T310_SKLEP",
            "kind": "thermometer",
            "model": "T310",
            "online": True,
            "current_temperature": 14.2,
            "target_temperature": None,
            "frost_protection_on": False,
            "humidity": 63.0,
        },
        {
            "alias": "Teploměr venku",
            "device_id": "MOCK_T315_VENKU",
            "kind": "thermometer",
            "model": "T315",
            "online": True,
            "current_temperature": 3.4,
            "target_temperature": None,
            "frost_protection_on": False,
            "humidity": 78.0,
        },
    ]


def configure_preview_server(tmpdir: str, temperature: float = 68.5, return_sensor: bool = True) -> None:
    """Nastaví sdílený stav Flask serveru na realistická ukázková data."""
    kasa_settings_path = os.path.join(tmpdir, "kasa_settings.json")
    servo_settings_path = os.path.join(tmpdir, "servo_settings.json")

    switches = get_default_device_switches()
    switches["Term.pracovna"] = False

    Server.sensor = MockTemperatureSensor(temperature)
    Server.server_history = [42.0, 48.5, 55.0, 61.2, 66.0, 69.5, 71.0, 70.2, 69.0, round(temperature, 1)]
    if return_sensor:
        Server.server_return_sensor = MockTemperatureSensor(51.4)
        Server.server_return_history = [32.0, 35.5, 39.0, 43.2, 46.8, 49.5, 51.0, 51.8, 51.6, 51.4]
        Server.server_return_temp_state = {
            "serial": "28-00000mockret",
            "temperature": 51.4,
            "connected": True,
        }
    else:
        Server.server_return_sensor = None
        Server.server_return_history = []
        Server.server_return_temp_state = {
            "serial": None,
            "temperature": None,
            "connected": False,
        }
    Server.server_maxTemp = SimpleNamespace(value=max(71.0, round(temperature, 1)))
    Server.server_averageTemp = SimpleNamespace(value=62.1)
    Server.server_temp_warn = 85

    Server.server_kasa_settings_path = kasa_settings_path
    Server.server_kasa_state = {
        "enabled": True,
        "low_temp_threshold": DEFAULT_LOW_TEMP_THRESHOLD,
        "low_middle_temp_threshold": DEFAULT_LOW_MIDDLE_TEMP_THRESHOLD,
        "high_middle_temp_threshold": DEFAULT_HIGH_MIDDLE_TEMP_THRESHOLD,
        "high_temp_threshold": DEFAULT_HIGH_TEMP_THRESHOLD,
        "device_switches": switches,
        "zone_profiles": get_default_zone_profiles(),
        "hub_connected": True,
        "hub_error": None,
        "devices_overview": _build_mock_devices_overview(),
        "devices_updated_at": time.time(),
    }

    Server.server_servo_settings_path = servo_settings_path
    Server.server_servo_state = {
        "enabled": True,
        "mode": "auto",
        "prikladani_active": False,
        "manual_percent": None,
        "temp_50": DEFAULT_TEMP_50,
        "temp_25": DEFAULT_TEMP_25,
        "temp_closed": DEFAULT_TEMP_CLOSED,
        "angle_closed": DEFAULT_ANGLE_CLOSED,
        "angle_open": DEFAULT_ANGLE_OPEN,
        "pwm_backend": "hardware",
        "current_state": STATE_OPEN_50,
        "current_percent": 50,
        "current_angle": percent_to_angle(50, DEFAULT_ANGLE_CLOSED, DEFAULT_ANGLE_OPEN),
        "label": "Otevřeno 50 %",
        "gpio_pin": DEFAULT_SERVO_PIN,
        "shutdown_requested": False,
    }
    Server.server_sound_state = {"decline_alert_enabled": True}


def main() -> None:
    parser = argparse.ArgumentParser(description="Lokální náhled webového rozhraní kotle.")
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("KOTEL_PORT", 5000)),
        help="Port pro lokální server (výchozí: 5000).",
    )
    parser.add_argument(
        "--temp",
        type=float,
        default=68.5,
        help="Ukázková aktuální teplota kotle v °C (výchozí: 68.5).",
    )
    parser.add_argument(
        "--no-return-sensor",
        action="store_true",
        help="Spustí náhled bez simulovaného druhého čidla (zpátečka).",
    )
    args = parser.parse_args()

    with tempfile.TemporaryDirectory(prefix="kotel_preview_") as tmpdir:
        configure_preview_server(
            tmpdir,
            temperature=args.temp,
            return_sensor=not args.no_return_sensor,
        )
        url = f"http://127.0.0.1:{args.port}"
        print(f"[preview] Lokální náhled kotle běží na {url}")
        print("[preview] Ukončení: Ctrl+C")
        Server.app.config["TEMPLATES_AUTO_RELOAD"] = True
        Server.app.run(host="127.0.0.1", port=args.port, debug=False, use_reloader=False)


if __name__ == "__main__":
    main()
