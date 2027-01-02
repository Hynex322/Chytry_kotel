from flask import Flask, jsonify, redirect, render_template, request, url_for
import multiprocessing
import os
import subprocess
import sys

from KasaControl import (
    DEFAULT_HIGH_MIDDLE_TEMP_THRESHOLD,
    DEFAULT_HIGH_TEMP_THRESHOLD,
    DEFAULT_LOW_MIDDLE_TEMP_THRESHOLD,
    DEFAULT_LOW_TEMP_THRESHOLD,
    EDITABLE_ZONES,
    TOGGLEABLE_THERMOSTATS,
    load_kasa_settings,
    normalize_device_switches,
    normalize_zone_profiles,
    save_kasa_settings,
)
from ServoControl import (
    DEFAULT_ANGLE_CLOSED,
    DEFAULT_ANGLE_OPEN,
    DEFAULT_SERVO_PIN,
    DEFAULT_TEMP_25,
    DEFAULT_TEMP_50,
    DEFAULT_TEMP_CLOSED,
    PERCENT_TO_STATE,
    STATE_CLOSED,
    STATE_LABELS,
    VALID_PERCENTS,
    _format_percent_label,
    _percent_to_state,
    load_servo_settings,
    percent_to_angle,
    save_servo_settings,
)

_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
app = Flask(
    'Kotel server',
    template_folder=os.path.join(_BASE_DIR, 'templates'),
    static_folder=os.path.join(_BASE_DIR, 'static'),
)

sensor = None
server_history = None  # Sdílená historie
server_maxTemp = None
server_averageTemp = None
server_temp_warn = 85
server_kasa_state = None
server_kasa_settings_path = None
server_servo_state = None
server_servo_settings_path = None
server_sound_state = None
server_return_sensor = None
server_return_history = None
server_return_temp_state = None


def _get_return_temp_payload():
    temp_val = None
    if server_return_sensor is not None:
        try:
            temp_val = server_return_sensor.get_temperature(retries=1)
        except TypeError:
            try:
                temp_val = server_return_sensor.get_temperature()
            except Exception:
                temp_val = None
        except Exception:
            temp_val = None

    serial = None
    if server_return_temp_state is not None:
        try:
            serial = server_return_temp_state.get("serial")
            if temp_val is None:
                temp_val = server_return_temp_state.get("temperature")
        except Exception:
            pass
    if serial is None and server_return_sensor is not None:
        serial = getattr(server_return_sensor, "serial", None)

    rounded = round(float(temp_val), 1) if temp_val is not None else None
    hist_list = list(server_return_history) if server_return_history is not None else []
    return {
        "serial": serial,
        "connected": rounded is not None,
        "temperature": rounded,
        "history": hist_list,
    }


def _ensure_sound_state():
    global server_sound_state
    if server_sound_state is None:
        server_sound_state = {"decline_alert_enabled": True}
    return server_sound_state


def _sound_state_payload():
    enabled = bool(_ensure_sound_state().get("decline_alert_enabled", True))
    return {
        "decline_alert_enabled": enabled,
        "muted": not enabled,
    }


def _ensure_kasa_state():
    global server_kasa_state
    if server_kasa_state is None:
        settings, _ = load_kasa_settings(
            settings_path=server_kasa_settings_path,
            default_low=DEFAULT_LOW_TEMP_THRESHOLD,
            default_low_middle=DEFAULT_LOW_MIDDLE_TEMP_THRESHOLD,
            default_high_middle=DEFAULT_HIGH_MIDDLE_TEMP_THRESHOLD,
            default_high=DEFAULT_HIGH_TEMP_THRESHOLD,
        )
        server_kasa_state = {
            "enabled": True,
            "low_temp_threshold": settings["low_temp_threshold"],
            "low_middle_temp_threshold": settings["low_middle_temp_threshold"],
            "high_middle_temp_threshold": settings["high_middle_temp_threshold"],
            "high_temp_threshold": settings["high_temp_threshold"],
            "device_switches": dict(settings["device_switches"]),
            "zone_profiles": {z: dict(p) for z, p in settings["zone_profiles"].items()},
            "hub_connected": None,
            "hub_error": None,
            "devices_overview": [],
            "devices_updated_at": None,
        }
    return server_kasa_state


