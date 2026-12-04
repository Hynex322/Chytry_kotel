from flask import Flask, jsonify, redirect, render_template, request, url_for
import multiprocessing
import os
import subprocess
import sys

from KasaControl import (
    DEFAULT_HIGH_TEMP_THRESHOLD,
    DEFAULT_LOW_TEMP_THRESHOLD,
    load_kasa_settings,
    save_kasa_settings,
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


def _ensure_kasa_state():
    global server_kasa_state
    if server_kasa_state is None:
        settings, _ = load_kasa_settings(
            settings_path=server_kasa_settings_path,
            default_high=DEFAULT_HIGH_TEMP_THRESHOLD,
            default_low=DEFAULT_LOW_TEMP_THRESHOLD,
        )
        server_kasa_state = {
            "enabled": True,
            "high_temp_threshold": settings["high_temp_threshold"],
            "low_temp_threshold": settings["low_temp_threshold"],
        }
    return server_kasa_state


def _kasa_state_payload():
    state = _ensure_kasa_state()
    return {
        "enabled": bool(state.get("enabled", True)),
        "high_temp_threshold": float(state.get("high_temp_threshold", DEFAULT_HIGH_TEMP_THRESHOLD)),
        "low_temp_threshold": float(state.get("low_temp_threshold", DEFAULT_LOW_TEMP_THRESHOLD)),
    }


@app.route("/")
def index():
    global server_history, server_maxTemp, server_averageTemp, server_temp_warn
    current_temp = sensor.get_temperature()
    temp_display = round(current_temp, 1) if current_temp is not None else "N/A"
    kasa_payload = _kasa_state_payload()
    return render_template(
        'main.html', 
        temp=temp_display,
        len=len(server_history), 
        history=list(server_history),  # Převod sdíleného seznamu na běžný seznam
        server_maxTemp=server_maxTemp.value,
        server_averageTemp=server_averageTemp.value,  # Čtení sdílené proměnné
        temp_warn=server_temp_warn,
        kasa_enabled=kasa_payload["enabled"],
        kasa_high_temp=kasa_payload["high_temp_threshold"],
        kasa_low_temp=kasa_payload["low_temp_threshold"],
    )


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

    high_raw = data.get("high_temp_threshold", data.get("high"))
    low_raw = data.get("low_temp_threshold", data.get("low"))

    try:
        saved, _ = save_kasa_settings(
            high_raw,
            low_raw,
            settings_path=server_kasa_settings_path,
        )
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except OSError as exc:
        return jsonify({"error": f"Nepodařilo se uložit konfiguraci: {exc}"}), 500

    state["high_temp_threshold"] = saved["high_temp_threshold"]
    state["low_temp_threshold"] = saved["low_temp_threshold"]
    return jsonify(_kasa_state_payload())


@app.route("/temp")
def temp():
    current_temp = sensor.get_temperature()
    if current_temp is None:
        return "Error", 503
    return str(round(current_temp, 1))

@app.route("/maxTemp")   
def maxTemp():
    return str(server_maxTemp.value)

@app.route("/avgTemp")   
def avgTemp():
    return str(server_averageTemp.value)
    
def _schedule_power_action(action):
    """Naplánuje restart nebo vypnutí za 1 s přes systemd (kompatibilní s Raspberry Pi OS Trixie)."""
    if not sys.platform.startswith("linux"):
        print(f"[SERVER] Simulace akce napájení ({action}) mimo Linux.")
        return

    use_sudo = hasattr(os, "geteuid") and os.geteuid() != 0
    prefix = "sudo -n " if use_sudo else ""
    if action == "reboot":
        cmd = f"sleep 1 && ({prefix}systemctl reboot || {prefix}reboot)"
    else:
        cmd = f"sleep 1 && ({prefix}systemctl poweroff || {prefix}shutdown -h now)"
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
    _schedule_power_action("poweroff")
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
):
    global sensor, server_history, server_maxTemp, server_averageTemp, server_temp_warn
    global server_kasa_state, server_kasa_settings_path
    sensor = tmp_sensor
    server_history = history
    server_maxTemp = max_temp  # Sdílená proměnná
    server_averageTemp = averageTemp
    server_temp_warn = temp_warn
    server_kasa_state = kasa_state
    server_kasa_settings_path = kasa_settings_path
    _ensure_kasa_state()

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