"""CC1101 command service for the RP2040 dongle (MicroPython 1.29).

Not auto-started. The host starts it with:
    mpremote connect id:<serial> exec 'import cc1101_service'
and then talks newline-delimited JSON over the USB serial port.

RX: GDO0 (GP2) carries the CC1101's demodulated OOK data. PIO state
machine 0 times every level in 1 us units and DMA copies the results into
a ring buffer, so no edges are lost while Python is busy. A viper routine
turns the stream into bursts (mark/space durations in microseconds).

TX: PIO state machine 1 replays mark/space durations on GP2, which the
CC1101 uses as its TX data input in asynchronous serial mode. RX state
machine 0 keeps timing the same pin during TX, as a loopback check of
what was actually driven.

Never use sys.stdout.flush() here: it is unsupported on this build.
"""
import sys, time, uselect, ujson, rp2, uctypes, micropython
from array import array
from machine import Pin
import cc1101_driver as drv

FW_VERSION = "2.2.0"
RING_WORDS = 2048            # 8 KiB DMA ring, must be a power of two
RING_BITS = 13               # log2(RING_WORDS * 4)
MASK = RING_WORDS - 1
COUNT0 = 0x7FFFFFFF
PIO0_RXF0 = 0x50200020       # PIO0 SM0 RX FIFO
DREQ_PIO0_RX0 = 4
MAX_PULSES = 1024
MAX_TX_WORDS = 8192
MAX_TX_US = 4_000_000


def valid_freq(f):
    return (300 <= f <= 348) or (387 <= f <= 464) or (779 <= f <= 928)


def out(x):
    print(ujson.dumps(x))


# Times each level of GP2. High levels are pushed as ~count (bit 31 set),
# low levels as count (bit 31 clear). Both loops take 2 cycles per count,
# so at 2 MHz one count is 1 us.
@rp2.asm_pio()
def rx_prog():
    wrap_target()
    mov(x, invert(null))
    label("hi")
    jmp(pin, "hi_cont")
    jmp("hi_done")
    label("hi_cont")
    jmp(x_dec, "hi")
    label("hi_done")
    mov(isr, x)
    push(noblock)
    mov(x, invert(null))
    label("lo")
    jmp(pin, "lo_done")
    jmp(x_dec, "lo")
    label("lo_done")
    mov(isr, invert(x))
    push(noblock)
    wrap()


# Each 32-bit word is (duration_us - 4); words alternate mark, space.
# At 1 MHz the loop takes 1 cycle per count plus 4 cycles overhead.
@rp2.asm_pio(set_init=rp2.PIO.OUT_LOW)
def tx_prog():
    wrap_target()
    pull(block)
    set(pins, 1)
    mov(x, osr)
    label("h")
    jmp(x_dec, "h")
    pull(block)
    set(pins, 0)
    mov(x, osr)
    label("l")
    jmp(x_dec, "l")
    wrap()


# st: 0 out_len, 1 level (-1 none), 2 level duration, 3 min_us,
#     4 gap_us, 5 max pulses, 6 ready flag
@micropython.viper
def _feed(ring: ptr32, start: int, n: int, outp: ptr32, st: ptr32) -> int:
    olen = st[0]
    lvl = st[1]
    dur = st[2]
    minus = st[3]
    gap = st[4]
    maxl = st[5]
    ready = 0
    i = 0
    while i < n:
        v = ring[(start + i) & 2047]
        i += 1
        if v < 0:
            L = 1
            d = -1 - v
        else:
            L = 0
            d = v
        if d <= 0:
            continue
        if d < minus or L == lvl:
            dur += d          # glitch or same level: extend current level
            continue
        if lvl == 1:
            if dur > 100000:
                olen = 0      # stale or stuck mark (>100 ms): not a signal
            else:
                outp[olen] = dur
                olen += 1
        elif lvl == 0:
            if dur >= gap:
                if olen > 0:
                    ready = 1
            elif olen > 0:
                outp[olen] = dur
                olen += 1
        lvl = L
        dur = d
        if olen >= maxl:
            ready = 2
        if ready:
            break
    st[0] = olen
    st[1] = lvl
    st[2] = dur
    st[6] = ready
    return i