def _kasa_state_payload():
    state = _ensure_kasa_state()
    raw_connected = state.get("hub_connected", None)
    raw_error = state.get("hub_error", None)
    return {
        "enabled": bool(state.get("enabled", True)),
        "low_temp_threshold": float(state.get("low_temp_threshold", DEFAULT_LOW_TEMP_THRESHOLD)),
        "low_middle_temp_threshold": float(
            state.get("low_middle_temp_threshold", DEFAULT_LOW_MIDDLE_TEMP_THRESHOLD)
        ),
        "high_middle_temp_threshold": float(
            state.get("high_middle_temp_threshold", DEFAULT_HIGH_MIDDLE_TEMP_THRESHOLD)
        ),
        "high_temp_threshold": float(state.get("high_temp_threshold", DEFAULT_HIGH_TEMP_THRESHOLD)),
        "device_switches": normalize_device_switches(state.get("device_switches")),
        "zone_profiles": normalize_zone_profiles(state.get("zone_profiles")),
        "hub_connected": None if raw_connected is None else bool(raw_connected),
        "hub_error": str(raw_error) if raw_error else None,
        "devices_overview": list(state.get("devices_overview") or []),
        "devices_updated_at": state.get("devices_updated_at", None),
    }


def _ensure_servo_state():
    global server_servo_state
    if server_servo_state is None:
        settings, _ = load_servo_settings(
            settings_path=server_servo_settings_path,
            default_temp_50=DEFAULT_TEMP_50,
            default_temp_25=DEFAULT_TEMP_25,
            default_temp_closed=DEFAULT_TEMP_CLOSED,
        )
        server_servo_state = {
            "enabled": True,
            "mode": "auto",
            "prikladani_active": False,
            "manual_percent": None,
            "temp_50": settings["temp_50"],
            "temp_25": settings["temp_25"],
            "temp_closed": settings["temp_closed"],
            "angle_closed": settings["angle_closed"],
            "angle_open": settings["angle_open"],
            "pwm_backend": "uninitialized",
            "current_state": None,
            "current_percent": None,
            "current_angle": None,
            "label": "Čeká na čidlo",
            "gpio_pin": DEFAULT_SERVO_PIN,
            "shutdown_requested": False,
        }
    return server_servo_state


def _servo_state_payload():
    state = _ensure_servo_state()
    enabled = bool(state.get("enabled", True))
    prikladani_active = bool(state.get("prikladani_active", False))
    raw_manual = state.get("manual_percent", None)
    manual_percent = int(raw_manual) if raw_manual is not None else None
    if manual_percent is not None and not (0 <= manual_percent <= 100):
        manual_percent = None

    if prikladani_active:
        mode = "prikladani"
    elif manual_percent is not None:
        mode = "manual"
    elif enabled:
        mode = "auto"
    else:
        mode = "off"
    current_percent = state.get("current_percent", None)
    current_angle = state.get("current_angle", None)
    return {
        "enabled": enabled,
        "mode": mode,
        "prikladani_active": prikladani_active,
        "manual_percent": manual_percent,
        "temp_50": float(state.get("temp_50", DEFAULT_TEMP_50)),
        "temp_25": float(state.get("temp_25", DEFAULT_TEMP_25)),
        "temp_closed": float(state.get("temp_closed", DEFAULT_TEMP_CLOSED)),
        "angle_closed": float(state.get("angle_closed", DEFAULT_ANGLE_CLOSED)),
        "angle_open": float(state.get("angle_open", DEFAULT_ANGLE_OPEN)),
        "pwm_backend": str(state.get("pwm_backend") or "uninitialized"),
        "current_state": state.get("current_state", None),
        "current_percent": int(current_percent) if current_percent is not None else None,
        "current_angle": float(current_angle) if current_angle is not None else None,
        "label": str(state.get("label") or "Čeká na čidlo"),
        "gpio_pin": int(state.get("gpio_pin", DEFAULT_SERVO_PIN)),
    }


