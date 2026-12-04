import RPi.GPIO as io


def _ensure_bcm_mode():
    if hasattr(io, "setwarnings"):
        io.setwarnings(False)
    if not hasattr(io, "getmode") or io.getmode() != io.BCM:
        io.setmode(io.BCM)


class Pin:
    def __init__(self, pin):
        _ensure_bcm_mode()
        self.pin = pin
        io.setup(pin, io.OUT)

    def high(self):
        io.output(self.pin, io.HIGH)

    def low(self):
        io.output(self.pin, io.LOW)


