"""Řízení termostatických hlavic TP-Link Kasa KE100 přes bránu KH100.

Modul využívá knihovnu ``python-kasa`` (verze >= 0.7.0, která podporuje bránu
KH100 a hlavice KE100). Přihlašovací údaje se načítají z externího JSON souboru
mimo Git repozitář, aby nedošlo k úniku hesel.

Výchozí pořadí hledání konfiguračního souboru:
    1. Explicitně předaná cesta (parametr ``config_path``)
    2. Proměnná prostředí ``KASA_CONFIG_PATH``
    3. ``/etc/kotel/kasa_config.json`` (doporučeno na Raspberry Pi při spouštění přes sudo)
    4. ``../kasa_config.json`` (nadřazená složka mimo Git repozitář, např. ``/home/pi/kasa_config.json``)
    5. ``./kasa_config.json`` (lokální záložní cesta, ignorovaná v ``.gitignore``)

Poznámka k Raspberry Pi Zero / Raspbian GNU/Linux 10 (Buster):
    Výchozí Python v Raspbian 10 je Python 3.7, ale ``python-kasa`` s podporou
    KH100/KE100 (od verze 0.7.0) vyžaduje minimálně Python 3.9 (verze >= 0.8.0
    vyžadují Python 3.11+). Pokud knihovna ``kasa`` není dostupná nebo chybí
    konfigurace, kontroler chybu pouze zaloguje a neblokuje hlavní bezpečnostní
    smyčku kotle.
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


DEFAULT_HIGH_TEMP_THRESHOLD = 80.0
DEFAULT_LOW_TEMP_THRESHOLD = 70.0
DEFAULT_HIGH_TARGET_TEMP = 30.0
DEFAULT_LOW_TARGET_TEMP = 5.0
DEFAULT_TIMEOUT = 10
DEFAULT_RETRY_INTERVAL = 60.0

MIN_THRESHOLD_TEMP = 0.0
MAX_THRESHOLD_TEMP = 120.0

SYSTEM_CONFIG_PATH = "/etc/kotel/kasa_config.json"
CONFIG_ENV_VAR = "KASA_CONFIG_PATH"
CONFIG_FILENAME = "kasa_config.json"

SETTINGS_ENV_VAR = "KASA_SETTINGS_PATH"
SETTINGS_FILENAME = "kasa_settings.json"


def get_default_settings_path(base_dir: Optional[str] = None) -> str:
    """Vrátí cestu ke konfiguračnímu souboru pro trvalé uložení teplotních prahů."""
    env_path = os.environ.get(SETTINGS_ENV_VAR)
    if env_path:
        return os.path.expanduser(env_path)
    project_dir = os.path.abspath(base_dir or os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(project_dir, SETTINGS_FILENAME)


def validate_thresholds(
    high_temp_threshold: Any,
    low_temp_threshold: Any,
) -> Tuple[float, float]:
    """Zvaliduje horní a spodní prahovou teplotu pro ovládání Kasa."""
    try:
        high = round(float(high_temp_threshold), 1)
        low = round(float(low_temp_threshold), 1)
    except (TypeError, ValueError) as exc:
        raise ValueError("Teplotní prahy musí být platná čísla.") from exc

    if not (math.isfinite(high) and math.isfinite(low)):
        raise ValueError("Teplotní prahy musí být konečná čísla.")
    if low < MIN_THRESHOLD_TEMP or high > MAX_THRESHOLD_TEMP:
        raise ValueError(
            f"Teplotní prahy musí být v rozsahu {MIN_THRESHOLD_TEMP:.0f} až {MAX_THRESHOLD_TEMP:.0f} °C."
        )
    if low >= high:
        raise ValueError("Spodní prahová teplota musí být menší než horní prahová teplota.")

    return high, low


def load_kasa_settings(
    settings_path: Optional[str] = None,
    default_high: float = DEFAULT_HIGH_TEMP_THRESHOLD,
    default_low: float = DEFAULT_LOW_TEMP_THRESHOLD,
) -> Tuple[Dict[str, float], str]:
    """Načte uložené teplotní prahy z JSON souboru; při chybě nebo neexistenci vrátí výchozí."""
    resolved = os.path.expanduser(settings_path) if settings_path else get_default_settings_path()
    defaults = {
        "high_temp_threshold": float(default_high),
        "low_temp_threshold": float(default_low),
    }

    if not os.path.isfile(resolved):
        return defaults, resolved

    try:
        with open(resolved, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            raise ValueError("Soubor nastavení musí obsahovat JSON objekt.")

        high, low = validate_thresholds(
            data.get("high_temp_threshold", default_high),
            data.get("low_temp_threshold", default_low),
        )
        return {"high_temp_threshold": high, "low_temp_threshold": low}, resolved
    except Exception as exc:
        print(f"[kasa][warn] Nepodařilo se načíst uložené prahy z {resolved}: {exc}. Používám výchozí.")
        return defaults, resolved


def save_kasa_settings(
    high_temp_threshold: Any,
    low_temp_threshold: Any,
    settings_path: Optional[str] = None,
) -> Tuple[Dict[str, float], str]:
    """Validuje a atomicky uloží teplotní prahy do JSON souboru (přežije restart/vypnutí)."""
    high, low = validate_thresholds(high_temp_threshold, low_temp_threshold)
    resolved = os.path.expanduser(settings_path) if settings_path else get_default_settings_path()
    parent_dir = os.path.dirname(os.path.abspath(resolved))
    if parent_dir:
        os.makedirs(parent_dir, exist_ok=True)

    payload = {
        "high_temp_threshold": high,
        "low_temp_threshold": low,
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

    hub_host = data.get("hub_host")
    if hub_host is not None:
        hub_host = str(hub_host).strip() or None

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


async def _set_child_target_temperature(child: Any, target_temp: float) -> Tuple[bool, str]:
    """Nastaví cílovou teplotu na jedné hlavici KE100.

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


