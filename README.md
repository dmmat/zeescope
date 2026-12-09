<p align="center">
  <img src="zeescope/io.github.zeescope.svg" width="96" alt="">
</p>
<h1 align="center">ZeeScope</h1>
<p align="center">
  A native GNOME companion app for the <b>Zeeweii DSO3D12</b> handheld oscilloscope running <a href="https://github.com/taligentx/ZeeTweak">ZeeTweak</a> firmware.<br>
  Live waveforms, screen mirror, saved-waveform library and multimeter — over the scope's own USB cable.
</p>
<p align="center">
  <b>English</b> · <a href="README.uk.md">Українська</a>
</p>

![ZeeScope showing a live capture with measurement cursors](docs/scope.png)

## What it does

| | |
|---|---|
| **Live scope** | Pulls the full acquisition record from the FPGA (tens of thousands of samples, not the 300-pixel screen trace) and redraws it continuously. Phosphor-style density rendering or a clean median line with a noise envelope. |
| **Measurements** | Frequency, period, peak-to-peak, amplitude, RMS, average, max, min and duty for both channels, exactly as the scope computes them. |
| **Cursors** | Click or drag on the plot to place cursors **A** and **B**: time and voltage per channel, Δt, ΔV and 1/Δt. Right-click clears them. Hovering shows a live readout. |
| **Saved waveforms** | One click downloads every screenshot stored in the scope's memory and lists it next to the captures saved on your computer, with thumbnails. Open any of them with the same view, measurements and cursors. |
| **Screen mirror** | A pixel-exact live copy of the scope's LCD — works in every mode, including the signal generator and menus. |
| **Multimeter** | When the scope's DMM is in full-screen mode, shows the reading in large digits with min / max / average, a rolling chart and CSV logging. |
| **Export** | High-resolution PNG reports, CSV with every sample, PNG screenshots of the LCD. |
| **Languages** | English and Ukrainian (follows the system language, switchable in the menu). |

<table>
  <tr>
    <td><img src="docs/saved.png" alt="Saved waveforms library"></td>
    <td><img src="docs/lcd.png" alt="Screen mirror"></td>
  </tr>
  <tr>
    <td align="center"><i>Saved waveforms from the scope and from disk</i></td>
    <td align="center"><i>Mirror of the scope's screen</i></td>
  </tr>
</table>

## Requirements

