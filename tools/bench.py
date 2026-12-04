"""Headless bench test for the CC1101 service, run on the uConsole.

  python tools/bench.py info|sweep|rx SECONDS|txcheck
Never transmits: 'txcheck' keeps PATABLE at 0x00.
"""
import json, subprocess, sys, time
import serial

DEV_ID = "53032847492b701c"
PORT = "/dev/serial/by-id/usb-MicroPython_Board_in_FS_mode_53032847492b701c-if00"
MP = "/home/unagi/cc1101-diagnostics/venv/bin/mpremote"


def bootstrap():
    try:
        subprocess.run([MP, "connect", "id:" + DEV_ID, "exec", "import cc1101_service"],
                       timeout=4, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        pass
    s = serial.Serial(PORT, 115200, timeout=0.2)
    return s


def send(s, obj):
    s.write((json.dumps(obj) + "\n").encode())


def read_for(s, secs, until=None, quiet=False):
    end = time.time() + secs
    got = []
    while time.time() < end:
        line = s.readline()
        if not line:
            continue
        try:
            m = json.loads(line)
        except Exception:
            print("RAW", line[:200]); continue
        got.append(m)
        if not quiet:
            t = dict(m)
            if "pulses" in t:
                t["pulses"] = t["pulses"][:24] + (["..."] if len(t["pulses"]) > 24 else [])
            print(json.dumps(t))
        if until and m.get("event") in until:
            break
    return got


if __name__ == "__main__":
    what = sys.argv[1] if len(sys.argv) > 1 else "info"
    s = bootstrap()
    send(s, {"cmd": "info"})
    read_for(s, 3, until=("info", "fatal"))
    if what == "sweep":
        send(s, {"cmd": "sweep", "start": 432.92, "stop": 434.92, "step": 0.05})
        read_for(s, 20, until=("sweep", "error"))
    elif what == "rx":
        secs = float(sys.argv[2]) if len(sys.argv) > 2 else 15
        extra = json.loads(sys.argv[3]) if len(sys.argv) > 3 else {}
        send(s, dict({"cmd": "rx_start", "freq": 433.92}, **extra))
        got = read_for(s, secs)
        send(s, {"cmd": "stop"})
        read_for(s, 2, until=("stopped",))
        bursts = [m for m in got if m.get("event") == "burst"]
        if bursts:
            with open("/tmp/cc1101-bench-bursts.json", "w") as f:
                json.dump(bursts, f)
            print("saved", len(bursts), "bursts to /tmp/cc1101-bench-bursts.json")
    elif what == "txtest":
        # RADIATES. Synthetic Princeton-format test frame, made-up code 0x123456,
        # te = 400 us, 0 dBm, 5 repeats. For validating TX with a Flipper in Read.
        code, te = 0x123456, 400
        p = []
        for i in range(23, -1, -1):
            p += [3 * te, te] if (code >> i) & 1 else [te, 3 * te]
        p += [te, 31 * te]
        send(s, {"cmd": "tx", "freq": 433.92, "profile": "ook433-async-v1", "pulses": p,
                 "repeat": 5, "gap_us": 31 * te, "power_dbm": 0})
        read_for(s, 6, until=("tx_done", "error"))
    elif what == "txcheck":
        send(s, {"cmd": "tx_check"})
        read_for(s, 5, until=("tx_check", "error"))
        send(s, {"cmd": "info"})
        read_for(s, 3, until=("info",))
