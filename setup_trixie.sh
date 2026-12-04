#!/usr/bin/env bash
set -euo pipefail

# Instalační skript pro Raspberry Pi OS Lite (Trixie / Debian 13, Python 3.13)
# Použití: chmod +x setup_trixie.sh && ./setup_trixie.sh

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPT_DIR"

echo "=== 1/4 Instalace systémových balíčků (APT) ==="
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

echo "=== 2/4 Vytvoření virtuálního prostředí (.venv s --system-site-packages) ==="
if [ ! -d "$SCRIPT_DIR/.venv" ]; then
    python3 -m venv --system-site-packages "$SCRIPT_DIR/.venv"
fi

"$SCRIPT_DIR/.venv/bin/pip" install --upgrade pip
"$SCRIPT_DIR/.venv/bin/pip" install -r "$SCRIPT_DIR/requirements.txt"

chmod +x "$SCRIPT_DIR/kotel.sh" "$SCRIPT_DIR/start.sh"

echo "=== 3/4 Kontrola 1-Wire (DS18B20) v /boot/firmware/config.txt ==="
BOOT_CFG="/boot/firmware/config.txt"
if [ -f "$BOOT_CFG" ]; then
    if grep -Eq '^[[:space:]]*dtoverlay=w1-gpio' "$BOOT_CFG"; then
        echo "[OK] 1-Wire (dtoverlay=w1-gpio) je povoleno v $BOOT_CFG."
    else
        echo "[POZOR] V $BOOT_CFG chybí 'dtoverlay=w1-gpio'!"
        echo "        Povolte 1-Wire přes: sudo raspi-config -> Interface Options -> 1-Wire"
        echo "        nebo přidejte řádek 'dtoverlay=w1-gpio' do $BOOT_CFG a restartujte Pi."
    fi
else
    echo "[INFO] Soubor $BOOT_CFG nebyl nalezen (nebude zkontrolován)."
fi

echo "=== 4/4 Kontrola konfigurace Kasa mimo Git ==="
if [ -f "/etc/kotel/kasa_config.json" ] || [ -f "$SCRIPT_DIR/../kasa_config.json" ]; then
    echo "[OK] Konfigurační soubor Kasa nalezen."
else
    echo "[INFO] Konfigurace Kasa zatím neexistuje. Vytvořte ji mimo Git:"
    echo "       sudo mkdir -p /etc/kotel"
    echo "       sudo cp \"$SCRIPT_DIR/kasa_config.example.json\" /etc/kotel/kasa_config.json"
    echo "       sudo nano /etc/kotel/kasa_config.json"
    echo "       sudo chmod 600 /etc/kotel/kasa_config.json"
fi

echo ""
echo "Instalace hotova!"
echo "Test Kasa hlavic:  $SCRIPT_DIR/.venv/bin/python $SCRIPT_DIR/KasaControl.py --status"
echo "Ruční spuštění:    $SCRIPT_DIR/start.sh"
echo "Autostart systemd: upravte cesty v kotel.service a nainstalujte:"
echo "  sed \"s|/opt/kotel|$SCRIPT_DIR|g\" \"$SCRIPT_DIR/kotel.service\" | sudo tee /etc/systemd/system/kotel.service >/dev/null"
echo "  sudo systemctl daemon-reload && sudo systemctl enable --now kotel.service"
