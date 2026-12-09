#!/usr/bin/env python3
# ZeeScope - GNOME companion app for the Zeeweii DSO3D12 running ZeeTweak 5.x firmware.
# Uses zeetweak.py (GPL-3.0, https://github.com/taligentx/ZeeTweak) for the scope protocol.
# SPDX-License-Identifier: GPL-3.0-or-later

import os
import sys
import re
import json
import time
import queue
import argparse
import threading
import traceback
import contextlib
import io
import hashlib
from datetime import datetime

os.environ.setdefault("MPLBACKEND", "Agg")
HERE = os.path.dirname(os.path.realpath(__file__))
for _p in (HERE, os.path.dirname(HERE)):
    if os.path.isfile(os.path.join(_p, "zeetweak.py")):
        sys.path.insert(0, _p)
        break

import numpy as np
import zeetweak as z

try:
    # user-space CH340 driver: avoids the kernel's DTR/RTS toggling that powers the scope off
    import ch340usb
except Exception:  # pyusb/libusb missing -> fall back to /dev/ttyUSB*
    ch340usb = None

import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Gdk", "4.0")
gi.require_version("Gsk", "4.0")
gi.require_version("Graphene", "1.0")
from gi.repository import Gtk, Adw, Gdk, Gsk, GLib, Gio, Graphene, Pango  # noqa: E402
import cairo  # noqa: E402

# ---- interface language: the source strings are Ukrainian, lang_en.py maps them to English
LANG_CHOICES = (("auto", "Системна / System"), ("uk", "Українська"), ("en", "English"))


def pick_language():
    lang = os.environ.get("ZEESCOPE_LANG")
    if not lang:
        try:
            with open(os.path.join(GLib.get_user_config_dir(), "zeescope", "config.json")) as f:
                lang = json.load(f).get("lang")
        except (OSError, ValueError, AttributeError):
            lang = None
    if lang not in ("uk", "en"):
        env = next((os.environ[k] for k in ("LANGUAGE", "LC_ALL", "LC_MESSAGES", "LANG") if os.environ.get(k)), "")
        lang = "uk" if env.lower().startswith("uk") else "en"
    return lang


LANG = pick_language()
try:
    from lang_en import EN as _EN
except ImportError:
    _EN = {}


def tr(text):
    return _EN.get(text, text) if LANG == "en" else text


APP_ID = "io.github.zeescope"
APP_NAME = "ZeeScope"
VERSION = "1.1"

CH1_COLOR = "#80ff00"
CH2_COLORS = {0: "#2fe02f", 1: "#d84ad8", 2: "#22d6d2"}   # green / purple / cyan (scope setting)
TRIG_POS_COLOR = "#00fbf7"
BAUD_CHOICES = (1000000, 1500000, 2000000)
# Live refresh period (s).  While it sends a capture the scope firmware freezes its own screen, so a slower
# rate leaves it idle time between captures and its display stays smooth.
LIVE_CHOICES = ((0.0, tr("Максимально")), (0.5, tr("2 рази на секунду")), (1.0, tr("Раз на секунду")), (2.0, tr("Раз на 2 секунди")))

GRID_DIVS_X, GRID_DIVS_Y = 12, 8
ADC_CENTER, ADC_DIV = 128, 25
ADC_TOP, ADC_BOT = ADC_CENTER + 4 * ADC_DIV, ADC_CENTER - 4 * ADC_DIV

# saved screenshots in the scope's flash (zeetweak PERSIST_RECORDS): 4 KiB index, then 63 slots of 2 KiB
SLOT_INDEX_ADDR, SLOT_INDEX_LEN = 0x080BF000, 0x1000
SLOT_SIZE, SLOT_COUNT = 0x800, 63
CURSOR_COLORS = ("#ffb000", "#4cc2ff")

MEAS_ROWS = (("Freq", tr("Частота")), ("T", tr("Період")), ("PkPk", tr("Розмах")), ("Amp", tr("Амплітуда")),
             ("RMS", "RMS"), ("Avg", tr("Середнє")), ("Max", tr("Макс")), ("Min", tr("Мін")),
             ("+Duty", tr("Заповнення")))

CSS = """
.scope-canvas { background: #07090c; border-radius: 12px; }
.pill { border-radius: 999px; padding: 3px 12px; background: alpha(currentColor, 0.10);
        font-weight: 600; font-feature-settings: "tnum"; }
.pill.dim { opacity: 0.85; }
.meas-card { background: alpha(#ffffff, 0.04); border-radius: 12px; padding: 12px 14px; }
.meas-title { font-weight: 800; font-size: 13pt; }
.meas-label { opacity: 0.6; }
.meas-value { font-family: monospace; font-feature-settings: "tnum"; font-weight: 600; }
.status-dot { min-width: 10px; min-height: 10px; border-radius: 5px; background: #888; }
.status-dot.ok { background: #80ff00; }
.status-dot.wait { background: #f6d32d; }
.status-dot.bad { background: #e01b24; }
.status-dot.dmm { background: #62a0ea; }
.lcd-card { background: #000; border-radius: 14px; padding: 10px; box-shadow: 0 8px 28px alpha(black, 0.55); }
.dmm-value { font-size: 112px; font-weight: 800; color: #80ff00;
             font-feature-settings: "tnum"; }
.dmm-unit { font-size: 38px; font-weight: 700; opacity: 0.85; }
.dmm-flag { border-radius: 6px; padding: 2px 10px; font-weight: 800; font-size: 11pt;
            background: alpha(#80ff00, 0.14); color: #80ff00; }
.dmm-flag.warn { background: alpha(#e01b24, 0.2); color: #ff7b7b; }
.dmm-stat-label { opacity: 0.6; font-size: 10pt; }
.dmm-stat-value { font-family: monospace; font-feature-settings: "tnum"; font-weight: 700; font-size: 15pt; }
.lib-thumb { border-radius: 6px; }
.lib-header { font-weight: 700; font-size: 9.5pt; opacity: 0.6; padding: 10px 12px 4px 12px; }
.big-card { background: alpha(#ffffff, 0.04); border-radius: 16px; padding: 18px 24px; }
"""


# ----------------------------------------------------------------------------- helpers

def user_dir(kind, sub=APP_NAME):
    base = GLib.get_user_special_dir(kind) or os.path.expanduser("~")
    path = os.path.join(base, sub)
    os.makedirs(path, exist_ok=True)
    return path


def pictures_dir():
    return user_dir(GLib.UserDirectory.DIRECTORY_PICTURES)


def documents_dir():
    return user_dir(GLib.UserDirectory.DIRECTORY_DOCUMENTS)


def cache_dir():
    path = os.path.join(GLib.get_user_cache_dir(), "zeescope")
    os.makedirs(path, exist_ok=True)
    return path


def stamp():
    return datetime.now().strftime("%Y%m%d_%H%M%S")


CONFIG_PATH = os.path.join(GLib.get_user_config_dir(), "zeescope", "config.json")


def load_config():
    cfg = {"baud": 1000000, "style": "phosphor", "live_interval": 0.0, "lang": "auto"}
    try:
        with open(CONFIG_PATH) as f:
            cfg.update(json.load(f))
    except (OSError, ValueError):
        pass
    if cfg.get("baud") not in BAUD_CHOICES:
        cfg["baud"] = 1000000
    if cfg.get("live_interval") not in [v for v, _ in LIVE_CHOICES]:
        cfg["live_interval"] = 0.0
    if cfg.get("lang") not in [v for v, _ in LANG_CHOICES]:
        cfg["lang"] = "auto"
    return cfg


def save_config(cfg):
    try:
        os.makedirs(os.path.dirname(CONFIG_PATH), exist_ok=True)
        with open(CONFIG_PATH, "w") as f:
            json.dump(cfg, f, indent=2)
    except OSError:
        pass


def baud_text(rate):
    if not rate:
        return "—"
    if rate >= 1000000:
        text = tr("%g Мбод") % (rate / 1e6)
        return text.replace(".", ",") if LANG == "uk" else text
    return tr("%d бод") % rate


def hex_rgb(color):
    color = color.lstrip("#")
    return tuple(int(color[i:i + 2], 16) / 255.0 for i in (0, 2, 4))


def fmt_si(value, unit, digits=4):
    if value is None or not np.isfinite(value):
        return "—"
    av = abs(value)
    v, prefix = 0.0, ""
    if av > 0:
        for scale, prefix in ((1e9, "G"), (1e6, "M"), (1e3, "k"), (1, ""), (1e-3, "m"), (1e-6, "µ"), (1e-9, "n"), (1e-12, "p")):
            if av >= scale * 0.9995 or scale == 1e-12:
                v = value / scale
                break
    decimals = max(0, digits - 1 - (len(str(int(abs(v)))) - 1))
    return ("%+.*f %s%s" % (decimals, v, prefix, unit)).replace("-", "−")


def report_args(**kw):
    a = argparse.Namespace(source=None, port=None, baud=None, output=z.DEFAULT_OUTPUT, sidecar=False,
                           width=1650, title=None, datetime=False, meas=None, window=None, trigline=False,
                           nocurs=False, color1=CH1_COLOR, color2=None, waveform=False, scale=False,
                           backup=None, dso2512g_v1=False, dso2512g_v2=False, debug=False)
    for k, v in kw.items():
        setattr(a, k, v)
    return a


@contextlib.contextmanager
def quiet():
    with contextlib.redirect_stdout(io.StringIO()):
        yield


DEBUG = bool(os.environ.get("ZEESCOPE_DEBUG"))
_T0 = time.monotonic()


def dbg(*parts):
    if DEBUG:
        sys.__stderr__.write("[%8.2f] %s\n" % (time.monotonic() - _T0, " ".join(str(p) for p in parts)))
        sys.__stderr__.flush()


# ----------------------------------------------------------------------------- FS9922 (DMM relay)

FS_RE = re.compile(rb"[+-][0-9?:]{4} [0124][\x00-\xff]{5}\r\n")
FS_PREFIX = ((2, 0x80, "µ", 1e-6), (2, 0x40, "m", 1e-3), (2, 0x20, "k", 1e3), (2, 0x10, "M", 1e6), (1, 0x02, "n", 1e-9))
FS_UNITS = ((3, 0x80, "V"), (3, 0x40, "A"), (3, 0x20, "Ω"), (3, 0x10, "hFE"), (3, 0x08, "Hz"),
            (3, 0x04, "F"), (3, 0x02, "°C"), (3, 0x01, "°F"), (2, 0x02, "%"))


def parse_fs9922(pkt):
    sb = (pkt[7], pkt[8], pkt[9], pkt[10])
    digits = pkt[1:5].decode("latin-1")
    point = {b"0": None, b"1": 1, b"2": 2, b"4": 3}.get(pkt[6:7])
    negative = pkt[0:1] == b"-"
    prefix, mult = "", 1.0
    for idx, bit, p, m in FS_PREFIX:
        if sb[idx] & bit:
            prefix, mult = p, m
            break
    unit = ""
    for idx, bit, u in FS_UNITS:
        if sb[idx] & bit:
            unit = u
            break
    flags = []
    for idx, bit, name in ((0, 0x20, "AUTO"), (0, 0x10, "DC"), (0, 0x08, "AC"), (0, 0x04, "REL"),
                           (0, 0x02, "HOLD"), (1, 0x20, "MAX"), (1, 0x10, "MIN"), (2, 0x08, "🔊"),
                           (2, 0x04, "▶|")):
        if sb[idx] & bit:
            flags.append(name)
    low_batt = bool(sb[1] & 0x04)
    if not digits.isdigit():
        return dict(text="OL", value=None, base=None, prefix=prefix, unit=unit, flags=flags,
                    low_batt=low_batt, key=(prefix, unit))
    text = digits if point is None else digits[:point] + "." + digits[point:]
    whole, _, frac = text.partition(".")
    whole = whole.lstrip("0") or "0"
    text = whole + ("." + frac if point is not None else "")
    value = float(text) * (-1 if negative else 1)
    if negative:
        text = "−" + text
    return dict(text=text, value=value, base=value * mult, prefix=prefix, unit=unit, flags=flags,
                low_batt=low_batt, key=(prefix, unit))


# ----------------------------------------------------------------------------- capture -> view

def density_bgra(density, color):
    """density: (256, columns) float 0..1, row = ADC value (origin lower) -> premultiplied BGRA, row 0 = ADC 255."""
    d = np.clip(density[::-1], 0.0, 1.0)
    r, g, b = hex_rgb(color)
    out = np.empty(d.shape + (4,), dtype=np.uint8)
    a = d * 255.0
    out[..., 0] = (a * b).astype(np.uint8)
    out[..., 1] = (a * g).astype(np.uint8)
    out[..., 2] = (a * r).astype(np.uint8)
    out[..., 3] = a.astype(np.uint8)
    return out.tobytes(), d.shape[1]


