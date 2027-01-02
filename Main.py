import os
import sched
import signal
import subprocess
import sys
import threading
import time
from multiprocessing import Manager

import RPi.GPIO as GPIO
import schedule

from Button import Button
from KasaControl import (
    DEFAULT_HIGH_MIDDLE_TEMP_THRESHOLD,
    DEFAULT_HIGH_TEMP_THRESHOLD,
    DEFAULT_LOW_MIDDLE_TEMP_THRESHOLD,
    DEFAULT_LOW_TEMP_THRESHOLD,
    KasaThermostatController,
    load_kasa_settings,
    normalize_device_switches,
    normalize_zone_profiles,
)
from LedBar import LedBar
from Pin import Pin
from Relay import Relay
import Server
from ServoControl import (
    DEFAULT_ANGLE_CLOSED,
    DEFAULT_ANGLE_OPEN,
    DEFAULT_HYSTERESIS,
    DEFAULT_SERVO_PIN,
    DEFAULT_TEMP_25,
    DEFAULT_TEMP_50,
    VALID_PERCENTS,
    ServoDoorController,
    load_servo_settings,
)
from Temperature import TemperatureSensor, find_secondary_w1_sensor

# config
check_delay = 30  # delay between temp checks
siren_btn_shutoff = 600  # shutoff time after btn press
temp_bounds = [20, 120]  # bounds for LEDs
temp_warn = 85  # limit temp for warning
TEMP_SOS_WARN = 83 # limit temp for SOS warning
SOS_OMEZENI_SPUSTENI = 480 # omezeni kolikrat za minutu se SOS spusti ve vterinach
SOS_TREND_MINUTES = 3 # casove okno v minutach pro vyhodnoceni trendu teploty v Sos()
SOS_RISING_PAUSES = (0.6, 0.4, 0.25, 0.15, 0.08)   # zrychlujici se pipani = efekt stoupani
SOS_FALLING_PAUSES = (0.08, 0.15, 0.25, 0.4, 0.6)  # zpomalujici se pipani = efekt klesani
press_for_turnoff = 50  # times btn is pressed to turnoff
press_for_prikladani_max = 20  # max ticks (2.0 s) pro kratke stisknuti -> prikladani
lowBound  = 40
FALLaLARM = 2
HISTORYlEN = 10
PERIODhISTORY = 120 # ve vterinach, vzdalenost zaznamu 
TEPLOTA_ROZTOPENO = 50 #°C #Hranice od kdy se aktivuje automatickemu vypnuti
LIMIT_VYPNUTI = 30     #°C #Hranice automatickeho vypnuti
SPODNI_ALARM_LIMIT= 45 #°C #Spodni hranice od kdy prestane hlasit FALLaLARM

# Kasa KH100 / KE100 config (přihlašovací údaje se načítají ze souboru mimo Git)
LOW_TEMP_THRESHOLD = DEFAULT_LOW_TEMP_THRESHOLD                  # °C - pod touto hodnotou jsou aktivní hlavice vypnuté
LOW_MIDDLE_TEMP_THRESHOLD = DEFAULT_LOW_MIDDLE_TEMP_THRESHOLD    # °C - horní hranice zóny 2
HIGH_MIDDLE_TEMP_THRESHOLD = DEFAULT_HIGH_MIDDLE_TEMP_THRESHOLD  # °C - horní hranice zóny 3
HIGH_TEMP_THRESHOLD = DEFAULT_HIGH_TEMP_THRESHOLD                # °C - nad touto hodnotou se všechny hlavice otevřou na 30 °C
KASA_HIGH_TEMP = HIGH_TEMP_THRESHOLD
KASA_LOW_TEMP = LOW_TEMP_THRESHOLD
KASA_TARGET_HIGH = 30  # °C
KASA_TARGET_LOW = 5    # °C
KASA_CONFIG_PATH = None    # None = automatické hledání (/etc/kotel/kasa_config.json, ../kasa_config.json, ...)
KASA_SETTINGS_PATH = None  # None = kasa_settings.json (uložené teplotní prahy a přepínače hlavic z webu)

main_tmp_sensor = '28-00000a10a10f'
return_tmp_sensor = None  # None = automatická detekce druhého 1-Wire čidla (zpátečka / přívod)

# gpio bcm config
siren_pin = 22
bar_pins = [12, 5, 6, 13, 19]
yellowLed_pin = 16
servo_pin = DEFAULT_SERVO_PIN

