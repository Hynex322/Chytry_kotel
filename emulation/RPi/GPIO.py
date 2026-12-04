
BCM = "bcm"
OUT = "out"
IN = "in"
HIGH = "high"
LOW = "low"
PUD_UP = "pull up"
PUD_DOWN = "pull down"


mode = None


def setwarnings(flag):
    pass


def getmode():
    return mode


def setmode(new_mode):
    global mode
    mode = new_mode


def cleanup():
    global mode
    mode = None

def setup(pin, how, pull_up_down=None):
    print("Pin", pin, "setup as", how)
    if pull_up_down:
        print("Pin", pin, "is", pull_up_down)

def output(pin, what):
    print("Pin", pin, "is", what)

def input(pin):
    return False