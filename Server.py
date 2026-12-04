from flask import Flask, redirect, render_template, url_for
import multiprocessing
import os
import subprocess
import sys
#from Temperature import TemperatureSensor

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

@app.route("/")
def index():
    global server_history, server_maxTemp, server_averageTemp, server_temp_warn
    current_temp = sensor.get_temperature()
    temp_display = round(current_temp, 1) if current_temp is not None else "N/A"
    return render_template(
        'main.html', 
        temp=temp_display,
        len=len(server_history), 
        history=list(server_history),  # Převod sdíleného seznamu na běžný seznam
        server_maxTemp=server_maxTemp.value,
        server_averageTemp=server_averageTemp.value,  # Čtení sdílené proměnné
        temp_warn=server_temp_warn)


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

def run(tmp_sensor, ip, history, max_temp, averageTemp, temp_warn=85):
    global sensor, server_history, server_maxTemp, server_averageTemp, server_temp_warn
    sensor = tmp_sensor
    server_history = history
    server_maxTemp = max_temp  # Sdílená proměnná
    server_averageTemp = averageTemp
    server_temp_warn = temp_warn

    port = int(os.environ.get("KOTEL_PORT", 80))
    app.run(host='0.0.0.0', port=port, debug=False, use_reloader=False)

def run_async(sensor, ip, history, max_temp, averageTemp, temp_warn=85):
    p = multiprocessing.Process(target=run, args=(sensor, ip, history, max_temp, averageTemp, temp_warn))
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