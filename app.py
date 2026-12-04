"""CC1101 433 MHz Monitor for the ClockworkPi uConsole.

Talks to the RP2040 + CC1101 dongle running firmware/cc1101_service.py.
Connect: syncs firmware files if needed, starts the service with
`mpremote connect id:<serial> exec 'import cc1101_service'`, then opens the
stable /dev/serial/by-id path with pyserial.
"""
import hashlib, json, os, queue, shutil, subprocess, threading, time
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
import serial

HERE = Path(__file__).resolve().parent
FW_DIR = HERE / "firmware"
FW_FILES = ("cc1101_driver.py", "cc1101_service.py")
DEV_ID = os.environ.get("CC1101_ID", "53032847492b701c")
DEVICE = os.environ.get("CC1101_DEVICE") or f"/dev/serial/by-id/usb-MicroPython_Board_in_FS_mode_{DEV_ID}-if00"
MPREMOTE = os.environ.get("MPREMOTE") or shutil.which("mpremote") or "/home/unagi/cc1101-diagnostics/venv/bin/mpremote"
CAPTURE_DIR = Path.home() / "CC1101-Captures"
FLIPPER_DIR = Path.home() / "Flipper-Subs"
FLIPPER_CACHE = HERE / "flipper-sub-index.json"
FLIPPER_CACHE_VERSION = 3
PROFILE = "ook433-async-v1"
FREQ = 433.92
POWERS = (-10, 0, 5, 10)
FLIPPER_MAX_PULSES = 8192
FLIPPER_MAX_DURATION_US = 4_000_000

BG, PANEL, FG, DIM, ACC, WARN, OK, BAD = "#0b1118", "#0f1a24", "#d9e6f2", "#8093a6", "#53d8ff", "#ffb454", "#5be49b", "#ff6b6b"


def mp(*args, timeout=20):
    return subprocess.run([MPREMOTE, "connect", "id:" + DEV_ID, *args], timeout=timeout,
                          capture_output=True, text=True)


def load_flipper_index():
    try:
        doc = json.loads(FLIPPER_CACHE.read_text())
        if doc.get("version") == FLIPPER_CACHE_VERSION and isinstance(doc.get("files"), dict):
            return doc["files"]
    except Exception:
        pass
    return {}


def save_flipper_index(files):
    tmp = FLIPPER_CACHE.with_suffix(".json.tmp")
    try:
        tmp.write_text(json.dumps({"version": FLIPPER_CACHE_VERSION, "files": files},
                                  separators=(",", ":")))
        tmp.replace(FLIPPER_CACHE)
    except Exception:
        pass


def valid_freq(mhz):
    return 300 <= mhz <= 348 or 387 <= mhz <= 464 or 779 <= mhz <= 928


def sub_fields(text):
    fields, raw_lines = {}, []
    for line in text.splitlines():
        line = line.strip()
        if not line or ":" not in line:
            continue
        key, value = (part.strip() for part in line.split(":", 1))
        if key == "RAW_Data":
            if value:
                raw_lines.append(value)
        else:
            fields[key] = value
    return fields, raw_lines


def raw_pulses(raw_lines):
    """Flipper signs: positive = mark, negative = space. Start at the first mark."""
    for line in raw_lines:
        try:
            values = [int(v) for v in line.split()]
        except ValueError:
            continue
        if len(values) < 2:
            continue  # Flipper sometimes writes a leading RAW_Data line count
        start = next((i for i, v in enumerate(values) if v > 0), None)
        if start is None:
            continue
        pulses = []
        clamped = False
        for value in values[start:]:
            duration = abs(value)
            limited = min(100000, max(10, duration))
            clamped = clamped or limited != duration
            duration = limited
            sign = 1 if value > 0 else -1
            last_sign = 1 if (len(pulses) - 1) % 2 == 0 else -1
            if pulses and sign == last_sign:
                pulses[-1] += duration
            else:
                pulses.append(duration)
        if len(pulses) < 2:
            return None, "RAW data has fewer than two levels", ""
        if len(pulses) % 2:
            pulses.append(10000)
        return pulses, None, "levels clamped to firmware range" if clamped else ""
    return None, "no usable RAW_Data", ""


def int_field(fields, name, default=None):
    try:
        return int(fields.get(name, "").strip())
    except (AttributeError, ValueError):
        return default


def key_value(fields):
    text = fields.get("Key") or fields.get("Data_RAW") or fields.get("Data") or ""
    try:
        return int("".join(text.split()), 16)
    except ValueError:
        return None


def clamp_pulses(pulses):
    result = [min(100000, max(10, int(duration))) for duration in pulses]
    if result and len(result) % 2:
        result.append(10000)
    return result


def preset_kind(preset):
    normalized = preset.replace(" ", "").replace("-", "").lower()
    if "2fsk" in normalized or "fskdev" in normalized:
        return "fsk"
    if "custom" in normalized:
        return "custom"
    if "ook" in normalized:
        return "ook"
    return "unknown"


def key_protocol_pulses(fields, protocol):
    """Synthesize OOK mark/space durations from Flipper key-based protocols."""
    name = protocol.strip().lower().replace("_", "").replace(" ", "")
    supported = {"princeton", "gatetx", "holtek", "holtekht12x", "intertechnov3",
                 "keeloq", "megacode", "came", "niceflo", "smc5326"}
    if name not in supported:
        return None, f"no raw pulses ({protocol} protocol)", ""
    bit_count = int_field(fields, "Bit")
    if bit_count is None or not 1 <= bit_count <= 64:
        return None, f"invalid {protocol} bit count", ""
    value = key_value(fields)
    if value is None:
        return None, "invalid key data", ""
    bits = [(value >> index) & 1 for index in range(bit_count - 1, -1, -1)]
    note = f"{protocol} key synthesized from bit pattern"

    if name == "princeton":
        te = int_field(fields, "TE", 390)
        guard = int_field(fields, "Guard_time", 30)
        pulses = []
        for bit in bits:
            pulses.extend((te * 3, te) if bit else (te, te * 3))
        pulses.extend((te, te * guard))
    elif name == "gatetx":
        pulses = [700]
        for bit in bits:
            pulses.extend((700, 350) if bit else (350, 700))
    elif name in ("holtek", "holtekht12x"):
        te = int_field(fields, "TE", 430 if name == "holtek" else 320)
        pulses = [te]
        for bit in bits:
            pulses.extend((te * 2, te) if bit else (te, te * 2))
    elif name == "intertechnov3":
        te, long_te = 275, 1375
        pulses = [te, te * 38, te, te * 10]
        for bit in bits:
            pulses.extend((te, long_te, te, te) if bit else (te, te, te, long_te))
    elif name == "keeloq":
        te = 400
        pulses = []
        for _index in range(11):
            pulses.extend((te, te))
        pulses.extend((te, te * 10))
        for bit in bits:
            pulses.extend((te, te * 2) if bit else (te * 2, te))
        pulses.extend((te, te * 2, te, te * 40))
        note = "captured KeeLoq frame; rolling code may be stale"
    elif name == "megacode":
        te = 1000
        pulses = [te]
        for index in range(bit_count - 1, 0, -1):
            bit = (value >> index) & 1
            previous = (value >> (index - 1)) & 1
            if bit:
                space = te * 5 if previous else te * 2
            else:
                space = te * 8 if previous else te * 5
            pulses.extend((space, te))
    elif name in ("came", "niceflo"):
        te = 320 if name == "came" else 700
        pulses = [te]
        for bit in bits:
            pulses.extend((te * 2, te) if bit else (te, te * 2))
    else:
        te = int_field(fields, "TE", 300)
        pulses = []
        for bit in bits:
            pulses.extend((te * 3, te) if bit else (te, te * 3))
        pulses.extend((te, te * 25))
    return clamp_pulses(pulses), None, note