@app.route("/")
def index():
    global server_history, server_maxTemp, server_averageTemp, server_temp_warn
    current_temp = sensor.get_temperature()
    temp_display = round(current_temp, 1) if current_temp is not None else "N/A"
    kasa_payload = _kasa_state_payload()
    servo_payload = _servo_state_payload()
    sound_payload = _sound_state_payload()
    return_payload = _get_return_temp_payload()
    return render_template(
        'main.html', 
        temp=temp_display,
        len=len(server_history), 
        history=list(server_history),  # Převod sdíleného seznamu na běžný seznam
        return_temp=return_payload["temperature"],
        return_connected=return_payload["connected"],
        return_history=return_payload["history"],
        server_maxTemp=server_maxTemp.value,
        server_averageTemp=server_averageTemp.value,  # Čtení sdílené proměnné
        temp_warn=server_temp_warn,
        kasa_enabled=kasa_payload["enabled"],
        kasa_low_temp=kasa_payload["low_temp_threshold"],
        kasa_low_middle_temp=kasa_payload["low_middle_temp_threshold"],
        kasa_high_middle_temp=kasa_payload["high_middle_temp_threshold"],
        kasa_high_temp=kasa_payload["high_temp_threshold"],
        kasa_device_switches=kasa_payload["device_switches"],
        kasa_zone_profiles=kasa_payload["zone_profiles"],
        kasa_toggleable_thermostats=list(TOGGLEABLE_THERMOSTATS),
        kasa_hub_connected=kasa_payload["hub_connected"],
        kasa_hub_error=kasa_payload["hub_error"],
        kasa_devices_overview=kasa_payload["devices_overview"],
        servo_enabled=servo_payload["enabled"],
        servo_mode=servo_payload["mode"],
        servo_prikladani_active=servo_payload["prikladani_active"],
        servo_manual_percent=servo_payload["manual_percent"],
        servo_temp_50=servo_payload["temp_50"],
        servo_temp_25=servo_payload["temp_25"],
        servo_temp_closed=servo_payload["temp_closed"],
        servo_angle_closed=servo_payload["angle_closed"],
        servo_angle_open=servo_payload["angle_open"],
        servo_pwm_backend=servo_payload["pwm_backend"],
        servo_label=servo_payload["label"],
        servo_percent=servo_payload["current_percent"],
        decline_alert_enabled=sound_payload["decline_alert_enabled"],
    )


@app.route("/api/sound", methods=["GET"])
def api_sound_get():
    return jsonify(_sound_state_payload())


@app.route("/api/sound/mute", methods=["POST"])
def api_sound_mute():
    state = _ensure_sound_state()
    data = request.get_json(silent=True) or {}
    if "muted" in data:
        state["decline_alert_enabled"] = not bool(data["muted"])
    elif "decline_alert_enabled" in data:
        state["decline_alert_enabled"] = bool(data["decline_alert_enabled"])
    else:
        state["decline_alert_enabled"] = not bool(state.get("decline_alert_enabled", True))
    return jsonify(_sound_state_payload())


@app.route("/api/kasa", methods=["GET"])
def api_kasa_get():
    return jsonify(_kasa_state_payload())


@app.route("/api/kasa/toggle", methods=["POST"])
def api_kasa_toggle():
    state = _ensure_kasa_state()
    data = request.get_json(silent=True) or {}
    if "enabled" in data:
        state["enabled"] = bool(data["enabled"])
    else:
        state["enabled"] = not bool(state.get("enabled", True))
    return jsonify(_kasa_state_payload())


@app.route("/api/kasa/thresholds", methods=["POST"])
def api_kasa_thresholds():
    state = _ensure_kasa_state()
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        data = request.form

    low_raw = data.get("low_temp_threshold", data.get("low"))
    low_mid_raw = data.get("low_middle_temp_threshold", data.get("low_middle"))
    high_mid_raw = data.get("high_middle_temp_threshold", data.get("high_middle"))
    high_raw = data.get("high_temp_threshold", data.get("high"))

    try:
        saved, _ = save_kasa_settings(
            low_raw,
            low_mid_raw,
            high_mid_raw,
            high_raw,
            device_switches=state.get("device_switches"),
            settings_path=server_kasa_settings_path,
            zone_profiles=state.get("zone_profiles"),
        )
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except OSError as exc:
        return jsonify({"error": f"Nepodařilo se uložit konfiguraci: {exc}"}), 500

    state["low_temp_threshold"] = saved["low_temp_threshold"]
    state["low_middle_temp_threshold"] = saved["low_middle_temp_threshold"]
    state["high_middle_temp_threshold"] = saved["high_middle_temp_threshold"]
    state["high_temp_threshold"] = saved["high_temp_threshold"]
    return jsonify(_kasa_state_payload())


