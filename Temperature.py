

import time


class TemperatureSensor:

    def __init__(self, serial, note="Temperature sensor", base_path="/sys/bus/w1/devices"):
        self.serial = serial
        self.note = note
        self.base_path = base_path

    def _read_lines(self):
        path = f"{self.base_path}/{self.serial}/w1_slave"
        with open(path, encoding="utf-8") as log:
            return log.readlines()

    def _has_valid_crc(self, lines):
        for line in lines:
            if "crc=" in line:
                return line.strip().endswith("YES")
        return False

    def get_temperature(self, retries=3, retry_delay=0.2):
        for attempt in range(retries):
            try:
                lines = self._read_lines()
            except OSError as exc:
                print(f"[error] Chyba čtení čidla {self.serial}: {exc}")
                if attempt < retries - 1:
                    time.sleep(retry_delay)
                continue

            if not self._has_valid_crc(lines):
                print(f"[error] Neplatné CRC čidla {self.serial} (pokus {attempt + 1}/{retries})")
                if attempt < retries - 1:
                    time.sleep(retry_delay)
                continue

            for line in lines:
                idx = line.find('t=')
                if idx != -1:
                    try:
                        return int(line[idx + 2:].strip()) / 1000
                    except ValueError:
                        break

            if attempt < retries - 1:
                time.sleep(retry_delay)

        return None

    def is_working(self):
        try:
            lines = self._read_lines()
        except OSError:
            return "NO"
        return "YES" if self._has_valid_crc(lines) else "NO"

    def status(self):
        temp = self.get_temperature()
        print('Type:', '1-wire sensor')
        print('Serial:', self.serial)
        print('Note:', self.note)
        print('Working:', self.is_working())
        print('Temp:', f'{temp} °C' if temp is not None else 'N/A')


# 28-00000a10a10f
#
# sensor = TemperatureSensor("28-00000a10a10f", "Virtual sensor")
# print(sensor.get_temperature(), "°C")
# sensor.status()