def build_view(data, columns, ch1_color=CH1_COLOR):
    """Mirror of zeetweak.fpga_capture_process_buffer() window logic, producing drawable layers."""
    info, ch1, ch2 = z.fpga_capture_parse(data)
    if info["busy"]:
        return dict(busy=True)
    buf, state = z.fpga_capture_state_dict(info)

    win_start, win_len = info["window_start"], info["window_length"]
    if win_len <= 0:
        win_start, win_len = 0, len(ch1)
    trigger = info["trigger_sample"]
    if trigger is None and info["full"]:
        tb_ns = state.get("Timebase Value (ns/div)", 0)
        delay_ps = state.get("Horiz Trigger Delay (ps)", 0)
        pos = 150.0 + (((delay_ps / 1000.0) / tb_ns) * 25.0 if tb_ns > 0 else 0.0)
        trigger = info["visible_offset"] + pos / 300.0 * info["visible_samples"]
    w_off = state.get("Window Address Offset (1/1000 smp)", 0) / 1000.0
    disp_start = float(win_start)
    if info["full"] and trigger is not None and state.get("Fast Render Enable", 0) == 1:
        trig_samples = ch2 if state.get("Trigger Source", 0) == 1 and ch2 else ch1
        level = state.get("Trigger Level ADC")
        edge = state.get("Trigger Edge", 0)
        cross = None
        if state.get("Render Scale Factor", 0) >= 20001:
            cross = z.sinc_trigger_crossing(trig_samples, level, edge, trigger)
        if cross is None:
            cross = z.trigger_crossing(trig_samples, level, edge, trigger)
        if cross is not None and 0.0 <= cross - w_off and cross - w_off + win_len <= len(ch1):
            disp_start = cross - w_off
    lo = max(int(np.floor(disp_start)), 0)
    hi = min(int(np.ceil(disp_start + win_len)), len(ch1))
    data_start, data_count = lo, max(hi - lo, 0)
    frac = disp_start - data_start
    window = (disp_start, win_len, disp_start + w_off) if info["full"] else None

    fast_interp = state.get("Fast Render Enable", 0) == 1 and state.get("Render Scale Factor", 0) >= 20001
    col_start, col_end = 0, 300
    if state.get("Roll Mode Enable", 0) == 1:
        col_start = max(0, min(int(state.get("Display Start Column", 0)), 299))
        col_end = min(300, max(col_start + 1, int(state.get("Display End Column", 299)) + 1))

    ch2_on = bool(state.get("CH2 Enabled", 0) and ch2)
    ch2_color = CH2_COLORS.get(state.get("Settings-CH2 Color", 0), CH2_COLORS[0])
    layers = {}
    if data_count > 0:
        trig_src = state.get("Trigger Source", 0)
        skew = 0.5 if ch2_on else 0.0
        for ch, samples, color in ((1, ch1, ch1_color), (2, ch2, ch2_color)):
            if not samples or (ch == 2 and not ch2_on):
                continue
            ch_frac = frac
            if skew:
                if ch == 2 and trig_src == 0:
                    ch_frac += skew
                elif ch == 1 and trig_src == 1:
                    ch_frac -= skew
            lo_ctx = max(0, data_start - 18)
            hi_ctx = min(len(samples), data_start + win_len + 19)
            layer = z.fpga_capture_wave_layers(
                samples[data_start:data_start + data_count], columns, interp=fast_interp,
                context=samples[lo_ctx:hi_ctx], ctx_left=data_start - lo_ctx,
                n=win_len, frac=ch_frac, col_start=col_start, col_end=col_end)
            if layer.get("density") is not None:
                layer["bgra"], layer["cols"] = density_bgra(layer["density"], color)
                del layer["density"]
            layer["color"] = color
            layers[ch] = layer

    return finish_view(data, buf, state, layers, window, ch2_on, len(ch1), "fpga")


def finish_view(raw, buf, state, layers, window, ch2_on, samples, kind):
    """Texts, markers and measurements shared by live captures and saved screenshots."""
    ch2_color = CH2_COLORS.get(state.get("Settings-CH2 Color", 0), CH2_COLORS[0])
    with quiet():
        disp = z.write_scope_text(buf, "-", state, z.CONFIG_DSO3D12, write_file=False)

    # trigger level / position / zero markers (same maths as zeetweak's renderer)
    trig_src = state.get("Trigger Source", 0)
    tv = state.get("CH%d Trigger Level (uV)" % (trig_src + 1), 0)
    tscale = state.get("CH%d Volt Scale (uV)" % (trig_src + 1), 100000) or 1
    trig_y = 128 + int((tv / tscale) * 25.0)
    tb_ns = state.get("Timebase Value (ns/div)", 1)
    if window is not None:
        start, count, trig_at = window
        tb_x = (trig_at - start) * 300.0 / count if trig_at is not None and count else 150.0
    else:
        off_ps = state.get("Horiz Trigger Delay (ps)", 0) - state.get("View Scroll Offset (ps)", 0)
        tb_x = 150 + (off_ps / 1000.0) / tb_ns * 25.0 if tb_ns > 0 else 150.0

    meas = {}
    for ch in (1, 2):
        probe = state.get("CH%d Probe Mode" % ch, 0)
        off = z.CONFIG_DSO3D12["meas_ch%d_offset" % ch]
        meas[ch] = dict(z.parse_all_measurements(buf, off, probe))

    sr = state.get("Sample Rate (Meas)", 0)
    return dict(busy=False, kind=kind, raw=raw, layers=layers, state=state, disp=disp, meas=meas,
                ch2_on=ch2_on, ch2_color=ch2_color, trig_src=trig_src, trig_y=trig_y, tb_x=tb_x,
                tb_ns=tb_ns, zero={1: 128 + state.get("CH1 Zero Volt (pixels)", 0),
                                   2: 128 + state.get("CH2 Zero Volt (pixels)", 0)},
                samples=samples, sample_rate=z.format_sample_rate(sr) if sr else "",
                run=z.RUN_STATES.get(state.get("Run State", 0), "?"))


def saved_state(buf):
    return {label: z.get_val(buf, off, size, signed=signed)
            for off, (label, size, signed) in z.CONFIG_DSO3D12["map"].items()}


def build_saved_view(data, ch1_color=CH1_COLOR):
    """A screenshot saved on the scope: 300 min/max columns per channel + the settings/measurement record."""
    buf = bytes(data)
    state = saved_state(buf)
    ch2_on = bool(state.get("CH2 Enabled", 0))
    ch2_color = CH2_COLORS.get(state.get("Settings-CH2 Color", 0), CH2_COLORS[0])
    col_lo = max(0, min(state.get("Display Start Column", 0), 299))
    col_hi = max(col_lo, min(state.get("Display End Column", 299), 299))
    cols = slice(col_lo, col_hi + 1)
    x = np.arange(300, dtype=float)[cols]
    raw = 255.0 - np.frombuffer(buf[:1200], dtype=np.uint8)
    layers = {}
    for ch, base, color in ((1, 0, ch1_color), (2, 600, ch2_color)):
        if ch == 2 and not ch2_on:
            continue
        a, b = raw[base:base + 300][cols], raw[base + 300:base + 600][cols]
        lo, hi = np.minimum(a, b), np.maximum(a, b)
        layers[ch] = dict(x=x, lo=lo, hi=hi, p50=(lo + hi) / 2.0, envelope=True, color=color)
    return finish_view(buf, buf, state, layers, None, ch2_on, 300, "saved")


def is_saved_record(data):
    return z.PUSH_STATE_MIN <= len(data) <= z.PUSH_STATE_MAX


def build_any_view(data, columns):
    if is_saved_record(data):
        return build_saved_view(data)
    if data[:8] == z.FPGA_CAPTURE_MAGIC:
        view = build_view(data, columns)
        if view["busy"]:
            raise ValueError("busy capture")
        return view
    raise ValueError("unknown record")


def slot_used(raw):
    """Erased (0xFF) or zeroed flash, or a record whose settings make no sense, is not a screenshot."""
    if len(set(raw[:1200])) <= 1 and raw[0] in (0x00, 0xFF):
        return False
    st = saved_state(raw)
    return (0 < st.get("Timebase Value (ns/div)", 0) <= 10 ** 12 and
            0 < st.get("CH1 Volt Scale (uV)", 0) <= 10 ** 9)


def split_slots(blob):
    """blob = index + SLOT_COUNT slots, as read from flash -> [(slot number, record)]"""
    out = []
    for n in range(SLOT_COUNT):
        raw = blob[SLOT_INDEX_LEN + n * SLOT_SIZE:SLOT_INDEX_LEN + (n + 1) * SLOT_SIZE]
        if len(raw) == SLOT_SIZE and slot_used(raw):
            out.append((n + 1, raw))
    return out


class LibItem:
    """One entry of the saved-waveform library: a slot in the scope's flash or a .bin file on disk."""

    def __init__(self, raw, group, slot=None, path=None, when=None):
        view = build_any_view(raw, 160)
        self.raw, self.group, self.slot, self.path = raw, group, slot, path
        self.kind = view["kind"]
        self.when = when
        self.digest = hashlib.sha1(raw).hexdigest()
        d = view["disp"]
        bits = ["%s/div" % d["tb_str"], "CH1 %s" % d["c1_vdiv"]]
        if view["ch2_on"]:
            bits.append("CH2 %s" % d["c2_vdiv"])
        if group == "scope":
            self.title = tr("Комірка %d") % slot
        else:
            self.title = datetime.fromtimestamp(when).strftime("%d.%m.%Y  %H:%M:%S")
            bits.insert(0, tr("запис") if self.kind == "fpga" else tr("знімок"))
        self.subtitle = " · ".join(bits)
        self.thumb = []
        for ch in ((1, 2) if view["state"].get("Active Channel", 0) == 1 else (2, 1)):
            layer = view["layers"].get(ch)
            if layer is None:
                continue
            lo, hi = layer.get("lo"), layer.get("hi")
            if lo is None or hi is None:
                lo = hi = layer["p50"]
            self.thumb.append((layer["color"], np.asarray(layer["x"], dtype=float),
                               np.asarray(lo, dtype=float), np.asarray(hi, dtype=float)))

    @property
    def key(self):
        return (self.group, self.slot if self.group == "scope" else self.path)


def scan_library():
    items = []
    folder = pictures_dir()
    for name in os.listdir(folder):
        if not name.endswith(".bin"):
            continue
        path = os.path.join(folder, name)
        try:
            with open(path, "rb") as f:
                raw = f.read(4 << 20)
            items.append(LibItem(raw, "file", path=path, when=os.path.getmtime(path)))
        except Exception:
            continue
    items.sort(key=lambda it: it.when, reverse=True)
    return items


def slot_items(blob):
    items = []
    for n, raw in split_slots(blob):
        try:
            items.append(LibItem(raw, "scope", slot=n))
        except Exception:
            continue
    return items


