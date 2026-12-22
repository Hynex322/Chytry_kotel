"""Řízení větracích dvířek kotle pomocí servomotoru MG996R (0°–180°).

Stavy otevření dvířek podle teploty čidla (výchozí prahy):
    1. teplota < 65,0 °C:       Otevřeno 100 % (180°)
    2. 65,0 <= teplota < 75,0: Otevřeno 50 %  (90°)
    3. 75,0 <= teplota < 83,0: Otevřeno 25 %  (45°)
    4. teplota >= 83,0 °C:     Zavřeno        (0°, odpovídá TEMP_SOS_WARN)

Při růstu teploty (přivírání dvířek) reaguje řadič okamžitě bez hystereze.
Při chladnutí (otevírání dvířek) používá hysterezi (výchozí 0,5 °C), aby servo
na hranici prahu zbytečně nekmitalo. Po nastavení polohy se PWM signál odpojí
(duty cycle = 0), aby MG996R nebzučel a zbytečně se nepřehříval.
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
DEFAULT_MIN_DUTY_CYCLE = 2.5
DEFAULT_MAX_DUTY_CYCLE = 12.5
DEFAULT_ANGLE_CLOSED = 0.0
DEFAULT_ANGLE_OPEN = 180.0
DEFAULT_SETTLE_TIME = 0.7
DEFAULT_HYSTERESIS = 0.5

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

VALID_PERCENTS: Tuple[int, ...] = (0, 25, 50, 100)

STATE_TO_PERCENT: Dict[str, int] = {
    STATE_OPEN_100: 100,
    STATE_OPEN_50: 50,
    STATE_OPEN_25: 25,
    STATE_CLOSED: 0,
}

PERCENT_TO_STATE: Dict[int, str] = {
    100: STATE_OPEN_100,
    50: STATE_OPEN_50,
    25: STATE_OPEN_25,
    0: STATE_CLOSED,
}

STATE_LABELS: Dict[str, str] = {
    STATE_OPEN_100: "Otevřeno 100 %",
    STATE_OPEN_50: "Otevřeno 50 %",
    STATE_OPEN_25: "Otevřeno 25 %",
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
        raise ValueError("Musí platit: práh 50 % < práh 25 % < práh Zavřeno.")

    return t50, t25, tclosed


def load_servo_settings(
    settings_path: Optional[str] = None,
    default_temp_50: float = DEFAULT_TEMP_50,
    default_temp_25: float = DEFAULT_TEMP_25,
    default_temp_closed: float = DEFAULT_TEMP_CLOSED,
) -> Tuple[Dict[str, float], str]:
    """Načte uložené teplotní prahy dvířek z JSON souboru; při chybě vrátí výchozí."""
    resolved = os.path.expanduser(settings_path) if settings_path else get_default_settings_path()
    defaults: Dict[str, float] = {
        "temp_50": float(default_temp_50),
        "temp_25": float(default_temp_25),
        "temp_closed": float(default_temp_closed),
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
        return {
            "temp_50": t50,
            "temp_25": t25,
            "temp_closed": tclosed,
        }, resolved
    except Exception as exc:
        print(f"[servo][warn] Nepodařilo se načíst nastavení z {resolved}: {exc}. Používám výchozí.")
        return defaults, resolved


def save_servo_settings(
    temp_50: Any,
    temp_25: Any,
    temp_closed: Any,
    settings_path: Optional[str] = None,
) -> Tuple[Dict[str, float], str]:
    """Validuje a atomicky uloží teplotní prahy dvířek do JSON souboru."""
    t50, t25, tclosed = validate_servo_thresholds(temp_50, temp_25, temp_closed)
    resolved = os.path.expanduser(settings_path) if settings_path else get_default_settings_path()

    parent_dir = os.path.dirname(os.path.abspath(resolved))
    if parent_dir:
        os.makedirs(parent_dir, exist_ok=True)

    payload: Dict[str, float] = {
        "temp_50": t50,
        "temp_25": t25,
        "temp_closed": tclosed,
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
    ) -> None:
        t50, t25, tclosed = validate_servo_thresholds(temp_50, temp_25, temp_closed)

        self.pin = int(pin)
        self.temp_50 = t50
        self.temp_25 = t25
        self.temp_closed = tclosed
        self.hysteresis = max(0.0, float(hysteresis))
        self.angle_closed = float(angle_closed)
        self.angle_open = float(angle_open)
        self.pwm_frequency = int(pwm_frequency)
        self.min_duty_cycle = float(min_duty_cycle)
        self.max_duty_cycle = float(max_duty_cycle)
        self.settle_time = max(0.0, float(settle_time))

        self._gpio_override = gpio_module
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

        gpio = self._get_gpio()
        if hasattr(gpio, "setwarnings"):
            gpio.setwarnings(False)
        if not hasattr(gpio, "getmode") or gpio.getmode() != gpio.BCM:
            gpio.setmode(gpio.BCM)
        gpio.setup(self.pin, gpio.OUT)

        pwm = gpio.PWM(self.pin, self.pwm_frequency)
        pwm.start(0)
        self._pwm = pwm
        self._gpio_initialized = True

    def compute_state(self, temperature: float) -> str:
        """Vyhodnotí cílový stav dvířek podle teploty s hysterezí pouze při chladnutí."""
        with self._lock:
            return self._compute_state_locked(float(temperature))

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

    def _move_to_percent_locked(self, percent: int, force: bool = False) -> bool:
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
        self._current_state = PERCENT_TO_STATE.get(int(percent))

        label = STATE_LABELS.get(self._current_state or "", f"{percent} %")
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

            target_state = self._compute_state_locked(temp_val)
            if target_state != self._current_state:
                moved = self._move_to_percent_locked(STATE_TO_PERCENT[target_state])
                if not moved:
                    self._current_state = target_state
            return target_state

    def set_manual_percent(
        self,
        percent: Optional[int],
        last_temperature: Optional[float] = None,
    ) -> Optional[str]:
        """Nastaví ruční testovací polohu (0/25/50/100 %) nebo vrátí automatiku (None)."""
        if percent is None:
            with self._lock:
                self._manual_percent = None
                auto_enabled = self._enabled
                current_state = self._current_state
            if auto_enabled and last_temperature is not None:
                return self.update_for_temperature(last_temperature)
            return current_state

        try:
            pct = int(percent)
        except (TypeError, ValueError) as exc:
            raise ValueError("Poloha dvířek musí být jedno z procent: 0, 25, 50, 100.") from exc

        if pct not in VALID_PERCENTS:
            raise ValueError(f"Neplatná poloha dvířek {pct} %. Povolené hodnoty jsou: 0, 25, 50, 100.")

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
            print("[servo] Režim PŘIKLÁDÁNÍ aktivován -> dvířka zavřena (0°), řízení teplotou deaktivováno.")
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
            f"25 % od {t25:.1f} °C, Zavřeno od {tclosed:.1f} °C"
        )

    def get_status(self) -> Dict[str, Any]:
        """Vrátí kompletní slovník stavu řadiče dvířek (vhodný pro webové API)."""
        with self._lock:
            if self._prikladani_active:
                mode = "prikladani"
                label = "Přikládání (Zavřeno)"
            elif self._manual_percent is not None:
                mode = "manual"
                if self._current_state is not None:
                    label = STATE_LABELS.get(self._current_state, "Neznámý stav")
                else:
                    label = "Čeká na čidlo"
            elif self._enabled:
                mode = "auto"
                if self._current_state is not None:
                    label = STATE_LABELS.get(self._current_state, "Neznámý stav")
                else:
                    label = "Čeká na čidlo"
            else:
                mode = "off"
                if self._current_state is not None:
                    label = STATE_LABELS.get(self._current_state, "Neznámý stav")
                else:
                    label = "Čeká na čidlo"

            return {
                "enabled": self._enabled,
                "mode": mode,
                "prikladani_active": self._prikladani_active,
                "manual_percent": self._manual_percent,
                "temp_50": self.temp_50,
                "temp_25": self.temp_25,
                "temp_closed": self.temp_closed,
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