@app.route("/api/kasa/device-toggle", methods=["POST"])
def api_kasa_device_toggle():
    state = _ensure_kasa_state()
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        data = request.form

    alias_raw = str(data.get("alias") or "").strip()
    canonical = None
    for name in TOGGLEABLE_THERMOSTATS:
        if name.strip().lower() == alias_raw.lower():
            canonical = name
            break

    if canonical is None:
        return jsonify({"error": f"Neznámá nebo nepřepínatelná hlavice: '{alias_raw}'"}), 400

    switches = normalize_device_switches(state.get("device_switches"))
    if "enabled" in data:
        val = data["enabled"]
        if isinstance(val, str):
            switches[canonical] = val.strip().lower() in ("1", "true", "yes", "on")
        else:
            switches[canonical] = bool(val)
    else:
        switches[canonical] = not switches[canonical]

    try:
        saved, _ = save_kasa_settings(
            state.get("low_temp_threshold", DEFAULT_LOW_TEMP_THRESHOLD),
            state.get("low_middle_temp_threshold", DEFAULT_LOW_MIDDLE_TEMP_THRESHOLD),
            state.get("high_middle_temp_threshold", DEFAULT_HIGH_MIDDLE_TEMP_THRESHOLD),
            state.get("high_temp_threshold", DEFAULT_HIGH_TEMP_THRESHOLD),
            device_switches=switches,
            settings_path=server_kasa_settings_path,
            zone_profiles=state.get("zone_profiles"),
        )
    except (ValueError, OSError) as exc:
        return jsonify({"error": f"Nepodařilo se uložit stav hlavice: {exc}"}), 500

    # Přiřazení nového dictu zajistí propagaci přes multiprocessing.Manager.dict
    state["device_switches"] = dict(saved["device_switches"])
    return jsonify(_kasa_state_payload())


@app.route("/api/kasa/profiles", methods=["POST"])
def api_kasa_profiles():
    state = _ensure_kasa_state()
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Očekávám JSON objekt s teplotními profily."}), 400

    raw_profiles = data.get("zone_profiles")
    if raw_profiles is None and any(zone in data for zone in EDITABLE_ZONES):
        raw_profiles = data

    try:
        saved, _ = save_kasa_settings(
            state.get("low_temp_threshold", DEFAULT_LOW_TEMP_THRESHOLD),
            state.get("low_middle_temp_threshold", DEFAULT_LOW_MIDDLE_TEMP_THRESHOLD),
            state.get("high_middle_temp_threshold", DEFAULT_HIGH_MIDDLE_TEMP_THRESHOLD),
            state.get("high_temp_threshold", DEFAULT_HIGH_TEMP_THRESHOLD),
            device_switches=state.get("device_switches"),
            settings_path=server_kasa_settings_path,
            zone_profiles=raw_profiles,
        )
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except OSError as exc:
        return jsonify({"error": f"Nepodařilo se uložit teplotní profily: {exc}"}), 500

    # Přiřazení nového dictu zajistí propagaci přes multiprocessing.Manager.dict
    state["zone_profiles"] = {z: dict(p) for z, p in saved["zone_profiles"].items()}
    return jsonify(_kasa_state_payload())


@app.route("/api/servo", methods=["GET"])
def api_servo_get():
    return jsonify(_servo_state_payload())


@app.route("/api/servo/toggle", methods=["POST"])
def api_servo_toggle():
    state = _ensure_servo_state()
    data = request.get_json(silent=True) or {}
    if "enabled" in data:
        desired = bool(data["enabled"])
    else:
        desired = not bool(state.get("enabled", True))
    state["enabled"] = desired
    state["prikladani_active"] = False
    if desired:
        state["manual_percent"] = None
        state["mode"] = "auto"
    elif state.get("manual_percent") is None:
        state["mode"] = "off"
    return jsonify(_servo_state_payload())


