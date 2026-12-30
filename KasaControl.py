"""Řízení termostatických hlavic TP-Link Kasa KE100 přes bránu KH100.

Modul využívá knihovnu ``python-kasa`` (verze >= 0.7.0, která podporuje bránu
KH100 a hlavice KE100). Přihlašovací údaje se načítají z externího JSON souboru
mimo Git repozitář, aby nedošlo k úniku hesel.

Teplotní zóny (4 prahové hodnoty: LOW < LOW_MIDDLE < HIGH_MIDDLE < HIGH):
    1. teplota < LOW_TEMP_THRESHOLD:
       všechny aktivní hlavice jsou vypnuté (režim frost_protection_on=True)
    2. LOW_TEMP_THRESHOLD <= teplota < LOW_MIDDLE_TEMP_THRESHOLD:
       profil mírného topení (16 / 16 / 18 / 18 / 18 °C)
    3. LOW_MIDDLE_TEMP_THRESHOLD <= teplota < HIGH_MIDDLE_TEMP_THRESHOLD:
       profil běžného topení (16 / 20 / 20 / 22 / 22 °C)
    4. HIGH_MIDDLE_TEMP_THRESHOLD <= teplota <= HIGH_TEMP_THRESHOLD:
       profil vyššího topení (20 / 21 / 21 / 24 / 24 °C)
    5. teplota > HIGH_TEMP_THRESHOLD:
       nouzové otevření VŠECH hlavic na 30 °C (včetně hlavic označených jako vypnuté);
       u vypnutých hlavic se předem uloží původní stav (cílová teplota / režim vypnuto)

Pokud je některá z přepínatelných hlavic v nastavení označená jako vypnutá,
KasaControl ji neovládá v zónách 1–4, dokud teplota nepřesáhne HIGH_TEMP_THRESHOLD.
Po poklesu teploty zpět do bezpečné zóny se vypnutým hlavicím obnoví jejich původní
nastavení uložené před přehřátím (a poté se opět neovládají).
"""

import argparse
import asyncio
import json
import math
import os
import stat
import sys
import threading
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple


DEFAULT_LOW_TEMP_THRESHOLD = 50.0
DEFAULT_LOW_MIDDLE_TEMP_THRESHOLD = 60.0
DEFAULT_HIGH_MIDDLE_TEMP_THRESHOLD = 70.0
DEFAULT_HIGH_TEMP_THRESHOLD = 80.0

DEFAULT_HIGH_TARGET_TEMP = 30.0
DEFAULT_LOW_TARGET_TEMP = 5.0
DEFAULT_HYSTERESIS = 0.5
DEFAULT_TIMEOUT = 10
DEFAULT_RETRY_INTERVAL = 60.0
DEFAULT_HUB_CHECK_INTERVAL = 60.0

MIN_THRESHOLD_TEMP = 0.0
MAX_THRESHOLD_TEMP = 120.0

SYSTEM_CONFIG_PATH = "/etc/kotel/kasa_config.json"
CONFIG_ENV_VAR = "KASA_CONFIG_PATH"
CONFIG_FILENAME = "kasa_config.json"

SETTINGS_ENV_VAR = "KASA_SETTINGS_PATH"
SETTINGS_FILENAME = "kasa_settings.json"

# Hlavice, které lze v nastavení jednotlivě vypnout/zapnout (výchozí: všechny zapnuté)
TOGGLEABLE_THERMOSTATS: Tuple[str, ...] = (
    "Termostat u Kuby",
    "Termostat ložnice",
    "Termostat koupelna patro",
    "Term.pracovna",
    "Hynkův pokoj",
)

MIN_PROFILE_TEMP = 5.0
MAX_PROFILE_TEMP = 30.0

ZONE_OFF = "off"
ZONE_LOW_MIDDLE = "low_middle"
ZONE_MIDDLE = "middle"
ZONE_HIGH_MIDDLE = "high_middle"
ZONE_OVERHEAT = "overheat"

ZONE_ORDER: Tuple[str, ...] = (
    ZONE_OFF,
    ZONE_LOW_MIDDLE,
    ZONE_MIDDLE,
    ZONE_HIGH_MIDDLE,
    ZONE_OVERHEAT,
)

EDITABLE_ZONES: Tuple[str, ...] = (
    ZONE_LOW_MIDDLE,
    ZONE_MIDDLE,
    ZONE_HIGH_MIDDLE,
)

# Cílové teploty jednotlivých hlavic pro zóny 2, 3 a 4
ZONE_PROFILES: Dict[str, Dict[str, float]] = {
    ZONE_LOW_MIDDLE: {
        "Termostat u Kuby": 16.0,
        "Termostat ložnice": 16.0,
        "Termostat koupelna patro": 18.0,
        "Term.pracovna": 18.0,
        "Hynkův pokoj": 18.0,
    },
    ZONE_MIDDLE: {
        "Termostat u Kuby": 16.0,
        "Termostat ložnice": 20.0,
        "Termostat koupelna patro": 20.0,
        "Term.pracovna": 22.0,
        "Hynkův pokoj": 22.0,
    },
    ZONE_HIGH_MIDDLE: {
        "Termostat u Kuby": 20.0,
        "Termostat ložnice": 21.0,
        "Termostat koupelna patro": 21.0,
        "Term.pracovna": 24.0,
        "Hynkův pokoj": 24.0,
    },
}


def get_default_device_switches() -> Dict[str, bool]:
    """Vrátí výchozí stav přepínačů jednotlivých hlavic (všechny zapnuté)."""
    return {name: True for name in TOGGLEABLE_THERMOSTATS}


def normalize_device_switches(raw_switches: Optional[Dict[str, Any]] = None) -> Dict[str, bool]:
    """Normalizuje slovník přepínačů pro 4 přepínatelné hlavice."""
    switches = get_default_device_switches()
    if not isinstance(raw_switches, dict):
        return switches

    lookup = {str(k).strip().lower(): bool(v) for k, v in raw_switches.items()}
    for name in TOGGLEABLE_THERMOSTATS:
        key = name.strip().lower()
        if key in lookup:
            switches[name] = lookup[key]
    return switches


def get_default_settings_path(base_dir: Optional[str] = None) -> str:
    """Vrátí cestu ke konfiguračnímu souboru pro trvalé uložení teplotních prahů a přepínačů."""
    env_path = os.environ.get(SETTINGS_ENV_VAR)
    if env_path:
        return os.path.expanduser(env_path)
    project_dir = os.path.abspath(base_dir or os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(project_dir, SETTINGS_FILENAME)


def validate_thresholds(
    low_temp_threshold: Any,
    low_middle_temp_threshold: Any,
    high_middle_temp_threshold: Any,
    high_temp_threshold: Any,
) -> Tuple[float, float, float, float]:
    """Zvaliduje všechny 4 prahové teploty (LOW < LOW_MIDDLE < HIGH_MIDDLE < HIGH)."""
    try:
        low = round(float(low_temp_threshold), 1)
        low_middle = round(float(low_middle_temp_threshold), 1)
        high_middle = round(float(high_middle_temp_threshold), 1)
        high = round(float(high_temp_threshold), 1)
    except (TypeError, ValueError) as exc:
        raise ValueError("Teplotní prahy musí být platná čísla.") from exc

    values = (low, low_middle, high_middle, high)
    if not all(math.isfinite(v) for v in values):
        raise ValueError("Teplotní prahy musí být konečná čísla.")
    if low < MIN_THRESHOLD_TEMP or high > MAX_THRESHOLD_TEMP:
        raise ValueError(
            f"Teplotní prahy musí být v rozsahu {MIN_THRESHOLD_TEMP:.0f} až {MAX_THRESHOLD_TEMP:.0f} °C."
        )
    if not (low < low_middle < high_middle < high):
        raise ValueError(
            "Musí platit: LOW < LOW_MIDDLE < HIGH_MIDDLE < HIGH."
        )

    return low, low_middle, high_middle, high


def get_default_zone_profiles() -> Dict[str, Dict[str, float]]:
    """Vrátí výchozí teplotní profily pro upravitelné zóny 2, 3 a 4."""
    return {zone: dict(ZONE_PROFILES[zone]) for zone in EDITABLE_ZONES}


def validate_zone_profiles(raw_profiles: Any) -> Dict[str, Dict[str, float]]:
    """Zvaliduje cílové teploty hlavic pro zóny low_middle, middle a high_middle."""
    if not isinstance(raw_profiles, dict):
        raise ValueError("Profily teplot hlavic musí být objekt (slovník zón).")

    profiles = get_default_zone_profiles()
    for zone in EDITABLE_ZONES:
        if zone not in raw_profiles:
            continue
        raw_zone = raw_profiles[zone]
        if not isinstance(raw_zone, dict):
            raise ValueError(f"Profil zóny '{zone}' musí být objekt (slovník hlavic).")
        lookup = {str(k).strip().lower(): v for k, v in raw_zone.items()}
        for alias in TOGGLEABLE_THERMOSTATS:
            key = alias.strip().lower()
            if key not in lookup:
                continue
            raw_val = lookup[key]
            try:
                temp = round(float(raw_val), 1)
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    f"Teplota pro '{alias}' v zóně '{zone}' musí být platné číslo."
                ) from exc
            if not math.isfinite(temp) or temp < MIN_PROFILE_TEMP or temp > MAX_PROFILE_TEMP:
                raise ValueError(
                    f"Teplota pro '{alias}' v zóně '{zone}' musí být v rozsahu "
                    f"{MIN_PROFILE_TEMP:.0f} až {MAX_PROFILE_TEMP:.0f} °C."
                )
            profiles[zone][alias] = temp
    return profiles