async def set_all_thermostats_temperature(
    config: Dict[str, Any],
    target_temp: float,
) -> Dict[str, Any]:
    """Připojí se ke KH100 a nastaví cílovou teplotu na vybraných hlavicích KE100."""
    hub = await _connect_hub(config)
    try:
        raw_children = getattr(hub, "children", None)
        if isinstance(raw_children, dict):
            children = list(raw_children.values())
        else:
            children = list(raw_children or [])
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


async def read_thermostats_status(config: Dict[str, Any]) -> Dict[str, Any]:
    """Načte aktuální stav brány KH100 a všech připojených hlavic KE100."""
    hub = await _connect_hub(config)
    try:
        raw_children = getattr(hub, "children", None)
        if isinstance(raw_children, dict):
            children = list(raw_children.values())
        else:
            children = list(raw_children or [])
        items: List[Dict[str, Any]] = []
        for child in children:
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
        return {
            "hub_alias": getattr(hub, "alias", None),
            "hub_host": getattr(hub, "host", None),
            "hub_model": getattr(hub, "model", None),
            "thermostats": items,
        }
    finally:
        try:
            await hub.disconnect()
        except Exception:
            pass


class KasaThermostatController:
    """Neblokující řadič hlavic KE100 s hysterezí podle teploty kotle.

    Pravidla:
        - ``temperature > high_temp_threshold`` (výchozí 80 °C) -> cílová teplota ``30 °C``
        - ``temperature < low_temp_threshold`` (výchozí 70 °C)  -> cílová teplota ``5 °C``
        - mezi 70 °C a 80 °C (včetně) -> stav zůstává beze změny (hystereze)

    Komunikace s bránou KH100 probíhá v samostatném daemon vlákně, takže
    případný výpadek Wi-Fi nebo brány nikdy nezablokuje hlavní smyčku kotle.
    """

    def __init__(
        self,
        config_path: Optional[str] = None,
        high_temp_threshold: float = DEFAULT_HIGH_TEMP_THRESHOLD,
        low_temp_threshold: float = DEFAULT_LOW_TEMP_THRESHOLD,
        high_target_temp: float = DEFAULT_HIGH_TARGET_TEMP,
        low_target_temp: float = DEFAULT_LOW_TARGET_TEMP,
        retry_interval: float = DEFAULT_RETRY_INTERVAL,
        search_paths: Optional[Sequence[str]] = None,
        start_worker: bool = True,
        enabled: bool = True,
    ) -> None:
        high, low = validate_thresholds(high_temp_threshold, low_temp_threshold)

        self.config_path = config_path
        self.search_paths = search_paths
        self.high_temp_threshold = high
        self.low_temp_threshold = low
        self.high_target_temp = float(high_target_temp)
        self.low_target_temp = float(low_target_temp)
        self.retry_interval = float(retry_interval)

        self._lock = threading.Lock()
        self._wakeup = threading.Event()
        self._stop_event = threading.Event()

        self._enabled: bool = bool(enabled)
        self._desired_target: Optional[float] = None
        self._applied_target: Optional[float] = None
        self._last_attempt_target: Optional[float] = None
        self._last_attempt_ts: float = 0.0
        self._last_error: Optional[str] = None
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

    def set_enabled(self, enabled: bool) -> None:
        """Aktivuje nebo deaktivuje automatické ovládání hlavic Kasa."""
        new_enabled = bool(enabled)
        with self._lock:
            if self._enabled == new_enabled:
                return
            self._enabled = new_enabled
            if new_enabled:
                # Při znovuzapnutí vynulujeme předchozí stav, aby se teplota znovu vyhodnotila.
                self._desired_target = None
                self._applied_target = None
                self._last_attempt_target = None
                self._last_attempt_ts = 0.0
                print("[kasa] Automatické ovládání Kasa ZAPNUTO.")
            else:
                print("[kasa] Automatické ovládání Kasa VYPNUTO.")

    def set_thresholds(self, high_temp_threshold: float, low_temp_threshold: float) -> None:
        """Aktualizuje horní a spodní prahovou teplotu za běhu."""
        high, low = validate_thresholds(high_temp_threshold, low_temp_threshold)
        with self._lock:
            if self.high_temp_threshold == high and self.low_temp_threshold == low:
                return
            self.high_temp_threshold = high
            self.low_temp_threshold = low
            print(f"[kasa] Aktualizovány teplotní prahy: horní={high:.1f} °C, spodní={low:.1f} °C")

    @property
    def desired_target(self) -> Optional[float]:
        with self._lock:
            return self._desired_target

    @property
    def applied_target(self) -> Optional[float]:
        with self._lock:
            return self._applied_target

    @property
    def last_error(self) -> Optional[str]:
        with self._lock:
            return self._last_error

    @property
    def is_configured(self) -> bool:
        return self._config is not None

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
            print(f"[kasa] Konfigurace načtena z {resolved} (brána: {hub_info})")
            return True
        except Exception as exc:
            self._config = None
            with self._lock:
                self._last_error = str(exc)
            if not self._config_missing_logged:
                print(f"[kasa][warn] Ovládání hlavic KE100 není aktivní: {exc}")
                self._config_missing_logged = True
            return False

    def compute_target_temperature(self, sensor_temperature: Optional[float]) -> Optional[float]:
        """Vyhodnotí požadovanou teplotu hlavic podle teploty ze senzoru.

        Vrací ``high_target_temp`` při teplotě > ``high_temp_threshold``,
        ``low_target_temp`` při teplotě < ``low_temp_threshold``, jinak ``None``
        (pásmo hystereze nebo neplatné čtení).
        """
        if sensor_temperature is None:
            return None
        with self._lock:
            high = self.high_temp_threshold
            low = self.low_temp_threshold
        if sensor_temperature > high:
            return self.high_target_temp
        if sensor_temperature < low:
            return self.low_target_temp
        return None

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

    def update_for_temperature(self, sensor_temperature: Optional[float]) -> Optional[float]:
        """Zpracuje aktuální teplotu ze senzoru TemperatureSensor (neblokující).

        Vrací aktuální požadovanou cílovou teplotu hlavic (nebo ``None``).
        """
        if not self.enabled:
            return None

        new_target = self.compute_target_temperature(sensor_temperature)
        should_wake = False

        with self._lock:
            if not self._enabled:
                return None

            if new_target is not None:
                if self._desired_target != new_target:
                    print(
                        f"[kasa] Teplota čidla {sensor_temperature:.1f} °C -> "
                        f"požadavek nastavit hlavice KE100 na {new_target:.0f} °C"
                    )
                    self._desired_target = new_target
                    self._applied_target = None
                    should_wake = True
                elif self._applied_target != new_target:
                    now = time.monotonic()
                    if (now - self._last_attempt_ts) >= self.retry_interval:
                        should_wake = True

            current_desired = self._desired_target

        if should_wake:
            self._wakeup.set()

        return current_desired

    def _run_apply_once(self, target_temp: float) -> bool:
        """Synchronně aplikuje požadovanou teplotu uvnitř pracovního vlákna."""
        if self._config is None and not self._try_load_config():
            return False

        try:
            result = asyncio.run(set_all_thermostats_temperature(self._config, target_temp))
            if result["all_ok"]:
                with self._lock:
                    self._applied_target = target_temp
                    self._last_error = None
                return True

            with self._lock:
                self._last_error = "; ".join(result["failed"])
            return False
        except ImportError as exc:
            with self._lock:
                self._last_error = str(exc)
            if not self._kasa_missing_logged:
                print(f"[kasa][error] {exc}")
                self._kasa_missing_logged = True
            return False
        except Exception as exc:
            with self._lock:
                self._last_error = str(exc)
            print(
                f"[kasa][error] Nepodařilo se nastavit hlavice KE100 na "
                f"{target_temp:.0f} °C: {exc}"
            )
            return False

    def _worker_loop(self) -> None:
        """Smyčka na pozadí, která posílá příkazy bráně KH100."""
        while not self._stop_event.is_set():
            with self._lock:
                enabled = self._enabled
                target = self._desired_target
                applied = self._applied_target
                last_target = self._last_attempt_target
                last_attempt = self._last_attempt_ts

            wait_timeout = self.retry_interval
            should_run = False

            if enabled and target is not None and target != applied:
                elapsed = time.monotonic() - last_attempt if last_attempt > 0 else self.retry_interval
                if last_target != target or elapsed >= self.retry_interval:
                    should_run = True
                else:
                    wait_timeout = max(0.1, self.retry_interval - elapsed)

            if should_run:
                self._wakeup.clear()
                with self._lock:
                    if not self._enabled:
                        continue
                    target = self._desired_target
                    self._last_attempt_target = target
                    self._last_attempt_ts = time.monotonic()
                if target is not None:
                    self._run_apply_once(target)
                continue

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
        help="Vypíše nalezenou bránu KH100 a stav všech hlavic KE100.",
    )
    parser.add_argument(
        "--set",
        dest="target_temp",
        type=float,
        default=None,
        help="Nastaví cílovou teplotu (°C) na vybraných hlavicích KE100 (např. 30 nebo 5).",
    )
    args = parser.parse_args(argv)

    if not args.status and args.target_temp is None:
        args.status = True

    try:
        config, resolved = load_kasa_config(config_path=args.config)
        print(f"Načtena konfigurace: {resolved}")
    except Exception as exc:
        print(f"Chyba konfigurace: {exc}", file=sys.stderr)
        return 1

    try:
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