@app.route("/api/servo/thresholds", methods=["POST"])
def api_servo_thresholds():
    state = _ensure_servo_state()
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        data = request.form

    t50_raw = data.get("temp_50")
    t25_raw = data.get("temp_25")
    tclosed_raw = data.get("temp_closed")
    angle_closed_raw = data.get("angle_closed", state.get("angle_closed", DEFAULT_ANGLE_CLOSED))
    angle_open_raw = data.get("angle_open", state.get("angle_open", DEFAULT_ANGLE_OPEN))

    try:
        saved, _ = save_servo_settings(
            t50_raw,
            t25_raw,
            tclosed_raw,
            angle_closed=angle_closed_raw,
            angle_open=angle_open_raw,
            settings_path=server_servo_settings_path,
        )
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except OSError as exc:
        return jsonify({"error": f"Nepodařilo se uložit konfiguraci dvířek: {exc}"}), 500

    state["temp_50"] = saved["temp_50"]
    state["temp_25"] = saved["temp_25"]
    state["temp_closed"] = saved["temp_closed"]
    state["angle_closed"] = saved["angle_closed"]
    state["angle_open"] = saved["angle_open"]
    return jsonify(_servo_state_payload())


@app.route("/api/servo/position", methods=["POST"])
def api_servo_position():
    state = _ensure_servo_state()
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        data = request.form

    mode_raw = str(data.get("mode") or "").strip().lower()
    raw_pct = data.get("percent")
    if mode_raw == "auto" or ("percent" in data and raw_pct is None) or str(raw_pct or "").strip().lower() == "auto":
        state["prikladani_active"] = False
        state["manual_percent"] = None
        state["mode"] = "auto" if bool(state.get("enabled", True)) else "off"
        return jsonify(_servo_state_payload())

    try:
        if isinstance(raw_pct, bool) or raw_pct is None or str(raw_pct).strip() == "":
            raise ValueError()
        num = float(raw_pct)
        if not num.is_integer():
            raise ValueError()
        pct = int(num)
    except (TypeError, ValueError):
        return jsonify({"error": "Neplatná poloha dvířek. Zadejte celé číslo 0–100 nebo auto."}), 400

    if not (0 <= pct <= 100):
        return jsonify({"error": f"Neplatná poloha {pct} %. Povolený rozsah je 0 až 100 %."}), 400

    target_state = _percent_to_state(pct)
    state["prikladani_active"] = False
    state["manual_percent"] = pct
    state["mode"] = "manual"
    state["current_percent"] = pct
    state["current_state"] = target_state
    state["current_angle"] = percent_to_angle(
        pct,
        angle_closed=state.get("angle_closed", DEFAULT_ANGLE_CLOSED),
        angle_open=state.get("angle_open", DEFAULT_ANGLE_OPEN),
    )
    state["label"] = _format_percent_label(pct)
    return jsonify(_servo_state_payload())


@app.route("/api/servo/prikladani", methods=["POST"])
def api_servo_prikladani():
    state = _ensure_servo_state()
    data = request.get_json(silent=True) or {}
    if "active" in data:
        desired = bool(data["active"])
    else:
        desired = not bool(state.get("prikladani_active", False))

    if desired:
        state["prikladani_active"] = True
        state["enabled"] = False
        state["manual_percent"] = None
        state["mode"] = "prikladani"
        state["current_percent"] = 0
        state["current_state"] = STATE_CLOSED
        state["current_angle"] = percent_to_angle(
            0,
            angle_closed=state.get("angle_closed", DEFAULT_ANGLE_CLOSED),
            angle_open=state.get("angle_open", DEFAULT_ANGLE_OPEN),
        )
        state["label"] = "Přikládání (Zavřeno)"
    else:
        state["prikladani_active"] = False
        state["enabled"] = True
        state["manual_percent"] = None
        state["mode"] = "auto"
    return jsonify(_servo_state_payload())


@app.route("/temp")
def temp():
    current_temp = sensor.get_temperature()
    if current_temp is None:
        return "Error", 503
    return str(round(current_temp, 1))


@app.route("/api/return_temp", methods=["GET"])
def api_return_temp():
    return jsonify(_get_return_temp_payload())

@app.route("/maxTemp")   
def maxTemp():
    return str(server_maxTemp.value)

@app.route("/avgTemp")   
def avgTemp():
    return str(server_averageTemp.value)
    
def _schedule_power_action(action, delay=1):
    """Naplánuje restart nebo vypnutí za ``delay`` s přes systemd (kompatibilní s Raspberry Pi OS Trixie)."""
    if not sys.platform.startswith("linux"):
        print(f"[SERVER] Simulace akce napájení ({action}) mimo Linux.")
        return

    delay_s = max(1, int(delay))
    use_sudo = hasattr(os, "geteuid") and os.geteuid() != 0
    prefix = "sudo -n " if use_sudo else ""
    if action == "reboot":
        cmd = f"sleep {delay_s} && ({prefix}systemctl reboot || {prefix}reboot)"
    else:
        cmd = f"sleep {delay_s} && ({prefix}systemctl poweroff || {prefix}shutdown -h now)"
    subprocess.Popen(["/bin/sh", "-c", cmd], start_new_session=True)