def lcd_rgb(data):
    info, fb, pal = z.lcd_parse_screenshot(data)
    p = np.frombuffer(pal[:512].ljust(512, b"\0"), dtype="<u2").astype(np.uint32)
    lut = np.stack([((p >> 11) & 31) * 255 // 31, ((p >> 5) & 63) * 255 // 63, (p & 31) * 255 // 31], axis=1).astype(np.uint8)
    rgb = lut[np.frombuffer(fb, dtype=np.uint8)]
    return info["width"], info["height"], rgb.tobytes()


# ----------------------------------------------------------------------------- serial worker

def _fast_link_class():
    """zeetweak's fetch() lingers 3*ack_timeout (1.5 s at 1 Mbaud) after the last DATA frame to re-ACK a
    possible resend; fine for the CLI, but it caps a live view at <1 fps.  Re-use the same code with a
    30 ms linger (the USB link does not lose the final ACK in practice)."""
    import inspect
    import textwrap
    src = textwrap.dedent(inspect.getsource(z.ScopeLink.fetch))
    old = "end = time.monotonic() + 3.0 * t_ack"
    if old not in src:
        return z.ScopeLink
    ns = {}
    exec(compile(src.replace(old, "end = time.monotonic() + min(3.0 * t_ack, 0.03)"), "<zeescope fetch>", "exec"),
         dict(vars(z)), ns)
    return type("FastLink", (z.ScopeLink,), {"fetch": ns["fetch"]})


FastLink = _fast_link_class()


class Worker(threading.Thread):
    KEEPALIVE = 1.5
    SETTLE = 2.5          # let the scope finish booting before the (single) port open
    HELLO_TRIES = 3
    DMM_BAUD = 2400

    def __init__(self, emit, baud):
        super().__init__(daemon=True, name="zeescope-serial")
        self.emit = emit
        self.cmds = queue.Queue()
        self.stop_evt = threading.Event()
        self.baud = baud
        self.page = "scope"
        self.live_scope = False
        self.live_lcd = False
        self.live_interval = 0.0
        self.next_live = 0.0
        self.columns = 600
        self.ser = None
        self.link = None
        self.port = None
        self.rate = None
        self.caps = 0
        self.mode = "offline"            # offline | unlinked | protocol | dmm
        self.seen_port = None
        self.seen_at = 0.0
        self.last_ok = 0.0
        self.fails = 0
        self.dmm_buf = bytearray()
        self.dmm_last = 0.0
        self.push_buf = bytearray()
        self.push_last = 0.0
        self._status = None

    # -- plumbing
    def request(self, cmd, **kw):
        self.cmds.put((cmd, kw))

    def status(self, state, text, **extra):
        key = (state, text)
        if key != self._status:
            self._status = key
            self.emit("status", dict(state=state, text=text, rate=self.rate, mode=self.mode, **extra))

    def stop(self):
        self.stop_evt.set()

    def run(self):
        while not self.stop_evt.is_set():
            try:
                if self.ser is None:
                    self.connect()
                elif self.mode == "dmm":
                    self.dmm_step()
                elif self.mode == "unlinked":
                    self.unlinked_step()
                else:
                    self.protocol_step()
            except z.serial_exceptions as e:
                self.drop(tr("Зв'язок втрачено (%s)") % e)
            except Exception as e:
                traceback.print_exc()
                self.emit("toast", tr("Помилка: %s") % e)
                time.sleep(0.5)
        self.close()

    def close(self):
        z.close_quietly(self.ser)
        self.ser = self.link = None
        self.mode = "offline"

    def drop(self, why):
        dbg("drop:", why)
        self.close()
        self.rate = None
        self.status("wait", why)
        time.sleep(0.5)

    def scope_present(self):
        if self.port == "usb":
            return ch340usb is not None and ch340usb.present()
        return bool(self.port and os.path.exists(self.port))

    def take_cmd(self):
        try:
            return self.cmds.get_nowait()
        except queue.Empty:
            return None, None

    def offline_cmd(self, cmd):
        if cmd in ("capture", "lcd", "slots"):
            self.emit("toast", tr("Осцилограф не підключено"))
        if cmd == "slots":
            self.emit("slots", None)

    # -- connection
    def connect(self):
        cmd, _ = self.take_cmd()
        self.offline_cmd(cmd)
        port = None
        if ch340usb is not None and ch340usb.present():
            port = "usb"
        else:
            try:
                infos = z.serial_port_candidates() or []
            except Exception:
                infos = []
            bridges = [i for i in infos if z.is_ch340_port(i)]
            if bridges:
                port = bridges[0].device
        if port is None:
            if self.seen_port:
                dbg("port gone", self.seen_port)
            self.seen_port = None
            self.status("bad", tr("Осцилограф не знайдено — підключіть USB і увімкніть його"))
            self.stop_evt.wait(0.25)
            return
        now = time.monotonic()
        if port != self.seen_port:
            self.seen_port, self.seen_at = port, now
            dbg("port appeared", port)
        if now - self.seen_at < self.SETTLE:
            self.status("wait", tr("Осцилограф знайдено, чекаю, поки він завантажиться…"))
            self.stop_evt.wait(0.25)
            return
        if port == "usb":
            try:
                dbg("claim CH340 via libusb")
                ser = ch340usb.Ch340Usb(baudrate=z.SCOPE_BOOT_BAUD, timeout=0.05)
                dbg("claimed", ser.port, "version 0x%02x" % ser.version)
            except Exception as e:
                dbg("libusb claim failed", e)
                self.status("bad", tr("Не вдалося підключитися до USB-адаптера: %s") % e)
                self.stop_evt.wait(2.0)
                return
            self.ser, self.port = ser, port
            self.mode = "unlinked"
            self.handshake()
            return
        if not os.access(port, os.R_OK | os.W_OK):
            self.status("bad", tr("Немає доступу до %s — додайте себе в групу uucp і перезайдіть") % port)
            self.stop_evt.wait(2.0)
            return
        try:
            with quiet():
                dbg("open", port)
                ser = z.open_scope_port(port, timeout=0.05, toggle_lines=False, quiet=True)
                dbg("opened; present:", os.path.exists(port))
        except (z.LinkError,) + z.serial_exceptions as e:
            dbg("open failed", e)
            self.status("bad", tr("Не вдалося відкрити %s: %s") % (port, e))
            self.stop_evt.wait(1.5)
            return
        self.ser, self.port = ser, port
        self.mode = "unlinked"
        self.handshake()

    def handshake(self):
        self.status("wait", tr("З'єднання з осцилографом…"))
        for attempt in range(self.HELLO_TRIES):
            dbg("hello attempt", attempt + 1, "target", self.baud)
            try:
                with quiet():
                    link, rate, info = self.open_any_rate()
                link.__class__ = FastLink
            except (z.LinkError, z.FrameTimeout, z.ScopeError) as e:
                dbg("hello failed:", e, "| present:", self.scope_present())
                if not self.scope_present():
                    raise z.serial.SerialException("port vanished during handshake")
                if attempt + 1 < self.HELLO_TRIES:
                    self.stop_evt.wait(1.0)
                continue
            break
        else:
            if self.try_dmm():
                return
            self.link = None
            self.mode = "unlinked"
            self.status("bad", tr("Осцилограф не відповідає — вимкніть і знову ввімкніть його"))
            return
        self.link, self.rate, self.mode = link, rate, "protocol"
        self.caps = info.get("caps", 0) if isinstance(info, dict) else 0
        self.last_ok = time.monotonic()
        self.fails = 0
        dbg("linked at", rate, info)
        self.status("ok", "DSO3D12 · %s" % baud_text(rate))

    def open_any_rate(self):
        """open_link only tries 115200 and the target rate, but the scope keeps the last negotiated rate until it
        is power-cycled (e.g. after the rate was changed in the menu), so look for it at the other rates too."""
        try:
            return z.open_link(self.ser, self.baud)
        except z.LinkError:
            pass
        link = z.ScopeLink(self.ser)
        for rate in BAUD_CHOICES:
            if rate == self.baud:
                continue
            link.switch_rate(rate)
            z.drain_serial(self.ser, idle=0.05, limit=0.3)
            info = z.probe_link(link, max(0.5, z.wire_timeout(rate)))
            if info is not None:
                dbg("scope was still at", rate)
                return link, z.negotiate_baud(link, self.baud), info
        raise z.LinkError("no HELLO reply at any rate")

    def unlinked_step(self):
        cmd, _ = self.take_cmd()
        self.offline_cmd(cmd)
        if not self.scope_present():
            self.drop(tr("Осцилограф вимкнено — увімкніть його"))
            return
        self.stop_evt.wait(1.5)
        if self.ser is not None:
            self.handshake()

    def try_dmm(self, listen=1.6):
        dbg("try_dmm: listening at 2400")
        link = self.link or FastLink(self.ser)
        link.switch_rate(self.DMM_BAUD)
        self.dmm_buf.clear()
        end = time.monotonic() + listen
        while time.monotonic() < end and not self.stop_evt.is_set():
            n = self.ser.in_waiting
            if n:
                self.dmm_buf += self.ser.read(n)
                if FS_RE.search(self.dmm_buf):
                    self.link = link
                    self.mode = "dmm"
                    self.rate = self.DMM_BAUD
                    self.dmm_last = time.monotonic()
                    self.status("dmm", tr("Мультиметр · 2400 бод"))
                    self.emit("dmm-mode", True)
                    return True
            time.sleep(0.02)
        link.switch_rate(self.rate or z.SCOPE_BOOT_BAUD)
        return False

    def leave_dmm(self):
        self.emit("dmm-mode", False)
        link = self.link
        for rate in dict.fromkeys((self.baud, z.SCOPE_BOOT_BAUD)):
            link.switch_rate(rate)
            for _ in range(3):
                if z.probe_link(link, 0.3) is not None:
                    self.rate, self.mode = rate, "protocol"
                    self.last_ok = time.monotonic()
                    self.fails = 0
                    if rate != self.baud:
                        with quiet():
                            self.rate = z.negotiate_baud(link, self.baud)
                    self.status("ok", "DSO3D12 · %s" % baud_text(self.rate))
                    return
                time.sleep(0.2)
        # still silent: maybe the DMM is just paused; go back to listening
        link.switch_rate(self.DMM_BAUD)
        self.dmm_last = time.monotonic() - 1.0
        self.status("wait", tr("Очікування осцилографа…"))

    # -- DMM relay mode
    def dmm_step(self):
        cmd, _ = self.take_cmd()
        if cmd in ("capture", "lcd", "slots"):
            self.emit("toast", tr("Осцилограф зараз у режимі мультиметра"))
        if cmd == "slots":
            self.emit("slots", None)
        n = self.ser.in_waiting
        if n:
            self.dmm_buf += self.ser.read(n)
            last_end = 0
            for m in FS_RE.finditer(self.dmm_buf):
                self.dmm_last = time.monotonic()
                last_end = m.end()
                if self._status and self._status[0] != "dmm":
                    self.status("dmm", tr("Мультиметр · 2400 бод"))
                try:
                    self.emit("dmm", parse_fs9922(m.group(0)))
                except Exception:
                    pass
            if last_end:
                del self.dmm_buf[:last_end]
            if len(self.dmm_buf) > 256:
                del self.dmm_buf[:-32]
        elif time.monotonic() - self.dmm_last > 2.5:
            self.leave_dmm()
            return
        time.sleep(0.03)

    # -- protocol mode
    def link_failed(self, err):
        dbg("link_failed:", err, "| present:", self.scope_present())
        self.fails += 1
        if self.fails >= 2:
            self.fails = 0
            if not self.scope_present():
                self.drop(tr("Осцилограф вимкнено — увімкніть його"))
                return
            if self.try_dmm():
                return
            self.status("wait", tr("Повторне з'єднання…"))
            self.handshake()

    def protocol_step(self):
        cmd, kw = self.take_cmd()
        if cmd == "baud":
            self.baud = kw["rate"]
            with quiet():
                self.rate = z.negotiate_baud(self.link, self.baud)
            self.status("ok", "DSO3D12 · %s" % baud_text(self.rate))
        elif cmd == "reconnect":
            self.drop(tr("Перепідключення…"))
            return
        self.collect_push()
        now = time.monotonic()
        due = now >= self.next_live
        if cmd == "slots":
            self.read_slots()
        elif cmd == "capture" or (self.live_scope and self.page == "scope" and due):
            self.next_live = now + self.live_interval
            self.capture_scope()
        elif cmd == "lcd" or (self.live_lcd and self.page == "lcd" and due):
            self.next_live = now + self.live_interval
            self.capture_lcd()
        else:
            if time.monotonic() - self.last_ok > self.KEEPALIVE and not self.push_buf:
                if z.probe_link(self.link, 0.3) is None:
                    self.link_failed("keepalive")
                else:
                    self.last_ok = time.monotonic()
                    self.fails = 0
            time.sleep(0.02)

    def collect_push(self):
        """Saved screenshots opened on the scope are pushed unsolicited; gather them while idle."""
        while True:
            n = self.ser.in_waiting
            if n:
                self.push_buf += self.ser.read(n)
                self.push_last = time.monotonic()
                if len(self.push_buf) > z.PUSH_BUF_LIMIT:
                    self.push_buf.clear()
            elif not self.push_buf or time.monotonic() - self.push_last > z.PUSH_IDLE:
                break
            time.sleep(0.005)
        if self.push_buf:
            data = bytes(self.push_buf)
            self.push_buf.clear()
            self.last_ok = time.monotonic()
            if not data.startswith(z.FRAME_SYNC) and z.PUSH_STATE_MIN <= len(data) <= z.PUSH_STATE_MAX:
                self.emit("push", data)

    def capture_scope(self):
        t0 = time.monotonic()
        try:
            data, _ = self.link.fetch_retry(z.FRAME_FPGA_CAPTURE, z.FRAME_FPGA_CAPTURE_BEGIN,
                                            z.FRAME_CONTAINER_FPGA_CAPTURE, timeout=5.0, stats={})
        except z.ScopeError as e:
            if e.code == z.FRAME_BUSY:
                self.emit("scope-busy", None)
                time.sleep(0.2)
                return
            self.emit("toast", tr("Захоплення не вдалося: %s") % e)
            self.link_failed(e)
            return
        except (z.LinkError, z.FrameTimeout) as e:
            self.link_failed(e)
            return
        xfer = time.monotonic() - t0
        self.last_ok = time.monotonic()
        self.fails = 0
        try:
            view = build_view(data, self.columns)
        except z.FpgaCaptureError as e:
            self.emit("toast", tr("Пошкоджені дані: %s") % e)
            return
        if view["busy"]:
            self.emit("scope-busy", None)
            time.sleep(0.15)
            return
        view["xfer"] = xfer
        self.emit("scope", view)

    def read_slots(self):
        """Read the saved-screenshot area (index + all slots) of the scope's flash in one transfer."""
        t0 = time.monotonic()
        length = SLOT_INDEX_LEN + SLOT_COUNT * SLOT_SIZE
        try:
            if not self.caps & z.CAP_FLASH:
                raise z.BackupError(0, tr("ця прошивка не вміє віддавати збережені знімки"))
            data, _ = self.link.persist(SLOT_INDEX_ADDR, length, timeout=5.0, stats={})
            addr, payload, _meta = z.parse_persist_container(data)
            if addr != SLOT_INDEX_ADDR or len(payload) != length:
                raise z.BackupError(0, tr("осцилограф повернув іншу ділянку пам'яті"))
        except (z.BackupError, z.ScopeError) as e:
            self.emit("toast", tr("Не вдалося зчитати пам'ять осцилографа: %s") % e)
            self.emit("slots", None)
            return
        except (z.LinkError, z.FrameTimeout) as e:
            self.emit("slots", None)
            self.link_failed(e)
            return
        self.last_ok = time.monotonic()
        self.fails = 0
        dbg("slots read in %.2f s" % (time.monotonic() - t0))
        self.emit("slots", payload)

    def capture_lcd(self):
        t0 = time.monotonic()
        try:
            data, _ = self.link.fetch(z.FRAME_LCD_SCREENSHOT, z.FRAME_LCD_SHOT_BEGIN,
                                      z.FRAME_CONTAINER_LCD_SCREENSHOT, timeout=2.0, stats={})
            w, h, rgb = lcd_rgb(data)
        except z.LcdScreenshotError as e:
            self.emit("toast", tr("Пошкоджений знімок екрана: %s") % e)
            return
        except (z.LinkError, z.FrameTimeout, z.ScopeError) as e:
            self.link_failed(e)
            return
        self.last_ok = time.monotonic()
        self.fails = 0
        self.emit("lcd", dict(w=w, h=h, rgb=rgb, xfer=time.monotonic() - t0))


# ----------------------------------------------------------------------------- scope canvas

class ScopeCanvas(Gtk.DrawingArea):
    def __init__(self):
        super().__init__(hexpand=True, vexpand=True)
        self.add_css_class("scope-canvas")
        self.view = None
        self.surfaces = {}
        self.style = "phosphor"
        self.hover = None
        self.busy = False
        self.message = tr("Натисніть «Наживо» або «Захопити»")
        self.plot = (0, 0, 1, 1)
        self.cursors = []           # up to two [x 0..300, adc] measurement cursors
        self.drag_idx = None
        self.set_draw_func(self.draw)
        motion = Gtk.EventControllerMotion()
        motion.connect("motion", self.on_motion)
        motion.connect("leave", self.on_leave)
        self.add_controller(motion)
        drag = Gtk.GestureDrag(button=1)
        drag.connect("drag-begin", self.on_drag_begin)
        drag.connect("drag-update", self.on_drag_update)
        self.add_controller(drag)
        clear = Gtk.GestureClick(button=3)
        clear.connect("pressed", lambda *_: self.clear_cursors())
        self.add_controller(clear)

    def set_view(self, view):
        self.view = view
        self.busy = False
        self.surfaces = {}
        for ch, layer in view["layers"].items():
            if "bgra" in layer:
                cols = layer["cols"]
                surf = cairo.ImageSurface.create_for_data(bytearray(layer["bgra"]), cairo.FORMAT_ARGB32,
                                                          cols, 256, cols * 4)
                self.surfaces[ch] = surf
        self.queue_draw()

    def clear_view(self, message):
        self.view = None
        self.busy = False
        self.surfaces = {}
        self.message = message
        self.queue_draw()

    def plot_width(self):
        return int(self.plot[2])

    # measurement cursors: click/drag places A then B, afterwards moves the nearest; right click clears
    def to_plot(self, x, y):
        px, py, pw, ph = self.plot
        return [min(max((x - px) / pw * 300.0, 0.0), 300.0),
                min(max(ADC_TOP - (y - py) / ph * 200.0, ADC_BOT), ADC_TOP)]

    def clear_cursors(self):
        self.cursors = []
        self.queue_draw()

    def on_drag_begin(self, _g, x, y):
        px, py, pw, ph = self.plot
        self.drag_idx = None
        if self.view is None or not (px - 6 <= x <= px + pw + 6 and py - 6 <= y <= py + ph + 6):
            return
        if len(self.cursors) < 2:
            self.cursors.append(self.to_plot(x, y))
            self.drag_idx = len(self.cursors) - 1
        else:
            dist = [(self.X(c[0]) - x) ** 2 + (self.Y(c[1]) - y) ** 2 for c in self.cursors]
            self.drag_idx = dist.index(min(dist))
            self.cursors[self.drag_idx] = self.to_plot(x, y)
        self.queue_draw()

    def on_drag_update(self, gesture, dx, dy):
        if self.drag_idx is None:
            return
        ok, sx, sy = gesture.get_start_point()
        if ok:
            self.cursors[self.drag_idx] = self.to_plot(sx + dx, sy + dy)
            self.hover = (sx + dx, sy + dy)
            self.queue_draw()

    def on_motion(self, _c, x, y):
        self.hover = (x, y)
        self.queue_draw()

    def on_leave(self, _c):
        self.hover = None
        self.queue_draw()

    # geometry helpers
    def X(self, xv):
        px, py, pw, ph = self.plot
        return px + xv / 300.0 * pw

    def Y(self, adc):
        px, py, pw, ph = self.plot
        return py + (ADC_TOP - adc) / 200.0 * ph

    def draw(self, _area, cr, width, height):
        cr.set_source_rgb(0.027, 0.035, 0.047)
        cr.paint()
        margin_l, margin_r, margin_t, margin_b = 30, 30, 22, 14
        aw, ah = width - margin_l - margin_r, height - margin_t - margin_b
        pw = min(aw, ah * 1.5)
        ph = pw / 1.5
        px = margin_l + (aw - pw) / 2
        py = margin_t + (ah - ph) / 2
        self.plot = (px, py, pw, ph)
        self.draw_grid(cr)
        v = self.view
        if v is not None:
            self.draw_traces(cr, v)
            self.draw_markers(cr, v)
            if self.cursors:
                self.draw_cursors(cr, v)
            if self.hover and self.drag_idx is None:
                self.draw_hover(cr, v)
        if v is None or self.busy:
            text = self.message if v is None else tr("Очікування тригера…")
            self.draw_center_text(cr, text, alpha=0.75 if v is None else 0.9)

    def draw_grid(self, cr):
        px, py, pw, ph = self.plot
        cr.set_line_width(1.0)
        cr.set_source_rgba(1, 1, 1, 0.09)
        cr.set_dash([1.0, 4.0])
        for i in range(1, GRID_DIVS_X):
            x = round(px + i * pw / GRID_DIVS_X) + 0.5
            cr.move_to(x, py)
            cr.line_to(x, py + ph)
        for j in range(1, GRID_DIVS_Y):
            y = round(py + j * ph / GRID_DIVS_Y) + 0.5
            cr.move_to(px, y)
            cr.line_to(px + pw, y)
        cr.stroke()
        cr.set_dash([])
        cx, cy = round(px + pw / 2) + 0.5, round(py + ph / 2) + 0.5
        cr.set_source_rgba(1, 1, 1, 0.16)
        cr.move_to(cx, py)
        cr.line_to(cx, py + ph)
        cr.move_to(px, cy)
        cr.line_to(px + pw, cy)
        cr.stroke()
        for i in range(GRID_DIVS_X * 5 + 1):
            x = px + i * pw / (GRID_DIVS_X * 5)
            cr.move_to(x, cy - 3)
            cr.line_to(x, cy + 3)
        for j in range(GRID_DIVS_Y * 5 + 1):
            y = py + j * ph / (GRID_DIVS_Y * 5)
            cr.move_to(cx - 3, y)
            cr.line_to(cx + 3, y)
        cr.stroke()
        cr.set_source_rgba(1, 1, 1, 0.22)
        self.rounded_rect(cr, px + 0.5, py + 0.5, pw - 1, ph - 1, 6)
        cr.stroke()

    @staticmethod
    def rounded_rect(cr, x, y, w, h, r):
        cr.new_sub_path()
        cr.arc(x + w - r, y + r, r, -1.5708, 0)
        cr.arc(x + w - r, y + h - r, r, 0, 1.5708)
        cr.arc(x + r, y + h - r, r, 1.5708, 3.1416)
        cr.arc(x + r, y + r, r, 3.1416, 4.7124)
        cr.close_path()

    def polyline(self, cr, xs, ys):
        pen = False
        for xv, yv in zip(xs, ys):
            if not (np.isfinite(xv) and np.isfinite(yv)):
                pen = False
                continue
            if pen:
                cr.line_to(self.X(xv), self.Y(yv))
            else:
                cr.move_to(self.X(xv), self.Y(yv))
                pen = True

    def band(self, cr, xs, lo, hi):
        ok = np.isfinite(xs) & np.isfinite(lo) & np.isfinite(hi)
        idx = np.flatnonzero(ok)
        if idx.size == 0:
            return
        breaks = np.flatnonzero(np.diff(idx) > 1)
        starts = np.concatenate(([0], breaks + 1))
        ends = np.concatenate((breaks + 1, [idx.size]))
        for s, e in zip(starts, ends):
            seg = idx[s:e]
            cr.move_to(self.X(xs[seg[0]]), self.Y(hi[seg[0]]))
            for k in seg[1:]:
                cr.line_to(self.X(xs[k]), self.Y(hi[k]))
            for k in seg[::-1]:
                cr.line_to(self.X(xs[k]), self.Y(lo[k]))
            cr.close_path()
        cr.fill()

    def draw_traces(self, cr, v):
        px, py, pw, ph = self.plot
        cr.save()
        cr.rectangle(px, py, pw, ph)
        cr.clip()
        order = (1, 2) if v["state"].get("Active Channel", 0) == 1 else (2, 1)
        for ch in order:
            layer = v["layers"].get(ch)
            if layer is None:
                continue
            r, g, b = hex_rgb(layer["color"])
            x = layer["x"]
            if layer.get("envelope"):       # saved screenshot: min/max per column
                cr.set_source_rgba(r, g, b, 0.5)
                self.band(cr, x, layer["lo"], layer["hi"])
                cr.set_line_width(1.2)
                cr.set_line_join(cairo.LINE_JOIN_ROUND)
                cr.set_source_rgba(r, g, b, 1.0)
                self.polyline(cr, x, layer["lo"])
                self.polyline(cr, x, layer["hi"])
                cr.stroke()
                continue
            surf = self.surfaces.get(ch)
            if surf is not None and self.style == "phosphor":
                cr.save()
                cr.translate(self.X(0), self.Y(255.5))
                cr.scale(pw / layer["cols"], (self.Y(-0.5) - self.Y(255.5)) / 256.0)
                cr.set_source_surface(surf, 0, 0)
                cr.get_source().set_filter(cairo.FILTER_GOOD)
                cr.paint()
                cr.restore()
                cr.set_source_rgba(r, g, b, 0.10)
                self.band(cr, x, layer["p05"], layer["p95"])
                cr.set_source_rgba(r, g, b, 0.26)
                self.band(cr, x, layer["p25"], layer["p75"])
                cr.set_line_width(1.3)
            elif surf is not None:
                cr.set_source_rgba(r, g, b, 0.30)
                self.band(cr, x, layer["lo"], layer["hi"])
                cr.set_line_width(2.0)
            else:
                cr.set_line_width(2.0)
            cr.set_line_join(cairo.LINE_JOIN_ROUND)
            cr.set_line_cap(cairo.LINE_CAP_ROUND)
            cr.set_source_rgba(r, g, b, 1.0)
            self.polyline(cr, x, layer["p50"])
            cr.stroke()
        cr.restore()

    def arrow(self, cr, x, y, direction, color, label=None):
        r, g, b = hex_rgb(color)
        s = 7
        cr.set_source_rgb(r, g, b)
        if direction == "right":
            cr.move_to(x, y)
            cr.line_to(x - 2 * s, y - s)
            cr.line_to(x - 2 * s, y + s)
        elif direction == "left":
            cr.move_to(x, y)
            cr.line_to(x + 2 * s, y - s)
            cr.line_to(x + 2 * s, y + s)
        else:  # down
            cr.move_to(x, y)
            cr.line_to(x - s, y - 2 * s + 2)
            cr.line_to(x + s, y - 2 * s + 2)
        cr.close_path()
        cr.fill()
        if label:
            cr.set_source_rgb(0, 0, 0)
            cr.select_font_face("sans-serif", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
            cr.set_font_size(9)
            ext = cr.text_extents(label)
            if direction == "right":
                cr.move_to(x - 2 * s + 1, y + ext.height / 2)
            elif direction == "left":
                cr.move_to(x + s + 1, y + ext.height / 2)
            else:
                cr.move_to(x - ext.width / 2 - 0.5, y - s + 1)
            cr.show_text(label)

    def draw_markers(self, cr, v):
        px, py, pw, ph = self.plot
        clamp = lambda a: min(max(a, ADC_BOT), ADC_TOP)  # noqa: E731
        chans = [(1, CH1_COLOR)] + ([(2, v["ch2_color"])] if v["ch2_on"] else [])
        for ch, color in chans:
            self.arrow(cr, px - 2, self.Y(clamp(v["zero"][ch])), "right", color, str(ch))
        trig_color = v["ch2_color"] if v["trig_src"] == 1 else CH1_COLOR
        self.arrow(cr, px + pw + 2, self.Y(clamp(v["trig_y"])), "left", trig_color, "T")
        tbx = min(max(v["tb_x"], 0), 300)
        self.arrow(cr, self.X(tbx), py - 2, "down", TRIG_POS_COLOR, "T")

    def volts_at(self, v, ch, adc):
        st = v["state"]
        scale_uv = st.get("CH%d Volt Scale (uV)" % ch, 0)
        probe = st.get("CH%d Probe Mode" % ch, 0)
        return (adc - v["zero"][ch]) / ADC_DIV * scale_uv * 1e-6 * (10 ** probe)

    def time_at(self, v, xv):
        return (xv - v["tb_x"]) / ADC_DIV * v["tb_ns"] * 1e-9

    def draw_cursors(self, cr, v):
        px, py, pw, ph = self.plot
        chans = [(1, CH1_COLOR)] + ([(2, v["ch2_color"])] if v["ch2_on"] else [])
        cr.select_font_face("monospace", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        cr.set_line_width(1)
        rows = []
        for i, (xv, adc) in enumerate(self.cursors):
            name, rgb = "AB"[i], hex_rgb(CURSOR_COLORS[i])
            cx, cy = round(self.X(xv)) + 0.5, round(self.Y(adc)) + 0.5
            cr.set_source_rgba(*rgb, 0.85)
            cr.set_dash([6, 4])
            cr.move_to(cx, py)
            cr.line_to(cx, py + ph)
            cr.move_to(px, cy)
            cr.line_to(px + pw, cy)
            cr.stroke()
            cr.set_dash([])
            cr.arc(cx, cy, 3.5, 0, 6.2832)
            cr.fill()
            cr.set_font_size(11)
            cr.rectangle(cx + 2, py + 2, 14, 14)
            cr.fill()
            cr.set_source_rgb(0, 0, 0)
            cr.move_to(cx + 5.5, py + 13)
            cr.show_text(name)
            cells = [(name, rgb), ("t " + fmt_si(self.time_at(v, xv), "s"), (0.9, 0.9, 0.9))]
            cells += [(fmt_si(self.volts_at(v, ch, adc), "V"), hex_rgb(color)) for ch, color in chans]
            rows.append(cells)
        if len(self.cursors) == 2:
            (xa, ya), (xb, yb) = self.cursors
            dt = self.time_at(v, xb) - self.time_at(v, xa)
            cells = [("Δ", (1, 1, 1)), ("t " + fmt_si(dt, "s"), (0.9, 0.9, 0.9))]
            cells += [(fmt_si(self.volts_at(v, ch, yb) - self.volts_at(v, ch, ya), "V"), hex_rgb(color))
                      for ch, color in chans]
            if dt:
                cells.append(("1/Δt " + fmt_si(abs(1.0 / dt), "Hz").lstrip("+"), (0.9, 0.9, 0.9)))
            rows.append(cells)
        cr.set_font_size(12)
        ncol = max(len(r) for r in rows)
        widths = [max((cr.text_extents(r[c][0]).x_advance for r in rows if c < len(r)), default=0) for c in range(ncol)]
        lh, gap = 17, 14
        bw, bh = sum(widths) + gap * (ncol - 1) + 20, lh * len(rows) + 10
        # put the readout in the plot corner that hides the least of the traces
        best = None
        for bx, by in ((px + 8, py + ph - bh - 8), (px + pw - bw - 8, py + ph - bh - 8),
                       (px + 8, py + 22), (px + pw - bw - 8, py + 22)):
            x0, x1 = (bx - px) / pw * 300.0, (bx + bw - px) / pw * 300.0
            a0, a1 = ADC_TOP - (by + bh - py) / ph * 200.0, ADC_TOP - (by - py) / ph * 200.0
            hidden = 0
            for layer in v["layers"].values():
                lx = np.asarray(layer["x"], dtype=float)
                lo, hi = layer.get("lo"), layer.get("hi")
                if lo is None or hi is None:
                    lo = hi = layer["p50"]
                with np.errstate(invalid="ignore"):
                    hidden += int(np.count_nonzero((lx >= x0) & (lx <= x1) & (hi >= a0) & (lo <= a1)) * 300 / max(len(lx), 1))
            hidden += sum(40 for c in self.cursors if x0 <= c[0] <= x1 and a0 <= c[1] <= a1)
            if best is None or hidden < best[0]:
                best = (hidden, bx, by)
        _, bx, by = best
        cr.set_source_rgba(0.08, 0.09, 0.11, 0.92)
        self.rounded_rect(cr, bx, by, bw, bh, 7)
        cr.fill_preserve()
        cr.set_source_rgba(1, 1, 1, 0.15)
        cr.stroke()
        for i, cells in enumerate(rows):
            x = bx + 10
            for c, (text, rgb) in enumerate(cells):
                cr.set_source_rgb(*rgb)
                cr.move_to(x, by + 5 + lh * (i + 1) - 5)
                cr.show_text(text)
                x += widths[c] + gap

    def draw_hover(self, cr, v):
        px, py, pw, ph = self.plot
        hx, hy = self.hover
        if not (px <= hx <= px + pw and py <= hy <= py + ph):
            return
        xv = (hx - px) / pw * 300.0
        adc = ADC_TOP - (hy - py) / ph * 200.0
        cr.set_source_rgba(1, 1, 1, 0.35)
        cr.set_line_width(1)
        cr.set_dash([4, 3])
        cr.move_to(round(hx) + 0.5, py)
        cr.line_to(round(hx) + 0.5, py + ph)
        cr.move_to(px, round(hy) + 0.5)
        cr.line_to(px + pw, round(hy) + 0.5)
        cr.stroke()
        cr.set_dash([])
        lines = [("t  " + fmt_si(self.time_at(v, xv), "s"), (0.9, 0.9, 0.9))]
        lines.append(("1  " + fmt_si(self.volts_at(v, 1, adc), "V"), hex_rgb(CH1_COLOR)))
        if v["ch2_on"]:
            lines.append(("2  " + fmt_si(self.volts_at(v, 2, adc), "V"), hex_rgb(v["ch2_color"])))
        cr.select_font_face("monospace", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        cr.set_font_size(12)
        lh = 16
        tw = max(cr.text_extents(s).x_advance for s, _ in lines)
        bw, bh = tw + 18, lh * len(lines) + 10
        bx = hx + 14 if hx + 14 + bw < px + pw else hx - 14 - bw
        by = hy + 14 if hy + 14 + bh < py + ph else hy - 14 - bh
        cr.set_source_rgba(0.08, 0.09, 0.11, 0.92)
        self.rounded_rect(cr, bx, by, bw, bh, 7)
        cr.fill_preserve()
        cr.set_source_rgba(1, 1, 1, 0.15)
        cr.stroke()
        for i, (s, (r, g, b)) in enumerate(lines):
            cr.set_source_rgb(r, g, b)
            cr.move_to(bx + 9, by + 5 + lh * (i + 1) - 4)
            cr.show_text(s)

    def draw_center_text(self, cr, text, alpha=0.8):
        px, py, pw, ph = self.plot
        cr.select_font_face("sans-serif", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        cr.set_font_size(max(13, min(20, pw / 40)))
        ext = cr.text_extents(text)
        x, y = px + (pw - ext.width) / 2, py + ph / 2 - 30
        cr.set_source_rgba(0.03, 0.04, 0.05, 0.8)
        self.rounded_rect(cr, x - 16, y - ext.height - 10, ext.width + 32, ext.height + 22, 10)
        cr.fill()
        cr.set_source_rgba(1, 1, 1, alpha)
        cr.move_to(x - ext.x_bearing, y)
        cr.show_text(text)


# ----------------------------------------------------------------------------- waveform panel

class ScopePanel(Gtk.Box):
    """Settings pills + canvas + measurement cards; used for the live view and for the saved library."""

    def __init__(self, style):
        super().__init__(spacing=12, vexpand=True, hexpand=True)
        left = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, hexpand=True)
        self.info_row = Adw.WrapBox(child_spacing=8, line_spacing=6)
        self.pill_ch1 = self.pill("CH1")
        self.pill_ch2 = self.pill("CH2")
        self.pill_tb = self.pill("—/div", dim=True)
        self.pill_trig = self.pill(tr("Тригер"), dim=True)
        self.pill_run = self.pill("—", dim=True)
        for p in (self.pill_ch1, self.pill_ch2, self.pill_tb, self.pill_trig, self.pill_run):
            self.info_row.append(p)
        self.pill_ch2.set_visible(False)
        left.append(self.info_row)
        self.canvas = ScopeCanvas()
        self.canvas.style = style
        left.append(self.canvas)
        self.append(left)

        side = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10, width_request=210)
        self.meas_cards = {}
        for ch in (1, 2):
            card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
            card.add_css_class("meas-card")
            title = Gtk.Label(xalign=0)
            title.add_css_class("meas-title")
            title.set_markup('<span foreground="%s">● CH%d</span>' % (CH1_COLOR if ch == 1 else CH2_COLORS[0], ch))
            card.append(title)
            grid = Gtk.Grid(column_spacing=12, row_spacing=3)
            values = {}
            for row, (key, label) in enumerate(MEAS_ROWS):
                l = Gtk.Label(label=label, xalign=0)
                l.add_css_class("meas-label")
                v = Gtk.Label(label="—", xalign=1, hexpand=True)
                v.add_css_class("meas-value")
                grid.attach(l, 0, row, 1, 1)
                grid.attach(v, 1, row, 1, 1)
                values[key] = v
            card.append(grid)
            side.append(card)
            self.meas_cards[ch] = (card, title, values)
        self.meas_cards[2][0].set_visible(False)
        self.meas_scroller = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, child=side,
                                                propagate_natural_width=True)
        self.append(self.meas_scroller)

    @staticmethod
    def pill(text, dim=False):
        l = Gtk.Label(label=text)
        l.add_css_class("pill")
        if dim:
            l.add_css_class("dim")
        return l

    def show_view(self, v):
        self.canvas.set_view(v)
        d = v["disp"]
        self.pill_ch1.set_markup('<span foreground="%s">CH1  %s/div  %s  %s</span>' % (CH1_COLOR, d["c1_vdiv"], d["c1_cpl"], d["c1_prb"]))
        self.pill_ch2.set_visible(v["ch2_on"])
        self.pill_ch2.set_markup('<span foreground="%s">CH2  %s/div  %s  %s</span>' % (v["ch2_color"], d["c2_vdiv"], d["c2_cpl"], d["c2_prb"]))
        self.pill_tb.set_text("%s/div  ·  %s" % (d["tb_str"], v["sample_rate"]) if v["sample_rate"] else "%s/div" % d["tb_str"])
        edge = "↑" if d["trig_edge"] == "Rise" else "↓"
        src = "CH2" if v["trig_src"] == 1 else "CH1"
        mode = tr("Авто") if d["trig_mode"] == "Auto" else tr("Норм.")
        self.pill_trig.set_text("T %s %s %s  %s" % (src, edge, d["trig_lvl_str"], mode))
        self.pill_run.set_text({"Run": "▶ Run", "Stop": "■ Stop", "Wait": "… Wait"}.get(v["run"], v["run"]))
        for ch in (1, 2):
            card, title, values = self.meas_cards[ch]
            card.set_visible(ch == 1 or v["ch2_on"])
            if ch == 2:
                title.set_markup('<span foreground="%s">● CH2</span>' % v["ch2_color"])
            for key, _ in MEAS_ROWS:
                values[key].set_text(v["meas"][ch].get(key, "—"))

    def clear(self, message):
        self.canvas.clear_view(message)
        self.canvas.cursors = []
        self.pill_ch1.set_text("CH1")
        self.pill_ch2.set_visible(False)
        self.pill_tb.set_text("—/div")
        self.pill_trig.set_text(tr("Тригер"))
        self.pill_run.set_text("—")
        for ch in (1, 2):
            card, _title, values = self.meas_cards[ch]
            card.set_visible(ch == 1)
            for label in values.values():
                label.set_text("—")


class Thumb(Gtk.DrawingArea):
    """Miniature of a library item's traces."""

    def __init__(self, thumb):
        super().__init__(valign=Gtk.Align.CENTER)
        self.set_content_width(84)
        self.set_content_height(56)
        self.thumb = thumb
        self.set_draw_func(self.draw)

    def draw(self, _a, cr, w, h):
        ScopeCanvas.rounded_rect(cr, 0, 0, w, h, 6)
        cr.clip()
        cr.set_source_rgb(0.027, 0.035, 0.047)
        cr.paint()
        cr.set_line_width(1)
        cr.set_source_rgba(1, 1, 1, 0.10)
        cr.move_to(0, round(h / 2) + 0.5)
        cr.line_to(w, round(h / 2) + 0.5)
        cr.move_to(round(w / 2) + 0.5, 0)
        cr.line_to(round(w / 2) + 0.5, h)
        cr.stroke()
        cr.set_line_join(cairo.LINE_JOIN_ROUND)
        for color, x, lo, hi in self.thumb:
            ok = np.isfinite(x) & np.isfinite(lo) & np.isfinite(hi)
            if ok.sum() < 2:
                continue
            xs = x[ok] / 300.0 * w
            top = (ADC_TOP - hi[ok]) / 200.0 * h
            bot = (ADC_TOP - lo[ok]) / 200.0 * h
            cr.set_source_rgb(*hex_rgb(color))
            cr.move_to(xs[0], top[0])
            for px, py in zip(xs[1:], top[1:]):
                cr.line_to(px, py)
            for px, py in zip(xs[::-1], bot[::-1]):
                cr.line_to(px, py)
            cr.close_path()
            cr.fill_preserve()
            cr.stroke()


# ----------------------------------------------------------------------------- LCD mirror widget

class LcdView(Gtk.Widget):
    def __init__(self):
        super().__init__(hexpand=True, vexpand=True)
        self.texture = None

    def set_frame(self, w, h, rgb):
        self.texture = Gdk.MemoryTexture.new(w, h, Gdk.MemoryFormat.R8G8B8, GLib.Bytes.new(rgb), w * 3)
        self.queue_draw()

    def do_measure(self, orientation, for_size):
        return (160, 480, -1, -1) if orientation == Gtk.Orientation.HORIZONTAL else (120, 360, -1, -1)

    def do_snapshot(self, snapshot):
        w, h = self.get_width(), self.get_height()
        tw, th = (320, 240) if self.texture is None else (self.texture.get_width(), self.texture.get_height())
        scale = min(w / tw, h / th)
        if scale >= 1:
            scale = max(1, int(scale)) if scale < 4 else scale
        dw, dh = tw * scale, th * scale
        rect = Graphene.Rect().init((w - dw) / 2, (h - dh) / 2, dw, dh)
        if self.texture is None:
            color = Gdk.RGBA()
            color.parse("#0b0d10")
            snapshot.append_color(color, rect)
            return
        snapshot.append_scaled_texture(self.texture, Gsk.ScalingFilter.NEAREST, rect)


# ----------------------------------------------------------------------------- DMM chart

class DmmChart(Gtk.DrawingArea):
    def __init__(self):
        super().__init__(hexpand=True)
        self.set_content_height(170)
        self.points = []          # (t, value)
        self.unit = ""
        self.set_draw_func(self.draw)

    def draw(self, _a, cr, w, h):
        cr.set_source_rgba(1, 1, 1, 0.03)
        ScopeCanvas.rounded_rect(cr, 0.5, 0.5, w - 1, h - 1, 12)
        cr.fill()
        pts = [(t, v) for t, v in self.points if v is not None]
        if len(pts) < 2:
            cr.set_source_rgba(1, 1, 1, 0.35)
            cr.select_font_face("sans-serif", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
            cr.set_font_size(13)
            text = tr("Тут з'явиться графік вимірювань")
            ext = cr.text_extents(text)
            cr.move_to((w - ext.width) / 2, h / 2)
            cr.show_text(text)
            return
        t0, t1 = pts[0][0], pts[-1][0]
        span = max(t1 - t0, 1e-6)
        vals = np.array([v for _, v in pts])
        lo, hi = float(vals.min()), float(vals.max())
        if hi - lo < 1e-12:
            lo, hi = lo - 0.5 * (abs(lo) or 1), hi + 0.5 * (abs(hi) or 1)
        pad = (hi - lo) * 0.12
        lo, hi = lo - pad, hi + pad
        L, R, T, B = 64, 14, 12, 22
        pw, ph = w - L - R, h - T - B
        cr.set_line_width(1)
        cr.select_font_face("monospace", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
        cr.set_font_size(10.5)
        for i in range(5):
            y = T + ph * i / 4
            val = hi - (hi - lo) * i / 4
            cr.set_source_rgba(1, 1, 1, 0.07)
            cr.move_to(L, round(y) + 0.5)
            cr.line_to(L + pw, round(y) + 0.5)
            cr.stroke()
            cr.set_source_rgba(1, 1, 1, 0.45)
            label = "%.4g" % val
            ext = cr.text_extents(label)
            cr.move_to(L - 8 - ext.width, y + 4)
            cr.show_text(label)
        cr.set_source_rgba(1, 1, 1, 0.45)
        label = tr("−%.0f с") % span
        cr.move_to(L, h - 6)
        cr.show_text(label)
        cr.move_to(L + pw - 24, h - 6)
        cr.show_text(tr("зараз"))
        r, g, b = hex_rgb(CH1_COLOR)
        path = [(L + (t - t0) / span * pw, T + (hi - v) / (hi - lo) * ph) for t, v in pts]
        cr.move_to(path[0][0], T + ph)
        for x, y in path:
            cr.line_to(x, y)
        cr.line_to(path[-1][0], T + ph)
        cr.close_path()
        grad = cairo.LinearGradient(0, T, 0, T + ph)
        grad.add_color_stop_rgba(0, r, g, b, 0.28)
        grad.add_color_stop_rgba(1, r, g, b, 0.0)
        cr.set_source(grad)
        cr.fill()
        cr.set_source_rgb(r, g, b)
        cr.set_line_width(2)
        cr.set_line_join(cairo.LINE_JOIN_ROUND)
        for i, (x, y) in enumerate(path):
            (cr.line_to if i else cr.move_to)(x, y)
        cr.stroke()
        x, y = path[-1]
        cr.arc(x, y, 4, 0, 6.2832)
        cr.fill()


# ----------------------------------------------------------------------------- window

class ZeeScopeWindow(Adw.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title=APP_NAME)
        self.set_default_size(1240, 780)
        self.app = app
        self.cfg = app.cfg
        self.last_view = None
        self.last_lcd = None
        self.frame_times = []
        self.lcd_times = []
        self.dmm_points = []
        self.dmm_key = None
        self.dmm_log = None
        self.render_lock = threading.Lock()
        self.link_ok = False
        self.lib_files = []
        self.lib_slots = []
        self.lib_slots_when = None
        self.lib_rows = []
        self.lib_view = None
        self.lib_item = None
        self.lib_want = None
        self.lib_rebuilding = False
        self.slots_asked = False

        self.toasts = Adw.ToastOverlay()
        tv = Adw.ToolbarView()
        self.toasts.set_child(tv)
        self.set_content(self.toasts)

        header = Adw.HeaderBar()
        tv.add_top_bar(header)
        self.stack = Adw.ViewStack()
        switcher = Adw.ViewSwitcher(stack=self.stack, policy=Adw.ViewSwitcherPolicy.WIDE)
        header.set_title_widget(switcher)

        status_box = Gtk.Box(spacing=8, margin_start=6)
        self.dot = Gtk.Box(valign=Gtk.Align.CENTER)
        self.dot.add_css_class("status-dot")
        self.status_label = Gtk.Label(label=tr("Пошук осцилографа…"), ellipsize=Pango.EllipsizeMode.END,
                                      max_width_chars=34)
        self.status_label.add_css_class("dim-label")
        status_box.append(self.dot)
        status_box.append(self.status_label)
        header.pack_start(status_box)

        menu = Gio.Menu()
        sec = Gio.Menu()
        sec.append(tr("Відкрити теку знімків"), "app.open-folder")
        sec.append(tr("Перепідключитися"), "app.reconnect")
        menu.append_section(None, sec)
        baud = Gio.Menu()
        for rate in BAUD_CHOICES:
            baud.append(baud_text(rate), "app.baud::%d" % rate)
        menu.append_submenu(tr("Швидкість зв'язку"), baud)
        live = Gio.Menu()
        for value, label in LIVE_CHOICES:
            live.append(label, "app.live-rate::%g" % value)
        menu.append_submenu(tr("Оновлення наживо"), live)
        lang = Gio.Menu()
        for value, label in LANG_CHOICES:
            lang.append(label, "app.lang::%s" % value)
        menu.append_submenu("Мова / Language", lang)
        sec2 = Gio.Menu()
        sec2.append(tr("Комбінації клавіш"), "app.shortcuts")
        sec2.append(tr("Про ZeeScope"), "app.about")
        menu.append_section(None, sec2)
        header.pack_end(Gtk.MenuButton(icon_name="open-menu-symbolic", menu_model=menu, primary=True,
                                       tooltip_text=tr("Головне меню")))

        self.banner = Adw.Banner(button_label=tr("Повторити"))
        self.banner.connect("button-clicked", lambda *_: app.worker.request("reconnect"))
        tv.add_top_bar(self.banner)

        self.stack.add_titled_with_icon(self.build_scope_page(), "scope", tr("Осцилограф"), "utilities-system-monitor-symbolic")
        self.stack.add_titled_with_icon(self.build_lcd_page(), "lcd", tr("Екран"), "video-display-symbolic")
        self.stack.add_titled_with_icon(self.build_library_page(), "library", tr("Збережені"), "folder-symbolic")
        self.stack.add_titled_with_icon(self.build_dmm_page(), "dmm", tr("Мультиметр"), "accessories-calculator-symbolic")
        self.stack.connect("notify::visible-child-name", self.on_page_changed)
        tv.set_content(self.stack)

        bottom = Adw.ViewSwitcherBar(stack=self.stack)
        tv.add_bottom_bar(bottom)
        bp = Adw.Breakpoint.new(Adw.BreakpointCondition.parse("max-width: 860sp"))
        bp.add_setter(switcher, "policy", Adw.ViewSwitcherPolicy.NARROW)
        bp.add_setter(bottom, "reveal", True)
        bp.add_setter(self.panel.meas_scroller, "visible", False)
        bp.add_setter(self.lib_panel.meas_scroller, "visible", False)
        self.add_breakpoint(bp)
        self.lib_load_cache()
        self.lib_scan()

    # ---- scope page
    def build_scope_page(self):
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.panel = ScopePanel(self.cfg.get("style", "phosphor"))
        self.panel.set_margin_start(12)
        self.panel.set_margin_end(12)
        self.panel.set_margin_top(10)
        self.canvas = self.panel.canvas
        page.append(self.panel)

        bar = Gtk.ActionBar()
        self.live_btn = Gtk.ToggleButton()
        self.live_btn.set_child(Adw.ButtonContent(icon_name="media-playback-start-symbolic", label=tr("Наживо")))
        self.live_btn.set_tooltip_text(tr("Безперервне захоплення (Пробіл)"))
        self.live_btn.connect("toggled", self.on_live_toggled)
        bar.pack_start(self.live_btn)
        cap = Gtk.Button(child=Adw.ButtonContent(icon_name="camera-photo-symbolic", label=tr("Захопити")),
                         tooltip_text=tr("Одне захоплення (C)"))
        cap.connect("clicked", lambda *_: self.app.worker.request("capture"))
        bar.pack_start(cap)
        tg = Adw.ToggleGroup(margin_start=12)
        tg.add(Adw.Toggle(name="phosphor", label=tr("Фосфор"), tooltip=tr("Щільність як на аналоговому осцилографі")))
        tg.add(Adw.Toggle(name="line", label=tr("Лінія"), tooltip=tr("Медіанна лінія з обвідною шуму")))
        tg.set_active_name(self.canvas.style)
        tg.connect("notify::active-name", self.on_style_changed)
        bar.pack_start(tg)
        self.scope_stats = Gtk.Label(label="", ellipsize=Pango.EllipsizeMode.END)
        self.scope_stats.add_css_class("dim-label")
        self.scope_stats.add_css_class("caption")
        bar.set_center_widget(self.scope_stats)
        save = Gtk.Button(child=Adw.ButtonContent(icon_name="document-save-symbolic", label=tr("Зберегти PNG")),
                          tooltip_text=tr("Звіт у високій роздільності (Ctrl+S)"))
        save.connect("clicked", lambda *_: self.save_report())
        csvb = Gtk.Button(child=Adw.ButtonContent(icon_name="x-office-spreadsheet-symbolic", label="CSV"),
                          tooltip_text=tr("Усі точки запису в CSV (Ctrl+E)"))
        csvb.connect("clicked", lambda *_: self.save_csv())
        bar.pack_end(csvb)
        bar.pack_end(save)
        page.append(bar)
        return page

    # ---- library page (saved waveforms: scope flash + files on this computer)
    def build_library_page(self):
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        body = Gtk.Box(vexpand=True)
        self.lib_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.BROWSE)
        self.lib_list.add_css_class("navigation-sidebar")
        self.lib_list.set_header_func(self.lib_header)
        self.lib_list.set_placeholder(Gtk.Label(
            label=tr("Збережених осцилограм ще немає.\n\nНатисніть «Зчитати з осцилографа»\nабо збережіть захоплення на вкладці\n«Осцилограф»."),
            justify=Gtk.Justification.CENTER, margin_top=36, margin_start=12, margin_end=12, css_classes=["dim-label"]))
        self.lib_list.connect("row-selected", self.on_lib_selected)
        body.append(Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, child=self.lib_list,
                                       width_request=300))
        body.append(Gtk.Separator(orientation=Gtk.Orientation.VERTICAL))
        self.lib_panel = ScopePanel(self.cfg.get("style", "phosphor"))
        self.lib_panel.set_margin_start(12)
        self.lib_panel.set_margin_end(12)
        self.lib_panel.set_margin_top(10)
        self.lib_panel.canvas.message = tr("Виберіть осцилограму зі списку")
        body.append(self.lib_panel)
        page.append(body)

        bar = Gtk.ActionBar()
        self.lib_read_btn = Gtk.Button(child=Adw.ButtonContent(icon_name="view-refresh-symbolic", label=tr("Зчитати з осцилографа")),
                                       tooltip_text=tr("Завантажити всі знімки, збережені в пам'яті осцилографа (F5)"))
        self.lib_read_btn.connect("clicked", lambda *_: self.lib_read_scope())
        bar.pack_start(self.lib_read_btn)
        self.lib_spinner = Adw.Spinner(visible=False)
        bar.pack_start(self.lib_spinner)
        self.lib_stats = Gtk.Label(label="", ellipsize=Pango.EllipsizeMode.END)
        self.lib_stats.add_css_class("dim-label")
        self.lib_stats.add_css_class("caption")
        bar.set_center_widget(self.lib_stats)
        self.lib_del_btn = Gtk.Button(icon_name="user-trash-symbolic", tooltip_text=tr("Перемістити файл до смітника (Delete)"))
        self.lib_del_btn.connect("clicked", lambda *_: self.lib_delete())
        self.lib_csv_btn = Gtk.Button(child=Adw.ButtonContent(icon_name="x-office-spreadsheet-symbolic", label="CSV"),
                                      tooltip_text=tr("Експорт точок у CSV (Ctrl+E)"))
        self.lib_csv_btn.connect("clicked", lambda *_: self.save_csv())
        self.lib_png_btn = Gtk.Button(child=Adw.ButtonContent(icon_name="document-save-symbolic", label=tr("Зберегти PNG")),
                                      tooltip_text=tr("Звіт у високій роздільності; знімок з осцилографа також копіюється на комп'ютер (Ctrl+S)"))
        self.lib_png_btn.connect("clicked", lambda *_: self.lib_save_png())
        bar.pack_end(self.lib_del_btn)
        bar.pack_end(self.lib_csv_btn)
        bar.pack_end(self.lib_png_btn)
        page.append(bar)
        self.lib_update_buttons()
        return page

    def lib_header(self, row, before):
        if before is not None and before.item.group == row.item.group:
            row.set_header(None)
            return
        if row.item.group == "scope":
            text = tr("НА ОСЦИЛОГРАФІ")
            if self.lib_slots_when:
                text += tr("  ·  зчитано %s") % datetime.fromtimestamp(self.lib_slots_when).strftime("%d.%m %H:%M")
        else:
            text = tr("НА КОМП'ЮТЕРІ")
        label = Gtk.Label(label=text, xalign=0)
        label.add_css_class("lib-header")
        row.set_header(label)

    def lib_rebuild(self, select=None):
        """Refill the list, keeping (or setting) the selection by item key."""
        want = select or self.lib_want or (self.lib_item.key if self.lib_item else None)
        self.lib_want = None
        prev = self.lib_item
        self.lib_rebuilding = True
        self.lib_list.remove_all()
        self.lib_rows = []
        chosen = None
        for item in self.lib_slots + self.lib_files:
            row = Gtk.ListBoxRow()
            box = Gtk.Box(spacing=10, margin_top=4, margin_bottom=4)
            box.append(Thumb(item.thumb))
            text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, valign=Gtk.Align.CENTER)
            title = Gtk.Label(label=item.title, xalign=0, ellipsize=Pango.EllipsizeMode.END)
            sub = Gtk.Label(label=item.subtitle, xalign=0, ellipsize=Pango.EllipsizeMode.END)
            sub.add_css_class("caption")
            sub.add_css_class("dim-label")
            text.append(title)
            text.append(sub)
            box.append(text)
            row.set_child(box)
            row.item = item
            self.lib_rows.append(row)
            self.lib_list.append(row)
            if item.key == want:
                chosen = row
        if chosen is not None:
            self.lib_list.select_row(chosen)
        self.lib_rebuilding = False
        if chosen is None:
            if prev is not None:
                self.lib_show(None)
        elif prev is None or prev.key != chosen.item.key or prev.digest != chosen.item.digest:
            self.lib_show(chosen.item)
        else:
            self.lib_item = chosen.item
        parts = []
        if self.lib_slots:
            parts.append(tr("%d на осцилографі") % len(self.lib_slots))
        parts.append(tr("%d на комп'ютері") % len(self.lib_files))
        self.lib_stats.set_text(" · ".join(parts))

    def lib_scan(self, select=None):
        """Re-read the files folder in the background."""
        if select:
            self.lib_want = select

        def run():
            try:
                items = scan_library()
            except Exception:
                traceback.print_exc()
                return

            def done():
                self.lib_files = items
                self.lib_rebuild()
            GLib.idle_add(done)
        threading.Thread(target=run, daemon=True).start()

    def lib_load_cache(self):
        path = os.path.join(cache_dir(), "slots.bin")
        try:
            with open(path, "rb") as f:
                blob = f.read()
            self.lib_slots = slot_items(blob)
            self.lib_slots_when = os.path.getmtime(path)
        except OSError:
            pass

    def lib_read_scope(self):
        if not self.lib_read_btn.get_sensitive():
            return
        self.slots_asked = True
        self.lib_read_btn.set_sensitive(False)
        self.lib_spinner.set_visible(True)
        self.app.worker.request("slots")
        self.lib_read_serial = getattr(self, "lib_read_serial", 0) + 1
        serial = self.lib_read_serial

        def give_up():      # never leave the button dead if the answer got lost
            if serial == self.lib_read_serial and not self.lib_read_btn.get_sensitive():
                self.on_slots(None)
            return False
        GLib.timeout_add_seconds(20, give_up)

    def on_slots(self, blob):
        self.lib_read_btn.set_sensitive(True)
        self.lib_spinner.set_visible(False)
        if blob is None:
            return
        try:
            with open(os.path.join(cache_dir(), "slots.bin"), "wb") as f:
                f.write(blob)
        except OSError:
            pass
        self.lib_slots = slot_items(blob)
        self.lib_slots_when = time.time()
        self.lib_rebuild()
        self.toast(tr("У пам'яті осцилографа %d збережених знімків") % len(self.lib_slots) if self.lib_slots
                   else tr("У пам'яті осцилографа немає збережених знімків"))

    def on_lib_selected(self, _list, row):
        if self.lib_rebuilding:
            return
        self.lib_show(row.item if row is not None else None)

    def lib_show(self, item):
        changed = item is None or self.lib_item is None or item.key != self.lib_item.key
        self.lib_item = item
        self.lib_view = None
        if item is not None:
            try:
                columns = max(300, min(1400, self.lib_panel.canvas.plot_width()))
                self.lib_view = build_any_view(item.raw, columns)
            except Exception as e:
                self.toast(tr("Не вдалося відкрити: %s") % e)
        if changed:
            self.lib_panel.canvas.cursors = []
        if self.lib_view is None:
            self.lib_panel.clear(tr("Виберіть осцилограму зі списку"))
        else:
            self.lib_panel.show_view(self.lib_view)
        self.lib_update_buttons()

    def lib_update_buttons(self):
        item = self.lib_item if self.lib_view is not None else None
        self.lib_png_btn.set_sensitive(item is not None)
        self.lib_csv_btn.set_sensitive(item is not None)
        self.lib_del_btn.set_sensitive(item is not None and item.group == "file")

    def lib_select(self, key):
        self.stack.set_visible_child_name("library")
        for row in self.lib_rows:
            if row.item.key == key:
                self.lib_list.select_row(row)
                return
        self.lib_scan(select=key)

    def lib_save_png(self):
        item, v = self.lib_item, self.lib_view
        if item is None or v is None:
            self.toast(tr("Спершу виберіть осцилограму"))
            return
        data = item.raw
        if item.path:
            stem = os.path.splitext(item.path)[0]
        else:
            twin = next((it for it in self.lib_files if it.digest == item.digest), None)
            stem = os.path.splitext(twin.path)[0] if twin else \
                os.path.join(pictures_dir(), "ZeeScope_Saved_%s_%02d" % (stamp(), item.slot))

        def work():
            if not os.path.exists(stem + ".bin"):
                with open(stem + ".bin", "wb") as f:
                    f.write(data)
            if v["kind"] == "fpga":
                z.fpga_capture_process_buffer(data, stem, report_args())
            else:
                z.process_capture(data, stem, report_args())
            import matplotlib.pyplot as plt
            plt.close("all")
            return stem + ".png"
        self.toast(tr("Рендеринг звіту…"))
        self.in_background(work, tr("Звіт збережено"), after=None if item.path else self.lib_scan)

    def lib_delete(self):
        item = self.lib_item
        if item is None or item.group != "file":
            return
        try:
            Gio.File.new_for_path(item.path).trash(None)
            png = os.path.splitext(item.path)[0] + ".png"
            if os.path.exists(png):
                Gio.File.new_for_path(png).trash(None)
        except GLib.Error as e:
            self.toast(tr("Не вдалося видалити: %s") % e.message)
            return
        idx = self.lib_files.index(item)
        self.lib_files.remove(item)
        nxt = self.lib_files[min(idx, len(self.lib_files) - 1)].key if self.lib_files else None
        self.lib_item = None
        self.lib_rebuild(select=nxt)
        self.toast(tr("Переміщено до смітника: %s") % os.path.basename(item.path))

    # ---- LCD page
    def build_lcd_page(self):
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        frame = Gtk.Box(halign=Gtk.Align.FILL, valign=Gtk.Align.FILL, vexpand=True, hexpand=True,
                        margin_start=24, margin_end=24, margin_top=18, margin_bottom=18)
        frame.add_css_class("lcd-card")
        self.lcd = LcdView()
        frame.append(self.lcd)
        page.append(frame)
        bar = Gtk.ActionBar()
        self.lcd_live_btn = Gtk.ToggleButton()
        self.lcd_live_btn.set_child(Adw.ButtonContent(icon_name="media-playback-start-symbolic", label=tr("Наживо")))
        self.lcd_live_btn.set_tooltip_text(tr("Дзеркало екрана осцилографа (Пробіл)"))
        self.lcd_live_btn.connect("toggled", self.on_lcd_live_toggled)
        bar.pack_start(self.lcd_live_btn)
        shot = Gtk.Button(child=Adw.ButtonContent(icon_name="camera-photo-symbolic", label=tr("Оновити")),
                          tooltip_text=tr("Один знімок екрана (C)"))
        shot.connect("clicked", lambda *_: self.app.worker.request("lcd"))
        bar.pack_start(shot)
        self.lcd_stats = Gtk.Label(label=tr("Працює в усіх режимах: осцилограф, генератор, меню"), ellipsize=Pango.EllipsizeMode.END)
        self.lcd_stats.add_css_class("dim-label")
        self.lcd_stats.add_css_class("caption")
        bar.set_center_widget(self.lcd_stats)
        save = Gtk.Button(child=Adw.ButtonContent(icon_name="document-save-symbolic", label=tr("Зберегти PNG")),
                          tooltip_text="Ctrl+S")
        save.connect("clicked", lambda *_: self.save_lcd())
        bar.pack_end(save)
        page.append(bar)
        return page

    # ---- DMM page
    def build_dmm_page(self):
        self.dmm_stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE)
        empty = Adw.StatusPage(icon_name="accessories-calculator-symbolic", title=tr("Мультиметр"),
                               description=tr("Відкрийте мультиметр на осцилографі в <b>повноекранному</b> режимі "
                                           "(меню персоналізації → DMM → на весь екран).\n"
                                           "ZeeScope сам перемкнеться на 2400 бод і покаже показання тут."))
        self.dmm_stack.add_named(empty, "empty")

        live = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        clamp = Adw.Clamp(maximum_size=900, vexpand=True)
        col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14, margin_top=18, margin_bottom=18,
                      margin_start=12, margin_end=12)
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        card.add_css_class("big-card")
        self.dmm_flags = Gtk.Box(spacing=6, halign=Gtk.Align.START)
        card.append(self.dmm_flags)
        row = Gtk.Box(spacing=18, halign=Gtk.Align.CENTER)
        self.dmm_value = Gtk.Label(label="—")
        self.dmm_value.add_css_class("dmm-value")
        self.dmm_unit = Gtk.Label(label="", valign=Gtk.Align.END, margin_bottom=22)
        self.dmm_unit.add_css_class("dmm-unit")
        row.append(self.dmm_value)
        row.append(self.dmm_unit)
        card.append(row)
        stats = Gtk.Box(spacing=0, homogeneous=True)
        self.dmm_stats = {}
        for key, label in (("min", tr("Мін")), ("max", tr("Макс")), ("avg", tr("Середнє")), ("n", tr("Вимірів"))):
            b = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            l = Gtk.Label(label=label)
            l.add_css_class("dmm-stat-label")
            v = Gtk.Label(label="—")
            v.add_css_class("dmm-stat-value")
            b.append(l)
            b.append(v)
            stats.append(b)
            self.dmm_stats[key] = v
        card.append(stats)
        col.append(card)
        self.dmm_chart = DmmChart()
        col.append(self.dmm_chart)
        clamp.set_child(col)
        live.append(clamp)
        bar = Gtk.ActionBar()
        reset = Gtk.Button(child=Adw.ButtonContent(icon_name="edit-clear-all-symbolic", label=tr("Скинути")))
        reset.connect("clicked", lambda *_: self.dmm_reset())
        bar.pack_start(reset)
        self.dmm_rec = Gtk.ToggleButton(child=Adw.ButtonContent(icon_name="media-record-symbolic", label=tr("Запис у CSV")))
        self.dmm_rec.connect("toggled", self.on_dmm_record)
        bar.pack_end(self.dmm_rec)
        self.dmm_file = Gtk.Label(label="", ellipsize=Pango.EllipsizeMode.MIDDLE)
        self.dmm_file.add_css_class("dim-label")
        self.dmm_file.add_css_class("caption")
        bar.set_center_widget(self.dmm_file)
        live.append(bar)
        self.dmm_stack.add_named(live, "live")
        return self.dmm_stack

    # ---- events from worker
    def on_event(self, kind, payload):
        if kind == "status":
            self.on_status(payload)
        elif kind == "scope":
            self.on_scope(payload)
        elif kind == "scope-busy":
            if self.canvas.view is not None:
                self.canvas.busy = True
                self.canvas.queue_draw()
            else:
                self.canvas.message = tr("Очікування тригера…")
                self.canvas.queue_draw()
        elif kind == "lcd":
            self.on_lcd(payload)
        elif kind == "dmm":
            self.on_dmm(payload)
        elif kind == "dmm-mode":
            if payload:
                self.stack.set_visible_child_name("dmm")
        elif kind == "push":
            self.on_push(payload)
        elif kind == "slots":
            self.on_slots(payload)
        elif kind == "toast":
            self.toast(payload)
        return False

    def on_status(self, st):
        for cls in ("ok", "wait", "bad", "dmm"):
            self.dot.remove_css_class(cls)
        self.dot.add_css_class(st["state"])
        self.status_label.set_text(st["text"])
        self.link_ok = st["state"] == "ok"
        self.lib_auto_read()
        if st["state"] == "bad":
            self.banner.set_title(st["text"])
            self.banner.set_revealed(True)
        else:
            self.banner.set_revealed(False)
        if st["state"] == "ok" and self.canvas.view is None:
            self.canvas.message = tr("Натисніть «Наживо» або «Захопити»")
            self.canvas.queue_draw()

    def on_scope(self, v):
        self.last_view = v
        self.panel.show_view(v)
        now = time.monotonic()
        self.frame_times = [t for t in self.frame_times if now - t < 5] + [now]
        fps = (len(self.frame_times) - 1) / (self.frame_times[-1] - self.frame_times[0]) if len(self.frame_times) > 1 else 0
        self.scope_stats.set_text(tr("%s точок · передача %.2f с%s") % (
            "{:,}".format(v["samples"]).replace(",", " "), v["xfer"], tr(" · %.1f кадр/с") % fps if fps else ""))
        self.app.worker.columns = max(300, min(1400, self.canvas.plot_width()))

    def on_lcd(self, f):
        self.last_lcd = f
        self.lcd.set_frame(f["w"], f["h"], f["rgb"])
        now = time.monotonic()
        self.lcd_times = [t for t in self.lcd_times if now - t < 5] + [now]
        fps = (len(self.lcd_times) - 1) / (self.lcd_times[-1] - self.lcd_times[0]) if len(self.lcd_times) > 1 else 0
        self.lcd_stats.set_text(tr("%d×%d · передача %.2f с%s") % (f["w"], f["h"], f["xfer"], tr(" · %.1f кадр/с") % fps if fps else ""))

    def on_dmm(self, r):
        self.dmm_stack.set_visible_child_name("live")
        if r["key"] != self.dmm_key:
            self.dmm_key = r["key"]
            self.dmm_points = []
        self.dmm_value.set_text(r["text"])
        self.dmm_unit.set_text(r["prefix"] + r["unit"])
        child = self.dmm_flags.get_first_child()
        while child:
            nxt = child.get_next_sibling()
            self.dmm_flags.remove(child)
            child = nxt
        for f in r["flags"] + ([tr("БАТ")] if r["low_batt"] else []):
            l = Gtk.Label(label=f)
            l.add_css_class("dmm-flag")
            if f == tr("БАТ"):
                l.add_css_class("warn")
            self.dmm_flags.append(l)
        now = time.monotonic()
        self.dmm_points.append((now, r["value"]))
        self.dmm_points = [p for p in self.dmm_points if now - p[0] <= 120]
        vals = [v for _, v in self.dmm_points if v is not None]
        unit = r["prefix"] + r["unit"]
        fmt = lambda x: ("%.4g" % x).replace("-", "−") + " " + unit  # noqa: E731
        if vals:
            self.dmm_stats["min"].set_text(fmt(min(vals)))
            self.dmm_stats["max"].set_text(fmt(max(vals)))
            self.dmm_stats["avg"].set_text(fmt(sum(vals) / len(vals)))
        self.dmm_stats["n"].set_text(str(len(vals)))
        self.dmm_chart.points = self.dmm_points
        self.dmm_chart.queue_draw()
        if self.dmm_log:
            ts = datetime.now().isoformat(timespec="milliseconds")
            self.dmm_log.write("%s,%s,%s,%s,%s\n" % (ts, "" if r["value"] is None else r["value"],
                                                   "" if r["base"] is None else "%.9g" % r["base"],
                                                   unit, " ".join(r["flags"])))
            self.dmm_log.flush()

    def dmm_reset(self):
        self.dmm_points = []
        for v in self.dmm_stats.values():
            v.set_text("—")
        self.dmm_chart.points = []
        self.dmm_chart.queue_draw()

    def on_dmm_record(self, btn):
        if btn.get_active():
            path = os.path.join(documents_dir(), "ZeeScope_DMM_%s.csv" % stamp())
            self.dmm_log = open(path, "w")
            self.dmm_log.write("time,value,value_si,unit,flags\n")
            self.dmm_file.set_text(path)
            self.toast(tr("Запис у %s") % os.path.basename(path))
        elif self.dmm_log:
            path = self.dmm_log.name
            self.dmm_log.close()
            self.dmm_log = None
            self.dmm_file.set_text("")
            self.toast_open(tr("Запис збережено"), path)

    # ---- controls
    def on_page_changed(self, *_):
        self.app.worker.page = self.stack.get_visible_child_name()
        self.lib_auto_read()

    def lib_auto_read(self):
        """First visit of the library with a linked scope: fetch its saved screenshots without being asked."""
        if not self.slots_asked and self.link_ok and self.stack.get_visible_child_name() == "library":
            self.lib_read_scope()

    def on_live_toggled(self, btn):
        on = btn.get_active()
        self.app.worker.live_scope = on
        btn.get_child().set_icon_name("media-playback-pause-symbolic" if on else "media-playback-start-symbolic")
        (btn.add_css_class if on else btn.remove_css_class)("suggested-action")

    def on_lcd_live_toggled(self, btn):
        on = btn.get_active()
        self.app.worker.live_lcd = on
        btn.get_child().set_icon_name("media-playback-pause-symbolic" if on else "media-playback-start-symbolic")
        (btn.add_css_class if on else btn.remove_css_class)("suggested-action")

    def on_style_changed(self, tg, _p):
        self.canvas.style = tg.get_active_name() or "phosphor"
        self.cfg["style"] = self.canvas.style
        save_config(self.cfg)
        self.canvas.queue_draw()
        self.lib_panel.canvas.style = self.canvas.style
        self.lib_panel.canvas.queue_draw()

    def toggle_live(self):
        page = self.stack.get_visible_child_name()
        if page == "scope":
            self.live_btn.set_active(not self.live_btn.get_active())
        elif page == "lcd":
            self.lcd_live_btn.set_active(not self.lcd_live_btn.get_active())

    def capture(self):
        page = self.stack.get_visible_child_name()
        if page in ("scope", "lcd"):
            self.app.worker.request("capture" if page == "scope" else "lcd")

    def save(self):
        page = self.stack.get_visible_child_name()
        if page == "scope":
            self.save_report()
        elif page == "lcd":
            self.save_lcd()
        elif page == "library":
            self.lib_save_png()

    # ---- saving
    def toast(self, text):
        self.toasts.add_toast(Adw.Toast(title=text, timeout=3))

    def toast_open(self, text, path):
        t = Adw.Toast(title=text, button_label=tr("Відкрити"), timeout=5)
        t.connect("button-clicked", lambda *_: Gtk.FileLauncher.new(Gio.File.new_for_path(path)).launch(self, None, None))
        self.toasts.add_toast(t)

    def in_background(self, work, done_text, after=None):
        def run():
            try:
                with self.render_lock, quiet():
                    path = work()
                GLib.idle_add(self.toast_open, done_text, path)
                if after:
                    GLib.idle_add(lambda: after() and False)
            except Exception as e:
                traceback.print_exc()
                GLib.idle_add(self.toast, tr("Не вдалося зберегти: %s") % e)
        threading.Thread(target=run, daemon=True).start()

    def save_report(self):
        v = self.last_view
        if v is None:
            self.toast(tr("Спершу захопіть сигнал"))
            return
        stem = os.path.join(pictures_dir(), "ZeeScope_%s" % stamp())
        data = v["raw"]

        def work():
            with open(stem + ".bin", "wb") as f:
                f.write(data)
            z.fpga_capture_process_buffer(data, stem, report_args())
            import matplotlib.pyplot as plt
            plt.close("all")
            return stem + ".png"
        self.toast(tr("Рендеринг звіту…"))
        self.in_background(work, tr("Звіт збережено"), after=self.lib_scan)

    def save_csv(self):
        if self.stack.get_visible_child_name() == "library":
            v, item = self.lib_view, self.lib_item
            if v is None:
                self.toast(tr("Спершу виберіть осцилограму"))
                return
            name = os.path.splitext(os.path.basename(item.path))[0] if item.path else \
                "ZeeScope_Saved_%s_%02d" % (stamp(), item.slot)
        else:
            v, name = self.last_view, "ZeeScope_%s" % stamp()
            if v is None:
                self.toast(tr("Спершу захопіть сигнал"))
                return
        stem = os.path.join(documents_dir(), name)
        data = v["raw"]

        def work():
            if v["kind"] == "saved":
                z.save_csv(data, stem, v["state"])
            else:
                info, ch1, ch2 = z.fpga_capture_parse(data)
                _buf, state = z.fpga_capture_state_dict(info)
                z.save_capture_csv(stem, info, state, ch1, ch2, 0, len(ch1), 0.0)
            return stem + ".csv"
        self.in_background(work, tr("CSV збережено"))

    def save_lcd(self):
        f = self.last_lcd
        if f is None:
            self.toast(tr("Спершу отримайте знімок екрана"))
            return
        path = os.path.join(pictures_dir(), "ZeeScope_LCD_%s.png" % stamp())

        def work():
            from PIL import Image
            Image.frombytes("RGB", (f["w"], f["h"]), f["rgb"]).save(path)
            return path
        self.in_background(work, tr("Знімок екрана збережено"))

    def on_push(self, data):
        """A saved screenshot opened on the scope arrives unsolicited: file it in the library (once)."""
        digest = hashlib.sha1(data).hexdigest()
        known = next((it for it in self.lib_files if it.digest == digest), None)
        if known is not None:
            if self.stack.get_visible_child_name() == "library":
                self.lib_select(known.key)
            else:
                t = Adw.Toast(title=tr("Цей знімок уже є в збережених"), button_label=tr("Показати"), timeout=5)
                t.connect("button-clicked", lambda *_: self.lib_select(known.key))
                self.toasts.add_toast(t)
            return
        stem = os.path.join(pictures_dir(), "ZeeScope_Saved_%s" % stamp())
        try:
            with open(stem + ".bin", "wb") as f:
                f.write(data)
        except OSError as e:
            self.toast(tr("Не вдалося зберегти: %s") % e)
            return
        key = ("file", stem + ".bin")
        if self.stack.get_visible_child_name() == "library":
            self.lib_scan(select=key)
            self.toast(tr("Отримано знімок з осцилографа"))
        else:
            self.lib_scan()
            t = Adw.Toast(title=tr("Отримано знімок з осцилографа"), button_label=tr("Показати"), timeout=5)
            t.connect("button-clicked", lambda *_: self.lib_select(key))
            self.toasts.add_toast(t)