# Servo dvířka kotle (MG996R 180°)
SERVO_TEMP_50 = DEFAULT_TEMP_50
SERVO_TEMP_25 = DEFAULT_TEMP_25
SERVO_TEMP_CLOSED = float(TEMP_SOS_WARN)
SERVO_ANGLE_CLOSED = DEFAULT_ANGLE_CLOSED
SERVO_ANGLE_OPEN = DEFAULT_ANGLE_OPEN
SERVO_HYSTERESIS = DEFAULT_HYSTERESIS
SERVO_SETTINGS_PATH = None

# server config
ip = '192.168.43.102'

# remote config
remote_url = 'http://kotel.esy.es/upload'
remote_key = 'secret_key'

# runtime state (inicializováno až v init_system pod __main__)
tmp_sensor = None
tmp_sensor_return = None
sirena = None
yellowLed = None
siren_ontime = 0
alarm_active = False
_suppress_prikladani_on_release = False
bar = None
siren_stop_btn = None
kasa_controller = None
kasa_state = None
servo_controller = None
servo_state = None
sound_state = None
server_process = None
history_60 = []  # list pro vypocet prumeru za 60 minut
manager = None
maxTemp = None
averageTemp = None
history = None
return_history = None
return_temp_state = None
sos_omezeni_counter = False
_stop_event = threading.Event()


def _enable_w1_modules():
    """Na Linuxu zkusí zavést moduly 1-Wire, pokud nejsou načtené přes dtoverlay."""
    if not sys.platform.startswith("linux"):
        return

    prefix = [] if (hasattr(os, "geteuid") and os.geteuid() == 0) else ["sudo", "-n"]
    modules = (
        ("w1-gpio", "/sys/module/w1_gpio"),
        ("w1-therm", "/sys/module/w1_therm"),
    )
    for mod_name, sys_path in modules:
        if not os.path.isdir(sys_path):
            try:
                subprocess.run(prefix + ["modprobe", mod_name], check=False)
            except OSError as exc:
                print(f"[warn] Nepodařilo se spustit modprobe {mod_name}: {exc}")


def _run_power_action(action):
    """Spustí vypnutí nebo restart přes systemd (s fallbackem na shutdown/reboot)."""
    if not sys.platform.startswith("linux"):
        print(f"[log] Simulace akce napájení ({action}) mimo Linux.")
        return

    prefix = [] if (hasattr(os, "geteuid") and os.geteuid() == 0) else ["sudo", "-n"]
    if action == "poweroff":
        candidates = (["systemctl", "poweroff"], ["shutdown", "-h", "now"])
    else:
        candidates = (["systemctl", "reboot"], ["reboot"])

    for cmd in candidates:
        try:
            res = subprocess.run(prefix + cmd, check=False)
            if res.returncode == 0:
                return
        except OSError:
            continue


def _resolve_return_sensor(base_path="/sys/bus/w1/devices"):
    """Vrátí objekt druhého čidla (zpátečka) podle pevného sériového čísla nebo auto-detekce."""
    serial = return_tmp_sensor or find_secondary_w1_sensor(
        exclude_serial=main_tmp_sensor,
        base_path=base_path,
    )
    if not serial:
        return None
    return TemperatureSensor(serial, "Druhé čidlo teploty (zpátečka)", base_path=base_path)


def read_return_temperature(base_path="/sys/bus/w1/devices"):
    """Načte teplotu druhého 1-Wire čidla (s automatickou detekcí za běhu) a aktualizuje sdílený stav."""
    global tmp_sensor_return

    if tmp_sensor_return is None:
        tmp_sensor_return = _resolve_return_sensor(base_path=base_path)
        if tmp_sensor_return is not None:
            print(f"[sensor] Detekováno druhé 1-Wire čidlo: {tmp_sensor_return.serial}")

    temp_val = None
    if tmp_sensor_return is not None:
        temp_val = tmp_sensor_return.get_temperature(retries=2)
        if temp_val is None and return_tmp_sensor is None:
            # Ověříme, zda čidlo stále existuje na 1-Wire sběrnici
            if _resolve_return_sensor(base_path=base_path) is None:
                print(f"[sensor] Druhé čidlo {tmp_sensor_return.serial} bylo odpojeno.")
                tmp_sensor_return = None

    rounded = round(float(temp_val), 1) if temp_val is not None else None
    if return_temp_state is not None:
        try:
            return_temp_state["serial"] = tmp_sensor_return.serial if tmp_sensor_return is not None else None
            return_temp_state["temperature"] = rounded
            return_temp_state["connected"] = rounded is not None
        except Exception:
            pass

    return temp_val


