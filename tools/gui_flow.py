"""Scripted run of the real GUI on the uConsole display, for end-to-end tests.

  python tools/gui_flow.py RECORD_SECONDS [--replay]

Connect -> Spectrum -> Start RX -> Record (RECORD_SECONDS) -> Stop -> Save
-> TX check, then with --replay: select the first recorded burst and Replay
(the confirmation dialog is auto-accepted; this RADIATES at 0 dBm).
Screenshots go to /tmp/cc1101-gui-*.png (grim).
"""
import subprocess, sys, time
import tkinter as tk
from tkinter import messagebox
sys.path.insert(0, __import__("os").path.dirname(__import__("os").path.dirname(__import__("os").path.abspath(__file__))))
import app

rec_secs = float(sys.argv[1]) if len(sys.argv) > 1 else 20
do_replay = "--replay" in sys.argv
root = tk.Tk()
a = app.App(root)
log = []


def shot(name):
    root.update()
    subprocess.run(["grim", f"/tmp/cc1101-gui-{name}.png"])
    print("screenshot", name, flush=True)


def step(t, fn):
    root.after(int(t * 1000), fn)


def dump():
    print("LOG\n" + a.log.get("1.0", "end"), flush=True)


t = 0.5
step(t, a.connect); t += 12
step(t, lambda: (print("device:", a.device, flush=True), shot("1-connected")))
step(t + 0.5, a.spectrum); t += 6
step(t, lambda: shot("2-spectrum"))
step(t + 0.5, a.start_rx); t += 2
step(t, a.toggle_record); t += 1
step(t, lambda: print(">>> RECORDING NOW", flush=True))
t += rec_secs
step(t, a.toggle_record); t += 0.5
step(t, lambda: shot("3-recorded")); t += 0.5
step(t, a.stop); t += 1
step(t, a.save); t += 1
step(t, a.tx_check); t += 2
if do_replay:
    def replay_first():
        if not a.capture:
            print("nothing recorded; skipping replay", flush=True); return
        a.selected = 0; a.refresh_list()
        messagebox.askyesno = lambda *x, **k: True
        print(">>> TRANSMITTING", flush=True)
        a.repeat.set(5); a.power.set(0); a.replay()
    step(t, replay_first); t += 4
step(t, lambda: (shot("4-final"), dump())); t += 1
step(t, a.on_close)
root.mainloop()
