"""CC1101 driver for the RP2040-Zero dongle (MicroPython).

Wiring: SCK GP6, MOSI GP7, MISO/GDO1 GP4, CSN GP5, GDO0 GP2, GDO2 GP3.
SPI0, mode 0, 100 kHz.

One radio profile is implemented: PROFILE_ID, 433.92 MHz OOK in
asynchronous serial mode. In RX the demodulated data comes out on GDO0
(IOCFG0 = 0x0D) and carrier sense on GDO2 (IOCFG2 = 0x0E). In TX the
CC1101 reads the data to transmit from GDO0, which the MCU then drives.
"""
from machine import Pin, SPI
import time

PROFILE_ID = "ook433-async-v1"
XTAL_HZ = 26_000_000

# Strobes
SRES, SCAL, SRX, STX, SIDLE, SFRX, SFTX, SNOP = 0x30, 0x33, 0x34, 0x35, 0x36, 0x3A, 0x3B, 0x3D
# Status registers (read with burst bit)
PARTNUM, VERSION, RSSI, MARCSTATE = 0x30, 0x31, 0x34, 0x35
PATABLE = 0x3E

MARC_IDLE, MARC_RX, MARC_TX = 0x01, 0x0D, 0x13

# 433.92 MHz OOK, async serial, 650 kHz RX bandwidth, 26 MHz crystal.
# Modem/AGC values were chosen by A/B test against a fixed-code remote on
# 2026-12-04: this set gave repeat-to-repeat level jitter of ~75 us (sd)
# versus ~190 us for the narrower 325 kHz / 33 dB AGC set.
OOK433 = (
    (0x00, 0x0E),  # IOCFG2   GDO2 = carrier sense
    (0x01, 0x2E),  # IOCFG1   GDO1 = high-Z (shared with MISO)
    (0x02, 0x0D),  # IOCFG0   GDO0 = async serial data out (RX)
    (0x03, 0x07),  # FIFOTHR
    (0x07, 0x00),  # PKTCTRL1
    (0x08, 0x32),  # PKTCTRL0 async serial mode, infinite length
    (0x0B, 0x06),  # FSCTRL1  IF
    (0x0C, 0x00),  # FSCTRL0
    (0x10, 0x17),  # MDMCFG4  RX BW 650 kHz, DRATE_E 7
    (0x11, 0x32),  # MDMCFG3  ~3.8 kBaud (demodulator reference only)
    (0x12, 0x30),  # MDMCFG2  ASK/OOK, no preamble/sync
    (0x13, 0x00),  # MDMCFG1
    (0x14, 0x00),  # MDMCFG0
    (0x15, 0x47),  # DEVIATN  (unused for OOK)
    (0x16, 0x07),  # MCSM2
    (0x17, 0x30),  # MCSM1    stay IDLE after RX/TX
    (0x18, 0x18),  # MCSM0    autocal IDLE->RX/TX
    (0x19, 0x18),  # FOCCFG   no frequency offset compensation (OOK)
    (0x1A, 0x6C),  # BSCFG
    (0x1B, 0x07),  # AGCCTRL2 MAGN_TARGET 42 dB
    (0x1C, 0x00),  # AGCCTRL1
    (0x1D, 0x91),  # AGCCTRL0 8 dB OOK decision boundary
    (0x20, 0xFB),  # WORCTRL
    (0x21, 0xB6),  # FREND1
    (0x22, 0x11),  # FREND0   OOK: PATABLE[0]=off, PATABLE[1]=on
    (0x23, 0xE9),  # FSCAL3
    (0x24, 0x2A),  # FSCAL2
    (0x25, 0x00),  # FSCAL1
    (0x26, 0x1F),  # FSCAL0
    (0x29, 0x59),  # FSTEST
    (0x2C, 0x81),  # TEST2
    (0x2D, 0x35),  # TEST1
    (0x2E, 0x09),  # TEST0
)

# Rough output power for PATABLE[1] at 433 MHz (from TI tables).
POWER_TABLE = {-10: 0x34, 0: 0x60, 5: 0x84, 7: 0xC8, 10: 0xC0}