def init_shared_state():
    """Inicializuje sdílený stav a objekty bez otevření GPIO a bez spuštění vláken."""
    global tmp_sensor, tmp_sensor_return, kasa_controller, kasa_state, servo_controller, servo_state, sound_state
    global manager, maxTemp, averageTemp, history, return_history, return_temp_state
    global alarm_active, _suppress_prikladani_on_release

    alarm_active = False
    _suppress_prikladani_on_release = False

    _enable_w1_modules()

    saved_settings, _ = load_kasa_settings(
        settings_path=KASA_SETTINGS_PATH,
        default_low=LOW_TEMP_THRESHOLD,
        default_low_middle=LOW_MIDDLE_TEMP_THRESHOLD,
        default_high_middle=HIGH_MIDDLE_TEMP_THRESHOLD,
        default_high=HIGH_TEMP_THRESHOLD,
    )
    saved_servo_settings, _ = load_servo_settings(
        settings_path=SERVO_SETTINGS_PATH,
        default_temp_50=SERVO_TEMP_50,
        default_temp_25=SERVO_TEMP_25,
        default_temp_closed=SERVO_TEMP_CLOSED,
    )

    tmp_sensor = TemperatureSensor(main_tmp_sensor, "Hlavní čidlo teploty")
    tmp_sensor_return = _resolve_return_sensor()
    if tmp_sensor_return is not None:
        print(f"[sensor] Detekováno druhé 1-Wire čidlo: {tmp_sensor_return.serial}")
    kasa_controller = KasaThermostatController(
        config_path=KASA_CONFIG_PATH,
        low_temp_threshold=saved_settings["low_temp_threshold"],
        low_middle_temp_threshold=saved_settings["low_middle_temp_threshold"],
        high_middle_temp_threshold=saved_settings["high_middle_temp_threshold"],
        high_temp_threshold=saved_settings["high_temp_threshold"],
        high_target_temp=KASA_TARGET_HIGH,
        low_target_temp=KASA_TARGET_LOW,
        start_worker=False,
        enabled=True,  # Výchozí stav po zapnutí/restartu je vždy ZAPNUTO
        device_switches=saved_settings["device_switches"],
        zone_profiles=saved_settings["zone_profiles"],
    )
    servo_controller = ServoDoorController(
        pin=servo_pin,
        temp_50=saved_servo_settings["temp_50"],
        temp_25=saved_servo_settings["temp_25"],
        temp_closed=saved_servo_settings["temp_closed"],
        hysteresis=SERVO_HYSTERESIS,
        angle_closed=saved_servo_settings["angle_closed"],
        angle_open=saved_servo_settings["angle_open"],
        enabled=True,
        setup_gpio=False,
    )

    # Vytvoříme Manager pro sdílenou paměť (před spuštěním vláken i před otevřením GPIO)
    manager = Manager()
    maxTemp = manager.Value('d', 0)  # 'd' znamená double (desetinné číslo)
    averageTemp = manager.Value('d', 0)
    history = manager.list()
    return_history = manager.list()
    return_temp_state = manager.dict({
        "serial": tmp_sensor_return.serial if tmp_sensor_return is not None else None,
        "temperature": None,
        "connected": False,
    })
    hub_status = kasa_controller.get_hub_status()
    kasa_state = manager.dict({
        "enabled": True,
        "low_temp_threshold": saved_settings["low_temp_threshold"],
        "low_middle_temp_threshold": saved_settings["low_middle_temp_threshold"],
        "high_middle_temp_threshold": saved_settings["high_middle_temp_threshold"],
        "high_temp_threshold": saved_settings["high_temp_threshold"],
        "device_switches": dict(saved_settings["device_switches"]),
        "zone_profiles": {z: dict(p) for z, p in saved_settings["zone_profiles"].items()},
        "hub_connected": hub_status["hub_connected"],
        "hub_error": hub_status["hub_error"],
        "devices_overview": [],
        "devices_updated_at": None,
    })
    servo_state = manager.dict({**servo_controller.get_status(), "shutdown_requested": False})
    sound_state = manager.dict({"decline_alert_enabled": True})

    # definice jak casto se spusti ulozeni prumerne teploty
    schedule.clear()
    schedule.every().minute.do(PrumerTeploty)