def parse_sub(path):
    fields, raw_lines = sub_fields(path.read_text(errors="replace"))
    protocol = fields.get("Protocol", "unknown")
    try:
        freq_mhz = float(fields.get("Frequency", 0)) / 1_000_000
    except ValueError:
        freq_mhz = 0.0
    protocol_key = protocol.strip().lower()
    preset = fields.get("Preset", "")
    kind = preset_kind(preset)
    preset_norm = preset.replace(" ", "").replace("_", "").lower()
    if protocol_key == "raw":
        pulses, error, note = raw_pulses(raw_lines)
    else:
        pulses, error, note = key_protocol_pulses(fields, protocol)
    if error:
        status = error
    elif pulses is None:
        status = f"no raw pulses ({protocol} protocol)"
    elif not valid_freq(freq_mhz):
        status = f"unsupported frequency ({freq_mhz:.3f} MHz)"
    elif kind in ("fsk", "custom"):
        status = f"{kind.upper()} preset needs unsupported modulation"
    elif kind == "unknown":
        status = f"preset mismatch ({preset or 'unknown'})"
    else:
        if "ook270" in preset_norm:
            note = (note + "; " if note else "") + "OOK270 capture replayed with OOK650 profile"
        if len(pulses) > FLIPPER_MAX_PULSES:
            status = f"too many levels ({len(pulses)})"
        elif sum(pulses) > FLIPPER_MAX_DURATION_US:
            status = f"too long ({sum(pulses) / 1000:.0f} ms)"
        else:
            status = "ready"
    return {"fields": fields, "protocol": protocol, "freq_mhz": freq_mhz,
            "preset": preset, "pulses": pulses, "status": status, "note": note}