@app.route("/reboot")
def reboot_server():
    _schedule_power_action("reboot")
    return render_template('reboot.html')

@app.route("/update")
def update():
    try:
        result = subprocess.run(
            ["git", "-c", f"safe.directory={_BASE_DIR}", "pull"],
            cwd=_BASE_DIR,
            capture_output=True,
            text=True,
            timeout=60,
        )
        output = (result.stdout or "") + (result.stderr or "")
        if not output.strip():
            output = f"git pull skončil s kódem {result.returncode}"
    except Exception as exc:
        output = f"Chyba aktualizace: {exc}"
    return render_template('update.html', output=output)

@app.route("/shutdown")
def shutdown_server():
    state = _ensure_servo_state()
    state["shutdown_requested"] = True
    state["current_percent"] = 0
    state["current_state"] = STATE_CLOSED
    state["current_angle"] = percent_to_angle(
        0,
        angle_closed=state.get("angle_closed", DEFAULT_ANGLE_CLOSED),
        angle_open=state.get("angle_open", DEFAULT_ANGLE_OPEN),
    )
    state["label"] = STATE_LABELS[STATE_CLOSED]
    # Záložní vypnutí po 8 s, aby Main.ShutDown() stihl dvířka uzavřít a čistě vypnout
    _schedule_power_action("poweroff", delay=8)
    return redirect("/")

def run(
    tmp_sensor,
    ip,
    history,
    max_temp,
    averageTemp,
    temp_warn=85,
    kasa_state=None,
    kasa_settings_path=None,
    servo_state=None,
    servo_settings_path=None,
    sound_state=None,
    return_sensor=None,
    return_history=None,
    return_temp_state=None,
):
    global sensor, server_history, server_maxTemp, server_averageTemp, server_temp_warn
    global server_kasa_state, server_kasa_settings_path
    global server_servo_state, server_servo_settings_path
    global server_sound_state
    global server_return_sensor, server_return_history, server_return_temp_state
    sensor = tmp_sensor
    server_history = history
    server_maxTemp = max_temp  # Sdílená proměnná
    server_averageTemp = averageTemp
    server_temp_warn = temp_warn
    server_kasa_state = kasa_state
    server_kasa_settings_path = kasa_settings_path
    server_servo_state = servo_state
    server_servo_settings_path = servo_settings_path
    server_sound_state = sound_state
    server_return_sensor = return_sensor
    server_return_history = return_history
    server_return_temp_state = return_temp_state
    _ensure_kasa_state()
    _ensure_servo_state()
    _ensure_sound_state()

    port = int(os.environ.get("KOTEL_PORT", 80))
    app.run(host='0.0.0.0', port=port, debug=False, use_reloader=False)

def run_async(
    sensor,
    ip,
    history,
    max_temp,
    averageTemp,
    temp_warn=85,
    kasa_state=None,
    kasa_settings_path=None,
    servo_state=None,
    servo_settings_path=None,
    sound_state=None,
    return_sensor=None,
    return_history=None,
    return_temp_state=None,
):
    p = multiprocessing.Process(
        target=run,
        args=(
            sensor,
            ip,
            history,
            max_temp,
            averageTemp,
            temp_warn,
            kasa_state,
            kasa_settings_path,
            servo_state,
            servo_settings_path,
            sound_state,
            return_sensor,
            return_history,
            return_temp_state,
        ),
    )
    p.start()
    return p

def remote_worker(sensor, url, key):
    import requests, time
    delay = 1

    while True:
        try:
            current_temp = sensor.get_temperature()
            if current_temp is not None:
                requests.post(url, auth=('rpi-controll', key), data={'temp': current_temp}, timeout=5)
        except Exception as exc:
            print(f"[REMOTE WORKER]: Data upload failed: {exc}")
        time.sleep(delay)

def run_remote(sensor, url, key):
    p = multiprocessing.Process(target=remote_worker, args=(sensor, url, key,))
    p.start()
    return p