def _publish_kasa_status():
    """Zapíše aktuální stav připojení ke Kasa hubu a přehled teplot do sdíleného Manager.dict."""
    if kasa_controller is None or kasa_state is None:
        return
    try:
        status = kasa_controller.get_hub_status()
        if (
            kasa_state.get("hub_connected") != status["hub_connected"]
            or kasa_state.get("hub_error") != status["hub_error"]
        ):
            kasa_state["hub_connected"] = status["hub_connected"]
            kasa_state["hub_error"] = status["hub_error"]

        kasa_devices, updated_at = kasa_controller.get_devices_overview()
        if (
            kasa_state.get("devices_overview") != kasa_devices
            or kasa_state.get("devices_updated_at") != updated_at
        ):
            kasa_state["devices_overview"] = kasa_devices
            kasa_state["devices_updated_at"] = updated_at
    except Exception:
        pass


def sync_kasa_state(last_temperature=None):
    """Synchronizuje hlavní přepínač, 4 prahy, přepínače hlavic a profily zón Kasa z webu do řadiče."""
    if kasa_controller is None or kasa_state is None:
        return

    _publish_kasa_status()

    try:
        enabled = bool(kasa_state.get("enabled", True))
        low = float(kasa_state.get("low_temp_threshold", kasa_controller.low_temp_threshold))
        low_mid = float(kasa_state.get("low_middle_temp_threshold", kasa_controller.low_middle_temp_threshold))
        high_mid = float(kasa_state.get("high_middle_temp_threshold", kasa_controller.high_middle_temp_threshold))
        high = float(kasa_state.get("high_temp_threshold", kasa_controller.high_temp_threshold))
        switches = normalize_device_switches(kasa_state.get("device_switches"))
        profiles = normalize_zone_profiles(kasa_state.get("zone_profiles"))
    except Exception:
        return

    changed = (
        kasa_controller.enabled != enabled
        or kasa_controller.low_temp_threshold != low
        or kasa_controller.low_middle_temp_threshold != low_mid
        or kasa_controller.high_middle_temp_threshold != high_mid
        or kasa_controller.high_temp_threshold != high
        or kasa_controller.device_switches != switches
        or kasa_controller.zone_profiles != profiles
    )
    if not changed:
        return

    try:
        kasa_controller.set_thresholds(low, low_mid, high_mid, high)
    except ValueError as exc:
        print(f"[kasa][warn] Neplatné prahy ze sdíleného stavu: {exc}")

    try:
        kasa_controller.set_zone_profiles(profiles)
    except ValueError as exc:
        print(f"[kasa][warn] Neplatné profily zón ze sdíleného stavu: {exc}")

    kasa_controller.set_device_switches(switches)
    kasa_controller.set_enabled(enabled)

    if enabled and last_temperature is not None:
        kasa_controller.update_for_temperature(last_temperature)


def _publish_servo_state():
    """Zapíše aktuální stav servo řadiče do sdíleného Manager.dict."""
    if servo_controller is None or servo_state is None:
        return
    try:
        servo_state.update(servo_controller.get_status())
    except Exception:
        pass


def is_decline_alert_enabled():
    """Zjistí, zda je zapnuté pípání při poklesu teploty (nepersistováno, výchozí True)."""
    if sound_state is None:
        return True
    try:
        return bool(sound_state.get("decline_alert_enabled", True))
    except Exception:
        return True


def is_shutdown_requested():
    """Zjistí, zda webové rozhraní požádalo o vypnutí přes /shutdown."""
    if servo_state is None:
        return False
    try:
        return bool(servo_state.get("shutdown_requested", False))
    except Exception:
        return False


