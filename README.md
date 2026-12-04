# uConsole CC1101 Monitor

Tkinter app for the RP2040-Zero + CC1101 (433M v2.0) dongle on a ClockworkPi
uConsole. One radio profile: **`ook433-async-v1`**, 433.92 MHz OOK, 650 kHz
RX bandwidth (AGC target 42 dB, no frequency offset compensation), CC1101 asynchronous serial mode.

## What it does

- **Connect**: checks the firmware files on the dongle (SHA-256) and copies
  them if they differ, starts the service with
  `mpremote connect id:53032847492b701c exec 'import cc1101_service'`
  (the call times out on purpose because the service never returns), then
  opens `/dev/serial/by-id/usb-MicroPython_Board_in_FS_mode_53032847492b701c-if00`.
- **Spectrum**: RSSI sweep 432.92–434.92 MHz, retuning and recalibrating per
  step. It is an RSSI scan, not a calibrated spectrum analyzer.
- **Start RX / Stop**: live RSSI plus raw pulse bursts. GDO0 (GP2) carries the
  demodulated data; PIO state machine 0 times every level in 1 µs units and
  DMA streams it to a ring buffer, so edges are not lost while Python works.
  A burst ends after 8 ms of silence and is shown only if it has at least
  *Min pulses* levels and its peak RSSI is above *Squelch*.
- **Record / Save / Open**: Record collects bursts; Save writes JSON to
  `~/CC1101-Captures/`. Open only accepts captures made with the same profile
  and frequency.
- **TX check**: enters TX with the PA table set to 0x00 (nothing radiated),
  confirms GDO0 is an input of the CC1101 in TX, and loops the PIO output back
  into the capture state machine to measure timing error.
- **Replay**: transmits the selected burst (mark/space µs) immediately at the
  chosen frequency, power and repeat count. The **TX freq MHz** field defaults
  to 433.92; it is reset to 433.92 after every replay and the dongle is retuned
  to the default when the transmission finishes.

- **Library tab**: lists the saved captures in `~/CC1101-Captures/`, previews
  each burst, and replays a selected burst (press **Enter** or use the button).
  Only captures with this exact profile and frequency
  can be replayed. Rename works in place; Delete moves the file to
  `~/CC1101-Captures/trash/`.

- **Flipper tab**: lists `.sub` files from `~/Flipper-Subs/` (recursively),
  shows their metadata/raw text and waveform, and replays supported files with
  **Enter** or **Replay Selected**. **Replay Folder** replays every `.sub` file
  in the highlighted file's folder, in filename order, skipping files that are
  not replayable and logging each skip. Drop or SFTP files into that folder and press
  **Refresh**; a progress bar shows loading. **Max rows** defaults to 1000 so
  the tab opens quickly; raise it or use **Filter** to find other files. The
  first scan builds `flipper-sub-index.json` in the app directory; later
  refreshes only parse new or modified files, and an unchanged folder skips
  rebuilding the list. The cache version changed for expanded protocol support,
  so the first refresh after upgrading re-scans once. The seeded collection is organized by the upstream
  category/device folders, with the UberGuidoZ collection under `UberGuidoZ/`.

Use **Ctrl+1/2/3** to switch between Live, Library and Flipper. The **Spectrum**
button always brings the Live tab forward before sweeping. The log pane at the
bottom is larger and shows recent activity.

Replayable files are `Protocol: RAW` with an OOK preset (`Ook650Async` or
`Ook270Async`), or key-based `Princeton`, `GateTX`, `Holtek`, `Holtek_HT12X`,
`Intertechno_V3`, `KeeLoq`, `MegaCode`, `CAME`, `Nice FLO` and `SMC5326` files
with an OOK preset. Frequency is taken from the file and may be anywhere in the
CC1101 bands (300–348, 387–464 or 779–928 MHz); the radio returns to 433.92 MHz
after replay. The first positive `RAW_Data` level is treated as the first mark;
leading low/space time is omitted because radios idle low. OOK270 captures are
replayed through the fixed OOK650 profile. Key-based protocols are synthesized
into OOK pulse trains using Flipper's timings, with file `TE` used when
present. CAME keys of any bit count are synthesized from the bit pattern.
KeeLoq frames are replayed verbatim, so a captured rolling code may no longer
be accepted by the receiver. FSK/custom presets, `Security+ 2.0`, `CAME TWEE`,
`BinRAW` and weather-sensor protocols remain view-only, marked not replayable
in the **Replay** column, as are frequencies outside those bands.
All transmissions stay within the firmware's 8192-level / 4-second limits;
repeats are reduced automatically if needed.

## Files

- `app.py` – GUI.
- `firmware/cc1101_driver.py` – CC1101 SPI driver and register profile.
- `firmware/cc1101_service.py` – JSON command service (not auto-started).
- `firmware/boot.py` – minimal: only drives CSN (GP5) high.
- `tools/bench.py` – headless tests: `info`, `sweep`, `rx SECONDS`, `txcheck`.

The dongle must **not** have a `main.py`: an auto-starting service caused
unstable USB before. The app warns if one exists.

## Serial protocol (one JSON object per line)

Host → dongle: `info`, `set_freq {freq}`, `sweep {start, stop, step, rx_freq}`,
`rx_start {freq, squelch, min_pulses, min_us, gap_us}`, `status`, `stop`,
`tx_check`, `tx {freq, profile, pulses, repeat, gap_us, power_dbm, restore_freq}`.

Dongle → host: `ready`, `info`, `freq {freq}`, `sweep {freqs, rssi}`, `rx_started`,
`status {rssi, edges, bursts, dropped, overruns}` (every 250 ms in RX),
`burst {t, rssi, n, pulses}`, `tx_check` / `tx_done`, `stopped`, `error`.

## Run on the uConsole

```sh
cd ~/cc1101-app
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
python3 app.py
```
