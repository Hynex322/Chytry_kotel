"""Řízení větracích dvířek kotle pomocí servomotoru MG996R (0°–180°).

Stavy otevření dvířek podle teploty čidla (výchozí prahy a invertovaný směr):
    1. teplota < 65,0 °C:       Otevřeno 100 % (0°)
    2. 65,0 <= teplota < 75,0: Otevřeno 50 %  (90°)
    3. 75,0 <= teplota < 83,0: Otevřeno 35 %  (117°)
    4. teplota >= 83,0 °C:     Zavřeno        (180°, odpovídá TEMP_SOS_WARN)

Rozsah PWM pulzů je bezpečně omezen na 4,0–11,0 % (800–2200 µs při 50 Hz),
aby servo netlačilo do mechanických dorazů (střed 90° zůstává přesných 1500 µs / 7,5 %).
Na Raspberry Pi s povoleným ``dtoverlay=pwm,pin=18,func=2`` se přednostně používá
hardwarové PWM přes ``/sys/class/pwm`` (nulový jitter, pevná nula), jinak záložní
softwarové ``RPi.GPIO.PWM``.
"""

import json
import math
import os
import threading
import time
from typing import Any, Dict, Optional, Tuple

import RPi.GPIO as GPIO


DEFAULT_SERVO_PIN = 18
DEFAULT_PWM_FREQUENCY = 50
DEFAULT_MIN_DUTY_CYCLE = 4.0   # 800 µs při 50 Hz (bezpečně před dorazem)
DEFAULT_MAX_DUTY_CYCLE = 11.0  # 2200 µs při 50 Hz (bezpečně před dorazem; 90° = 7.5 % / 1500 µs)
DEFAULT_ANGLE_CLOSED = 180.0   # 0 % Zavřeno
DEFAULT_ANGLE_OPEN = 0.0       # 100 % Otevřeno
DEFAULT_SETTLE_TIME = 1.2
DEFAULT_HYSTERESIS = 0.5
DEFAULT_PWM_SYSFS_BASE = "/sys/class/pwm"

MIN_SERVO_ANGLE = 0.0
MAX_SERVO_ANGLE = 180.0

DEFAULT_TEMP_50 = 65.0
DEFAULT_TEMP_25 = 75.0
DEFAULT_TEMP_CLOSED = 83.0

MIN_THRESHOLD_TEMP = 0.0
MAX_THRESHOLD_TEMP = 120.0

SETTINGS_ENV_VAR = "SERVO_SETTINGS_PATH"
SETTINGS_FILENAME = "servo_settings.json"

STATE_OPEN_100 = "open_100"
STATE_OPEN_50 = "open_50"
STATE_OPEN_25 = "open_25"
STATE_CLOSED = "closed"

STATE_ORDER: Tuple[str, ...] = (
    STATE_OPEN_100,
    STATE_OPEN_50,
    STATE_OPEN_25,
    STATE_CLOSED,
)

VALID_PERCENTS: Tuple[int, ...] = (0, 35, 50, 100)

STATE_TO_PERCENT: Dict[str, int] = {
    STATE_OPEN_100: 100,
    STATE_OPEN_50: 50,
    STATE_OPEN_25: 35,
    STATE_CLOSED: 0,
}

PERCENT_TO_STATE: Dict[int, str] = {
    100: STATE_OPEN_100,
    50: STATE_OPEN_50,
    35: STATE_OPEN_25,
    0: STATE_CLOSED,
}

STATE_LABELS: Dict[str, str] = {
    STATE_OPEN_100: "Otevřeno 100 %",
    STATE_OPEN_50: "Otevřeno 50 %",
    STATE_OPEN_25: "Otevřeno 35 %",
    STATE_CLOSED: "Zavřeno",
}