def sync_servo_state(last_temperature=None):
    """Synchronizuje přepínač, 3 prahy, úhly, režim přikládání a ruční polohu serva z webu do řadiče."""
    if servo_controller is None or servo_state is None:
        return

    try:
        enabled = bool(servo_state.get("enabled", True))
        prikladani_active = bool(servo_state.get("prikladani_active", False))
        raw_manual = servo_state.get("manual_percent", None)
        manual_percent = int(raw_manual) if raw_manual is not None else None
        if manual_percent is not None and not (0 <= manual_percent <= 100):
            manual_percent = None
        t50 = float(servo_state.get("temp_50", servo_controller.temp_50))
        t25 = float(servo_state.get("temp_25", servo_controller.temp_25))
        tclosed = float(servo_state.get("temp_closed", servo_controller.temp_closed))
        angle_closed = float(servo_state.get("angle_closed", servo_controller.angle_closed))
        angle_open = float(servo_state.get("angle_open", servo_controller.angle_open))
    except Exception:
        return

    thresholds_changed = (
        servo_controller.temp_50 != t50
        or servo_controller.temp_25 != t25
        or servo_controller.temp_closed != tclosed
    )
    angles_changed = (
        servo_controller.angle_closed != angle_closed
        or servo_controller.angle_open != angle_open
    )
    enabled_changed = servo_controller.enabled != enabled
    prikladani_changed = servo_controller.prikladani_active != prikladani_active
    manual_changed = servo_controller.manual_percent != manual_percent

    if not (thresholds_changed or angles_changed or enabled_changed or prikladani_changed or manual_changed):
        return

    if thresholds_changed:
        try:
            servo_controller.set_thresholds(t50, t25, tclosed)
        except ValueError as exc:
            print(f"[servo][warn] Neplatné prahy dvířek ze sdíleného stavu: {exc}")

    if angles_changed:
        try:
            # Pokud se zároveň mění i ruční poloha nebo přikládání, pohne servo až následující krok.
            should_reapply = not (prikladani_changed or manual_changed)
            servo_controller.set_angles(angle_closed, angle_open, reapply=should_reapply)
        except ValueError as exc:
            print(f"[servo][warn] Neplatné úhly dvířek ze sdíleného stavu: {exc}")

    if prikladani_changed:
        if prikladani_active:
            servo_controller.activate_prikladani()
        else:
            if manual_percent is not None:
                try:
                    servo_controller.set_manual_percent(manual_percent, last_temperature=last_temperature)
                except ValueError as exc:
                    print(f"[servo][warn] Neplatná ruční poloha ze sdíleného stavu: {exc}")
            elif not enabled:
                servo_controller.set_enabled(False)
            else:
                servo_controller.deactivate_prikladani(last_temperature=last_temperature)
    else:
        if enabled_changed:
            servo_controller.set_enabled(enabled)

        if manual_changed:
            try:
                servo_controller.set_manual_percent(manual_percent, last_temperature=last_temperature)
            except ValueError as exc:
                print(f"[servo][warn] Neplatná ruční poloha ze sdíleného stavu: {exc}")
        elif (thresholds_changed or enabled_changed) and enabled and manual_percent is None and not prikladani_active:
            if last_temperature is not None:
                servo_controller.update_for_temperature(last_temperature)

    _publish_servo_state()


def init_gpio():
    """Inicializuje GPIO piny až po forku webového serveru (prevence 'GPIO busy' v rpi-lgpio)."""
    global sirena, yellowLed, bar, siren_stop_btn, servo_controller

    sirena = Pin(siren_pin)  # siren_relay = Relay(siren_pin)
    yellowLed = Pin(yellowLed_pin)
    bar = LedBar(bar_pins, temp_bounds)
    siren_stop_btn = Button(17, 27)
    if servo_controller is None:
        servo_controller = ServoDoorController(
            pin=servo_pin,
            temp_50=SERVO_TEMP_50,
            temp_25=SERVO_TEMP_25,
            temp_closed=SERVO_TEMP_CLOSED,
            hysteresis=SERVO_HYSTERESIS,
            angle_closed=SERVO_ANGLE_CLOSED,
            angle_open=SERVO_ANGLE_OPEN,
            enabled=True,
            setup_gpio=True,
        )
    else:
        servo_controller.setup()

    # turn off the relay
    Pin(26).low()


def init_system(start_kasa_worker=True):
    """Kompletní inicializace systému (zachováno pro zpětnou kompatibilitu)."""
    init_shared_state()
    init_gpio()
    if start_kasa_worker and kasa_controller is not None:
        kasa_controller.start()


def cleanup_system():
    """Bezpečně ukončí vlákna, webový server a uvolní GPIO linky pro lgpio/rpi-lgpio."""
    global server_process, manager, kasa_state, servo_state, sound_state

    _stop_event.set()

    if kasa_controller is not None:
        try:
            kasa_controller.stop()
        except Exception:
            pass

    if servo_controller is not None:
        try:
            servo_controller.cleanup()
        except Exception:
            pass

    for fn in (
        lambda: sirena.low() if sirena is not None else None,
        lambda: yellowLed.low() if yellowLed is not None else None,
        lambda: bar.off() if bar is not None else None,
    ):
        try:
            fn()
        except Exception:
            pass

    if server_process is not None:
        try:
            if server_process.is_alive():
                server_process.terminate()
                server_process.join(timeout=3)
        except Exception:
            pass
        server_process = None

    if manager is not None:
        try:
            manager.shutdown()
        except Exception:
            pass
        manager = None
        kasa_state = None
        servo_state = None
        sound_state = None
        return_history = None
        return_temp_state = None

    if hasattr(GPIO, "cleanup"):
        try:
            GPIO.cleanup()
        except Exception:
            pass

