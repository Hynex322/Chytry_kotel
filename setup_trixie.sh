#!/usr/bin/env bash
set -euo pipefail

# Kompletní instalační skript pro Raspberry Pi OS Lite (Trixie / Debian 13, Python 3.13)
#
# Lze spustit oběma způsoby:
#   1) Na zcela čistém Raspberry Pi bez ručního git clone:
#      curl -fsSL https://raw.githubusercontent.com/Hynex322/Chytry_kotel/main/setup_trixie.sh | bash
#   2) Z již naklonovaného repozitáře:
#      chmod +x setup_trixie.sh && ./setup_trixie.sh

REPO_URL="${KOTEL_REPO_URL:-https://github.com/Hynex322/Chytry_kotel.git}"
DEFAULT_INSTALL_DIR="${KOTEL_INSTALL_DIR:-$HOME/Chytry_kotel}"
KASA_CFG="/etc/kotel/kasa_config.json"
BOOT_CFG="/boot/firmware/config.txt"
REBOOT_REQUIRED=0

# Zjistí, zda skript běží uvnitř již staženého repozitáře (nebo přes curl | bash)
SCRIPT_PATH="${BASH_SOURCE[0]:-}"
SCRIPT_DIR=""
if [ -n "$SCRIPT_PATH" ] && [ -f "$SCRIPT_PATH" ]; then
    SCRIPT_DIR="$(cd "$(dirname "$SCRIPT_PATH")" && pwd)"
fi

echo "=== 1/7 Instalace systémových balíčků (APT) ==="
sudo apt-get update
sudo apt-get install -y \
    git \
    python3 \
    python3-venv \
    python3-pip \
    python3-flask \
    python3-cryptography \
    python3-aiohttp \
    python3-rpi-lgpio

echo "=== 2/7 Stažení / aktualizace projektu přes Git ==="
if [ -n "$SCRIPT_DIR" ] && [ -f "$SCRIPT_DIR/Main.py" ] && [ -f "$SCRIPT_DIR/requirements.txt" ]; then
    PROJECT_DIR="$SCRIPT_DIR"
    echo "[OK] Používám existující projekt v $PROJECT_DIR"
else
    PROJECT_DIR="$DEFAULT_INSTALL_DIR"
    if [ -d "$PROJECT_DIR/.git" ]; then
        echo "[OK] Repozitář již existuje v $PROJECT_DIR, provádím git pull..."
        git -C "$PROJECT_DIR" pull --ff-only
    else
        echo "[INFO] Klonuji $REPO_URL do $PROJECT_DIR..."
        git clone "$REPO_URL" "$PROJECT_DIR"
    fi
fi

cd "$PROJECT_DIR"

# Přidá repozitář do Git safe.directory pro root (pro webové /update a systemd)
if ! sudo git config --global --get-all safe.directory 2>/dev/null | grep -Fxq "$PROJECT_DIR"; then
    sudo git config --global --add safe.directory "$PROJECT_DIR"
    echo "[OK] Přidáno Git safe.directory pro root: $PROJECT_DIR"
fi

echo "=== 3/7 Povolení 1-Wire (DS18B20) a hardwarového PWM (GPIO 18) v $BOOT_CFG ==="
if [ -f "$BOOT_CFG" ]; then
    if grep -Eq '^[[:space:]]*dtoverlay=w1-gpio' "$BOOT_CFG"; then
        echo "[OK] 1-Wire (dtoverlay=w1-gpio) je již povoleno v $BOOT_CFG."
    else
        echo "dtoverlay=w1-gpio" | sudo tee -a "$BOOT_CFG" >/dev/null
        echo "[OK] Přidán řádek 'dtoverlay=w1-gpio' do $BOOT_CFG (bude vyžadován restart)."
        REBOOT_REQUIRED=1
    fi

    if grep -Eq '^[[:space:]]*dtoverlay=pwm,pin=18,func=2' "$BOOT_CFG"; then
        echo "[OK] Hardwarové PWM (dtoverlay=pwm,pin=18,func=2) je již povoleno v $BOOT_CFG."
    else
        echo "dtoverlay=pwm,pin=18,func=2" | sudo tee -a "$BOOT_CFG" >/dev/null
        echo "[OK] Přidán řádek 'dtoverlay=pwm,pin=18,func=2' do $BOOT_CFG (bude vyžadován restart)."
        REBOOT_REQUIRED=1
    fi
else
    echo "[INFO] Soubor $BOOT_CFG nebyl nalezen (přeskakuji kontrolu 1-Wire a PWM)."
fi

if [ -d "/sys/bus/w1/devices" ]; then
    FOUND_SENSORS="$(find /sys/bus/w1/devices -maxdepth 1 -name '28-*' -printf '%f ' 2>/dev/null || true)"
    if [ -n "$FOUND_SENSORS" ]; then
        echo "[OK] Nalezená 1-Wire čidla: $FOUND_SENSORS"
    else
        echo "[INFO] Zatím nebylo detekováno žádné čidlo 28-* (zkontrolujte zapojení nebo restartujte Pi)."
    fi
fi

echo "=== 4/7 Vytvoření Python virtuálního prostředí (.venv) a instalace python-kasa + závislostí ==="
if [ ! -d "$PROJECT_DIR/.venv" ]; then
    python3 -m venv --system-site-packages "$PROJECT_DIR/.venv"
fi