class Radio:
    def __init__(self):
        self.r = drv.CC1101()
        self.part, self.ver = self.r.configure_ook(433.92)
        self.sm = rp2.StateMachine(0, rx_prog, freq=2_000_000,
                                   jmp_pin=Pin(2), in_base=Pin(2))
        self._raw = bytearray(RING_WORDS * 8)
        a = uctypes.addressof(self._raw)
        self.ring = (a + RING_WORDS * 4 - 1) & ~(RING_WORDS * 4 - 1)
        self.dma = rp2.DMA()
        self.ctrl = self.dma.pack_ctrl(size=2, inc_read=False, inc_write=True,
                                       treq_sel=DREQ_PIO0_RX0,
                                       ring_size=RING_BITS, ring_sel=True)
        self.outbuf = array('i', bytearray(MAX_PULSES * 4))
        self.st = array('i', [0, -1, 0, 60, 8000, MAX_PULSES, 0, 0])
        self.rx_active = False
        self.min_pulses = 16
        self.squelch = -75.0
        self.max_rssi = -200.0
        self.rd = 0
        self.last_data = time.ticks_ms()
        self.edges = 0
        self.dropped = 0
        self.overruns = 0
        self.bursts = 0
        self.capturing = False

    # ---- capture plumbing ------------------------------------------
    def _written(self):
        return COUNT0 - self.dma.count

    def cap_start(self):
        self.sm.active(0)
        self.dma.active(0)
        while self.sm.rx_fifo():
            self.sm.get()
        self.dma.config(read=PIO0_RXF0, write=self.ring, count=COUNT0,
                        ctrl=self.ctrl, trigger=True)
        self.sm.restart()
        self.sm.active(1)
        self.rd = 0
        self.reset_burst()
        self.capturing = True

    def cap_stop(self):
        self.sm.active(0)
        self.dma.active(0)
        self.capturing = False

    def reset_burst(self):
        self.st[0] = 0
        self.st[1] = -1
        self.st[2] = 0
        self.st[6] = 0
        self.max_rssi = -200.0

    def skip_to_now(self):
        self.rd = self._written()
        self.reset_burst()

    def ring_word(self, idx):
        return uctypes.bytearray_at(self.ring + (idx & MASK) * 4, 4)

    def _emit(self, n):
        rssi = self.max_rssi
        if n >= self.min_pulses and rssi >= self.squelch:
            self.bursts += 1
            out({'event': 'burst', 't': time.ticks_ms(), 'rssi': rssi,
                 'n': n, 'pulses': list(self.outbuf[:n])})
        else:
            self.dropped += 1
        self.st[0] = 0
        self.max_rssi = -200.0

    def service(self):
        w = self._written()
        n = w - self.rd
        if n > RING_WORDS - 64:
            self.overruns += 1
            self.rd = w
            self.reset_burst()
            return
        st = self.st
        if n > 0:
            self.edges += n
            self.last_data = time.ticks_ms()
            v = self.r.rssi()
            if v > self.max_rssi:
                self.max_rssi = v
            while n > 0:
                k = _feed(self.ring, self.rd & MASK, n, self.outbuf, st)
                self.rd += k
                n -= k
                if st[6]:
                    st[6] = 0
                    self._emit(st[0])
        elif st[0] > 0 and time.ticks_diff(time.ticks_ms(), self.last_data) > st[4] // 1000 + 2:
            # Signal went quiet: close the burst with its final mark.
            if st[1] == 1 and st[0] < MAX_PULSES:
                self.outbuf[st[0]] = st[2]
                st[0] += 1
            self._emit(st[0])
            st[1] = 0
            st[2] = st[4]

    # ---- commands -----------------------------------------------------
    def set_freq(self, m):
        f = float(m.get('freq', 433.92))
        if not valid_freq(f):
            raise ValueError('frequency outside CC1101 bands')
        was_rx = self.rx_active
        self.r.idle()
        self.r.set_freq(f)
        if was_rx:
            self.r.rx()
            self.skip_to_now()
        out({'event': 'freq', 'freq': f})

    def info(self):
        out({'event': 'info', 'model': 'RP2040+CC1101', 'fw': FW_VERSION,
             'profile': drv.PROFILE_ID, 'freq': self.r.freq_mhz,
             'partnum': self.part, 'version': self.ver,
             'state': self.r.state(), 'protocol': 2})

    def rx_start(self, m):
        f = float(m.get('freq', 433.92))
        if not valid_freq(f):
            raise ValueError('frequency outside CC1101 bands')
        self.squelch = float(m.get('squelch', self.squelch))
        self.min_pulses = int(m.get('min_pulses', self.min_pulses))
        self.st[3] = int(m.get('min_us', self.st[3]))
        self.st[4] = int(m.get('gap_us', self.st[4]))
        self.r.idle()
        # Optional receiver tuning for bench work: [[addr, value], ...]
        # limited to modem/AGC/front-end registers (never PA or GDO0).
        for a, v in m.get('regs', []):
            if a not in (0x03, 0x0B, 0x10, 0x11, 0x12, 0x13, 0x14, 0x19, 0x1A,
                         0x1B, 0x1C, 0x1D, 0x21):
                raise ValueError('register 0x%02x not tunable' % a)
            self.r.write(a, v)
        self.r.set_freq(f)
        ok = self.r.rx()
        if not self.capturing:
            self.cap_start()
        self.skip_to_now()
        self.rx_active = True
        self.edges = self.dropped = self.overruns = self.bursts = 0
        out({'event': 'rx_started', 'freq': f, 'in_rx': ok,
             'profile': drv.PROFILE_ID, 'squelch': self.squelch,
             'min_pulses': self.min_pulses, 'min_us': self.st[3],
             'gap_us': self.st[4]})

    def stop(self):
        self.rx_active = False
        self.cap_stop()
        self.r.idle()
        out({'event': 'stopped'})

    def status(self):
        out({'event': 'status', 'rssi': self.r.rssi(), 'state': self.r.state(),
             'edges': self.edges, 'bursts': self.bursts,
             'dropped': self.dropped, 'overruns': self.overruns,
             'gdo2_cs': self.r.gdo2.value()})

    def sweep(self, m):
        start = float(m['start'])
        stop = float(m['stop'])
        step = max(0.01, float(m.get('step', 0.05)))
        if start < 432.0 or stop > 436.0 or stop < start:
            raise ValueError('sweep limited to 432-436 MHz')
        freqs = []
        vals = []
        f = start
        while f <= stop + 1e-6:
            self.r.strobe(drv.SIDLE)
            self.r.wait_state(drv.MARC_IDLE)
            self.r.set_freq(f)
            self.r.strobe(drv.SRX)       # autocal on IDLE->RX
            self.r.wait_state(drv.MARC_RX, 10)
            time.sleep_us(600)
            v = max(self.r.rssi(), self.r.rssi(), self.r.rssi())
            freqs.append(round(f, 3))
            vals.append(v)
            f += step
        rxf = float(m.get('rx_freq', 433.92))
        self.r.idle()
        self.r.set_freq(rxf)
        if self.rx_active:
            self.r.rx()
            self.skip_to_now()
        out({'event': 'sweep', 'freqs': freqs, 'rssi': vals})

    def _release_gdo0(self, sm1):
        sm1.active(0)
        sm1.exec('set(pindirs, 0)')
        Pin(2, Pin.IN)

    def _loopback(self, start_idx, end_idx, limit):
        got = []
        i = start_idx
        while i < end_idx and len(got) < limit:
            b = self.ring_word(i)
            v = b[0] | b[1] << 8 | b[2] << 16 | b[3] << 24
            i += 1
            if v & 0x80000000:
                got.append(0xFFFFFFFF - v)
            else:
                got.append(-v)
        return got

    def transmit(self, m, dry=False):
        """dry=True keeps PATABLE at 0x00 so nothing is radiated."""
        pulses = [int(x) for x in m.get('pulses', [])]
        repeat = max(1, min(20, int(m.get('repeat', 1))))
        gap = max(1000, min(100000, int(m.get('gap_us', 10000))))
        power = int(m.get('power_dbm', 0))
        if m.get('profile', drv.PROFILE_ID) != drv.PROFILE_ID:
            raise ValueError('capture profile does not match firmware profile')
        f = float(m.get('freq', 433.92))
        if not valid_freq(f):
            raise ValueError('frequency outside CC1101 bands')
        restore = m.get('restore_freq')
        restore = float(restore) if restore is not None else None
        if restore is not None and not valid_freq(restore):
            raise ValueError('restore frequency outside CC1101 bands')
        if power not in drv.POWER_TABLE:
            raise ValueError('power_dbm must be one of %s' % sorted(drv.POWER_TABLE))
        if not pulses:
            raise ValueError('no pulses')
        pulses = [max(10, min(100000, abs(p))) for p in pulses]
        if len(pulses) % 2:
            pulses.append(gap)       # always end on a space
        else:
            pulses[-1] = max(pulses[-1], gap)
        words = len(pulses) * repeat
        total = sum(pulses) * repeat
        if words > MAX_TX_WORDS or total > MAX_TX_US:
            raise ValueError('capture too long for TX (%d words, %d us)' % (words, total))
        buf = array('I', [p - 4 for p in pulses] * repeat)

        was_rx = self.rx_active
        r = self.r
        r.idle()
        r.set_freq(f)
        r.set_patable(0x00 if dry else drv.POWER_TABLE[power])
        gdo = Pin(2, Pin.IN, Pin.PULL_DOWN)   # hold data low while entering TX
        if not self.capturing:
            self.cap_start()
        result = {'event': 'tx_check' if dry else 'tx_done', 'dry': dry,
                  'words': words, 'duration_us': total, 'repeat': repeat}
        sm1 = None
        try:
            r.strobe(drv.STX)
            entered = r.wait_state(drv.MARC_TX, 20)
            result['entered_tx'] = entered
            if not entered:
                raise OSError('CC1101 did not enter TX (state %d)' % r.state())
            # GDO0 must be an input of the CC1101 in TX, i.e. follow our pulls.
            time.sleep_us(50)
            pd = gdo.value()
            gdo.init(Pin.IN, Pin.PULL_UP)
            time.sleep_us(50)
            pu = gdo.value() if dry else 1
            gdo.init(Pin.IN, Pin.PULL_DOWN)
            time.sleep_us(50)
            result['gdo0_hiz'] = (pd == 0 and pu == 1)
            if pd != 0:
                raise OSError('GDO0 is driven high by the CC1101 in TX; not driving it')
            mark = self._written()
            sm1 = rp2.StateMachine(1, tx_prog, freq=1_000_000, set_base=Pin(2))
            sm1.active(1)
            t0 = time.ticks_us()
            sm1.put(buf)
            while sm1.tx_fifo():
                pass
            time.sleep_us(pulses[-1] + 100)
            result['elapsed_us'] = time.ticks_diff(time.ticks_us(), t0)
            result['state_after'] = r.state()
            end = self._written()
            got = self._loopback(mark, end, min(len(pulses), 400))
            # Drop leading/trailing idle levels before comparing.
            while got and got[0] <= 0:
                got.pop(0)
            want = pulses[:len(got)]
            n = min(len(want), len(got))
            errs = [abs(abs(got[i]) - want[i]) for i in range(n - 1)]
            result['loopback_pulses'] = n
            result['loopback_max_err_us'] = max(errs) if errs else None
        finally:
            if sm1:
                self._release_gdo0(sm1)
            r.idle()
            if restore is not None:
                r.set_freq(restore)
            r.set_patable(0x00)
            Pin(2, Pin.IN)
            if was_rx:
                r.rx()
                self.skip_to_now()
            else:
                self.cap_stop()
        out(result)