# functions definition
def Start_alarm():
    global siren_ontime, alarm_active
    if time.time() >= siren_ontime:
        sirena.high() #siren_relay.on()
        alarm_active = True
        print("ALARM")
    else:
        sirena.low() #siren_relay.off()
        alarm_active = False

def Stop_alarm():
    global alarm_active
    if sirena is not None:
        sirena.low() #siren_relay.off()
    alarm_active = False


def prikladani(last_temperature=None):
    """Přepne režim přikládání (zavře dvířka na 0° a vypne řízení teplotou / obnoví řízení podle aktuální teploty)."""
    if servo_controller is None:
        print("[servo][warn] Servo řadič není inicializován, nelze přepnout přikládání.")
        return None
    active = servo_controller.toggle_prikladani(last_temperature=last_temperature)
    _publish_servo_state()
    return active


def process_button_tick(is_pressed, pressed_for, last_temperature=None):
    """Zpracuje jeden 0,1s krok stavu tlačítka (krátký stisk = přikládání, siréna = pauza + vypnutí přikládání, dlouhý = vypnutí)."""
    global siren_ontime, alarm_active, _suppress_prikladani_on_release
    if is_pressed:
        should_pause_siren = alarm_active or (
            last_temperature is not None
            and last_temperature >= temp_warn
            and siren_ontime <= time.time()
        )
        if should_pause_siren:
            print("[log]", "Alarm was paused")
            siren_ontime = time.time() + siren_btn_shutoff
            Stop_alarm()
            _suppress_prikladani_on_release = True
            if servo_controller is not None and servo_controller.prikladani_active:
                servo_controller.deactivate_prikladani(last_temperature=last_temperature)
                _publish_servo_state()
        pressed_for += 1
        if pressed_for >= press_for_turnoff:
            _suppress_prikladani_on_release = False
            ShutDown()
            return pressed_for, True
        return pressed_for, False

    if _suppress_prikladani_on_release:
        _suppress_prikladani_on_release = False
        return 0, False

    if 0 < pressed_for <= press_for_prikladani_max:
        prikladani(last_temperature=last_temperature)
    return 0, False
    
def ShutDown():
    print("[log]", "Shutting down")
    if servo_controller is not None:
        try:
            servo_controller.close_door()
            _publish_servo_state()
        except Exception as exc:
            print(f"[servo][warn] Nepodařilo se zavřít dvířka před vypnutím: {exc}")
    if kasa_controller is not None:
        kasa_controller.stop()
    if bar is not None:
        bar.snake(1, 3)
    cleanup_system()
    _run_power_action("poweroff")
    
def Reboot():
    print("[log]", "Rebooting")
    if kasa_controller is not None:
        kasa_controller.stop()
    if bar is not None:
        bar.snake(.3, 5)
    cleanup_system()
    _run_power_action("reboot")

def Decline_alert():
    if not is_decline_alert_enabled():
        print("[sound] Pípání při poklesu teploty je ztlumeno (mute).")
        return
    sirena.high() #siren_relay.on()
    time.sleep(0.3)
    sirena.low() #siren_relay.off()

def alert_long():
    sirena.high() #siren_relay.on()
    time.sleep(0.5)
    sirena.low() #siren_relay.off()

def alert_short():
    sirena.high() #siren_relay.on()
    time.sleep(0.2)
    sirena.low() #siren_relay.off()

def get_temperature_trend(current_temp=None, minutes=SOS_TREND_MINUTES):
    """Vyhodnotí trend teploty za poslední ``minutes`` minuty z historie teploty.

    Primárně využívá minutovou historii ``history_60`` (1 záznam / min),
    případně záložně ``history``. Vrací ``("rising" | "falling" | "steady", diff)``.
    """
    samples = list(history_60)
    if current_temp is not None:
        latest = round(float(current_temp), 1)
    elif samples:
        latest = samples[-1]
    elif history:
        latest = history[-1]
    else:
        return "steady", 0.0

    reference = None
    if samples:
        # history_60 má krok 1 minuta; pokud poslední záznam odpovídá aktuální minutě,
        # hodnota před N minutami je na indexu -(minutes + 1), jinak -minutes.
        if len(samples) >= minutes + 1:
            reference = samples[-(minutes + 1)]
        elif len(samples) >= minutes:
            reference = samples[-minutes]
        else:
            reference = samples[0]
    elif history:
        hist_list = list(history)
        if len(hist_list) >= 2:
            reference = hist_list[-2]
        elif current_temp is not None:
            reference = hist_list[-1]

    if reference is None:
        return "steady", 0.0

    diff = round(latest - float(reference), 2)
    if diff > 0:
        return "rising", diff
    if diff < 0:
        return "falling", diff
    return "steady", 0.0