"$PROJECT_DIR/.venv/bin/pip" install --upgrade pip
"$PROJECT_DIR/.venv/bin/pip" install -r "$PROJECT_DIR/requirements.txt"
"$PROJECT_DIR/.venv/bin/pip" install --upgrade "python-kasa>=0.7.0"
KASA_VER="$("$PROJECT_DIR/.venv/bin/python" -c "import kasa; print(getattr(kasa, '__version__', 'OK'))")"
echo "[OK] python-kasa nainstalováno (verze: $KASA_VER)."

chmod +x "$PROJECT_DIR/kotel.sh" "$PROJECT_DIR/start.sh" "$PROJECT_DIR/setup_trixie.sh"

echo "=== 5/7 Ověření projektu automatickými testy ==="
"$PROJECT_DIR/.venv/bin/python" -m unittest discover -s "$PROJECT_DIR/tests" -v

echo "=== 6/7 Konfigurace Kasa KH100 / KE100 mimo Git ($KASA_CFG) ==="
if [ -f "$KASA_CFG" ] || [ -f "$PROJECT_DIR/../kasa_config.json" ]; then
    echo "[OK] Konfigurační soubor Kasa již existuje."
else
    sudo mkdir -p /etc/kotel
    sudo cp "$PROJECT_DIR/kasa_config.example.json" "$KASA_CFG"
    sudo chmod 600 "$KASA_CFG"
    echo "[OK] Vytvořena šablona $KASA_CFG (oprávnění 600)."

    if [ -t 0 ]; then
        read -r -p "Chcete nyní zadat přihlašovací údaje pro Kasa KH100/KE100? [a/N]: " REPLY_KASA
        if [[ "${REPLY_KASA:-}" =~ ^[aAyY]$ ]]; then
            read -r -p "IP adresa brány KH100 (Enter = automatické vyhledání v LAN): " INPUT_HOST
            read -r -p "Kasa e-mail (username): " INPUT_USER
            read -r -s -p "Kasa heslo (password): " INPUT_PASS
            echo ""
            if [ -n "$INPUT_USER" ] && [ -n "$INPUT_PASS" ]; then
                INPUT_HOST="$INPUT_HOST" INPUT_USER="$INPUT_USER" INPUT_PASS="$INPUT_PASS" \
                    sudo --preserve-env=INPUT_HOST,INPUT_USER,INPUT_PASS \
                    "$PROJECT_DIR/.venv/bin/python" - "$KASA_CFG" <<'PYEOF'
import json, os, sys
cfg_path = sys.argv[1]
payload = {
    "hub_host": os.environ.get("INPUT_HOST", "").strip() or None,
    "username": os.environ["INPUT_USER"].strip(),
    "password": os.environ["INPUT_PASS"],
    "devices": [],
    "timeout": 10,
}
with open(cfg_path, "w", encoding="utf-8") as fh:
    json.dump(payload, fh, ensure_ascii=False, indent=2)
    fh.write("\n")
PYEOF
                sudo chmod 600 "$KASA_CFG"
                echo "[OK] Přihlašovací údaje uloženy do $KASA_CFG."
            else
                echo "[INFO] Údaje nebyly vyplněny – můžete je kdykoli dopsat přes: sudo nano $KASA_CFG"
            fi
        else
            echo "[INFO] Přihlašovací údaje doplňte později příkazem: sudo nano $KASA_CFG"
        fi
    else
        echo "[INFO] Neběží interaktivní terminál – doplňte údaje příkazem: sudo nano $KASA_CFG"
    fi
fi

# Pokud už jsou v konfiguraci reálné údaje, zkusíme rychlý test spojení na KH100
if [ -f "$KASA_CFG" ] && ! sudo grep -q 'vas_email@example.com' "$KASA_CFG"; then
    echo "[INFO] Testuji připojení ke Kasa bráně KH100..."
    sudo "$PROJECT_DIR/.venv/bin/python" "$PROJECT_DIR/KasaControl.py" --status || \
        echo "[WARN] Test Kasa zatím neuspěl (zkontrolujte IP/heslo v $KASA_CFG nebo dostupnost KH100)."
fi

echo "=== 7/7 Instalace a povolení systemd služby (kotel.service) ==="
sed "s|/opt/kotel|$PROJECT_DIR|g" "$PROJECT_DIR/kotel.service" | sudo tee /etc/systemd/system/kotel.service >/dev/null
sudo systemctl daemon-reload
sudo systemctl enable kotel.service

if [ "$REBOOT_REQUIRED" -eq 0 ]; then
    sudo systemctl restart kotel.service
    echo "[OK] Služba kotel.service byla spuštěna."
else
    echo "[POZOR] Bylo nově povoleno 1-Wire v $BOOT_CFG – služba kotel.service se spustí automaticky po restartu."
fi

PI_IP="$(hostname -I 2>/dev/null | awk '{print $1}' || true)"
echo ""
echo "============================================================"
echo "Instalace projektu Kotel dokončena!"
echo "Projekt:      $PROJECT_DIR"
echo "Konfigurace:  $KASA_CFG"
if [ -n "$PI_IP" ]; then
    echo "Web rozhraní: http://$PI_IP/"
fi
echo "Stav služby:  sudo systemctl status kotel.service"
echo "Živé logy:    sudo journalctl -u kotel.service -f"
echo "Test Kasa:    sudo $PROJECT_DIR/.venv/bin/python $PROJECT_DIR/KasaControl.py --status"
echo "============================================================"

if [ "$REBOOT_REQUIRED" -eq 1 ]; then
    echo ""
    echo ">>> Proveďte restart pro aktivaci 1-Wire čidla: sudo reboot <<<"
fi