def get_default_settings_path(base_dir: Optional[str] = None) -> str:
    """Vrátí cestu ke konfiguračnímu souboru pro uložení teplotních prahů dvířek."""
    env_path = os.environ.get(SETTINGS_ENV_VAR)
    if env_path:
        return os.path.expanduser(env_path)
    project_dir = os.path.abspath(base_dir or os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(project_dir, SETTINGS_FILENAME)


def validate_servo_thresholds(
    temp_50: Any,
    temp_25: Any,
    temp_closed: Any,
) -> Tuple[float, float, float]:
    """Zvaliduje 3 prahové teploty pro dvířka (temp_50 < temp_25 < temp_closed)."""
    try:
        t50 = round(float(temp_50), 1)
        t25 = round(float(temp_25), 1)
        tclosed = round(float(temp_closed), 1)
    except (TypeError, ValueError) as exc:
        raise ValueError("Teplotní prahy dvířek musí být platná čísla.") from exc

    values = (t50, t25, tclosed)
    if not all(math.isfinite(v) for v in values):
        raise ValueError("Teplotní prahy dvířek musí být konečná čísla.")
    if t50 < MIN_THRESHOLD_TEMP or tclosed > MAX_THRESHOLD_TEMP:
        raise ValueError(
            f"Teplotní prahy dvířek musí být v rozsahu {MIN_THRESHOLD_TEMP:.0f} až {MAX_THRESHOLD_TEMP:.0f} °C."
        )
    if not (t50 < t25 < tclosed):
        raise ValueError("Musí platit: práh 50 % < práh 35 % < práh Zavřeno.")

    return t50, t25, tclosed


def validate_servo_angles(
    angle_closed: Any,
    angle_open: Any,
) -> Tuple[float, float]:
    """Zvaliduje úhly pro Zavřeno (0 %) a Otevřeno (100 %) v rozsahu 0°–180°."""
    try:
        a_closed = round(float(angle_closed), 1)
        a_open = round(float(angle_open), 1)
    except (TypeError, ValueError) as exc:
        raise ValueError("Úhly dvířek musí být platná čísla.") from exc

    if not (math.isfinite(a_closed) and math.isfinite(a_open)):
        raise ValueError("Úhly dvířek musí být konečná čísla.")
    if not (MIN_SERVO_ANGLE <= a_closed <= MAX_SERVO_ANGLE) or not (
        MIN_SERVO_ANGLE <= a_open <= MAX_SERVO_ANGLE
    ):
        raise ValueError(
            f"Úhly dvířek musí být v rozsahu {MIN_SERVO_ANGLE:.0f}° až {MAX_SERVO_ANGLE:.0f}°."
        )
    if a_closed == a_open:
        raise ValueError("Úhel Zavřeno a úhel Otevřeno se musí lišit.")

    return a_closed, a_open


def load_servo_settings(
    settings_path: Optional[str] = None,
    default_temp_50: float = DEFAULT_TEMP_50,
    default_temp_25: float = DEFAULT_TEMP_25,
    default_temp_closed: float = DEFAULT_TEMP_CLOSED,
    default_angle_closed: float = DEFAULT_ANGLE_CLOSED,
    default_angle_open: float = DEFAULT_ANGLE_OPEN,
) -> Tuple[Dict[str, float], str]:
    """Načte uložené teplotní prahy a úhly dvířek z JSON souboru; při chybě vrátí výchozí."""
    resolved = os.path.expanduser(settings_path) if settings_path else get_default_settings_path()
    defaults: Dict[str, float] = {
        "temp_50": float(default_temp_50),
        "temp_25": float(default_temp_25),
        "temp_closed": float(default_temp_closed),
        "angle_closed": float(default_angle_closed),
        "angle_open": float(default_angle_open),
    }

    if not os.path.isfile(resolved):
        return defaults, resolved

    try:
        with open(resolved, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            raise ValueError("Soubor nastavení dvířek musí obsahovat JSON objekt.")

        t50, t25, tclosed = validate_servo_thresholds(
            data.get("temp_50", default_temp_50),
            data.get("temp_25", default_temp_25),
            data.get("temp_closed", default_temp_closed),
        )
        a_closed, a_open = validate_servo_angles(
            data.get("angle_closed", default_angle_closed),
            data.get("angle_open", default_angle_open),
        )
        return {
            "temp_50": t50,
            "temp_25": t25,
            "temp_closed": tclosed,
            "angle_closed": a_closed,
            "angle_open": a_open,
        }, resolved
    except Exception as exc:
        print(f"[servo][warn] Nepodařilo se načíst nastavení z {resolved}: {exc}. Používám výchozí.")
        return defaults, resolved


def save_servo_settings(
    temp_50: Any,
    temp_25: Any,
    temp_closed: Any,
    angle_closed: Any = None,
    angle_open: Any = None,
    settings_path: Optional[str] = None,
) -> Tuple[Dict[str, float], str]:
    """Validuje a atomicky uloží teplotní prahy a úhly dvířek do JSON souboru."""
    t50, t25, tclosed = validate_servo_thresholds(temp_50, temp_25, temp_closed)
    resolved = os.path.expanduser(settings_path) if settings_path else get_default_settings_path()

    if angle_closed is None or angle_open is None:
        existing, _ = load_servo_settings(settings_path=resolved)
        raw_closed = existing["angle_closed"] if angle_closed is None else angle_closed
        raw_open = existing["angle_open"] if angle_open is None else angle_open
    else:
        raw_closed = angle_closed
        raw_open = angle_open

    a_closed, a_open = validate_servo_angles(raw_closed, raw_open)

    parent_dir = os.path.dirname(os.path.abspath(resolved))
    if parent_dir:
        os.makedirs(parent_dir, exist_ok=True)

    payload: Dict[str, float] = {
        "temp_50": t50,
        "temp_25": t25,
        "temp_closed": tclosed,
        "angle_closed": a_closed,
        "angle_open": a_open,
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


def percent_to_angle(
    percent: float,
    angle_closed: float = DEFAULT_ANGLE_CLOSED,
    angle_open: float = DEFAULT_ANGLE_OPEN,
) -> float:
    """Převede procento otevření (0–100 %) na cílový úhel serva (podporuje i obrácený rozsah)."""
    clamped = max(0.0, min(100.0, float(percent)))
    angle = float(angle_closed) + (clamped / 100.0) * (float(angle_open) - float(angle_closed))
    return round(angle, 2)


def angle_to_duty_cycle(
    angle: float,
    min_duty: float = DEFAULT_MIN_DUTY_CYCLE,
    max_duty: float = DEFAULT_MAX_DUTY_CYCLE,
) -> float:
    """Převede úhel serva (0°–180°) na střídu PWM v procentech (50 Hz)."""
    clamped_angle = max(0.0, min(180.0, float(angle)))
    duty = float(min_duty) + (clamped_angle / 180.0) * (float(max_duty) - float(min_duty))
    return round(duty, 4)


RAMP_MAX_PERCENT = 35
RAMP_STEPS = 20


def compute_ramp_percent(
    temperature: float,
    temp_25: float = DEFAULT_TEMP_25,
    temp_closed: float = DEFAULT_TEMP_CLOSED,
) -> int:
    """Spočítá plynulé otevření 35 % -> 0 % ve 20 krocích mezi ``temp_25`` a ``temp_closed``."""
    temp_val = float(temperature)
    t25 = float(temp_25)
    tclosed = float(temp_closed)
    if temp_val >= tclosed:
        return 0
    if temp_val <= t25:
        return RAMP_MAX_PERCENT
    span = tclosed - t25
    if span <= 0:
        return 0
    ratio = (tclosed - temp_val) / span
    step = max(1, min(RAMP_STEPS, int(math.floor(float(RAMP_STEPS) * ratio + 0.5))))
    pct = int(math.floor(float(RAMP_MAX_PERCENT) * (step / float(RAMP_STEPS)) + 0.5))
    return max(1, min(RAMP_MAX_PERCENT, pct))


def _percent_to_state(percent: int) -> Optional[str]:
    pct = int(percent)
    if pct == 0:
        return STATE_CLOSED
    if 1 <= pct <= 35:
        return STATE_OPEN_25
    if pct == 50:
        return STATE_OPEN_50
    if pct == 100:
        return STATE_OPEN_100
    return PERCENT_TO_STATE.get(pct)


def _format_percent_label(percent: Optional[int]) -> str:
    if percent is None:
        return "Čeká na čidlo"
    pct = int(percent)
    if pct == 0:
        return STATE_LABELS[STATE_CLOSED]
    return f"Otevřeno {pct} %"


class SysfsHardwarePWM:
    """Hardwarové PWM přes Linux sysfs (/sys/class/pwm) s nanosekundovou přesností."""

    def __init__(
        self,
        chip: int = 0,
        channel: int = 0,
        frequency: int = DEFAULT_PWM_FREQUENCY,
        sysfs_base: str = DEFAULT_PWM_SYSFS_BASE,
        detach_delay: Optional[float] = None,
    ) -> None:
        self.chip = int(chip)
        self.channel = int(channel)
        self.frequency = int(frequency)
        self.period_ns = int(round(1_000_000_000 / float(self.frequency)))
        self.chip_path = os.path.join(sysfs_base, f"pwmchip{self.chip}")
        self.pwm_path = os.path.join(self.chip_path, f"pwm{self.channel}")
        self.detach_delay = (
            round((self.period_ns / 1_000_000_000.0) * 1.5, 4)
            if detach_delay is None
            else max(0.0, float(detach_delay))
        )
        self._enabled = False

    @staticmethod
    def is_available(sysfs_base: str = DEFAULT_PWM_SYSFS_BASE, chip: int = 0) -> bool:
        return os.path.isdir(os.path.join(sysfs_base, f"pwmchip{int(chip)}"))

    def _write(self, filename: str, value: str) -> None:
        path = os.path.join(self.pwm_path, filename)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(value)

    def setup(self) -> None:
        if not os.path.isdir(self.chip_path):
            raise FileNotFoundError(f"PWM čip nenalezen: {self.chip_path}")

        if not os.path.isdir(self.pwm_path):
            export_path = os.path.join(self.chip_path, "export")
            with open(export_path, "w", encoding="utf-8") as fh:
                fh.write(str(self.channel))
            for _ in range(20):
                if os.path.isdir(self.pwm_path):
                    break
                time.sleep(0.05)

        if not os.path.isdir(self.pwm_path):
            raise FileNotFoundError(f"PWM kanál se nepodařilo exportovat: {self.pwm_path}")

        self._write("enable", "0")
        self._write("period", str(self.period_ns))
        self._write("duty_cycle", "0")
        self._enabled = False

    def start(self, duty_cycle: float) -> None:
        self.ChangeDutyCycle(duty_cycle)

    def ChangeDutyCycle(self, duty_cycle: float) -> None:
        duty = float(duty_cycle)
        if duty <= 0.0:
            # Nejprve nastavíme duty_cycle na 0 a počkáme ~1,5 periody, aby poslední pulz
            # čistě doběhl a enable=0 ho neutnulo v polovině (prevence škubnutí).
            self._write("duty_cycle", "0")
            if self._enabled and self.detach_delay > 0.0:
                time.sleep(self.detach_delay)
            self._write("enable", "0")
            self._enabled = False
            return
        duty_ns = int(round((duty / 100.0) * self.period_ns))
        duty_ns = max(0, min(self.period_ns, duty_ns))
        self._write("duty_cycle", str(duty_ns))
        self._write("enable", "1")
        self._enabled = True

    def stop(self) -> None:
        try:
            self.ChangeDutyCycle(0)
        except OSError:
            pass


class ServoDoorController:
    """Řadič servomotoru MG996R pro 4polohové ovládání větracích dvířek kotle."""

    def __init__(
        self,
        pin: int = DEFAULT_SERVO_PIN,
        temp_50: float = DEFAULT_TEMP_50,
        temp_25: float = DEFAULT_TEMP_25,
        temp_closed: float = DEFAULT_TEMP_CLOSED,
        hysteresis: float = DEFAULT_HYSTERESIS,
        angle_closed: float = DEFAULT_ANGLE_CLOSED,
        angle_open: float = DEFAULT_ANGLE_OPEN,
        pwm_frequency: int = DEFAULT_PWM_FREQUENCY,
        min_duty_cycle: float = DEFAULT_MIN_DUTY_CYCLE,
        max_duty_cycle: float = DEFAULT_MAX_DUTY_CYCLE,
        settle_time: float = DEFAULT_SETTLE_TIME,
        enabled: bool = True,
        setup_gpio: bool = False,
        gpio_module: Any = None,
        use_hardware_pwm: bool = True,
        pwm_sysfs_base: str = DEFAULT_PWM_SYSFS_BASE,
        pwm_chip: int = 0,
        pwm_channel: int = 0,
    ) -> None:
        t50, t25, tclosed = validate_servo_thresholds(temp_50, temp_25, temp_closed)
        a_closed, a_open = validate_servo_angles(angle_closed, angle_open)

        self.pin = int(pin)
        self.temp_50 = t50
        self.temp_25 = t25
        self.temp_closed = tclosed
        self.hysteresis = max(0.0, float(hysteresis))
        self.angle_closed = a_closed
        self.angle_open = a_open
        self.pwm_frequency = int(pwm_frequency)
        self.min_duty_cycle = float(min_duty_cycle)
        self.max_duty_cycle = float(max_duty_cycle)
        self.settle_time = max(0.0, float(settle_time))

        self._gpio_override = gpio_module
        self._use_hardware_pwm = bool(use_hardware_pwm)
        self._pwm_sysfs_base = pwm_sysfs_base
        self._pwm_chip = int(pwm_chip)
        self._pwm_channel = int(pwm_channel)
        self._pwm_backend = "uninitialized"
        self._lock = threading.Lock()
        self._pwm: Any = None
        self._gpio_initialized = False

        self._current_state: Optional[str] = None
        self._current_percent: Optional[int] = None
        self._current_angle: Optional[float] = None
        self._manual_percent: Optional[int] = None
        self._prikladani_active: bool = False
        self._enabled = bool(enabled)

        if setup_gpio:
            self.setup()

    @property
    def enabled(self) -> bool:
        with self._lock:
            return self._enabled

    @property
    def manual_percent(self) -> Optional[int]:
        with self._lock:
            return self._manual_percent

    @property
    def current_state(self) -> Optional[str]:
        with self._lock:
            return self._current_state

    @property
    def current_percent(self) -> Optional[int]:
        with self._lock:
            return self._current_percent

    @property
    def current_angle(self) -> Optional[float]:
        with self._lock:
            return self._current_angle

    @property
    def prikladani_active(self) -> bool:
        with self._lock:
            return self._prikladani_active

    def _get_gpio(self) -> Any:
        return self._gpio_override if self._gpio_override is not None else GPIO

    def setup(self) -> None:
        """Bezpečně inicializuje GPIO pin a 50Hz PWM (odpojeno s duty cycle 0)."""
        with self._lock:
            self._setup_locked()

    def _setup_locked(self) -> None:
        if self._gpio_initialized and self._pwm is not None:
            return

        if (
            self._use_hardware_pwm
            and self._gpio_override is None
            and self.pin == DEFAULT_SERVO_PIN
            and SysfsHardwarePWM.is_available(self._pwm_sysfs_base, self._pwm_chip)
        ):
            try:
                hw_pwm = SysfsHardwarePWM(
                    chip=self._pwm_chip,
                    channel=self._pwm_channel,
                    frequency=self.pwm_frequency,
                    sysfs_base=self._pwm_sysfs_base,
                )
                hw_pwm.setup()
                self._pwm = hw_pwm
                self._pwm_backend = "hardware"
                self._gpio_initialized = True
                print(f"[servo] Používám hardwarové PWM ({hw_pwm.pwm_path}).")
                return
            except OSError as exc:
                print(f"[servo][warn] Hardwarové PWM selhalo ({exc}), přepínám na RPi.GPIO PWM.")

        gpio = self._get_gpio()
        if hasattr(gpio, "setwarnings"):
            gpio.setwarnings(False)
        if not hasattr(gpio, "getmode") or gpio.getmode() != gpio.BCM:
            gpio.setmode(gpio.BCM)
        gpio.setup(self.pin, gpio.OUT)

        pwm = gpio.PWM(self.pin, self.pwm_frequency)
        pwm.start(0)
        self._pwm = pwm
        self._pwm_backend = "software"
        self._gpio_initialized = True
        print(
            f"[servo] Používám softwarové RPi.GPIO PWM na GPIO {self.pin} "
            "(pro stabilní nulu bez chvění povolte dtoverlay=pwm,pin=18,func=2)."
        )

    def compute_state(self, temperature: float) -> str:
        """Vyhodnotí cílový stav dvířek podle teploty s hysterezí pouze při chladnutí."""
        with self._lock:
            return self._compute_state_locked(float(temperature))

    def compute_percent(self, temperature: float) -> int:
        """Vyhodnotí cílové procento otevření (s plynulým přivíráním 35 % -> 0 %)."""
        with self._lock:
            return self._compute_target_locked(float(temperature))[1]

    def _compute_target_locked(self, temperature: float) -> Tuple[str, int]:
        target_state = self._compute_state_locked(temperature)
        if target_state != STATE_OPEN_25:
            return target_state, STATE_TO_PERCENT[target_state]

        raw_pct = compute_ramp_percent(temperature, self.temp_25, self.temp_closed)
        if self._current_state == STATE_OPEN_25 and self._current_percent is not None:
            # Při růstu teploty (přivírání) reagujeme okamžitě bez hystereze
            if raw_pct <= self._current_percent:
                return STATE_OPEN_25, raw_pct
            # Při chladnutí (pootevírání v rampě 1–35 %) držíme hysterezi proti kmitání serva
            hyst_pct = compute_ramp_percent(
                temperature + self.hysteresis,
                self.temp_25,
                self.temp_closed,
            )
            if hyst_pct > self._current_percent:
                return STATE_OPEN_25, hyst_pct
            return STATE_OPEN_25, self._current_percent

        return STATE_OPEN_25, raw_pct

    def _compute_state_locked(self, temperature: float) -> str:
        if temperature >= self.temp_closed:
            raw_state = STATE_CLOSED
        elif temperature >= self.temp_25:
            raw_state = STATE_OPEN_25
        elif temperature >= self.temp_50:
            raw_state = STATE_OPEN_50
        else:
            raw_state = STATE_OPEN_100

        if self._current_state is None:
            return raw_state

        current_idx = STATE_ORDER.index(self._current_state)
        target_idx = STATE_ORDER.index(raw_state)

        # Při růstu teploty (přivírání dvířek) reagujeme okamžitě bez hystereze
        if target_idx >= current_idx:
            return raw_state

        # Při klesání teploty (otevírání dvířek) použijeme hysterezi
        boundaries: Tuple[Optional[float], float, float, float] = (
            None,
            self.temp_50,
            self.temp_25,
            self.temp_closed,
        )
        idx = current_idx
        while idx > target_idx:
            boundary = boundaries[idx]
            if boundary is not None and temperature <= (boundary - self.hysteresis):
                idx -= 1
            else:
                break
        return STATE_ORDER[idx]

    def _move_to_percent_locked(
        self,
        percent: int,
        force: bool = False,
        state: Optional[str] = None,
    ) -> bool:
        if not force and self._current_percent == percent:
            return False

        self._setup_locked()
        angle = percent_to_angle(percent, self.angle_closed, self.angle_open)
        duty = angle_to_duty_cycle(angle, self.min_duty_cycle, self.max_duty_cycle)

        self._pwm.ChangeDutyCycle(duty)
        if self.settle_time > 0:
            time.sleep(self.settle_time)
        self._pwm.ChangeDutyCycle(0)

        self._current_percent = int(percent)
        self._current_angle = angle
        self._current_state = state if state is not None else _percent_to_state(int(percent))

        label = _format_percent_label(self._current_percent)
        print(f"[servo] Dvířka -> {label} ({percent} %, {angle:.1f}°, PWM {duty:.2f} %)")
        return True

    def update_for_temperature(self, temperature: Optional[float]) -> Optional[str]:
        """Aktualizuje polohu dvířek podle aktuální teploty čidla."""
        if temperature is None:
            return None

        temp_val = float(temperature)
        with self._lock:
            if self._prikladani_active or not self._enabled:
                return None

            if self._manual_percent is not None:
                if temp_val >= self.temp_closed:
                    print(
                        f"[servo][warn] Teplota {temp_val:.1f} °C dosáhla limitu {self.temp_closed:.1f} °C "
                        "-> ručním režimu přebírám nouzové zavření dvířek!"
                    )
                    self._manual_percent = None
                else:
                    return self._current_state

            target_state, target_percent = self._compute_target_locked(temp_val)
            if target_state != self._current_state or target_percent != self._current_percent:
                moved = self._move_to_percent_locked(target_percent, state=target_state)
                if not moved:
                    self._current_state = target_state
            return target_state

    def set_manual_percent(
        self,
        percent: Optional[int],
        last_temperature: Optional[float] = None,
    ) -> Optional[str]:
        """Nastaví ruční testovací polohu (0–100 %) nebo vrátí automatiku (None)."""
        if percent is None:
            with self._lock:
                self._manual_percent = None
                auto_enabled = self._enabled
                current_state = self._current_state
            if auto_enabled and last_temperature is not None:
                return self.update_for_temperature(last_temperature)
            return current_state

        if isinstance(percent, bool):
            raise ValueError("Poloha dvířek musí být celé číslo v rozsahu 0 až 100 %.")
        try:
            num = float(percent)
        except (TypeError, ValueError) as exc:
            raise ValueError("Poloha dvířek musí být celé číslo v rozsahu 0 až 100 %.") from exc
        if not math.isfinite(num) or not num.is_integer():
            raise ValueError("Poloha dvířek musí být celé číslo v rozsahu 0 až 100 %.")
        pct = int(num)

        if not (0 <= pct <= 100):
            raise ValueError(f"Neplatná poloha dvířek {pct} %. Povolený rozsah je 0 až 100 %.")

        with self._lock:
            self._prikladani_active = False
            self._manual_percent = pct
            self._move_to_percent_locked(pct, force=True)
            return self._current_state

    def activate_prikladani(self) -> Optional[str]:
        """Aktivuje režim přikládání: zavře dvířka (0°) a vypne řízení teplotou."""
        with self._lock:
            if self._prikladani_active:
                return self._current_state
            self._prikladani_active = True
            self._enabled = False
            self._manual_percent = None
            self._move_to_percent_locked(0, force=True)
            print(
                f"[servo] Režim PŘIKLÁDÁNÍ aktivován -> dvířka zavřena ({self.angle_closed:.0f}°), "
                "řízení teplotou deaktivováno."
            )
            return self._current_state

    def close_door(self) -> Optional[str]:
        """Bezpečně uzavře dvířka (0 %) a vypne automatické řízení (např. před vypnutím)."""
        with self._lock:
            self._enabled = False
            self._manual_percent = None
            self._prikladani_active = False
            self._move_to_percent_locked(0, force=True)
            print(f"[servo] Dvířka uzavřena před vypnutím ({self.angle_closed:.0f}°).")
            return self._current_state

    def deactivate_prikladani(self, last_temperature: Optional[float] = None) -> Optional[str]:
        """Ukončí režim přikládání: pouze obnoví řízení teplotou (polohu určí aktuální teplota)."""
        with self._lock:
            if not self._prikladani_active:
                return self._current_state
            self._prikladani_active = False
            self._manual_percent = None
            self._enabled = True
            # Resetujeme _current_state, aby se při vyhodnocení aktuální teploty neuplatnila
            # falešná hystereze z uměle vynuceného zavření; _current_percent zůstává 0.
            self._current_state = None
            print("[servo] Režim PŘIKLÁDÁNÍ ukončen -> obnoveno řízení teplotou.")

        if last_temperature is not None:
            return self.update_for_temperature(last_temperature)
        return self.current_state

    def toggle_prikladani(self, last_temperature: Optional[float] = None) -> bool:
        """Přepne režim přikládání. Vrací True při aktivaci, False při ukončení."""
        if self.prikladani_active:
            self.deactivate_prikladani(last_temperature=last_temperature)
            return False
        self.activate_prikladani()
        return True

    def set_prikladani(self, active: bool, last_temperature: Optional[float] = None) -> bool:
        """Nastaví režim přikládání na požadovaný stav."""
        if active:
            self.activate_prikladani()
        else:
            self.deactivate_prikladani(last_temperature=last_temperature)
        return self.prikladani_active

    def set_enabled(self, enabled: bool) -> None:
        """Zapne nebo vypne automatické řízení dvířek (při zapnutí zruší ruční režim)."""
        with self._lock:
            self._enabled = bool(enabled)
            self._prikladani_active = False
            if self._enabled:
                self._manual_percent = None
        state_str = "ZAPNUTO" if bool(enabled) else "VYPNUTO"
        print(f"[servo] Automatické řízení dvířek {state_str}.")

    def set_thresholds(self, temp_50: Any, temp_25: Any, temp_closed: Any) -> None:
        """Validuje a za běhu aktualizuje všechny 3 teplotní prahy dvířek."""
        t50, t25, tclosed = validate_servo_thresholds(temp_50, temp_25, temp_closed)
        with self._lock:
            self.temp_50 = t50
            self.temp_25 = t25
            self.temp_closed = tclosed
        print(
            f"[servo] Aktualizovány prahy dvířek: 50 % od {t50:.1f} °C, "
            f"35 % od {t25:.1f} °C, Zavřeno od {tclosed:.1f} °C"
        )

    def set_angles(self, angle_closed: Any, angle_open: Any, reapply: bool = False) -> None:
        """Validuje a za běhu aktualizuje úhly pro Zavřeno (0 %) a Otevřeno (100 %)."""
        a_closed, a_open = validate_servo_angles(angle_closed, angle_open)
        with self._lock:
            changed = (self.angle_closed != a_closed) or (self.angle_open != a_open)
            self.angle_closed = a_closed
            self.angle_open = a_open
            if reapply and changed and self._current_percent is not None:
                self._move_to_percent_locked(self._current_percent, force=True)
        print(
            f"[servo] Aktualizovány úhly dvířek: Zavřeno (0 %) = {a_closed:.1f}°, "
            f"Otevřeno (100 %) = {a_open:.1f}°"
        )

    def get_status(self) -> Dict[str, Any]:
        """Vrátí kompletní slovník stavu řadiče dvířek (vhodný pro webové API)."""
        with self._lock:
            if self._prikladani_active:
                mode = "prikladani"
                label = "Přikládání (Zavřeno)"
            elif self._manual_percent is not None:
                mode = "manual"
                label = _format_percent_label(self._current_percent)
            elif self._enabled:
                mode = "auto"
                label = _format_percent_label(self._current_percent)
            else:
                mode = "off"
                label = _format_percent_label(self._current_percent)

            return {
                "enabled": self._enabled,
                "mode": mode,
                "prikladani_active": self._prikladani_active,
                "manual_percent": self._manual_percent,
                "temp_50": self.temp_50,
                "temp_25": self.temp_25,
                "temp_closed": self.temp_closed,
                "angle_closed": self.angle_closed,
                "angle_open": self.angle_open,
                "pwm_backend": self._pwm_backend,
                "current_state": self._current_state,
                "current_percent": self._current_percent,
                "current_angle": self._current_angle,
                "label": label,
                "gpio_pin": self.pin,
            }

    def cleanup(self) -> None:
        """Bezpečně zastaví PWM signál serva."""
        with self._lock:
            if self._pwm is not None:
                try:
                    self._pwm.ChangeDutyCycle(0)
                except Exception:
                    pass
                try:
                    self._pwm.stop()
                except Exception:
                    pass
                self._pwm = None
            self._gpio_initialized = False
            self._pwm_backend = "uninitialized"