def _play_short_effect(pauses):
    """Přehraje sérii krátkých pípnutí alert_short() s proměnlivou pauzou."""
    alert_short()
    for pause in pauses:
        time.sleep(pause)
        alert_short()


def Sos(current_temp=None):
    if Sos_omezeni():
        trend, diff = get_temperature_trend(current_temp=current_temp, minutes=SOS_TREND_MINUTES)
        if trend == "rising":
            print(f"[SOS] Teplota stoupá (+{diff:.1f} °C za {SOS_TREND_MINUTES} min) -> efekt stoupání")
            _play_short_effect(SOS_RISING_PAUSES)
        elif trend == "falling":
            print(f"[SOS] Teplota klesá ({diff:.1f} °C za {SOS_TREND_MINUTES} min) -> efekt klesání")
            _play_short_effect(SOS_FALLING_PAUSES)
        else:
            print(f"[SOS] Teplota stagnuje ({diff:+.1f} °C za {SOS_TREND_MINUTES} min) -> standardní SOS")
            alert_short()
            time.sleep(0.1)
            alert_short()
            time.sleep(0.1)
            alert_short()
            time.sleep(0.1)
            alert_long()
            time.sleep(0.1)
            alert_long()
            time.sleep(0.1)

# Vytvoření plánovače
scheduler = sched.scheduler(time.time, time.sleep)

def Sos_zruseni_omezeni():
    global sos_omezeni_counter
    sos_omezeni_counter=False

def Sos_omezeni():
    global sos_omezeni_counter
    if sos_omezeni_counter:
        return False
    else:
        sos_omezeni_counter = True
        scheduler.enter(SOS_OMEZENI_SPUSTENI, 1, Sos_zruseni_omezeni)
        return True
    
def run_scheduler():
    while True:
        scheduler.run(blocking=True)
        time.sleep(1)  # Krátká pauza pro uvolnění CPU

def PrumerTeploty():
    global averageTemp, history_60

    temperature = tmp_sensor.get_temperature()
    if temperature is None:
        print("[error] Nepodařilo se přečíst teplotu pro průměr.")
        return

    history_60.append(round(temperature, 1))  # Přidáme novou hodnotu

    if len(history_60) > 60:
        history_60.pop(0)  # Omezíme délku na 60 prvků

    if len(history_60) > 0:
        averageTemp.value = round(sum(history_60) / len(history_60), 1)
    print("hodnota averageTemp: ", averageTemp)

def KontrolaVypnuti(history, pocet_kontrolovanych, roztopen_kotel):
    # Pokud je seznam kratší než požadovaný počet kontrolovaných prvků, vrátíme False
    if (len(history) < pocet_kontrolovanych) or (not roztopen_kotel):
        #print("Seznam je příliš krátký! Požadováno:", pocet_kontrolovanych, "Dostupné:", len(history))
        return False

    # Procházíme prvky od konce seznamu směrem k začátku
    for ii in range(len(history) - 1, len(history) - 1 - pocet_kontrolovanych, -1):
        if history[ii] > LIMIT_VYPNUTI:
            print("Teplota je moc vysoká:", history[ii], "Kontrola pole:", ii)
            return False  # Okamžité ukončení při vysoké teplotě
    return True