def normalize_zone_profiles(
    raw_profiles: Optional[Dict[str, Any]] = None,
) -> Dict[str, Dict[str, float]]:
    """Normalizuje profily teplot bez vyhození výjimky (chybějící/neplatné hodnoty nahradí výchozími)."""
    profiles = get_default_zone_profiles()
    if not isinstance(raw_profiles, dict):
        return profiles

    for zone in EDITABLE_ZONES:
        raw_zone = raw_profiles.get(zone)
        if not isinstance(raw_zone, dict):
            continue
        lookup = {str(k).strip().lower(): v for k, v in raw_zone.items()}
        for alias in TOGGLEABLE_THERMOSTATS:
            key = alias.strip().lower()
            if key not in lookup:
                continue
            try:
                temp = round(float(lookup[key]), 1)
                if math.isfinite(temp) and MIN_PROFILE_TEMP <= temp <= MAX_PROFILE_TEMP:
                    profiles[zone][alias] = temp
            except (TypeError, ValueError):
                continue
    return profiles


def load_kasa_settings(
    settings_path: Optional[str] = None,
    default_low: float = DEFAULT_LOW_TEMP_THRESHOLD,
    default_low_middle: float = DEFAULT_LOW_MIDDLE_TEMP_THRESHOLD,
    default_high_middle: float = DEFAULT_HIGH_MIDDLE_TEMP_THRESHOLD,
    default_high: float = DEFAULT_HIGH_TEMP_THRESHOLD,
) -> Tuple[Dict[str, Any], str]:
    """Načte uložené prahy, přepínače hlavic a profily zón z JSON souboru; při chybě vrátí výchozí."""
    resolved = os.path.expanduser(settings_path) if settings_path else get_default_settings_path()
    defaults: Dict[str, Any] = {
        "low_temp_threshold": float(default_low),
        "low_middle_temp_threshold": float(default_low_middle),
        "high_middle_temp_threshold": float(default_high_middle),
        "high_temp_threshold": float(default_high),
        "device_switches": get_default_device_switches(),
        "zone_profiles": get_default_zone_profiles(),
    }

    if not os.path.isfile(resolved):
        return defaults, resolved

    try:
        with open(resolved, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            raise ValueError("Soubor nastavení musí obsahovat JSON objekt.")

        raw_low = data.get("low_temp_threshold", default_low)
        raw_high = data.get("high_temp_threshold", default_high)

        # Zpětná kompatibilita se starším 2prahovým souborem kasa_settings.json
        if "low_middle_temp_threshold" in data and "high_middle_temp_threshold" in data:
            raw_low_middle = data["low_middle_temp_threshold"]
            raw_high_middle = data["high_middle_temp_threshold"]
        else:
            f_low = float(raw_low)
            f_high = float(raw_high)
            if f_low < default_low_middle < default_high_middle < f_high:
                raw_low_middle = default_low_middle
                raw_high_middle = default_high_middle
            else:
                step = (f_high - f_low) / 3.0
                raw_low_middle = round(f_low + step, 1)
                raw_high_middle = round(f_low + 2.0 * step, 1)

        low, low_middle, high_middle, high = validate_thresholds(
            raw_low,
            raw_low_middle,
            raw_high_middle,
            raw_high,
        )
        switches = normalize_device_switches(data.get("device_switches"))
        profiles = normalize_zone_profiles(data.get("zone_profiles"))
        return (
            {
                "low_temp_threshold": low,
                "low_middle_temp_threshold": low_middle,
                "high_middle_temp_threshold": high_middle,
                "high_temp_threshold": high,
                "device_switches": switches,
                "zone_profiles": profiles,
            },
            resolved,
        )
    except Exception as exc:
        print(f"[kasa][warn] Nepodařilo se načíst uložené nastavení z {resolved}: {exc}. Používám výchozí.")
        return defaults, resolved


def save_kasa_settings(
    low_temp_threshold: Any,
    low_middle_temp_threshold: Any,
    high_middle_temp_threshold: Any,
    high_temp_threshold: Any,
    device_switches: Optional[Dict[str, Any]] = None,
    settings_path: Optional[str] = None,
    zone_profiles: Optional[Dict[str, Any]] = None,
) -> Tuple[Dict[str, Any], str]:
    """Validuje a atomicky uloží 4 prahové teploty, přepínače hlavic a profily zón do JSON souboru."""
    low, low_middle, high_middle, high = validate_thresholds(
        low_temp_threshold,
        low_middle_temp_threshold,
        high_middle_temp_threshold,
        high_temp_threshold,
    )
    resolved = os.path.expanduser(settings_path) if settings_path else get_default_settings_path()

    # Pokud přepínače nebo profily nebyly předány, zachováme stávající uložené hodnoty.
    if device_switches is None or zone_profiles is None:
        existing, _ = load_kasa_settings(settings_path=resolved)
    else:
        existing = {}

    if device_switches is None:
        switches = normalize_device_switches(existing.get("device_switches"))
    else:
        switches = normalize_device_switches(device_switches)

    if zone_profiles is None:
        profiles = normalize_zone_profiles(existing.get("zone_profiles"))
    else:
        profiles = validate_zone_profiles(zone_profiles)

    parent_dir = os.path.dirname(os.path.abspath(resolved))
    if parent_dir:
        os.makedirs(parent_dir, exist_ok=True)

    payload: Dict[str, Any] = {
        "low_temp_threshold": low,
        "low_middle_temp_threshold": low_middle,
        "high_middle_temp_threshold": high_middle,
        "high_temp_threshold": high,
        "device_switches": switches,
        "zone_profiles": profiles,
    }
    tmp_path = f"{resolved}.{os.getpid()}.tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, resolved)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass

    return payload, resolved


def get_default_config_paths(base_dir: Optional[str] = None) -> List[str]:
    """Vrátí seznam cest, kde se hledá soubor s přihlašovacími údaji."""
    project_dir = os.path.abspath(base_dir or os.path.dirname(os.path.abspath(__file__)))
    parent_dir = os.path.dirname(project_dir)

    paths: List[str] = []
    env_path = os.environ.get(CONFIG_ENV_VAR)
    if env_path:
        paths.append(os.path.expanduser(env_path))

    paths.append(SYSTEM_CONFIG_PATH)
    paths.append(os.path.join(parent_dir, CONFIG_FILENAME))
    paths.append(os.path.join(project_dir, CONFIG_FILENAME))
    return paths


def find_config_path(
    config_path: Optional[str] = None,
    search_paths: Optional[Sequence[str]] = None,
) -> Optional[str]:
    """Najde první existující konfigurační soubor."""
    if config_path:
        expanded = os.path.expanduser(config_path)
        return expanded if os.path.isfile(expanded) else None

    candidates = list(search_paths) if search_paths is not None else get_default_config_paths()
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    return None



def _normalize_hub_host_list(
    raw_value: Any,
    field_name: str,
    resolved: str,
    allow_string: bool = False,
) -> List[str]:
    """Zvaliduje a normalizuje seznam IP adres/hostnamů hubů z konfigurace."""
    if raw_value is None:
        return []
    if isinstance(raw_value, bool):
        raise ValueError(
            f"Pole '{field_name}' v {resolved} musí být seznam IP adres."
        )
    if allow_string and isinstance(raw_value, str):
        item = raw_value.strip()
        return [item] if item else []
    if isinstance(raw_value, list):
        hosts: List[str] = []
        for elem in raw_value:
            if not isinstance(elem, str):
                raise ValueError(
                    f"Pole '{field_name}' v {resolved} musí obsahovat pouze textové řetězce (IP adresy)."
                )
            stripped = elem.strip()
            if stripped:
                hosts.append(stripped)
        return hosts
    expected = "seznam IP adres nebo textový řetězec" if allow_string else "seznam IP adres"
    raise ValueError(f"Pole '{field_name}' v {resolved} musí být {expected}.")


def load_kasa_config(
    config_path: Optional[str] = None,
    search_paths: Optional[Sequence[str]] = None,
) -> Tuple[Dict[str, Any], str]:
    """Načte a zvaliduje JSON konfiguraci s přihlašovacími údaji Kasa.

    Vrací dvojici ``(config_dict, resolved_path)``.
    """
    resolved = find_config_path(config_path=config_path, search_paths=search_paths)
    if resolved is None:
        checked = [config_path] if config_path else (
            list(search_paths) if search_paths is not None else get_default_config_paths()
        )
        raise FileNotFoundError(
            "Konfigurační soubor Kasa nebyl nalezen. Hledáno v: " + ", ".join(checked)
        )

    # Na Linuxu upozorníme, pokud je soubor s heslem čitelný pro ostatní uživatele.
    if os.name == "posix":
        try:
            mode = os.stat(resolved).st_mode
            if mode & (stat.S_IRWXG | stat.S_IRWXO):
                print(
                    f"[kasa][warn] Soubor {resolved} má příliš volná oprávnění. "
                    f"Doporučeno: chmod 600 {resolved}"
                )
        except OSError:
            pass

    with open(resolved, "r", encoding="utf-8") as cfg_file:
        data = json.load(cfg_file)

    if not isinstance(data, dict):
        raise ValueError(f"Konfigurační soubor {resolved} musí obsahovat JSON objekt.")

    username = str(data.get("username") or "").strip()
    password = str(data.get("password") or "")
    if not username or not password:
        raise ValueError(
            f"V konfiguračním souboru {resolved} musí být vyplněna pole 'username' a 'password'."
        )

    raw_hub_host = data.get("hub_host")
    if raw_hub_host is not None:
        hub_host: Optional[str] = str(raw_hub_host).strip() or None
    else:
        hub_host = None

    hub_hosts = _normalize_hub_host_list(
        data.get("hub_hosts"),
        field_name="hub_hosts",
        resolved=resolved,
        allow_string=False,
    )
    raw_extra_hosts = _normalize_hub_host_list(
        data.get("extra_hub_hosts"),
        field_name="extra_hub_hosts",
        resolved=resolved,
        allow_string=True,
    )

    if not hub_host and hub_hosts:
        hub_host = hub_hosts[0]
        candidate_extra_hosts = hub_hosts[1:] + raw_extra_hosts
    else:
        candidate_extra_hosts = hub_hosts + raw_extra_hosts

    seen_hosts = {hub_host.lower()} if hub_host else set()
    extra_hub_hosts: List[str] = []
    for host in candidate_extra_hosts:
        host_key = host.lower()
        if host_key in seen_hosts:
            continue
        seen_hosts.add(host_key)
        extra_hub_hosts.append(host)

    raw_devices = data.get("devices")
    if raw_devices is None:
        devices: List[str] = []
    elif isinstance(raw_devices, list):
        devices = [str(item).strip() for item in raw_devices if str(item).strip()]
    else:
        raise ValueError(f"Pole 'devices' v {resolved} musí být seznam názvů nebo ID hlavic.")

    timeout = data.get("timeout", DEFAULT_TIMEOUT)
    try:
        timeout = int(timeout)
        if timeout <= 0:
            raise ValueError()
    except (TypeError, ValueError):
        raise ValueError(f"Pole 'timeout' v {resolved} musí být kladné celé číslo.")

    return (
        {
            "hub_host": hub_host,
            "extra_hub_hosts": extra_hub_hosts,
            "username": username,
            "password": password,
            "devices": devices,
            "timeout": timeout,
        },
        resolved,
    )


def _import_kasa() -> Tuple[Any, Any]:
    """Importuje potřebné třídy z knihovny python-kasa."""
    try:
        from kasa import Credentials, Discover
    except ImportError as exc:
        raise ImportError(
            "Knihovna 'python-kasa' (>= 0.7.0) není nainstalovaná nebo neodpovídá verze Pythonu "
            "(KH100/KE100 vyžaduje python-kasa >= 0.7.0 a Python >= 3.9; pro >= 0.8.0 Python >= 3.11)."
        ) from exc
    return Discover, Credentials


def _is_ke100_thermostat(child: Any) -> bool:
    """Ověří, zda podřízené zařízení na bráně KH100 je termostatická hlavice KE100."""
    features = getattr(child, "features", None) or {}
    if "target_temperature" in features:
        return True

    modules = getattr(child, "modules", None) or {}
    if "TemperatureControl" in modules:
        return True

    model = str(getattr(child, "model", "") or "").upper()
    return "KE100" in model


def _child_matches_filter(child: Any, allowed_devices: Sequence[str]) -> bool:
    """Vrátí True, pokud hlavice odpovídá filtru (nebo je filtr prázdný)."""
    if not allowed_devices:
        return True

    allowed_lower = {item.lower() for item in allowed_devices}
    alias = str(getattr(child, "alias", "") or "").strip().lower()
    device_id = str(getattr(child, "device_id", "") or "").strip().lower()
    return alias in allowed_lower or device_id in allowed_lower


def _is_child_enabled_by_switch(alias: str, device_switches: Dict[str, bool]) -> bool:
    """Vrátí False pouze tehdy, pokud je hlavice v nastavení výslovně vypnuta."""
    alias_lower = str(alias or "").strip().lower()
    for name, is_on in device_switches.items():
        if name.strip().lower() == alias_lower:
            return bool(is_on)
    return True


def _lookup_profile_temperature(
    zone: str,
    alias: str,
    zone_profiles: Optional[Dict[str, Dict[str, float]]] = None,
) -> Optional[float]:
    """Vrátí cílovou teplotu hlavice pro danou zónu (case-insensitive podle aliasu)."""
    source = zone_profiles if zone_profiles is not None else ZONE_PROFILES
    profile = source.get(zone)
    if not profile:
        return None

    alias_lower = str(alias or "").strip().lower()
    for name, temp in profile.items():
        if name.strip().lower() == alias_lower:
            return float(temp)
    return None



def _is_child_online(child: Any) -> bool:
    """Ověří, zda hlavice není hlášena jako offline."""
    if hasattr(child, "is_available"):
        try:
            if child.is_available is False:
                return False
        except Exception:
            pass

    sys_info = getattr(child, "sys_info", None)
    if isinstance(sys_info, dict):
        status = str(sys_info.get("status", "")).lower()
        if status and status != "online":
            return False

    return True


def _get_child_frost_protection(child: Any) -> bool:
    """Vrátí True, pokud má hlavice aktivní režim ochrany proti zamrznutí (vypnuto)."""
    sys_info = getattr(child, "sys_info", None)
    if isinstance(sys_info, dict) and "frost_protection_on" in sys_info:
        return bool(sys_info["frost_protection_on"])

    features = getattr(child, "features", None) or {}
    state_feature = features.get("state")
    if state_feature is not None:
        try:
            # V python-kasa je state == False tehdy, kdyz je frost_protection_on == True.
            return state_feature.value is False
        except Exception:
            pass

    return False


def _get_child_target_temperature(child: Any) -> Optional[float]:
    """Vrátí aktuální cílovou teplotu hlavice KE100 (nebo None, pokud není známa)."""
    features = getattr(child, "features", None) or {}
    target_feature = features.get("target_temperature")
    if target_feature is not None:
        try:
            val = getattr(target_feature, "value", None)
            if val is not None:
                fval = float(val)
                if math.isfinite(fval):
                    return fval
        except (TypeError, ValueError):
            pass

    modules = getattr(child, "modules", None) or {}
    temp_ctrl = modules.get("TemperatureControl")
    if temp_ctrl is not None:
        try:
            val = getattr(temp_ctrl, "target_temperature", None)
            if val is not None:
                fval = float(val)
                if math.isfinite(fval):
                    return fval
        except (TypeError, ValueError):
            pass

    sys_info = getattr(child, "sys_info", None)
    if isinstance(sys_info, dict) and "target_temp" in sys_info:
        try:
            val = sys_info.get("target_temp")
            if val is not None:
                fval = float(val)
                if math.isfinite(fval):
                    return fval
        except (TypeError, ValueError):
            pass

    return None


def _get_child_current_temperature(child: Any) -> Optional[float]:
    """Bezpečně přečte aktuální naměřenou teplotu hlavice nebo teploměru."""
    features = getattr(child, "features", None) or {}
    for feat_name in ("temperature", "current_temperature"):
        feat = features.get(feat_name)
        if feat is not None:
            try:
                val = getattr(feat, "value", None)
                if val is not None:
                    fval = float(val)
                    if math.isfinite(fval):
                        return round(fval, 1)
            except (TypeError, ValueError):
                pass

    modules = getattr(child, "modules", None) or {}
    for mod_name, attr_name in (("TemperatureSensor", "temperature"), ("TemperatureControl", "temperature")):
        mod = modules.get(mod_name)
        if mod is not None:
            try:
                val = getattr(mod, attr_name, None)
                if val is not None:
                    fval = float(val)
                    if math.isfinite(fval):
                        return round(fval, 1)
            except (TypeError, ValueError):
                pass

    sys_info = getattr(child, "sys_info", None)
    if isinstance(sys_info, dict):
        for key in ("current_temp", "temperature"):
            if key in sys_info:
                try:
                    val = sys_info.get(key)
                    if val is not None:
                        fval = float(val)
                        if math.isfinite(fval):
                            return round(fval, 1)
                except (TypeError, ValueError):
                    pass

    return None


def _get_child_humidity(child: Any) -> Optional[float]:
    """Bezpečně přečte vlhkost z teploměru/čidla, pokud ji zařízení poskytuje."""
    features = getattr(child, "features", None) or {}
    feat = features.get("humidity")
    if feat is not None:
        try:
            val = getattr(feat, "value", None)
            if val is not None:
                fval = float(val)
                if math.isfinite(fval):
                    return round(fval, 1)
        except (TypeError, ValueError):
            pass

    modules = getattr(child, "modules", None) or {}
    mod = modules.get("HumiditySensor")
    if mod is not None:
        try:
            val = getattr(mod, "humidity", None)
            if val is not None:
                fval = float(val)
                if math.isfinite(fval):
                    return round(fval, 1)
        except (TypeError, ValueError):
            pass

    sys_info = getattr(child, "sys_info", None)
    if isinstance(sys_info, dict):
        for key in ("current_humidity", "humidity"):
            if key in sys_info:
                try:
                    val = sys_info.get(key)
                    if val is not None:
                        fval = float(val)
                        if math.isfinite(fval):
                            return round(fval, 1)
                except (TypeError, ValueError):
                    pass

    return None


def _is_temperature_sensor(child: Any) -> bool:
    """Ověří, zda podřízené zařízení na bráně KH100 je samostatný teploměr (ne hlavice KE100)."""
    if _is_ke100_thermostat(child):
        return False

    features = getattr(child, "features", None) or {}
    if "temperature" in features or "current_temperature" in features:
        return True

    modules = getattr(child, "modules", None) or {}
    if "TemperatureSensor" in modules:
        return True

    sys_info = getattr(child, "sys_info", None)
    if isinstance(sys_info, dict) and ("current_temp" in sys_info or "temperature" in sys_info):
        return True

    model = str(getattr(child, "model", "") or "").upper()
    return any(tag in model for tag in ("T310", "T315", "T31", "TEMP"))


def _collect_hub_devices_overview(
    hub: Any,
    allowed_devices: Sequence[str] = (),
) -> List[Dict[str, Any]]:
    """Sestaví seřazený přehled všech hlavic KE100 a připojených teploměrů na hubu."""
    order_lookup = {name.strip().lower(): idx for idx, name in enumerate(TOGGLEABLE_THERMOSTATS)}
    thermostats: List[Dict[str, Any]] = []
    thermometers: List[Dict[str, Any]] = []

    for child in _get_hub_children(hub):
        alias = str(getattr(child, "alias", None) or getattr(child, "device_id", None) or "Zařízení").strip()
        device_id = getattr(child, "device_id", None)
        model = getattr(child, "model", None)
        online = _is_child_online(child)

        if _is_ke100_thermostat(child):
            if not _child_matches_filter(child, allowed_devices):
                continue
            target_temp = _get_child_target_temperature(child)
            thermostats.append(
                {
                    "alias": alias,
                    "device_id": device_id,
                    "kind": "thermostat",
                    "model": model,
                    "online": online,
                    "current_temperature": _get_child_current_temperature(child),
                    "target_temperature": round(target_temp, 1) if target_temp is not None else None,
                    "frost_protection_on": _get_child_frost_protection(child),
                    "humidity": _get_child_humidity(child),
                }
            )
        elif _is_temperature_sensor(child):
            thermometers.append(
                {
                    "alias": alias,
                    "device_id": device_id,
                    "kind": "thermometer",
                    "model": model,
                    "online": online,
                    "current_temperature": _get_child_current_temperature(child),
                    "target_temperature": None,
                    "frost_protection_on": False,
                    "humidity": _get_child_humidity(child),
                }
            )

    thermostats.sort(
        key=lambda item: (
            order_lookup.get(item["alias"].strip().lower(), len(order_lookup)),
            item["alias"].strip().lower(),
        )
    )
    thermometers.sort(key=lambda item: item["alias"].strip().lower())
    return thermostats + thermometers


def _merge_devices_overview(
    device_lists: Sequence[List[Dict[str, Any]]],
) -> List[Dict[str, Any]]:
    """Sloučí přehledy zařízení z více hubů bez duplicit a deterministicky je seřadí."""
    order_lookup = {name.strip().lower(): idx for idx, name in enumerate(TOGGLEABLE_THERMOSTATS)}
    seen_keys = set()
    merged: List[Dict[str, Any]] = []

    for device_list in device_lists:
        for item in device_list or ():
            device_id = item.get("device_id")
            if device_id is not None and str(device_id).strip():
                dedupe_key: Tuple[str, ...] = ("id", str(device_id).strip().lower())
            else:
                kind_key = str(item.get("kind") or "").strip().lower()
                alias_key = str(item.get("alias") or "").strip().lower()
                dedupe_key = ("alias", kind_key, alias_key)
            if dedupe_key in seen_keys:
                continue
            seen_keys.add(dedupe_key)
            merged.append(dict(item))

    def _sort_key(item: Dict[str, Any]) -> Tuple[int, int, str]:
        kind = str(item.get("kind") or "").strip().lower()
        alias_lower = str(item.get("alias") or "").strip().lower()
        if kind == "thermostat":
            return (0, order_lookup.get(alias_lower, len(order_lookup)), alias_lower)
        return (1, 0, alias_lower)

    merged.sort(key=_sort_key)
    return merged


async def _collect_extra_hubs_devices_overview(
    config: Dict[str, Any],
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Načte zařízení (teploměry i případné hlavice) z dalších hubů v ``extra_hub_hosts``.

    Případná chyba dalšího hubu nikdy nevyhodí výjimku — pouze se zaloguje varování
    a vrátí se seznam chyb, aby nebylo ovlivněno ovládání hlavic na primárním hubu.
    """
    raw_extra_hosts = config.get("extra_hub_hosts") or []
    primary_host = str(config.get("hub_host") or "").strip().lower()
    seen_hosts = {primary_host} if primary_host else set()
    extra_hosts: List[str] = []
    for raw_host in raw_extra_hosts:
        host = str(raw_host or "").strip()
        if not host:
            continue
        host_key = host.lower()
        if host_key in seen_hosts:
            continue
        seen_hosts.add(host_key)
        extra_hosts.append(host)

    if not extra_hosts:
        return [], []

    try:
        Discover, Credentials = _import_kasa()
        credentials = Credentials(config["username"], config["password"])
    except Exception as exc:
        err_msg = f"import/credentials: {exc}"
        print(f"[kasa][warn] Nepodařilo se načíst zařízení z dalších hubů: {exc}")
        return [], [err_msg]

    timeout = config.get("timeout", DEFAULT_TIMEOUT)
    allowed_devices = config.get("devices") or ()
    overview_lists: List[List[Dict[str, Any]]] = []
    errors: List[str] = []

    for extra_host in extra_hosts:
        extra_hub = None
        try:
            extra_hub = await Discover.discover_single(
                extra_host,
                credentials=credentials,
                timeout=timeout,
                discovery_timeout=timeout,
            )
            if extra_hub is None:
                raise ConnectionError(f"Brána na adrese {extra_host} neodpověděla.")
            await extra_hub.update()
            overview_lists.append(
                _collect_hub_devices_overview(extra_hub, allowed_devices=allowed_devices)
            )
        except Exception as exc:
            err_msg = f"{extra_host}: {exc}"
            print(f"[kasa][warn] Nepodařilo se načíst zařízení z dalšího hubu {extra_host}: {exc}")
            errors.append(err_msg)
        finally:
            if extra_hub is not None:
                try:
                    await extra_hub.disconnect()
                except Exception:
                    pass

    return _merge_devices_overview(overview_lists), errors


async def _connect_hub(config: Dict[str, Any]) -> Any:
    """Připojí se ke Kasa bráně KH100 přes IP adresu nebo LAN discovery."""
    Discover, Credentials = _import_kasa()
    credentials = Credentials(config["username"], config["password"])
    timeout = config["timeout"]
    hub_host = config.get("hub_host")

    if hub_host:
        hub = await Discover.discover_single(
            hub_host,
            credentials=credentials,
            timeout=timeout,
            discovery_timeout=timeout,
        )
        if hub is None:
            raise ConnectionError(f"Brána KH100 na adrese {hub_host} neodpověděla.")
        await hub.update()
        return hub

    discovered = await Discover.discover(
        credentials=credentials,
        timeout=timeout,
        discovery_timeout=timeout,
    )
    selected_hub = None
    try:
        for device in discovered.values():
            model = str(getattr(device, "model", "") or "").upper()
            dev_type = str(getattr(device, "device_type", "") or "").upper()
            if "KH100" in model or "HUB" in dev_type:
                selected_hub = device
                break
    finally:
        for device in discovered.values():
            if device is not selected_hub:
                try:
                    await device.disconnect()
                except Exception:
                    pass

    if selected_hub is None:
        raise ConnectionError(
            "V lokální síti nebyla nalezena žádná brána KH100. "
            "Doporučujeme nastavit 'hub_host' v konfiguračním souboru."
        )

    await selected_hub.update()
    return selected_hub


async def _set_child_off(child: Any) -> Tuple[bool, str]:
    """Vypne hlavici KE100 (zapne režim frost_protection_on / state=False).

    Vrací dvojici ``(changed, message)``.
    """
    alias = getattr(child, "alias", None) or getattr(child, "device_id", "KE100")
    if _get_child_frost_protection(child):
        return False, f"{alias}: již vypnuto"

    features = getattr(child, "features", None) or {}
    state_feature = features.get("state")
    if state_feature is not None:
        await state_feature.set_value(False)
        return True, f"{alias}: vypnuto"

    modules = getattr(child, "modules", None) or {}
    temp_ctrl = modules.get("TemperatureControl")
    if temp_ctrl is not None and hasattr(temp_ctrl, "set_state"):
        await temp_ctrl.set_state(False)
        return True, f"{alias}: vypnuto"

    # Záložní varianta, pokud firmware nevystavuje přepínač state
    return await _set_child_target_temperature(child, DEFAULT_LOW_TARGET_TEMP)


async def _set_child_target_temperature(child: Any, target_temp: float) -> Tuple[bool, str]:
    """Nastaví cílovou teplotu na jedné hlavici KE100 (a vypne frost_protection).

    Vrací dvojici ``(changed, message)``.
    """
    alias = getattr(child, "alias", None) or getattr(child, "device_id", "KE100")
    features = getattr(child, "features", None) or {}
    target_feature = features.get("target_temperature")

    if target_feature is not None:
        desired = float(target_temp)
        min_val = getattr(target_feature, "minimum_value", None)
        max_val = getattr(target_feature, "maximum_value", None)
        if min_val is not None and desired < min_val:
            desired = float(min_val)
        if max_val is not None and desired > max_val:
            desired = float(max_val)

        current_val = getattr(target_feature, "value", None)
        frost_on = _get_child_frost_protection(child)
        if (
            current_val is not None
            and abs(float(current_val) - desired) < 0.05
            and not frost_on
        ):
            return False, f"{alias}: již nastaveno na {desired:.1f} °C"

        value_to_send = int(desired) if desired.is_integer() else desired
        await target_feature.set_value(value_to_send)
        return True, f"{alias}: nastaveno na {desired:.1f} °C"

    modules = getattr(child, "modules", None) or {}
    temp_ctrl = modules.get("TemperatureControl")
    if temp_ctrl is not None:
        desired = float(target_temp)
        current_val = getattr(temp_ctrl, "target_temperature", None)
        frost_on = _get_child_frost_protection(child)
        if (
            current_val is not None
            and abs(float(current_val) - desired) < 0.05
            and not frost_on
        ):
            return False, f"{alias}: již nastaveno na {desired:.1f} °C"

        value_to_send = int(desired) if desired.is_integer() else desired
        await temp_ctrl.set_target_temperature(value_to_send)
        return True, f"{alias}: nastaveno na {desired:.1f} °C"

    raise RuntimeError(f"Zařízení {alias} nepodporuje nastavení cílové teploty.")


def _get_hub_children(hub: Any) -> List[Any]:
    raw_children = getattr(hub, "children", None)
    if isinstance(raw_children, dict):
        return list(raw_children.values())
    return list(raw_children or [])


async def set_all_thermostats_temperature(
    config: Dict[str, Any],
    target_temp: float,
) -> Dict[str, Any]:
    """Připojí se ke KH100 a nastaví jednotnou cílovou teplotu na vybraných hlavicích KE100."""
    hub = await _connect_hub(config)
    try:
        children = _get_hub_children(hub)
        thermostats = [
            child
            for child in children
            if _is_ke100_thermostat(child) and _child_matches_filter(child, config["devices"])
        ]

        if not thermostats:
            raise RuntimeError(
                "Na bráně KH100 nebyla nalezena žádná odpovídající hlavice KE100."
            )

        updated: List[str] = []
        skipped: List[str] = []
        failed: List[str] = []

        for child in thermostats:
            alias = getattr(child, "alias", None) or getattr(child, "device_id", "KE100")
            if not _is_child_online(child):
                msg = f"{alias}: hlavice je offline"
                print(f"[kasa][warn] {msg}")
                failed.append(msg)
                continue

            try:
                changed, msg = await _set_child_target_temperature(child, target_temp)
                if changed:
                    print(f"[kasa] {msg}")
                    updated.append(msg)
                else:
                    skipped.append(msg)
            except Exception as exc:
                err_msg = f"{alias}: chyba nastavení ({exc})"
                print(f"[kasa][error] {err_msg}")
                failed.append(err_msg)

        return {
            "hub_alias": getattr(hub, "alias", None) or config.get("hub_host") or "KH100",
            "target_temp": float(target_temp),
            "total": len(thermostats),
            "updated": updated,
            "skipped": skipped,
            "failed": failed,
            "all_ok": len(failed) == 0,
        }
    finally:
        try:
            await hub.disconnect()
        except Exception:
            pass


async def apply_zone_profile(
    config: Dict[str, Any],
    zone: str,
    device_switches: Optional[Dict[str, bool]] = None,
    overheat_temp: float = DEFAULT_HIGH_TARGET_TEMP,
    zone_profiles: Optional[Dict[str, Dict[str, float]]] = None,
    overheat_backup: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Připojí se ke KH100 a nastaví hlavice KE100 podle zvolené teplotní zóny.

    - ``ZONE_OFF``: vypne všechny aktivní hlavice (vypnuté v nastavení přeskočí,
      případně obnoví jejich zálohu z ``overheat_backup``).
    - ``ZONE_LOW_MIDDLE`` / ``ZONE_MIDDLE`` / ``ZONE_HIGH_MIDDLE``: nastaví cílovou
      teplotu každé aktivní hlavice podle ``ZONE_PROFILES[zone]`` (hlavice vypnuté
      přepínačem v nastavení přeskočí, případně obnoví jejich zálohu z ``overheat_backup``).
    - ``ZONE_OVERHEAT``: nouzově otevře VŠECHNY hlavice na ``overheat_temp`` (30 °C),
      včetně hlavic označených v nastavení jako vypnuté. Pokud je předán slovník
      ``overheat_backup``, uloží se do něj původní stav vypnuté hlavice (klíč je
      ``alias.strip().lower()``) před prvním úspěšným nastavením na ``overheat_temp``.
    """
    if zone not in ZONE_ORDER:
        raise ValueError(f"Neznámá teplotní zóna: {zone}")

    switches = normalize_device_switches(device_switches)
    hub = await _connect_hub(config)
    try:
        children = _get_hub_children(hub)
        thermostats = [
            child
            for child in children
            if _is_ke100_thermostat(child) and _child_matches_filter(child, config["devices"])
        ]

        if not thermostats:
            raise RuntimeError(
                "Na bráně KH100 nebyla nalezena žádná odpovídající hlavice KE100."
            )

        updated: List[str] = []
        skipped: List[str] = []
        failed: List[str] = []

        for child in thermostats:
            alias = getattr(child, "alias", None) or getattr(child, "device_id", "KE100")
            alias_key = str(alias).strip().lower()
            is_enabled = _is_child_enabled_by_switch(alias, switches)

            # Pokud je hlavice v nastavení vypnuta a nejsme v nouzovém přehřátí,
            # obnovíme její případný stav uložený před přehřátím, jinak ji přeskočíme.
            if zone != ZONE_OVERHEAT and not is_enabled:
                if overheat_backup is not None and alias_key in overheat_backup:
                    if not _is_child_online(child):
                        msg = f"{alias}: hlavice je offline"
                        print(f"[kasa][warn] {msg}")
                        failed.append(msg)
                        continue

                    saved = overheat_backup[alias_key]
                    saved_frost = bool(saved.get("frost_protection_on", False))
                    saved_temp = saved.get("target_temperature")
                    try:
                        if saved_frost:
                            changed, msg = await _set_child_off(child)
                        elif saved_temp is not None:
                            changed, msg = await _set_child_target_temperature(child, float(saved_temp))
                        else:
                            overheat_backup.pop(alias_key, None)
                            skipped.append(f"{alias}: ovládání vypnuto v nastavení")
                            continue

                        overheat_backup.pop(alias_key, None)
                        restored_msg = f"{msg} (obnoveno po přehřátí)"
                        if changed:
                            print(f"[kasa] [{zone}] {restored_msg}")
                            updated.append(restored_msg)
                        else:
                            skipped.append(restored_msg)
                    except Exception as exc:
                        err_msg = f"{alias}: chyba nastavení ({exc})"
                        print(f"[kasa][error] [{zone}] {err_msg}")
                        failed.append(err_msg)
                    continue

                skipped.append(f"{alias}: ovládání vypnuto v nastavení")
                continue

            # Zapnutá hlavice mimo přehřátí se řídí běžným profilem zóny; případnou zálohu odstraníme.
            if zone != ZONE_OVERHEAT and is_enabled and overheat_backup is not None:
                overheat_backup.pop(alias_key, None)

            if not _is_child_online(child):
                msg = f"{alias}: hlavice je offline"
                print(f"[kasa][warn] {msg}")
                failed.append(msg)
                continue

            pending_snapshot: Optional[Dict[str, Any]] = None
            if (
                zone == ZONE_OVERHEAT
                and not is_enabled
                and overheat_backup is not None
                and alias_key not in overheat_backup
            ):
                pending_snapshot = {
                    "alias": alias,
                    "frost_protection_on": _get_child_frost_protection(child),
                    "target_temperature": _get_child_target_temperature(child),
                }

            try:
                if zone == ZONE_OFF:
                    changed, msg = await _set_child_off(child)
                elif zone == ZONE_OVERHEAT:
                    changed, msg = await _set_child_target_temperature(child, overheat_temp)
                else:
                    desired_temp = _lookup_profile_temperature(zone, alias, zone_profiles=zone_profiles)
                    if desired_temp is None:
                        skipped.append(f"{alias}: není v profilu zóny {zone}")
                        continue
                    changed, msg = await _set_child_target_temperature(child, desired_temp)

                if pending_snapshot is not None:
                    overheat_backup[alias_key] = pending_snapshot

                if changed:
                    print(f"[kasa] [{zone}] {msg}")
                    updated.append(msg)
                else:
                    skipped.append(msg)
            except Exception as exc:
                err_msg = f"{alias}: chyba nastavení ({exc})"
                print(f"[kasa][error] [{zone}] {err_msg}")
                failed.append(err_msg)

        if updated:
            try:
                await hub.update()
            except Exception:
                pass

        primary_overview = _collect_hub_devices_overview(hub, config.get("devices") or ())
        hub_alias = getattr(hub, "alias", None) or config.get("hub_host") or "KH100"
        total = len(thermostats)
    finally:
        try:
            await hub.disconnect()
        except Exception:
            pass

    extra_overview: List[Dict[str, Any]] = []
    try:
        extra_overview, _extra_errors = await _collect_extra_hubs_devices_overview(config)
    except Exception as exc:
        print(f"[kasa][warn] Nepodařilo se načíst zařízení z dalších hubů: {exc}")

    devices_overview = _merge_devices_overview([primary_overview, extra_overview])
    return {
        "hub_alias": hub_alias,
        "zone": zone,
        "total": total,
        "updated": updated,
        "skipped": skipped,
        "failed": failed,
        "all_ok": len(failed) == 0,
        "devices_overview": devices_overview,
    }


async def read_thermostats_status(config: Dict[str, Any]) -> Dict[str, Any]:
    """Načte aktuální stav brány KH100, připojených hlavic KE100 a teploměrů z hubů."""
    hub = await _connect_hub(config)
    try:
        items: List[Dict[str, Any]] = []
        for child in _get_hub_children(hub):
            if not _is_ke100_thermostat(child):
                continue
            features = getattr(child, "features", None) or {}
            target_feat = features.get("target_temperature")
            current_feat = features.get("temperature") or features.get("current_temperature")
            sys_info = getattr(child, "sys_info", None) or {}
            items.append(
                {
                    "alias": getattr(child, "alias", None),
                    "device_id": getattr(child, "device_id", None),
                    "model": getattr(child, "model", None),
                    "online": _is_child_online(child),
                    "current_temperature": (
                        getattr(current_feat, "value", None)
                        if current_feat is not None
                        else sys_info.get("current_temp")
                    ),
                    "target_temperature": (
                        getattr(target_feat, "value", None)
                        if target_feat is not None
                        else sys_info.get("target_temp")
                    ),
                    "frost_protection_on": _get_child_frost_protection(child),
                    "matched_by_filter": _child_matches_filter(child, config["devices"]),
                }
            )
        hub_alias = getattr(hub, "alias", None)
        hub_host = getattr(hub, "host", None)
        hub_model = getattr(hub, "model", None)
        primary_overview = _collect_hub_devices_overview(hub, config.get("devices") or ())
    finally:
        try:
            await hub.disconnect()
        except Exception:
            pass

    extra_overview: List[Dict[str, Any]] = []
    try:
        extra_overview, _extra_errors = await _collect_extra_hubs_devices_overview(config)
    except Exception as exc:
        print(f"[kasa][warn] Nepodařilo se načíst zařízení z dalších hubů: {exc}")

    devices_overview = _merge_devices_overview([primary_overview, extra_overview])
    thermometers = [item for item in devices_overview if item.get("kind") == "thermometer"]
    return {
        "hub_alias": hub_alias,
        "hub_host": hub_host,
        "hub_model": hub_model,
        "thermostats": items,
        "thermometers": thermometers,
        "devices_overview": devices_overview,
    }


async def check_hub_connection(config: Dict[str, Any]) -> Dict[str, Any]:
    """Ověří připojení ke Kasa bráně KH100 a vrátí její základní identifikaci a přehled zařízení."""
    hub = await _connect_hub(config)
    try:
        hub_alias = getattr(hub, "alias", None) or config.get("hub_host") or "KH100"
        hub_host = getattr(hub, "host", None) or config.get("hub_host")
        primary_overview = _collect_hub_devices_overview(hub, config.get("devices") or ())
    finally:
        try:
            await hub.disconnect()
        except Exception:
            pass

    extra_overview, _extra_errors = await _collect_extra_hubs_devices_overview(config)
    return {
        "hub_alias": hub_alias,
        "hub_host": hub_host,
        "devices_overview": _merge_devices_overview([primary_overview, extra_overview]),
    }


class KasaThermostatController:
    """Neblokující řadič hlavic KE100 podle 4 prahových teplot a 5 teplotních zón.

    Komunikace s bránou KH100 probíhá v samostatném daemon vlákně, takže
    případný výpadek Wi-Fi nebo brány nikdy nezablokuje hlavní smyčku kotle.
    """

    def __init__(
        self,
        config_path: Optional[str] = None,
        low_temp_threshold: float = DEFAULT_LOW_TEMP_THRESHOLD,
        low_middle_temp_threshold: float = DEFAULT_LOW_MIDDLE_TEMP_THRESHOLD,
        high_middle_temp_threshold: float = DEFAULT_HIGH_MIDDLE_TEMP_THRESHOLD,
        high_temp_threshold: float = DEFAULT_HIGH_TEMP_THRESHOLD,
        high_target_temp: float = DEFAULT_HIGH_TARGET_TEMP,
        low_target_temp: float = DEFAULT_LOW_TARGET_TEMP,
        hysteresis: float = DEFAULT_HYSTERESIS,
        retry_interval: float = DEFAULT_RETRY_INTERVAL,
        hub_check_interval: float = DEFAULT_HUB_CHECK_INTERVAL,
        search_paths: Optional[Sequence[str]] = None,
        start_worker: bool = True,
        enabled: bool = True,
        device_switches: Optional[Dict[str, Any]] = None,
        zone_profiles: Optional[Dict[str, Any]] = None,
    ) -> None:
        low, low_mid, high_mid, high = validate_thresholds(
            low_temp_threshold,
            low_middle_temp_threshold,
            high_middle_temp_threshold,
            high_temp_threshold,
        )

        self.config_path = config_path
        self.search_paths = search_paths
        self.low_temp_threshold = low
        self.low_middle_temp_threshold = low_mid
        self.high_middle_temp_threshold = high_mid
        self.high_temp_threshold = high
        self.high_target_temp = float(high_target_temp)
        self.low_target_temp = float(low_target_temp)
        self.hysteresis = max(0.0, float(hysteresis))
        self.retry_interval = float(retry_interval)
        self.hub_check_interval = float(hub_check_interval)

        self._lock = threading.Lock()
        self._wakeup = threading.Event()
        self._stop_event = threading.Event()

        self._enabled: bool = bool(enabled)
        self._device_switches: Dict[str, bool] = normalize_device_switches(device_switches)
        self._zone_profiles: Dict[str, Dict[str, float]] = normalize_zone_profiles(zone_profiles)
        self._overheat_backup: Dict[str, Dict[str, Any]] = {}
        self._desired_zone: Optional[str] = None
        self._applied_zone: Optional[str] = None
        self._last_attempt_zone: Optional[str] = None
        self._last_attempt_ts: float = 0.0
        self._last_error: Optional[str] = None
        self._hub_connected: Optional[bool] = None
        self._hub_error: Optional[str] = None
        self._devices_overview: List[Dict[str, Any]] = []
        self._devices_updated_at: Optional[float] = None
        self._last_hub_check_ts: float = 0.0
        self._last_hub_check_error_logged: Optional[str] = None
        self._config: Optional[Dict[str, Any]] = None
        self._resolved_config_path: Optional[str] = None
        self._kasa_missing_logged = False
        self._config_missing_logged = False
        self._worker_thread: Optional[threading.Thread] = None

        self._try_load_config()

        if start_worker:
            self.start()

    @property
    def enabled(self) -> bool:
        with self._lock:
            return self._enabled

    @property
    def device_switches(self) -> Dict[str, bool]:
        with self._lock:
            return dict(self._device_switches)

    @property
    def zone_profiles(self) -> Dict[str, Dict[str, float]]:
        with self._lock:
            return {zone: dict(temps) for zone, temps in self._zone_profiles.items()}

    @property
    def overheat_backup(self) -> Dict[str, Dict[str, Any]]:
        with self._lock:
            return {key: dict(val) for key, val in self._overheat_backup.items()}

    @property
    def desired_zone(self) -> Optional[str]:
        with self._lock:
            return self._desired_zone

    @property
    def applied_zone(self) -> Optional[str]:
        with self._lock:
            return self._applied_zone

    @property
    def last_error(self) -> Optional[str]:
        with self._lock:
            return self._last_error

    @property
    def hub_connected(self) -> Optional[bool]:
        with self._lock:
            return self._hub_connected

    @property
    def hub_error(self) -> Optional[str]:
        with self._lock:
            return self._hub_error

    def get_hub_status(self) -> Dict[str, Any]:
        """Vrátí aktuální stav připojení ke Kasa hubu KH100."""
        with self._lock:
            return {
                "hub_connected": self._hub_connected,
                "hub_error": self._hub_error,
            }

    def get_devices_overview(self) -> Tuple[List[Dict[str, Any]], Optional[float]]:
        """Vrátí kopii přehledu aktuálních a nastavených teplot hlavic a teploměrů."""
        with self._lock:
            return [dict(item) for item in self._devices_overview], self._devices_updated_at

    @property
    def is_configured(self) -> bool:
        return self._config is not None

    def set_enabled(self, enabled: bool) -> None:
        """Aktivuje nebo deaktivuje automatické ovládání hlavic Kasa."""
        new_enabled = bool(enabled)
        with self._lock:
            if self._enabled == new_enabled:
                return
            self._enabled = new_enabled
            if new_enabled:
                # Při znovuzapnutí vynulujeme předchozí stav, aby se teplota znovu vyhodnotila.
                self._desired_zone = None
                self._applied_zone = None
                self._last_attempt_zone = None
                self._last_attempt_ts = 0.0
                print("[kasa] Automatické ovládání Kasa ZAPNUTO.")
            else:
                print("[kasa] Automatické ovládání Kasa VYPNUTO.")

    def set_thresholds(
        self,
        low_temp_threshold: float,
        low_middle_temp_threshold: float,
        high_middle_temp_threshold: float,
        high_temp_threshold: float,
    ) -> None:
        """Aktualizuje všechny 4 prahové teploty za běhu."""
        low, low_mid, high_mid, high = validate_thresholds(
            low_temp_threshold,
            low_middle_temp_threshold,
            high_middle_temp_threshold,
            high_temp_threshold,
        )
        with self._lock:
            if (
                self.low_temp_threshold == low
                and self.low_middle_temp_threshold == low_mid
                and self.high_middle_temp_threshold == high_mid
                and self.high_temp_threshold == high
            ):
                return
            self.low_temp_threshold = low
            self.low_middle_temp_threshold = low_mid
            self.high_middle_temp_threshold = high_mid
            self.high_temp_threshold = high
            # Vynulujeme zapamatovanou zónu, aby se nové prahy ihned projevily bez hystereze.
            self._desired_zone = None
            self._applied_zone = None
            self._last_attempt_zone = None
            self._last_attempt_ts = 0.0
            print(
                f"[kasa] Aktualizovány teplotní prahy: "
                f"LOW={low:.1f} °C, LOW_MID={low_mid:.1f} °C, "
                f"HIGH_MID={high_mid:.1f} °C, HIGH={high:.1f} °C"
            )

    def set_device_switches(self, device_switches: Dict[str, Any]) -> None:
        """Aktualizuje přepínače zapnutí/vypnutí jednotlivých hlavic za běhu."""
        normalized = normalize_device_switches(device_switches)
        should_wake = False
        with self._lock:
            if self._device_switches == normalized:
                return
            # Pokud byla některá hlavice nově zapnuta, zahodíme její zálohu po přehřátí
            # a znovu aplikujeme aktuální zónu.
            re_enabled_names = [
                name
                for name in TOGGLEABLE_THERMOSTATS
                if normalized[name] and not self._device_switches.get(name, True)
            ]
            re_enabled = bool(re_enabled_names)
            for name in re_enabled_names:
                self._overheat_backup.pop(name.strip().lower(), None)
            self._device_switches = normalized
            print(f"[kasa] Aktualizovány přepínače hlavic: {normalized}")
            if re_enabled and self._desired_zone is not None:
                self._applied_zone = None
                self._last_attempt_zone = None
                self._last_attempt_ts = 0.0
                if self._enabled:
                    should_wake = True

        if should_wake:
            self._wakeup.set()

    def set_zone_profiles(self, zone_profiles: Dict[str, Any]) -> None:
        """Validuje a za běhu aktualizuje cílové teploty hlavic pro jednotlivé zóny."""
        validated = validate_zone_profiles(zone_profiles)
        should_wake = False
        with self._lock:
            if self._zone_profiles == validated:
                return
            self._zone_profiles = validated
            print("[kasa] Aktualizovány teplotní profily zón.")
            if self._desired_zone in EDITABLE_ZONES:
                self._applied_zone = None
                self._last_attempt_zone = None
                self._last_attempt_ts = 0.0
                if self._enabled:
                    should_wake = True

        if should_wake:
            self._wakeup.set()

    def _try_load_config(self) -> bool:
        """Pokusí se načíst konfiguraci bez vyhození výjimky do hlavní smyčky."""
        try:
            config, resolved = load_kasa_config(
                config_path=self.config_path,
                search_paths=self.search_paths,
            )
            self._config = config
            self._resolved_config_path = resolved
            self._config_missing_logged = False
            hub_info = config["hub_host"] or "auto-discovery"
            extra_hosts = config.get("extra_hub_hosts") or []
            if extra_hosts:
                extra_info = ", ".join(extra_hosts)
                print(
                    f"[kasa] Konfigurace načtena z {resolved} "
                    f"(brána: {hub_info}, další huby: {extra_info})"
                )
            else:
                print(f"[kasa] Konfigurace načtena z {resolved} (brána: {hub_info})")
            return True
        except Exception as exc:
            self._config = None
            with self._lock:
                self._last_error = str(exc)
                self._hub_connected = False
                self._hub_error = str(exc)
            if not self._config_missing_logged:
                print(f"[kasa][warn] Ovládání hlavic KE100 není aktivní: {exc}")
                self._config_missing_logged = True
            return False

    def _raw_zone_index(self, temp: float, low: float, low_mid: float, high_mid: float, high: float) -> int:
        if temp > high:
            return 4
        if temp >= high_mid:
            return 3
        if temp >= low_mid:
            return 2
        if temp >= low:
            return 1
        return 0

    def compute_zone(
        self,
        sensor_temperature: Optional[float],
        current_zone: Optional[str] = None,
    ) -> Optional[str]:
        """Vyhodnotí teplotní zónu (1–5) podle teploty čidla a jemné sestupné hystereze."""
        if sensor_temperature is None:
            return None


        temp = float(sensor_temperature)
        with self._lock:
            low = self.low_temp_threshold
            low_mid = self.low_middle_temp_threshold
            high_mid = self.high_middle_temp_threshold
            high = self.high_temp_threshold
            h = self.hysteresis

        raw_idx = self._raw_zone_index(temp, low, low_mid, high_mid, high)
        if current_zone is None or current_zone not in ZONE_ORDER:
            return ZONE_ORDER[raw_idx]

        cur_idx = ZONE_ORDER.index(current_zone)
        if raw_idx >= cur_idx:
            # Při růstu teploty přepínáme okamžitě bez zpoždění (důležité pro bezpečnost)
            return ZONE_ORDER[raw_idx]

        # Při poklesu teploty použijeme malou hysterezi proti kmitání čidla
        min_gap = min(low_mid - low, high_mid - low_mid, high - high_mid)
        eff_h = min(h, max(0.0, min_gap * 0.45))
        thresholds = (low, low_mid, high_mid, high)

        new_idx = cur_idx
        while new_idx > raw_idx:
            boundary = thresholds[new_idx - 1]
            # Pro sestup ze ZONE_OVERHEAT (new_idx==4) je hranice <= high - eff_h,
            # pro ostatní zóny < boundary - eff_h.
            if new_idx == 4:
                crossed_down = temp <= (boundary - eff_h)
            else:
                crossed_down = temp < (boundary - eff_h)
            if crossed_down:
                new_idx -= 1
            else:
                break

        return ZONE_ORDER[new_idx]

    def start(self) -> None:
        """Spustí pracovní vlákno pro asynchronní komunikaci s bránou KH100."""
        if self._worker_thread is not None and self._worker_thread.is_alive():
            return
        self._stop_event.clear()
        self._worker_thread = threading.Thread(
            target=self._worker_loop,
            name="KasaThermostatWorker",
            daemon=True,
        )
        self._worker_thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        """Zastaví pracovní vlákno."""
        self._stop_event.set()
        self._wakeup.set()
        if self._worker_thread is not None and self._worker_thread.is_alive():
            self._worker_thread.join(timeout=timeout)

    def update_for_temperature(self, sensor_temperature: Optional[float]) -> Optional[str]:
        """Zpracuje aktuální teplotu ze senzoru TemperatureSensor (neblokující).

        Vrací aktuální požadovanou teplotní zónu (nebo ``None``).
        """
        if not self.enabled or sensor_temperature is None:
            return None


        with self._lock:
            current_zone = self._desired_zone

        new_zone = self.compute_zone(sensor_temperature, current_zone=current_zone)
        should_wake = False

        with self._lock:
            if not self._enabled:
                return None


            if new_zone is not None:
                if self._desired_zone != new_zone:
                    print(
                        f"[kasa] Teplota čidla {sensor_temperature:.1f} °C -> "
                        f"přepínám do zóny '{new_zone}'"
                    )
                    self._desired_zone = new_zone
                    self._applied_zone = None
                    should_wake = True
                elif self._applied_zone != new_zone:
                    now = time.monotonic()
                    if (now - self._last_attempt_ts) >= self.retry_interval:
                        should_wake = True

            active_zone = self._desired_zone

        if should_wake:
            self._wakeup.set()

        return active_zone

    def _run_apply_once(self, zone: str) -> bool:
        """Synchronně aplikuje požadovanou teplotní zónu uvnitř pracovního vlákna."""
        if self._config is None and not self._try_load_config():
            with self._lock:
                self._last_hub_check_ts = time.monotonic()
            return False

        with self._lock:
            switches_snapshot = dict(self._device_switches)
            profiles_snapshot = {zone: dict(temps) for zone, temps in self._zone_profiles.items()}
            backup_copy = {key: dict(val) for key, val in self._overheat_backup.items()}

        try:
            result = asyncio.run(
                apply_zone_profile(
                    self._config,
                    zone,
                    device_switches=switches_snapshot,
                    overheat_temp=self.high_target_temp,
                    zone_profiles=profiles_snapshot,
                    overheat_backup=backup_copy,
                )
            )
            now = time.monotonic()
            with self._lock:
                for key in list(self._overheat_backup.keys()):
                    if key not in backup_copy:
                        self._overheat_backup.pop(key, None)
                for key, snapshot in backup_copy.items():
                    alias = snapshot.get("alias", key)
                    if not _is_child_enabled_by_switch(alias, self._device_switches):
                        if key not in self._overheat_backup:
                            self._overheat_backup[key] = dict(snapshot)

                if result["all_ok"]:
                    if (
                        self._device_switches == switches_snapshot
                        and self._zone_profiles == profiles_snapshot
                        and self._desired_zone == zone
                    ):
                        self._applied_zone = zone
                    self._last_error = None
                else:
                    self._last_error = "; ".join(result["failed"])
                self._hub_connected = True
                self._hub_error = None
                if isinstance(result.get("devices_overview"), list):
                    self._devices_overview = [dict(item) for item in result["devices_overview"]]
                    self._devices_updated_at = time.time()
                self._last_hub_check_ts = now
                self._last_hub_check_error_logged = None
            return bool(result["all_ok"])
        except ImportError as exc:
            with self._lock:
                self._last_error = str(exc)
                self._hub_connected = False
                self._hub_error = str(exc)
                self._last_hub_check_ts = time.monotonic()
            if not self._kasa_missing_logged:
                print(f"[kasa][error] {exc}")
                self._kasa_missing_logged = True
            return False
        except Exception as exc:
            with self._lock:
                self._last_error = str(exc)
                self._hub_connected = False
                self._hub_error = str(exc)
                self._last_hub_check_ts = time.monotonic()
            print(
                f"[kasa][error] Nepodařilo se aplikovat zónu '{zone}' na hlavice KE100: {exc}"
            )
            return False

    def _check_hub_connection_once(self) -> bool:
        """Synchronně ověří připojení ke Kasa hubu uvnitř pracovního vlákna."""
        if self._config is None and not self._try_load_config():
            with self._lock:
                self._last_hub_check_ts = time.monotonic()
            return False

        try:
            info = asyncio.run(check_hub_connection(self._config))
            with self._lock:
                self._hub_connected = True
                self._hub_error = None
                if isinstance(info, dict) and isinstance(info.get("devices_overview"), list):
                    self._devices_overview = [dict(item) for item in info["devices_overview"]]
                    self._devices_updated_at = time.time()
                self._last_hub_check_ts = time.monotonic()
                self._last_hub_check_error_logged = None
            return True
        except ImportError as exc:
            err_msg = str(exc)
            should_log = False
            with self._lock:
                self._hub_connected = False
                self._hub_error = err_msg
                self._last_hub_check_ts = time.monotonic()
                if self._last_hub_check_error_logged != err_msg:
                    self._last_hub_check_error_logged = err_msg
                    should_log = True
            if should_log:
                print(f"[kasa][warn] Kasa Hub není připojen: {err_msg}")
            return False
        except Exception as exc:
            err_msg = str(exc)
            should_log = False
            with self._lock:
                self._hub_connected = False
                self._hub_error = err_msg
                self._last_hub_check_ts = time.monotonic()
                if self._last_hub_check_error_logged != err_msg:
                    self._last_hub_check_error_logged = err_msg
                    should_log = True
            if should_log:
                print(f"[kasa][warn] Kasa Hub není připojen: {err_msg}")
            return False

    def _worker_loop(self) -> None:
        """Smyčka na pozadí, která posílá příkazy bráně KH100."""
        while not self._stop_event.is_set():
            with self._lock:
                enabled = self._enabled
                zone = self._desired_zone
                applied = self._applied_zone
                last_zone = self._last_attempt_zone
                last_attempt = self._last_attempt_ts
                last_hub_check = self._last_hub_check_ts

            wait_timeout = self.retry_interval
            should_run = False

            if enabled and zone is not None and zone != applied:
                elapsed = time.monotonic() - last_attempt if last_attempt > 0 else self.retry_interval
                if last_zone != zone or elapsed >= self.retry_interval:
                    should_run = True
                else:
                    wait_timeout = max(0.1, self.retry_interval - elapsed)

            if should_run:
                self._wakeup.clear()
                with self._lock:
                    if not self._enabled:
                        continue
                    zone = self._desired_zone
                    self._last_attempt_zone = zone
                    self._last_attempt_ts = time.monotonic()
                if zone is not None:
                    self._run_apply_once(zone)
                continue

            if self.hub_check_interval > 0:
                hub_elapsed = time.monotonic() - last_hub_check if last_hub_check > 0 else self.hub_check_interval
                if last_hub_check == 0.0 or hub_elapsed >= self.hub_check_interval:
                    self._wakeup.clear()
                    self._check_hub_connection_once()
                    continue
                wait_timeout = min(wait_timeout, max(0.1, self.hub_check_interval - hub_elapsed))

            self._wakeup.wait(timeout=wait_timeout)
            self._wakeup.clear()


def _cli_main(argv: Optional[Sequence[str]] = None) -> int:
    """Pomocný CLI nástroj pro otestování připojení ke KH100 a hlavicím KE100."""
    parser = argparse.ArgumentParser(
        description="Test a ovládání hlavic TP-Link Kasa KE100 přes bránu KH100."
    )
    parser.add_argument(
        "--config",
        default=None,
        help="Cesta ke konfiguračnímu JSON souboru (jinak se hledá automaticky mimo Git).",
    )
    parser.add_argument(
        "--status",
        action="store_true",
        help="Vypíše nalezenou bránu KH100, stav hlavic KE100 a případných teploměrů.",
    )
    parser.add_argument(
        "--set",
        dest="target_temp",
        type=float,
        default=None,
        help="Nastaví jednotnou cílovou teplotu (°C) na vybraných hlavicích KE100 (např. 30 nebo 5).",
    )
    parser.add_argument(
        "--zone",
        choices=ZONE_ORDER,
        default=None,
        help="Aplikuje zónový profil (off, low_middle, middle, high_middle, overheat).",
    )
    args = parser.parse_args(argv)

    if not args.status and args.target_temp is None and args.zone is None:
        args.status = True

    try:
        config, resolved = load_kasa_config(config_path=args.config)
        print(f"Načtena konfigurace: {resolved}")
    except Exception as exc:
        print(f"Chyba konfigurace: {exc}", file=sys.stderr)
        return 1

    try:
        if args.zone is not None:
            settings, _ = load_kasa_settings()
            result = asyncio.run(
                apply_zone_profile(
                    config,
                    args.zone,
                    device_switches=settings.get("device_switches"),
                )
            )
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if result["all_ok"] else 2

        if args.target_temp is not None:
            result = asyncio.run(set_all_thermostats_temperature(config, args.target_temp))
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if result["all_ok"] else 2

        status = asyncio.run(read_thermostats_status(config))
        print(json.dumps(status, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        print(f"Chyba komunikace s KH100: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(_cli_main())