def handle(radio, m):
    c = m.get('cmd')
    if c == 'info':
        radio.info()
    elif c == 'stop':
        radio.stop()
    elif c == 'rx_start':
        radio.rx_start(m)
    elif c == 'status':
        radio.status()
    elif c == 'set_freq':
        radio.set_freq(m)
    elif c == 'sweep':
        radio.sweep(m)
    elif c == 'tx_check':
        radio.transmit({'pulses': m.get('pulses') or [500, 500] * 20,
                        'repeat': 1, 'gap_us': 2000}, dry=True)
    elif c == 'tx':
        radio.transmit(m, dry=False)
    else:
        out({'event': 'error', 'message': 'unknown command %s' % c})


def run():
    radio = None
    try:
        radio = Radio()
        out({'event': 'ready', 'fw': FW_VERSION, 'profile': drv.PROFILE_ID})
        poll = uselect.poll()
        poll.register(sys.stdin, uselect.POLLIN)
        last_status = time.ticks_ms()
        while True:
            if poll.poll(0 if radio.rx_active else 20):
                line = sys.stdin.readline()
                if line and line.strip():
                    try:
                        handle(radio, ujson.loads(line))
                    except Exception as e:
                        out({'event': 'error', 'message': str(e)})
            if radio.rx_active:
                radio.service()
                if time.ticks_diff(time.ticks_ms(), last_status) > 250:
                    last_status = time.ticks_ms()
                    radio.status()
    except Exception as e:
        out({'event': 'fatal', 'message': str(e)})
    finally:
        if radio:
            try:
                radio.cap_stop()
                radio.dma.close()
                radio.r.idle()
                radio.r.set_patable(0x00)
            except Exception:
                pass
        Pin(2, Pin.IN)


run()