# program loop
def main():
    global siren_ontime, maxTemp, history
    posledni_maxTemp=0
    pressed_for = 0
    blik_i = 0
    odpocet = 0
    roztopen_kotel = False
   
    while not _stop_event.is_set():
        temperature = tmp_sensor.get_temperature()
        return_temperature = read_return_temperature()
        #print("[teplota]", temperature)
        schedule.run_pending()  # Zkontroluje, zda je čas na spuštění úlohy

        sync_kasa_state()
        _publish_kasa_status()
        sync_servo_state()
        if temperature is not None:
            if kasa_controller is not None:
                kasa_controller.update_for_temperature(temperature)
            if servo_controller is not None:
                servo_controller.update_for_temperature(temperature)
                _publish_servo_state()
            if temperature >= temp_warn:
                Start_alarm()
            else:
                Stop_alarm()
            if temperature >= TEMP_SOS_WARN:
                Sos(temperature)
            if temperature < lowBound:
                yellowLed.high()
            else:
                yellowLed.low()

            bar.display(temperature)

            if maxTemp.value < temperature:
                maxTemp.value = round(temperature, 1)
                #print("Nová maximální hodnota: ", maxTemp.value)

            if posledni_maxTemp < temperature:
                posledni_maxTemp = temperature
                #print("Nová posledni maximální hodnota: ", posledni_maxTemp)
            elif ((temperature < (posledni_maxTemp - FALLaLARM)) and (temperature > SPODNI_ALARM_LIMIT)):
                Decline_alert()
                posledni_maxTemp = temperature
                #print("Maximální teplota byla snížena na: ", posledni_maxTemp)
        else:
            print("[error] Čtení teploty selhalo, přeskakuji vyhodnocení pro tento cyklus.")
         
        for tick in range(int(check_delay / .1)):
            if _stop_event.is_set():
                return
            if is_shutdown_requested():
                ShutDown()
                return
            if tick % 10 == 0:
                sync_kasa_state(last_temperature=temperature)
                sync_servo_state(last_temperature=temperature)
            pressed_for, should_exit = process_button_tick(
                siren_stop_btn.get(),
                pressed_for,
                last_temperature=temperature,
            )
            if should_exit:
                return
            if temperature is not None and temperature < temp_bounds[0]:
                if blik_i > 60:
                    blik_i = 0
                    bar.light(0)
                    if _stop_event.wait(0.5):
                        bar.off()
                        return
                    bar.off()
                else:
                    blik_i += 1
                    
            if _stop_event.wait(.1):
                return

        if temperature is None:
            continue

        odpocet += check_delay

        if odpocet >= PERIODhISTORY:
            history.append(round(temperature, 1))  # Přidáme novou hodnotu
            if len(history) > 10:
                history.pop(0)  # Omezíme délku na 10 prvků
            if return_history is not None:
                return_history.append(
                    round(float(return_temperature), 1) if return_temperature is not None else None
                )
                while len(return_history) > 10:
                    return_history.pop(0)
            odpocet = 0

        print("History:", list(history))  # Výpis historie

        if (not roztopen_kotel) and (temperature > TEPLOTA_ROZTOPENO):
            roztopen_kotel = True
    
        if KontrolaVypnuti(history, 6, roztopen_kotel):
            print("vypinam kotel")
            for _ in range(220):  # zpozdeni kdyby se nekde stala chyba
                if _stop_event.wait(1.0):
                    return
                if is_shutdown_requested():
                    break
            ShutDown()
            return


def _handle_stop_signal(signum, _frame):
    print(f"[log] Přijat signál {signum}, ukončuji kotel...")
    _stop_event.set()


# program start
if __name__ == '__main__':
    signal.signal(signal.SIGINT, _handle_stop_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_stop_signal)

    try:
        # 1. Inicializace sdílené paměti a senzoru (jednovláknově, bez otevřených GPIO linek)
        init_shared_state()

        # 2. Spuštění webového serveru PŘED otevřením GPIO a PŘED spuštěním vláken
        #    (na Python 3.13 + rpi-lgpio zabraňuje varování/deadlocku při fork() i chybě 'GPIO busy')
        server_process = Server.run_async(
            tmp_sensor,
            ip,
            history,
            maxTemp,
            averageTemp,
            temp_warn,
            kasa_state=kasa_state,
            kasa_settings_path=KASA_SETTINGS_PATH,
            servo_state=servo_state,
            servo_settings_path=SERVO_SETTINGS_PATH,
            sound_state=sound_state,
            return_sensor=tmp_sensor_return,
            return_history=return_history,
            return_temp_state=return_temp_state,
        )
        # Server.run_remote(tmp_sensor, url=remote_url, key=remote_key)

        # 3. Inicializace GPIO a startovní test
        init_gpio()
        bar.snake(0.5, 5)  # start!
        print("Test sirény")
        sirena.high()  # siren_relay.on()
        time.sleep(0.25)
        sirena.low()  # siren_relay.off()
        time.sleep(0.5)
        sirena.high()  # siren_relay.on()
        time.sleep(0.25)
        sirena.low()  # siren_relay.off()
        print("Konec testu sirény")

        # 4. Spuštění vláken na pozadí až po forku
        if kasa_controller is not None:
            kasa_controller.start()
        scheduler_thread = threading.Thread(target=run_scheduler, daemon=True)
        scheduler_thread.start()

        main()
    except KeyboardInterrupt:
        pass
    finally:
        cleanup_system()