def rssi_dbm(raw):
    if raw >= 128:
        raw -= 256
    return raw / 2 - 74


class CC1101:
    def __init__(self):
        self.cs = Pin(5, Pin.OUT, value=1)
        self.miso = Pin(4, Pin.IN)
        self.spi = SPI(0, baudrate=100_000, polarity=0, phase=0,
                       sck=Pin(6), mosi=Pin(7), miso=Pin(4))
        self.gdo0 = Pin(2, Pin.IN)
        self.gdo2 = Pin(3, Pin.IN)
        self.freq_mhz = 433.92
        self._b2 = bytearray(2)

    # ---- low level -------------------------------------------------
    def _ready(self):
        t = time.ticks_ms()
        while self.miso.value():
            if time.ticks_diff(time.ticks_ms(), t) > 100:
                self.cs(1)
                raise OSError("CC1101 not ready (MISO high)")

    def strobe(self, c):
        self.cs(0)
        try:
            self._ready()
            self.spi.write(bytes([c]))
        finally:
            self.cs(1)

    def write(self, a, v):
        self.cs(0)
        try:
            self._ready()
            self.spi.write(bytes([a & 0x3F, v & 0xFF]))
        finally:
            self.cs(1)

    def read(self, a, status=False):
        self.cs(0)
        try:
            self._ready()
            self.spi.write_readinto(bytes([a | (0xC0 if status else 0x80), 0]), self._b2)
            return self._b2[1]
        finally:
            self.cs(1)

    def write_burst(self, a, data):
        self.cs(0)
        try:
            self._ready()
            self.spi.write(bytes([a | 0x40]) + bytes(data))
        finally:
            self.cs(1)

    def read_burst(self, a, n):
        self.cs(0)
        try:
            self._ready()
            self.spi.write(bytes([a | 0xC0]))
            return self.spi.read(n, 0)
        finally:
            self.cs(1)

    # ---- chip control ---------------------------------------------
    def reset(self):
        self.cs(1); time.sleep_ms(1)
        self.cs(0); time.sleep_us(10)
        self.cs(1); time.sleep_us(50)
        self.strobe(SRES)
        time.sleep_ms(5)

    def ident(self):
        return self.read(PARTNUM, True), self.read(VERSION, True)

    def state(self):
        return self.read(MARCSTATE, True) & 0x1F

    def wait_state(self, want, ms=50):
        t = time.ticks_ms()
        while time.ticks_diff(time.ticks_ms(), t) < ms:
            if self.state() == want:
                return True
        return False

    def idle(self):
        self.strobe(SIDLE)
        return self.wait_state(MARC_IDLE)

    def set_freq(self, mhz):
        f = int(mhz * 1_000_000 * 65536 / XTAL_HZ + 0.5)
        self.write(0x0D, (f >> 16) & 0xFF)
        self.write(0x0E, (f >> 8) & 0xFF)
        self.write(0x0F, f & 0xFF)
        self.freq_mhz = mhz

    def set_patable(self, on_value):
        self.write_burst(PATABLE, (0x00, on_value, 0, 0, 0, 0, 0, 0))

    def configure_ook(self, mhz=433.92):
        self.reset()
        part, ver = self.ident()
        if part != 0x00 or ver in (0x00, 0xFF):
            raise OSError("unexpected CC1101 id %02x/%02x" % (part, ver))
        for a, v in OOK433:
            self.write(a, v)
        bad = [a for a, v in OOK433 if self.read(a) != v]
        if bad:
            raise OSError("register verify failed at %s" % bad)
        self.set_patable(0x00)  # no output power until a TX explicitly sets it
        self.set_freq(mhz)
        self.idle()
        self.strobe(SCAL)
        if not self.wait_state(MARC_IDLE, 100):
            raise OSError("calibration did not return to IDLE")
        return part, ver

    def rx(self):
        self.strobe(SIDLE)
        self.wait_state(MARC_IDLE)
        self.strobe(SFRX)
        self.strobe(SRX)
        return self.wait_state(MARC_RX, 20)

    def rssi(self):
        return rssi_dbm(self.read(RSSI, True))