class App:
    def __init__(self, root):
        self.root = root
        root.title("CC1101 433 MHz Monitor")
        root.geometry("1260x700")
        self.ser = None
        self.rxq = queue.Queue()
        self.running = False
        self.device = {}
        self.rx_on = False
        self.recording = False
        self.capture = []          # bursts in the current capture
        self.live = []             # recent bursts (not necessarily recorded)
        self.rssi_hist = []
        self.sweep = None
        self.selected = None
        self.status = tk.StringVar(value="Disconnected")
        self.rec_label = tk.StringVar(value="Record")
        self.squelch = tk.DoubleVar(value=-75.0)
        self.min_pulses = tk.IntVar(value=16)
        self.tx_freq = tk.DoubleVar(value=FREQ)
        self.power = tk.IntVar(value=0)
        self.repeat = tk.IntVar(value=3)
        self.stats = tk.StringVar(value="")
        self.build()
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        root.after(100, self.poll)

    # ---------------------------------------------------------------- UI
    def build(self):
        r = self.root
        r.configure(bg=BG)
        st = ttk.Style()
        st.theme_use("clam")
        st.configure(".", background=BG, foreground=FG, fieldbackground=PANEL)
        st.configure("TFrame", background=BG)
        st.configure("TLabel", background=BG, foreground=FG)
        st.configure("Header.TLabel", font=("TkDefaultFont", 16, "bold"), foreground="#63e6ff")
        st.configure("Sub.TLabel", foreground=DIM)
        st.configure("TButton", padding=(8, 4), background="#162431", foreground=FG)
        st.map("TButton", background=[("active", "#214258"), ("disabled", "#10181f")],
               foreground=[("disabled", "#4a5a68")])
        st.configure("Accent.TButton", background="#1d4a5e")
        st.configure("Danger.TButton", background="#5a2430")
        st.configure("TEntry", fieldbackground=PANEL, foreground=FG, insertcolor=FG)
        st.configure("TSpinbox", fieldbackground=PANEL, foreground=FG, arrowcolor=FG)
        st.configure("TCombobox", fieldbackground=PANEL, foreground=FG, arrowcolor=FG)
        st.map("TCombobox", fieldbackground=[("readonly", PANEL)], foreground=[("readonly", FG)],
               selectbackground=[("readonly", PANEL)], selectforeground=[("readonly", FG)])

        head = ttk.Frame(r, padding=(14, 10, 14, 2)); head.pack(fill="x")
        ttk.Label(head, text="CC1101 MONITOR", style="Header.TLabel").pack(side="left")
        ttk.Label(head, text=f"  {FREQ:.2f} MHz OOK · raw pulse capture", style="Sub.TLabel").pack(side="left")
        ttk.Label(head, textvariable=self.status).pack(side="right")

        bar = ttk.Frame(r, padding=(14, 4)); bar.pack(fill="x")
        self.btn = {}
        for key, text, cmd, style in [
            ("connect", "Connect", self.connect, "Accent.TButton"),
            ("spectrum", "Spectrum", self.spectrum, "TButton"),
            ("rx", "Start RX", self.start_rx, "TButton"),
            ("stop", "Stop", self.stop, "TButton"),
            ("record", None, self.toggle_record, "TButton"),
            ("save", "Save", self.save, "TButton"),
            ("open", "Open", self.open_capture, "TButton"),
            ("txcheck", "TX check", self.tx_check, "TButton"),
            ("replay", "Replay", self.replay, "Danger.TButton"),
        ]:
            b = ttk.Button(bar, text=text, command=cmd, style=style)
            if key == "record":
                b.configure(textvariable=self.rec_label)
            b.pack(side="left", padx=2)
            self.btn[key] = b

        opts = ttk.Frame(r, padding=(14, 2)); opts.pack(fill="x")
        ttk.Label(opts, text="Squelch dBm").pack(side="left")
        ttk.Spinbox(opts, from_=-110, to=-20, increment=5, textvariable=self.squelch, width=6).pack(side="left", padx=(4, 12))
        ttk.Label(opts, text="Min pulses").pack(side="left")
        ttk.Spinbox(opts, from_=4, to=500, increment=4, textvariable=self.min_pulses, width=5).pack(side="left", padx=(4, 12))
        ttk.Label(opts, text="TX freq MHz").pack(side="left")
        ttk.Spinbox(opts, from_=300, to=928, increment=0.01, textvariable=self.tx_freq,
                    width=8, format="%.2f").pack(side="left", padx=(4, 12))
        ttk.Label(opts, text="TX power dBm").pack(side="left")
        ttk.Combobox(opts, values=POWERS, textvariable=self.power, width=4, state="readonly").pack(side="left", padx=(4, 12))
        ttk.Label(opts, text="Repeats").pack(side="left")
        ttk.Spinbox(opts, from_=1, to=20, textvariable=self.repeat, width=4).pack(side="left", padx=(4, 12))
        ttk.Label(opts, textvariable=self.stats, style="Sub.TLabel").pack(side="right")

        st.configure("TNotebook", background=BG, borderwidth=0)
        st.configure("TNotebook.Tab", background="#162431", foreground=DIM, padding=(14, 4))
        st.map("TNotebook.Tab", background=[("selected", "#214258")], foreground=[("selected", FG)])
        self.tabs = ttk.Notebook(r)
        body = ttk.Frame(self.tabs, padding=(0, 6)); self.tabs.add(body, text="Live")
        lib = ttk.Frame(self.tabs, padding=(0, 6)); self.tabs.add(lib, text="Library")
        flip = ttk.Frame(self.tabs, padding=(0, 6)); self.tabs.add(flip, text="Flipper")
        self.build_library(lib)
        self.build_flipper(flip)
        self.tabs.bind("<<NotebookTabChanged>>", self.on_tab_change)
        for shortcut, index in (("<Control-Key-1>", 0), ("<Control-Key-2>", 1), ("<Control-Key-3>", 2)):
            self.root.bind(shortcut, lambda _e, i=index: self.tabs.select(i))
        left = ttk.Frame(body); left.pack(side="left", fill="both", expand=True)
        self.chart = tk.Canvas(left, bg=PANEL, height=230, highlightthickness=0)
        self.chart.pack(fill="both", expand=True, pady=(0, 6))
        self.wave = tk.Canvas(left, bg=PANEL, height=170, highlightthickness=0)
        self.wave.pack(fill="both", expand=True)
        right = ttk.Frame(body, width=360); right.pack(side="left", fill="y", padx=(8, 0))
        ttk.Label(right, text="Bursts (live / capture)", style="Sub.TLabel").pack(anchor="w")
        self.list = tk.Listbox(right, bg=PANEL, fg=FG, selectbackground="#214258", relief="flat",
                               highlightthickness=0, width=46, font=("TkFixedFont", 9))
        self.list.pack(fill="both", expand=True)
        self.list.bind("<<ListboxSelect>>", self.on_select)

        log_bar = ttk.Frame(r)
        log_bar.pack(side="bottom", fill="x", padx=14, pady=(6, 10))
        self.log = tk.Text(log_bar, height=8, bg=PANEL, fg="#9fb4c5", relief="flat",
                           insertbackground=FG)
        log_scroll = ttk.Scrollbar(log_bar, orient="vertical", command=self.log.yview)
        self.log.configure(yscrollcommand=log_scroll.set)
        self.log.pack(side="left", fill="both", expand=True)
        log_scroll.pack(side="right", fill="y")
        self.tabs.pack(side="top", fill="both", expand=True, padx=14, pady=(4, 0))
        self.chart.bind("<Configure>", lambda e: self.draw_chart())
        self.wave.bind("<Configure>", lambda e: self.draw_wave())
        self.update_buttons()
        self.draw_chart(); self.draw_wave()

    def update_buttons(self):
        c = self.ser is not None and bool(self.device)
        tx_busy = bool(self.flip_replay_queue or self.flip_replay_waiting)
        for k in ("spectrum", "rx", "stop", "txcheck"):
            self.btn[k].state(["!disabled"] if c else ["disabled"])
        self.btn["record"].state(["!disabled"] if c and self.rx_on else ["disabled"])
        self.btn["save"].state(["!disabled"] if self.capture else ["disabled"])
        self.btn["replay"].state(["!disabled"] if c and self.selected is not None and not tx_busy else ["disabled"])
        if hasattr(self, "lib_btn"):
            ok = self.lib_doc is not None and self.lib_doc.get("_compatible")
            self.lib_btn["replay"].state(["!disabled"] if c and ok and self.lib_sel is not None and not tx_busy else ["disabled"])
            for k in ("rename", "delete"):
                self.lib_btn[k].state(["!disabled"] if self.lib_path else ["disabled"])
        if hasattr(self, "flip_btn"):
            ok = bool(self.flip_info and self.flip_info.get("pulses")
                      and self.flip_info.get("status") == "ready")
            selected = self.flip_selected_path()
            folder_ok = selected is not None and bool(self.flip_folder_paths(selected, replayable_only=True))
            self.flip_btn["replay"].state(["!disabled"] if c and ok and not tx_busy else ["disabled"])
            self.flip_btn["replay_folder"].state(["!disabled"] if c and folder_ok and not tx_busy else ["disabled"])
        self.rec_label.set("■ Stop rec" if self.recording else "● Record")

    def on_tab_change(self, _e=None):
        tab = self.tabs.index("current")
        if tab == 1:
            self.lib_refresh()
        elif tab == 2:
            self.flip_refresh()

    def say(self, text):
        self.log.insert("end", time.strftime("%H:%M:%S ") + text + "\n")
        self.log.see("end")
        if int(self.log.index("end-1c").split(".")[0]) > 400:
            self.log.delete("1.0", "100.0")

    # ------------------------------------------------------- connection
    def write(self, obj):
        if not self.ser:
            self.say("not connected"); return False
        try:
            self.ser.write((json.dumps(obj) + "\n").encode())
            return True
        except Exception as e:
            self.say(f"write failed: {e}"); self.disconnect(); return False

    def disconnect(self):
        self.running = False
        if self.ser:
            try: self.ser.close()
            except Exception: pass
        self.ser = None; self.device = {}; self.rx_on = False; self.recording = False
        if self.flip_replay_queue or self.flip_replay_waiting:
            self.say("folder replay cancelled")
        self.flip_replay_queue = []; self.flip_replay_waiting = False
        self.status.set("Disconnected"); self.update_buttons()

    def connect(self):
        self.disconnect()
        self.status.set("Connecting…")
        self.btn["connect"].state(["disabled"])
        threading.Thread(target=self._connect_worker, daemon=True).start()

    def _connect_worker(self):
        q = self.rxq
        try:
            q.put({"event": "_log", "text": "checking firmware on dongle…"})
            code = ("import hashlib,binascii,os\n"
                    "for f in %r:\n"
                    "  try: print(f, binascii.hexlify(hashlib.sha256(open(f,'rb').read()).digest()).decode())\n"
                    "  except OSError: print(f, 'missing')\n"
                    "print('main.py' in os.listdir())\n" % (FW_FILES,))
            res = mp("exec", code, timeout=20)
            lines = res.stdout.strip().splitlines()
            remote = dict(l.split() for l in lines[:-1] if len(l.split()) == 2)
            if lines and lines[-1].strip() == "True":
                q.put({"event": "_log", "text": "warning: main.py exists on the dongle and will auto-start at boot"})
            copy = []
            for f in FW_FILES:
                local = hashlib.sha256((FW_DIR / f).read_bytes()).hexdigest()
                if remote.get(f) != local:
                    copy += ["+", "fs", "cp", str(FW_DIR / f), ":" + f] if copy else ["fs", "cp", str(FW_DIR / f), ":" + f]
            if copy:
                q.put({"event": "_log", "text": "updating firmware files on dongle"})
                res = mp(*copy, timeout=60)
                if res.returncode:
                    raise RuntimeError("firmware copy failed: " + res.stderr.strip()[-200:])
            try:
                subprocess.run([MPREMOTE, "connect", "id:" + DEV_ID, "exec", "import cc1101_service"],
                               timeout=4, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except subprocess.TimeoutExpired:
                pass  # the service loop never returns; that is expected
            path = DEVICE if os.path.exists(DEVICE) else "/dev/ttyACM0"
            ser = serial.Serial(path, 115200, timeout=0.2, write_timeout=2)
            q.put({"event": "_serial", "ser": ser})
        except Exception as e:
            q.put({"event": "_connect_failed", "text": str(e)})

    def reader(self, ser):
        buf = b""
        while self.running and ser is self.ser:
            try:
                line = ser.readline()
            except Exception as e:
                self.rxq.put({"event": "_lost", "text": str(e)}); break
            if not line:
                continue
            buf += line
            if not buf.endswith(b"\n"):
                continue
            try:
                self.rxq.put(json.loads(buf))
            except Exception:
                pass
            buf = b""

    # ------------------------------------------------------------ events
    def poll(self):
        redraw = False
        try:
            for _ in range(200):
                m = self.rxq.get_nowait()
                try:
                    redraw |= self.handle(m)
                except Exception as e:
                    self.say(f"event error: {e}")
        except queue.Empty:
            pass
        if redraw:
            try:
                self.draw_chart()
            except Exception as e:
                self.say(f"draw error: {e}")
        self.root.after(60, self.poll)

    def handle(self, m):
        ev = m.get("event")
        if ev == "_log":
            self.say(m["text"])
        elif ev == "_serial":
            self.ser = m["ser"]; self.running = True
            threading.Thread(target=self.reader, args=(self.ser,), daemon=True).start()
            self.write({"cmd": "info"})
            self.root.after(2500, self.check_handshake)
        elif ev == "_connect_failed":
            self.btn["connect"].state(["!disabled"])
            self.status.set("Dongle not detected"); self.say("connect failed: " + m["text"])
        elif ev == "_lost":
            self.say("serial lost: " + m["text"]); self.disconnect()
            self.btn["connect"].state(["!disabled"])
        elif ev == "info":
            self.device = m
            self.btn["connect"].state(["!disabled"])
            self.status.set(f"Connected · CC1101 v0x{m.get('version', 0):02x} · fw {m.get('fw')} · {m.get('profile')}")
            self.say(f"connected: {json.dumps(m)}")
            self.update_buttons()
            if m.get("profile") != PROFILE:
                self.say(f"warning: dongle profile {m.get('profile')} differs from app profile {PROFILE}")
        elif ev == "ready":
            pass
        elif ev == "sweep":
            self.sweep = (m["freqs"], m["rssi"])
            if m["rssi"]:
                peak = max(range(len(m["rssi"])), key=lambda i: m["rssi"][i])
                self.say(f"sweep done: peak {m['rssi'][peak]:.1f} dBm at {m['freqs'][peak]:.3f} MHz")
            else:
                self.say("sweep done: no samples")
            return True
        elif ev == "rx_started":
            self.rx_on = True; self.rssi_hist = []
            self.say(f"RX on {m['freq']} MHz, squelch {m['squelch']} dBm, min {m['min_pulses']} pulses")
            self.update_buttons()
        elif ev == "stopped":
            self.rx_on = False
            if self.recording:
                self.toggle_record()
            self.say("radio idle"); self.update_buttons()
        elif ev == "status":
            self.rssi_hist.append(m["rssi"]); self.rssi_hist = self.rssi_hist[-400:]
            self.stats.set(f"RSSI {m['rssi']:.1f} dBm · edges {m['edges']} · bursts {m['bursts']} · "
                           f"filtered {m['dropped']} · overruns {m['overruns']}")
            return True
        elif ev == "burst":
            self.add_burst(m)
        elif ev == "tx_done":
            self.tx_result(m)
            if self.flip_replay_waiting:
                self.flip_replay_next()
        elif ev == "tx_check":
            self.tx_result(m)
        elif ev in ("error", "fatal"):
            self.say(f"{ev}: {m.get('message')}")
            if self.flip_replay_waiting:
                self.say("folder replay item failed; continuing")
                self.flip_replay_next()
            if ev == "fatal":
                messagebox.showerror("Dongle", m.get("message", "fatal error"))
        return False

    def check_handshake(self):
        if self.ser and not self.device:
            self.status.set("No response · check firmware"); self.btn["connect"].state(["!disabled"])
            self.say("no info reply from dongle")

    # ---------------------------------------------------------- receive
    def add_burst(self, m):
        b = {"t_ms": m.get("t"), "rssi": m.get("rssi"), "pulses": m["pulses"],
             "received": time.strftime("%H:%M:%S")}
        self.live.append(b); self.live = self.live[-200:]
        if self.recording:
            self.capture.append(b)
        self.refresh_list(select_last=self.selected is None or self.selected == len(self.current()) - 2)

    def current(self):
        return self.capture if self.recording or (self.capture and not self.rx_on) else self.live

    def refresh_list(self, select_last=False):
        items = self.current()
        self.list.delete(0, "end")
        for i, b in enumerate(items):
            p = b["pulses"]
            self.list.insert("end", f"{i + 1:3d} {b.get('received', ''):8s} {len(p):4d}p {sum(p) / 1000:7.1f}ms {b.get('rssi', 0):6.1f}dBm")
        if items and select_last:
            self.selected = len(items) - 1
        if self.selected is not None and self.selected < len(items):
            self.list.selection_set(self.selected); self.list.see(self.selected)
        else:
            self.selected = None
        self.update_buttons(); self.draw_wave()

    def on_select(self, _e):
        sel = self.list.curselection()
        self.selected = sel[0] if sel else None
        self.update_buttons(); self.draw_wave()

    def spectrum(self):
        self.tabs.select(0)
        self.write({"cmd": "sweep", "start": FREQ - 1.0, "stop": FREQ + 1.0, "step": 0.05, "rx_freq": FREQ})
        self.say("sweeping 432.92-434.92 MHz…")

    def start_rx(self):
        self.write({"cmd": "rx_start", "freq": FREQ, "squelch": float(self.squelch.get()),
                    "min_pulses": int(self.min_pulses.get())})

    def stop(self):
        self.write({"cmd": "stop"})

    def toggle_record(self):
        if not self.recording:
            self.capture = []; self.recording = True; self.selected = None
            self.say("recording bursts…")
        else:
            self.recording = False
            self.say(f"recording stopped: {len(self.capture)} bursts")
        self.refresh_list()

    def save(self):
        if not self.capture:
            messagebox.showinfo("Save", "Record some bursts first."); return
        CAPTURE_DIR.mkdir(exist_ok=True)
        p = CAPTURE_DIR / time.strftime("capture-%Y%m%d-%H%M%S.json")
        doc = {"format": "cc1101-monitor-capture", "version": 1, "profile": PROFILE,
               "freq_mhz": FREQ, "modulation": "OOK", "units": "us",
               "pulse_order": "mark,space,mark,…", "created": time.strftime("%Y-%m-%dT%H:%M:%S"),
               "device": {k: self.device.get(k) for k in ("fw", "partnum", "version")},
               "bursts": self.capture}
        p.write_text(json.dumps(doc, indent=1))
        self.say(f"saved {len(self.capture)} bursts to {p}"); self.status.set(f"Saved {p.name}")

    def open_capture(self):
        CAPTURE_DIR.mkdir(exist_ok=True)
        p = filedialog.askopenfilename(initialdir=CAPTURE_DIR, filetypes=[("CC1101 capture", "*.json")])
        if not p:
            return
        try:
            doc = json.loads(Path(p).read_text())
            if doc.get("format") != "cc1101-monitor-capture":
                raise ValueError("not a CC1101 Monitor capture")
            if doc.get("profile") != PROFILE or abs(float(doc.get("freq_mhz", 0)) - FREQ) > 0.001:
                raise ValueError(f"capture profile {doc.get('profile')} @ {doc.get('freq_mhz')} MHz is not {PROFILE} @ {FREQ}")
            bursts = [b for b in doc["bursts"] if b.get("pulses")]
        except Exception as e:
            messagebox.showerror("Open", str(e)); return
        if self.recording:
            self.toggle_record()
        self.capture = bursts; self.selected = 0 if bursts else None
        self.say(f"loaded {len(bursts)} bursts from {Path(p).name}")
        self.refresh_list()

    # ---------------------------------------------------------- transmit
    def tx_check(self):
        self.write({"cmd": "tx_check"})
        self.say("TX check (PA off, nothing radiated)…")

    def replay(self):
        items = self.current()
        if self.selected is None or self.selected >= len(items):
            messagebox.showinfo("Replay", "Select a burst first."); return
        self.transmit(items[self.selected]["pulses"], f"burst {self.selected + 1}")

    def transmit(self, pulses, label, freq=None, quiet=False):
        if not self.ser or not self.device:
            if not quiet:
                messagebox.showinfo("Replay", "Connect to the dongle first.")
            return False
        freq = float(self.tx_freq.get()) if freq is None else float(freq)
        if not valid_freq(freq):
            if not quiet:
                messagebox.showerror("Replay", f"{freq:.3f} MHz is outside the CC1101 bands.")
            return False
        max_rep = min(20, FLIPPER_MAX_PULSES // max(1, len(pulses)),
                      FLIPPER_MAX_DURATION_US // max(1, sum(pulses)))
        if max_rep < 1:
            if not quiet:
                messagebox.showerror("Replay", "This pulse train exceeds the firmware TX limits.")
            return False
        wanted = max(1, min(20, int(self.repeat.get())))
        rep = min(wanted, max_rep)
        if rep < wanted:
            self.say(f"repeats limited to {rep} by firmware TX limits")
        pw = int(self.power.get())
        sent = self.write({"cmd": "tx", "freq": freq, "profile": PROFILE, "pulses": pulses,
                           "repeat": rep, "gap_us": 10000, "power_dbm": pw,
                           "restore_freq": FREQ})
        if not sent:
            return False
        self.tx_freq.set(FREQ)
        self.say(f"transmitting {label} on {freq:.3f} MHz…")
        return True

    # ----------------------------------------------------------- library
    def build_library(self, f):
        self.lib_path = None; self.lib_doc = None; self.lib_sel = None
        bar = ttk.Frame(f); bar.pack(fill="x", pady=(0, 6))
        self.lib_btn = {}
        for key, text, cmd, style in [("refresh", "Refresh", self.lib_refresh, "TButton"),
                                      ("replay", "Replay burst", self.lib_replay, "Danger.TButton"),
                                      ("rename", "Rename", self.lib_rename, "TButton"),
                                      ("delete", "Delete", self.lib_delete, "TButton")]:
            b = ttk.Button(bar, text=text, command=cmd, style=style); b.pack(side="left", padx=2)
            self.lib_btn[key] = b
        self.lib_info = tk.StringVar(value=f"Saved captures in {CAPTURE_DIR}")
        ttk.Label(bar, textvariable=self.lib_info, style="Sub.TLabel").pack(side="left", padx=10)
        st = ttk.Style()
        st.configure("Treeview", background=PANEL, fieldbackground=PANEL, foreground=FG, rowheight=22, borderwidth=0)
        st.configure("Treeview.Heading", background="#162431", foreground=DIM, relief="flat")
        st.map("Treeview", background=[("selected", "#214258")])
        top = ttk.Frame(f); top.pack(fill="both", expand=True)
        self.lib_files = ttk.Treeview(top, columns=("created", "bursts", "status"), show="tree headings",
                                      selectmode="browse", height=8)
        self.lib_files.heading("#0", text="Capture"); self.lib_files.column("#0", width=330)
        for col, txt, w in (("created", "Saved", 150), ("bursts", "Bursts", 60), ("status", "Replay", 260)):
            self.lib_files.heading(col, text=txt); self.lib_files.column(col, width=w, anchor="w")
        self.lib_files.pack(side="left", fill="both", expand=True)
        self.lib_files.bind("<<TreeviewSelect>>", self.lib_pick_file)
        self.lib_files.bind("<Return>", lambda _e: self.lib_replay())
        self.lib_bursts = tk.Listbox(top, bg=PANEL, fg=FG, selectbackground="#214258", relief="flat",
                                     highlightthickness=0, width=46, font=("TkFixedFont", 9))
        self.lib_bursts.pack(side="left", fill="y", padx=(8, 0))
        self.lib_bursts.bind("<<ListboxSelect>>", self.lib_pick_burst)
        self.lib_bursts.bind("<Return>", lambda _e: self.lib_replay())
        self.lib_wave = tk.Canvas(f, bg=PANEL, height=170, highlightthickness=0)
        self.lib_wave.pack(fill="x", pady=(6, 0))
        self.lib_wave.bind("<Configure>", lambda e: self.lib_draw())

    def lib_load(self, path):
        doc = json.loads(path.read_text())
        if doc.get("format") != "cc1101-monitor-capture":
            raise ValueError("not a CC1101 Monitor capture")
        doc["bursts"] = [b for b in doc.get("bursts", []) if b.get("pulses")]
        ok = doc.get("profile") == PROFILE and abs(float(doc.get("freq_mhz", 0)) - FREQ) < 0.001
        doc["_compatible"] = ok
        doc["_status"] = "ready" if ok else f"other profile ({doc.get('profile')} @ {doc.get('freq_mhz')} MHz)"
        return doc

    def lib_refresh(self):
        CAPTURE_DIR.mkdir(exist_ok=True)
        keep = self.lib_path
        self.lib_files.delete(*self.lib_files.get_children())
        files = sorted(CAPTURE_DIR.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
        for p in files:
            try:
                d = self.lib_load(p); created, n, status = d.get("created", "")[:19].replace("T", " "), len(d["bursts"]), d["_status"]
            except Exception as e:
                created, n, status = "", "", f"unreadable: {e}"[:60]
            self.lib_files.insert("", "end", iid=str(p), text=p.stem, values=(created, n, status))
        self.lib_info.set(f"{len(files)} saved captures in {CAPTURE_DIR}")
        if keep and self.lib_files.exists(str(keep)):
            self.lib_files.selection_set(str(keep))
        else:
            self.lib_path = None; self.lib_doc = None; self.lib_sel = None
            self.lib_bursts.delete(0, "end"); self.lib_draw(); self.update_buttons()

    def lib_pick_file(self, _e=None):
        sel = self.lib_files.selection()
        if not sel:
            return
        path = Path(sel[0])
        try:
            doc = self.lib_load(path)
        except Exception as e:
            self.lib_path, self.lib_doc = path, None
            self.lib_bursts.delete(0, "end"); self.say(f"cannot read {path.name}: {e}"); self.update_buttons(); return
        self.lib_path, self.lib_doc = path, doc
        self.lib_bursts.delete(0, "end")
        for i, b in enumerate(doc["bursts"]):
            p = b["pulses"]
            self.lib_bursts.insert("end", f"{i + 1:3d} {b.get('received', ''):8s} {len(p):4d}p {sum(p) / 1000:7.1f}ms {b.get('rssi') or 0:6.1f}dBm")
        self.lib_sel = 0 if doc["bursts"] else None
        if self.lib_sel is not None:
            self.lib_bursts.selection_set(0)
        self.lib_draw(); self.update_buttons()

    def lib_pick_burst(self, _e=None):
        sel = self.lib_bursts.curselection()
        self.lib_sel = sel[0] if sel else None
        self.lib_draw(); self.update_buttons()

    def lib_draw(self):
        pulses = None
        if self.lib_doc and self.lib_sel is not None and self.lib_sel < len(self.lib_doc["bursts"]):
            pulses = self.lib_doc["bursts"][self.lib_sel]["pulses"]
        self.draw_pulses(self.lib_wave, pulses, f"{self.lib_path.stem if self.lib_path else ''} · burst {(self.lib_sel or 0) + 1}",
                         "Pick a saved capture, then a burst")

    def lib_replay(self):
        if not (self.lib_doc and self.lib_doc["_compatible"] and self.lib_sel is not None):
            return
        self.transmit(self.lib_doc["bursts"][self.lib_sel]["pulses"], f"{self.lib_path.stem} burst {self.lib_sel + 1}")

    def lib_rename(self):
        if not self.lib_path:
            return
        win = tk.Toplevel(self.root); win.title("Rename capture"); win.configure(bg=BG); win.transient(self.root)
        name = tk.StringVar(value=self.lib_path.stem)
        ttk.Label(win, text="New name").pack(padx=12, pady=(12, 4), anchor="w")
        e = ttk.Entry(win, textvariable=name, width=40); e.pack(padx=12); e.focus_set(); e.select_range(0, "end")

        def done(_e=None):
            new = "".join(ch for ch in name.get().strip() if ch.isalnum() or ch in " -_.").strip(" .")
            if not new:
                return
            dst = self.lib_path.with_name(new + ".json")
            if dst.exists() and dst != self.lib_path:
                messagebox.showerror("Rename", f"{dst.name} already exists", parent=win); return
            self.lib_path.rename(dst); self.say(f"renamed {self.lib_path.name} to {dst.name}")
            self.lib_path = dst; win.destroy(); self.lib_refresh()
        e.bind("<Return>", done)
        ttk.Button(win, text="Rename", command=done).pack(pady=10)

    def lib_delete(self):
        if not self.lib_path:
            return
        if not messagebox.askyesno("Delete", f"Move {self.lib_path.name} to {CAPTURE_DIR / 'trash'}?"):
            return
        trash = CAPTURE_DIR / "trash"; trash.mkdir(exist_ok=True)
        self.lib_path.rename(trash / self.lib_path.name)
        self.say(f"moved {self.lib_path.name} to trash")
        self.lib_path = None; self.lib_refresh()

    # ----------------------------------------------------------- flipper
    def build_flipper(self, f):
        self.flip_path = None; self.flip_info = None
        self.flip_paths = []; self.flip_cache = {}; self.flip_loaded = False
        self.flip_rels = {}
        self.flip_index = load_flipper_index()
        self.flip_parsed = 0; self.flip_last_scanned = 0
        self.flip_folder_sig = None
        self.flip_shown_filter = None
        self.flip_job = None; self.flip_loading = False
        self.flip_pending = []; self.flip_total = 0; self.flip_done = 0; self.flip_keep = None
        self.flip_replay_queue = []; self.flip_replay_total = 0
        self.flip_replay_done = 0; self.flip_replay_waiting = False
        self.flip_limit = tk.IntVar(value=1000); self.flip_shown_limit = 0; self.flip_matched = 0
        bar = ttk.Frame(f); bar.pack(fill="x", pady=(0, 6))
        self.flip_btn = {}
        for key, text, cmd, style in [("refresh", "Refresh", lambda: self.flip_refresh(force=True), "TButton"),
                                      ("replay", "Replay Selected", self.flip_replay, "Danger.TButton"),
                                      ("replay_folder", "Replay Folder", self.flip_replay_folder, "Danger.TButton")]:
            b = ttk.Button(bar, text=text, command=cmd, style=style); b.pack(side="left", padx=2)
            self.flip_btn[key] = b
        self.flip_var = tk.StringVar(value=f"Flipper .sub files in {FLIPPER_DIR}")
        ttk.Label(bar, textvariable=self.flip_var, style="Sub.TLabel").pack(side="left", padx=10)
        ttk.Label(bar, text="Filter").pack(side="left", padx=(12, 2))
        self.flip_filter = tk.StringVar()
        entry = ttk.Entry(bar, textvariable=self.flip_filter, width=26)
        entry.pack(side="left"); entry.bind("<Return>", lambda _e: self.flip_refresh(force=True))
        self.flip_progress = ttk.Progressbar(bar, mode="determinate", length=140, maximum=100)
        ttk.Label(bar, text="Max rows").pack(side="left", padx=(12, 2))
        max_rows = ttk.Spinbox(bar, from_=200, to=50000, increment=200,
                               textvariable=self.flip_limit, width=7)
        max_rows.pack(side="left")
        max_rows.bind("<Return>", lambda _e: self.flip_refresh(force=True))

        top = ttk.Frame(f); top.pack(fill="both", expand=True)
        self.flip_files = ttk.Treeview(top, columns=("protocol", "freq", "levels", "status"),
                                       show="tree headings", selectmode="browse", height=9)
        self.flip_files.heading("#0", text="Flipper .sub file")
        self.flip_files.column("#0", width=430, stretch=True)
        for col, txt, w in (("protocol", "Protocol", 110), ("freq", "MHz", 80),
                            ("levels", "Levels", 70), ("status", "Replay", 220)):
            self.flip_files.heading(col, text=txt); self.flip_files.column(col, width=w, anchor="w")
        scroll = ttk.Scrollbar(top, orient="vertical", command=self.flip_files.yview)
        self.flip_files.configure(yscrollcommand=scroll.set)
        self.flip_files.pack(side="left", fill="both", expand=True)
        scroll.pack(side="left", fill="y")
        self.flip_files.bind("<<TreeviewSelect>>", self.flip_pick_file)
        self.flip_files.bind("<Return>", lambda _e: self.flip_replay())

        detail = ttk.Frame(f); detail.pack(fill="both", expand=True, pady=(6, 0))
        left = ttk.Frame(detail); left.pack(side="left", fill="both", expand=True)
        self.flip_text = tk.Text(left, bg=PANEL, fg="#9fb4c5", relief="flat", wrap="none",
                                 insertbackground=FG, height=8, font=("TkFixedFont", 9))
        self.flip_text.pack(fill="both", expand=True)
        right = ttk.Frame(detail, width=440); right.pack(side="left", fill="y", padx=(8, 0))
        self.flip_wave = tk.Canvas(right, bg=PANEL, height=180, highlightthickness=0)
        self.flip_wave.pack(fill="both", expand=True)
        self.flip_wave.bind("<Configure>", lambda _e: self.flip_draw())

    def flip_scan_paths(self):
        found, dirs = [], []
        for folder, _subdirs, files in os.walk(FLIPPER_DIR):
            try:
                stat = os.stat(folder)
            except OSError:
                continue
            rel_folder = Path(folder).relative_to(FLIPPER_DIR).as_posix()
            dirs.append((rel_folder, stat.st_mtime_ns))
            for name in files:
                if name.lower().endswith(".sub"):
                    rel = name if rel_folder == "." else rel_folder + "/" + name
                    found.append((rel, Path(folder) / name))
        found.sort(key=lambda item: item[0].lower())
        self.flip_paths = [p for _rel, p in found]
        self.flip_rels = {p: rel for rel, p in found}
        return dirs

    def flip_rel(self, path):
        return self.flip_rels.get(path, path.name)

    def flip_load(self, path, full=False):
        stat = path.stat()
        rel = self.flip_rel(path)
        row = self.flip_index.get(rel)
        cached = bool(row and row.get("mtime_ns") == stat.st_mtime_ns
                      and row.get("size") == stat.st_size)
        if cached and not full:
            return row
        info = parse_sub(path)
        row = {"mtime_ns": stat.st_mtime_ns, "size": stat.st_size,
               "protocol": info["protocol"], "freq_mhz": info["freq_mhz"],
               "preset": info["preset"], "status": info["status"],
               "note": info.get("note", ""),
               "levels": len(info["pulses"]) if info["pulses"] else 0}
        if not cached:
            self.flip_index[rel] = row
            self.flip_parsed += 1
        if full:
            return dict(row, pulses=info["pulses"])
        return row

    def flip_refresh(self, force=False):
        needle = self.flip_filter.get().strip().lower()
        limit = max(200, int(self.flip_limit.get()))
        if (not force and self.flip_loading and self.flip_shown_filter == needle
                and self.flip_shown_limit == limit):
            return
        if self.flip_job:
            self.root.after_cancel(self.flip_job); self.flip_job = None
        if not FLIPPER_DIR.is_dir():
            self.flip_var.set(f"Folder missing: {FLIPPER_DIR}")
            return
        dirs = self.flip_scan_paths()
        self.flip_loaded = True
        matched = [p for p in self.flip_paths
                   if not needle or needle in self.flip_rel(p).lower()]
        shown = matched[:limit]
        rows = []
        for p in shown:
            try:
                stat = p.stat()
                rows.append((self.flip_rel(p), stat.st_mtime_ns, stat.st_size))
            except OSError:
                pass
        signature = (len(self.flip_paths), tuple(sorted(dirs)), tuple(rows))
        if (self.flip_files.get_children() and not self.flip_loading
                and self.flip_shown_filter == needle and self.flip_shown_limit == limit
                and self.flip_folder_sig == signature):
            self.flip_var.set(f"{len(self.flip_files.get_children())} shown · no changes")
            self.update_buttons()
            return
        self.flip_folder_sig = signature
        self.flip_files.delete(*self.flip_files.get_children())
        self.flip_shown_filter = needle
        self.flip_shown_limit = limit
        self.flip_matched = len(matched)
        self.flip_parsed = 0
        self.flip_keep = self.flip_path
        self.flip_pending = list(shown); self.flip_total = len(shown); self.flip_done = 0
        self.flip_loading = True
        self.flip_progress.configure(maximum=max(1, self.flip_total), value=0)
        self.flip_progress.pack(side="left", padx=(6, 0))
        self.flip_var.set(f"Loading 0/{self.flip_total} of {self.flip_matched} matched .sub files…")
        self.flip_step()

    def flip_step(self):
        self.flip_job = None
        batch, self.flip_pending = self.flip_pending[:300], self.flip_pending[300:]
        for p in batch:
            try:
                info = self.flip_load(p)
                values = (info["protocol"], f"{info['freq_mhz']:.3f}",
                          info["levels"], info["status"])
            except Exception as e:
                values = ("", "", "", f"unreadable: {e}"[:60])
            self.flip_files.insert("", "end", iid=str(p),
                                   text=self.flip_rel(p), values=values)
        self.flip_done += len(batch)
        self.flip_progress.configure(value=self.flip_done)
        self.flip_var.set(f"Loading {self.flip_done}/{self.flip_total} · "
                          f"{self.flip_parsed} new scanned")
        if self.flip_pending:
            self.flip_job = self.root.after(5, self.flip_step)
            return
        self.flip_progress.pack_forget()
        self.flip_loading = False
        self.flip_last_scanned = self.flip_parsed
        current = set(self.flip_rels.values())
        self.flip_index = {k: v for k, v in self.flip_index.items() if k in current}
        save_flipper_index(self.flip_index)
        self.flip_var.set(f"{self.flip_done}/{self.flip_matched} shown · "
                          f"{self.flip_last_scanned} new scanned")
        if self.flip_keep and self.flip_files.exists(str(self.flip_keep)):
            self.flip_files.selection_set(str(self.flip_keep))
        else:
            self.flip_path = None; self.flip_info = None
            self.flip_text.delete("1.0", "end"); self.flip_draw()
        self.update_buttons()

    def flip_pick_file(self, _e=None):
        sel = self.flip_files.selection()
        if not sel:
            return
        path = Path(sel[0])
        try:
            info = self.flip_load(path, full=True)
            lines = path.read_text(errors="replace").splitlines()
        except Exception as e:
            self.flip_path, self.flip_info = path, None
            self.flip_text.delete("1.0", "end"); self.flip_text.insert("1.0", f"cannot read {path}: {e}")
            self.say(f"cannot read {path.name}: {e}"); self.flip_draw(); self.update_buttons(); return
        self.flip_path, self.flip_info = path, info
        body = "\n".join(lines[:200])
        if len(lines) > 200:
            body += f"\n\n… {len(lines) - 200} more lines"
        self.flip_text.delete("1.0", "end")
        header = f"{self.flip_rel(path)}\nStatus: {info['status']}"
        if info.get("note"):
            header += f"\nNote: {info['note']}"
        self.flip_text.insert("1.0", header + "\n\n" + body)
        self.flip_draw(); self.update_buttons()

    def flip_draw(self):
        pulses = self.flip_info.get("pulses") if self.flip_info else None
        label = (f"{self.flip_path.name} · {self.flip_info.get('protocol', '')}"
                 if self.flip_path and self.flip_info else "")
        status = (self.flip_info.get("status", "Pick a .sub file")
                  if self.flip_info else "Pick a .sub file")
        self.draw_pulses(self.flip_wave, pulses, label, status)

    def flip_replay(self):
        if not (self.flip_info and self.flip_info.get("pulses")
                and self.flip_info.get("status") == "ready"):
            return
        self.transmit(self.flip_info["pulses"], f"{self.flip_path.name} ({self.flip_info['protocol']})",
                      freq=self.flip_info["freq_mhz"])

    def flip_selected_path(self):
        selection = self.flip_files.selection()
        return Path(selection[0]) if selection else None

    def flip_folder_paths(self, path, replayable_only=False):
        folder = path.parent
        candidates = sorted((candidate for candidate in self.flip_paths if candidate.parent == folder),
                            key=lambda candidate: self.flip_rel(candidate).lower())
        if not replayable_only:
            return candidates
        ready = []
        for candidate in candidates:
            row = self.flip_index.get(self.flip_rel(candidate))
            if row and row.get("status") == "ready" and row.get("levels"):
                ready.append(candidate)
        return ready

    def flip_replay_folder(self):
        if self.flip_replay_queue or self.flip_replay_waiting:
            return
        if not self.ser or not self.device:
            messagebox.showinfo("Replay Folder", "Connect to the dongle first."); return
        selected = self.flip_selected_path()
        if selected is None:
            return
        paths = self.flip_folder_paths(selected)
        if not paths:
            return
        self.flip_replay_queue = list(paths)
        self.flip_replay_total = len(paths)
        self.flip_replay_done = 0
        self.say(f"replay folder {selected.parent}: {self.flip_replay_total} .sub files")
        self.update_buttons()
        self.flip_replay_next()

    def flip_replay_next(self):
        self.flip_replay_waiting = False
        while self.flip_replay_queue:
            path = self.flip_replay_queue.pop(0)
            self.flip_replay_done += 1
            rel = self.flip_rel(path)
            try:
                info = self.flip_load(path, full=True)
            except Exception as exc:
                self.say(f"skip {rel}: {exc}")
                continue
            if info.get("status") != "ready" or not info.get("pulses"):
                self.say(f"skip {rel}: {info.get('status', 'not replayable')}")
                continue
            if not valid_freq(info.get("freq_mhz", 0)):
                self.say(f"skip {rel}: unsupported frequency")
                continue
            self.flip_path = path; self.flip_info = info; self.flip_draw()
            self.flip_var.set(f"Replay folder {self.flip_replay_done}/{self.flip_replay_total}: {rel}")
            self.say(f"replay {self.flip_replay_done}/{self.flip_replay_total}: {rel} "
                     f"({info['protocol']} on {info['freq_mhz']:.3f} MHz)")
            self.flip_replay_waiting = True
            sent = self.transmit(info["pulses"], f"{path.name} ({info['protocol']})",
                                 freq=info["freq_mhz"], quiet=True)
            if not sent:
                self.flip_replay_waiting = False
                self.say(f"skip {rel}: transmit rejected")
                continue
            return
        self.flip_var.set(f"Replay folder complete: {self.flip_replay_done}/{self.flip_replay_total}")
        self.say(f"replay folder complete: {self.flip_replay_done}/{self.flip_replay_total}; "
                 f"radio back at {FREQ:.3f} MHz")
        self.update_buttons()

    def tx_result(self, m):
        ok = m.get("entered_tx") and m.get("gdo0_hiz") is not False
        what = "TX check" if m["event"] == "tx_check" else "TX"
        self.say(f"{what}: {'OK' if ok else 'FAILED'} · entered TX {m.get('entered_tx')} · GDO0 input {m.get('gdo0_hiz')} · "
                 f"{m.get('words')} levels in {m.get('elapsed_us', 0) / 1000:.1f} ms · "
                 f"loopback max error {m.get('loopback_max_err_us')} us")

    # ---------------------------------------------------------- drawing
    def draw_chart(self):
        c = self.chart; c.delete("all")
        w = max(50, c.winfo_width()); h = max(50, c.winfo_height())
        pad = 34
        if self.rx_on or (self.rssi_hist and not self.sweep):
            vals = self.rssi_hist; title = "Live RSSI at 433.92 MHz"
            xs = None
        elif self.sweep:
            xs, vals = self.sweep; title = "RSSI sweep (not a calibrated spectrum analyzer)"
        else:
            c.create_text(w / 2, h / 2, text="Connect, then Spectrum or Start RX", fill=DIM); return
        lo, hi = -110.0, -20.0
        if vals:
            lo = min(lo, min(vals)); hi = max(hi, max(vals))
        for db in range(int(lo // 10 * 10), int(hi) + 1, 10):
            y = h - pad - (db - lo) / (hi - lo) * (h - 2 * pad)
            c.create_line(pad, y, w - 8, y, fill="#1a2a38")
            c.create_text(pad - 4, y, text=str(db), fill=DIM, anchor="e", font=("TkDefaultFont", 8))
        sq = float(self.squelch.get() or -75)
        ysq = h - pad - (sq - lo) / (hi - lo) * (h - 2 * pad)
        c.create_line(pad, ysq, w - 8, ysq, fill=WARN, dash=(4, 4))
        c.create_text(w - 10, ysq - 8, text="squelch", fill=WARN, anchor="e", font=("TkDefaultFont", 8))
        c.create_text(pad, 10, text=title, fill=FG, anchor="w")
        if not vals:
            return
        n = len(vals)
        pts = []
        for i, v in enumerate(vals):
            x = pad + (i / max(1, n - 1)) * (w - pad - 8)
            pts += [x, h - pad - (v - lo) / (hi - lo) * (h - 2 * pad)]
        if len(pts) >= 4:
            c.create_line(*pts, fill=ACC, width=2)
        else:
            c.create_oval(pts[0] - 3, pts[1] - 3, pts[0] + 3, pts[1] + 3, fill=ACC, outline="")
        if xs:
            for i in range(0, n, max(1, n // 8)):
                x = pad + (i / max(1, n - 1)) * (w - pad - 8)
                c.create_text(x, h - pad + 12, text=f"{xs[i]:.2f}", fill=DIM, font=("TkDefaultFont", 8))
            k = max(range(n), key=lambda i: vals[i])
            c.create_text(w - 10, 10, text=f"peak {vals[k]:.1f} dBm @ {xs[k]:.3f} MHz", fill=FG, anchor="e")
        else:
            c.create_text(w - 10, 10, text=f"now {vals[-1]:.1f} dBm", fill=FG, anchor="e")

    def draw_wave(self):
        items = self.current()
        p = items[self.selected]["pulses"] if self.selected is not None and self.selected < len(items) else None
        self.draw_pulses(self.wave, p, f"burst {(self.selected or 0) + 1}", "Received bursts appear here (mark = high)")

    def draw_pulses(self, c, p, label, empty):
        c.delete("all")
        w = max(50, c.winfo_width()); h = max(50, c.winfo_height())
        if not p:
            c.create_text(w / 2, h / 2, text=empty, fill=DIM); return
        total = sum(p) or 1
        x0, x1, yh, yl = 10, w - 10, 40, h - 30
        pts = [x0, yl]; t = 0
        for i, d in enumerate(p):
            y = yh if i % 2 == 0 else yl
            xa = x0 + t / total * (x1 - x0); t += d; xb = x0 + t / total * (x1 - x0)
            pts += [xa, y, xb, y]
        pts += [x1, yl]
        c.create_line(*pts, fill=OK, width=1)
        marks = sorted(p[0::2]); spaces = sorted(p[1::2])
        med = lambda a: a[len(a) // 2] if a else 0
        c.create_text(10, 12, anchor="w", fill=FG,
                      text=f"{label}: {len(p)} levels · {total / 1000:.1f} ms · "
                           f"mark min/med/max {marks[0] if marks else 0}/{med(marks)}/{marks[-1] if marks else 0} us · "
                           f"space min/med/max {spaces[0] if spaces else 0}/{med(spaces)}/{spaces[-1] if spaces else 0} us")

    def on_close(self):
        try:
            if self.ser:
                self.write({"cmd": "stop"}); time.sleep(0.2)
        finally:
            self.disconnect(); self.root.destroy()

    def run(self):
        self.root.mainloop()


if __name__ == "__main__":
    App(tk.Tk()).run()