- **Zeeweii DSO3D12** flashed with **ZeeTweak 5.x**. The stock firmware does not speak the protocol ZeeScope uses.
  Get the firmware and flashing instructions from the [ZeeTweak project](https://github.com/taligentx/ZeeTweak).
  Developed and tested on a DSO3D12 (hardware revision III) with ZeeTweak 5.0.
- **Linux** with GTK 4 and **libadwaita 1.8 or newer** (GNOME 49+).
- Python 3 with PyGObject, pycairo, NumPy, Matplotlib, Pillow, pyserial and pyusb, plus libusb 1.0.
  The installer can install all of these for you.

## Install

```bash
git clone https://github.com/dmmat/zeescope.git
cd zeescope
./install.sh --deps --udev
```

| Command | What it does |
|---|---|
| `./install.sh` | Installs the app for the current user (`~/.local/share/zeescope`), a menu entry and a `zeescope` launcher. No root needed. |
| `./install.sh --deps` | Also installs the system packages with `pacman`, `apt`, `dnf` or `zypper` (asks for sudo). |
| `./install.sh --udev` | Also installs a udev rule so you can use the scope's USB adapter without root (asks for sudo). Re-plug the cable afterwards. |
| `./install.sh --uninstall` | Removes the app. Your captures and settings stay. |

To update, `git pull` and run `./install.sh` again.

You can also run it straight from the checkout without installing: `python3 zeescope/zeescope.py`.

## Using it

1. Connect the scope with its USB cable and switch it on. ZeeScope finds it by itself — the dot in the top-left corner turns green.
2. **Scope** — press **Live** for continuous capture or **Capture** for a single one. Drag on the plot to measure with cursors.
3. **Screen** — a live copy of the scope's display.
4. **Saved** — press **Read from scope** to fetch everything stored in the scope's memory. Screenshots you open on the scope itself also land here automatically.
5. **Multimeter** — open the DMM on the scope in full-screen mode; ZeeScope switches over on its own.

Link speed (1 / 1.5 / 2 Mbaud), the live refresh rate and the language are in the main menu.
While the scope sends a capture its own screen freezes for a moment; if that bothers you, pick a slower live refresh rate.

### Keyboard shortcuts

| Key | Action |
|---|---|
| <kbd>Space</kbd> | Live / pause |
| <kbd>C</kbd> | Single capture |
| <kbd>Ctrl</kbd>+<kbd>S</kbd> | Save PNG |
| <kbd>Ctrl</kbd>+<kbd>E</kbd> | Export CSV |
| <kbd>Alt</kbd>+<kbd>1</kbd> … <kbd>4</kbd> | Scope / Screen / Saved / Multimeter |
| <kbd>F5</kbd> | Read saved screenshots from the scope |
| <kbd>Delete</kbd> | Move the selected saved file to the trash |
| <kbd>Ctrl</kbd>+<kbd>R</kbd> | Reconnect |
| <kbd>Ctrl</kbd>+<kbd>?</kbd> | Show all shortcuts |

### Where things are kept

| | |
|---|---|
| PNG reports, raw captures (`.bin`), LCD screenshots | `~/Pictures/ZeeScope` |
| CSV exports and multimeter logs | `~/Documents/ZeeScope` |
| Settings | `~/.config/zeescope/config.json` |

## How it talks to the scope

The DSO3D12 has a CH340 USB-serial bridge. On Linux, simply opening `/dev/ttyUSB0` makes the kernel assert the DTR/RTS lines —
and a running DSO3D12 **powers itself off** when that happens. ZeeScope therefore ships a small user-space CH340 driver
(`zeescope/ch340usb.py`, libusb via ctypes) that sets the baud rate and moves data without ever touching the modem-control
lines. It also keeps a deep queue of asynchronous reads going, because the CH340 buffers only a few dozen bytes and drops data
at 1–2 Mbaud the moment the host stops polling.

A side effect: while ZeeScope is using the adapter, the kernel's serial driver is detached, so `/dev/ttyUSB0` is gone until you
re-plug the cable or power-cycle the scope. Do that before flashing firmware with `zeetweak.py`.

The protocol itself — capture framing, decoding, measurements, report rendering — comes from ZeeTweak's `zeetweak.py`,
which is bundled as released in ZeeTweak 5.01 with one line changed (the default CH1 colour of PNG reports is lime `#80ff00` instead of yellow).

## Troubleshooting

- **“Scope not found”** — check the cable (some are charge-only) and that the scope is on. `lsusb` should list `1a86:7523`.
- **“Could not claim the USB adapter”** — you have no permission for the USB device: run `./install.sh --udev` and re-plug the cable. Also close any other program that holds the port.
- **“The scope does not answer”** — power-cycle the scope; make sure it runs ZeeTweak 5.x.
- **The saved list shows screenshots you already deleted on the scope** — used slots are detected by their content, because the scope's slot index is not decoded yet. Please open an issue.
- For a connection log, start it from a terminal with `ZEESCOPE_DEBUG=1 zeescope`. `ZEESCOPE_LANG=en` or `uk` forces the language.

## Credits and license

- [ZeeTweak](https://github.com/taligentx/ZeeTweak) by taligentx — the custom firmware, the serial protocol and `zeetweak.py` (GPL-3.0), included here.
- ZeeScope is free software under the [GNU General Public License v3.0 or later](LICENSE).

This is an independent hobby project and is not affiliated with or endorsed by Zeeweii. Use it at your own risk.