# ----------------------------------------------------------------------------- application

class ZeeScopeApp(Adw.Application):
    def __init__(self, test_screenshot=None, demo=None):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.NON_UNIQUE if test_screenshot else Gio.ApplicationFlags.DEFAULT_FLAGS)
        self.cfg = load_config()
        self.worker = None
        self.win = None
        self.test_screenshot = test_screenshot
        self.demo = demo
        self.connect("activate", self.on_activate)
        self.connect("shutdown", self.on_shutdown)

    def on_activate(self, _app):
        if self.win:
            self.win.present()
            return
        Adw.StyleManager.get_default().set_color_scheme(Adw.ColorScheme.FORCE_DARK)
        css = Gtk.CssProvider()
        css.load_from_string(CSS)
        Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), css,
                                                  Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        icons = Gtk.IconTheme.get_for_display(Gdk.Display.get_default())
        icons.add_search_path(HERE)
        self.win = ZeeScopeWindow(self)
        self.win.set_icon_name(APP_ID)

        def emit(kind, payload):
            GLib.idle_add(self.win.on_event, kind, payload)
        if self.demo is None:
            self.worker = Worker(emit, self.cfg["baud"])
            self.worker.live_interval = self.cfg["live_interval"]
            self.worker.start()
        else:
            self.worker = Worker(emit, self.cfg["baud"])   # not started: demo feeds events
            self.demo(self.win)
        self.add_actions()
        self.win.present()
        if self.test_screenshot:
            GLib.timeout_add(1500, self.dump_screenshot)

    def add_actions(self):
        def act(name, cb, accels=None, param=None, state=None):
            if state is not None:
                a = Gio.SimpleAction.new_stateful(name, param, state)
            else:
                a = Gio.SimpleAction.new(name, param)
            a.connect("activate", cb)
            self.add_action(a)
            if accels:
                self.set_accels_for_action("app." + name, accels)
            return a
        w = self.win
        act("open-folder", lambda *_: Gtk.FileLauncher.new(Gio.File.new_for_path(pictures_dir())).launch(w, None, None))
        act("reconnect", lambda *_: self.worker.request("reconnect"), ["<Ctrl>r"])
        act("about", lambda *_: self.show_about())
        act("shortcuts", lambda *_: self.show_shortcuts(), ["<Ctrl>question"])
        act("toggle-live", lambda *_: w.toggle_live(), ["space"])
        act("capture", lambda *_: w.capture(), ["c"])
        act("save", lambda *_: w.save(), ["<Ctrl>s"])
        act("csv", lambda *_: w.save_csv(), ["<Ctrl>e"])
        act("quit", lambda *_: self.quit(), ["<Ctrl>q"])
        act("lib-refresh", lambda *_: w.stack.get_visible_child_name() == "library" and w.lib_read_scope(), ["F5"])
        act("lib-delete", lambda *_: w.stack.get_visible_child_name() == "library" and w.lib_delete(), ["Delete"])
        for i, name in enumerate(("scope", "lcd", "library", "dmm"), 1):
            act("page-%d" % i, lambda *_a, n=name: w.stack.set_visible_child_name(n), ["<Alt>%d" % i, "<Ctrl>%d" % i])

        def on_baud(action, value):
            action.set_state(value)
            rate = int(value.get_string())
            self.cfg["baud"] = rate
            save_config(self.cfg)
            self.worker.request("baud", rate=rate)
        act("baud", on_baud, param=GLib.VariantType.new("s"), state=GLib.Variant("s", str(self.cfg["baud"])))

        def on_live_rate(action, value):
            action.set_state(value)
            self.cfg["live_interval"] = float(value.get_string())
            save_config(self.cfg)
            self.worker.live_interval = self.cfg["live_interval"]
            self.worker.next_live = 0.0
        act("live-rate", on_live_rate, param=GLib.VariantType.new("s"),
            state=GLib.Variant("s", "%g" % self.cfg["live_interval"]))

        def on_lang(action, value):
            action.set_state(value)
            self.cfg["lang"] = value.get_string()
            save_config(self.cfg)
            w.toast("Мову буде змінено після перезапуску програми · The language changes after a restart")
        act("lang", on_lang, param=GLib.VariantType.new("s"), state=GLib.Variant("s", self.cfg["lang"]))

    def show_about(self):
        about = Adw.AboutDialog(application_name=APP_NAME, application_icon=APP_ID, version=VERSION,
                                comments=tr("GNOME-програма для осцилографа Zeeweii DSO3D12 з прошивкою ZeeTweak 5.x: "
                                         "живий сигнал з FPGA, дзеркало екрана, збережені осцилограми й мультиметр."),
                                website="https://github.com/taligentx/ZeeTweak",
                                license_type=Gtk.License.GPL_3_0)
        about.add_credit_section(tr("Протокол і прошивка"), ["ZeeTweak — taligentx https://github.com/taligentx/ZeeTweak"])
        about.present(self.win)

    def show_shortcuts(self):
        dlg = Adw.ShortcutsDialog()
        sec = Adw.ShortcutsSection(title="ZeeScope")
        for accel, title in (("space", tr("Наживо / пауза")), ("c", tr("Захопити")), ("<Ctrl>s", tr("Зберегти PNG")),
                             ("<Ctrl>e", tr("Експорт CSV")), ("<Alt>1", tr("Осцилограф")), ("<Alt>2", tr("Екран")),
                             ("<Alt>3", tr("Збережені")), ("<Alt>4", tr("Мультиметр")),
                             ("F5", tr("Зчитати знімки з осцилографа")), ("Delete", tr("Видалити збережений файл")), ("<Ctrl>r", tr("Перепідключитися")), ("<Ctrl>q", tr("Вийти"))):
            sec.add(Adw.ShortcutsItem(title=title, accelerator=accel))
        dlg.add(sec)
        dlg.present(self.win)

    def dump_screenshot(self):
        w = self.win
        paintable = Gtk.WidgetPaintable.new(w)
        width, height = w.get_width(), w.get_height()
        snap = Gtk.Snapshot()
        paintable.snapshot(snap, width, height)
        node = snap.to_node()
        renderer = w.get_native().get_renderer()
        tex = renderer.render_texture(node, Graphene.Rect().init(0, 0, width, height))
        tex.save_to_png(self.test_screenshot)
        print("screenshot:", self.test_screenshot, width, height)
        self.quit()
        return False

    def on_shutdown(self, _app):
        if self.worker:
            self.worker.stop()
            if self.worker.is_alive():
                self.worker.join(timeout=1.5)
        if self.win and self.win.dmm_log:
            self.win.dmm_log.close()


def main():
    ap = argparse.ArgumentParser(add_help=False)
    ap.add_argument("--screenshot")
    ap.add_argument("--demo")
    args, rest = ap.parse_known_args()
    demo = None
    if args.demo:
        sys.path.insert(0, os.path.dirname(os.path.abspath(args.demo)))
        demo = __import__(os.path.splitext(os.path.basename(args.demo))[0]).demo
    app = ZeeScopeApp(test_screenshot=args.screenshot, demo=demo)
    return app.run([sys.argv[0]] + rest)


if __name__ == "__main__":
    sys.exit(main())
