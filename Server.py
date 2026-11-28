from flask import Flask, redirect, render_template, url_for
import multiprocessing
import os
import subprocess
#from Temperature import TemperatureSensor

app = Flask('Kotel server')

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
    
@app.route("/reboot")
def reboot_server():
    os.system(' (sleep 1 && reboot) & ')
    return render_template('reboot.html')

@app.route("/update")
def update():
    VystupUpdate = subprocess.check_output("sudo git pull", shell=True, text=True)
    return render_template('update.html', output=VystupUpdate)
    #return f"{VystupUpdate}</pre><br><br><a href='/'>Zpět</a> <a href='/reboot'>Reboot</a>"
    
@app.route("/shutdown")
def shutdown_server():
    os.system('(sleep 1 && shutdown now &)')
    
    return redirect("/")

def run(tmp_sensor, ip, history, max_temp, averageTemp, temp_warn=85):
    global sensor, server_history, server_maxTemp, server_averageTemp, server_temp_warn
    sensor = tmp_sensor
    server_history = history
    server_maxTemp = max_temp  # Sdílená proměnná
    server_averageTemp = averageTemp
    server_temp_warn = temp_warn

    app.run(host='0.0.0.0', port=80, debug=False)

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
                requests.post(url, auth=('rpi-controll', key), data={'temp': current_temp})
        except:
            print("[REMOTE WORKER]: Data upload failed!")
        time.sleep(delay)

def run_remote(sensor, url, key):
    p = multiprocessing.Process(target=remote_worker, args=(sensor, url, key,))
    p.start()
    return p