"""Minimal user-space CH340 serial driver (libusb-1.0 via ctypes, asynchronous reads).

Why: on Linux, opening /dev/ttyUSB0 makes the kernel assert DTR/RTS (and re-configure the
chip), and the DSO3D12 powers itself off when that happens on a running scope.  Talking to
the CH340 directly over libusb lets us set the baud rate and move data without ever touching
the modem-control lines or re-running the chip init the kernel already did at plug-in.

Reads use a deep queue of asynchronous one-packet transfers, so the host keeps polling the
chip even while Python is busy (the CH340 only buffers a few dozen bytes; at 1 Mbaud a short
pause in a synchronous read loop drops data and stalls transfers).

The object mimics the small part of pyserial's API that zeetweak.ScopeLink uses:
write/flush/read/in_waiting/reset_input_buffer/baudrate/timeout/close.
"""

import ctypes
import ctypes.util
import threading
import time

VID, PID = 0x1A86, 0x7523
EP_OUT, EP_IN = 0x02, 0x82
REQ_READ_VERSION = 0x5F
REQ_WRITE_REG = 0x9A
REG_PRESCALER, REG_DIVISOR = 0x12, 0x13
REG_LCR, REG_LCR2 = 0x18, 0x25
LCR_8N1_RX_TX = 0xC3
CLKRATE = 48_000_000
PKT = 32            # CH340 bulk wMaxPacketSize: one packet per transfer, so nothing waits for a fill
QUEUE = 64          # queued IN transfers (64 x 32 B = 20 ms of data at 1 Mbaud)

TRANSFER_TYPE_BULK = 2
TRANSFER_COMPLETED = 0
TRANSFER_CANCELLED = 3
ERROR_TIMEOUT = -7
ERROR_INTERRUPTED = -10


class Ch340Error(OSError):
    pass


class _Transfer(ctypes.Structure):
    pass


_CB = ctypes.CFUNCTYPE(None, ctypes.POINTER(_Transfer))
_Transfer._fields_ = [
    ("dev_handle", ctypes.c_void_p),
    ("flags", ctypes.c_uint8),
    ("endpoint", ctypes.c_ubyte),
    ("type", ctypes.c_ubyte),
    ("timeout", ctypes.c_uint),
    ("status", ctypes.c_int),
    ("length", ctypes.c_int),
    ("actual_length", ctypes.c_int),
    ("callback", _CB),
    ("user_data", ctypes.c_void_p),
    ("buffer", ctypes.c_void_p),
    ("num_iso_packets", ctypes.c_int),
]


class _Timeval(ctypes.Structure):
    _fields_ = [("tv_sec", ctypes.c_long), ("tv_usec", ctypes.c_long)]


_lib = None


def _libusb():
    global _lib
    if _lib is None:
        lib = ctypes.CDLL(ctypes.util.find_library("usb-1.0") or "libusb-1.0.so.0")
        vp, i, u8, u16, u32 = ctypes.c_void_p, ctypes.c_int, ctypes.c_uint8, ctypes.c_uint16, ctypes.c_uint
        xp = ctypes.POINTER(_Transfer)
        sig = {
            "libusb_init": ([ctypes.POINTER(vp)], i),
            "libusb_exit": ([vp], None),
            "libusb_open_device_with_vid_pid": ([vp, u16, u16], vp),
            "libusb_close": ([vp], None),
            "libusb_kernel_driver_active": ([vp, i], i),
            "libusb_detach_kernel_driver": ([vp, i], i),
            "libusb_claim_interface": ([vp, i], i),
            "libusb_release_interface": ([vp, i], i),
            "libusb_control_transfer": ([vp, u8, u8, u16, u16, vp, u16, u32], i),
            "libusb_bulk_transfer": ([vp, ctypes.c_ubyte, vp, i, ctypes.POINTER(i), u32], i),
            "libusb_alloc_transfer": ([i], xp),
            "libusb_free_transfer": ([xp], None),
            "libusb_submit_transfer": ([xp], i),
            "libusb_cancel_transfer": ([xp], i),
            "libusb_handle_events_timeout_completed": ([vp, ctypes.POINTER(_Timeval), ctypes.POINTER(i)], i),
            "libusb_error_name": ([i], ctypes.c_char_p),
        }
        for name, (args, res) in sig.items():
            fn = getattr(lib, name)
            fn.argtypes, fn.restype = args, res
        _lib = lib
    return _lib


def _err(rc):
    try:
        return _libusb().libusb_error_name(rc).decode()
    except Exception:
        return str(rc)


def present():
    try:
        import usb.core
        return usb.core.find(idVendor=VID, idProduct=PID) is not None
    except Exception:
        return False


def _clk_div(ps, fact):
    return 1 << (12 - 3 * ps - fact)


def divisor(speed, version):
    """Same divisor/prescaler search as the Linux ch341 driver."""
    min_rates = [CLKRATE // (_clk_div(ps, 1) * 512) for ps in range(4)]
    fact = 1
    ps = 3
    while ps >= 0 and not speed > min_rates[ps]:
        ps -= 1
    if ps < 0:
        raise ValueError("baud rate too low: %d" % speed)
    clk_div = _clk_div(ps, fact)
    div = CLKRATE // (clk_div * speed)
    if div < 9 or div > 255:
        div //= 2
        clk_div *= 2
        fact = 0
    if div < 2:
        raise ValueError("baud rate too high: %d" % speed)
    if 16 * CLKRATE // (clk_div * div) - 16 * speed >= 16 * speed - 16 * CLKRATE // (clk_div * (div + 1)):
        div += 1
    if fact == 1 and div % 2 == 0:
        div //= 2
        fact = 0
    val = (0x100 - div) << 8 | fact << 2 | ps
    if version > 0x27:
        val |= 0x80
    return val


class Ch340Usb:
    def __init__(self, baudrate=115200, timeout=0.05):
        lib = self._lib = _libusb()
        self.timeout = timeout
        self.port = "usb:ch340"
        self.version = 0
        self._buf = bytearray()
        self._lock = threading.Lock()
        self._data = threading.Condition(self._lock)
        self._err = None
        self._stop = False
        self._pending = 0
        self._ctx = ctypes.c_void_p()
        self._h = None
        self._xfers = []
        self._events = None
        self._baud = None
        if lib.libusb_init(ctypes.byref(self._ctx)) != 0:
            raise Ch340Error("libusb_init failed")
        try:
            h = lib.libusb_open_device_with_vid_pid(self._ctx, VID, PID)
            if not h:
                raise Ch340Error("CH340 not found or no permission to open it")
            self._h = h
            if lib.libusb_kernel_driver_active(h, 0) == 1:
                rc = lib.libusb_detach_kernel_driver(h, 0)
                if rc != 0:
                    raise Ch340Error("cannot detach ch341 driver: %s" % _err(rc))
            rc = lib.libusb_claim_interface(h, 0)
            if rc != 0:
                raise Ch340Error("cannot claim CH340: %s" % _err(rc))
            ver = (ctypes.c_ubyte * 2)()
            rc = lib.libusb_control_transfer(h, 0xC0, REQ_READ_VERSION, 0, 0, ver, 2, 500)
            self.version = ver[0] if rc >= 1 else 0
            self.baudrate = baudrate
            self._start_reads()
        except Exception:
            self._stop = True
            self._teardown()
            raise
        self._events = threading.Thread(target=self._event_loop, name="ch340-usb", daemon=True)
        self._events.start()

    # -- pyserial-like surface
    @property
    def is_open(self):
        return self._h is not None and self._err is None

    @property
    def baudrate(self):
        return self._baud

    @baudrate.setter
    def baudrate(self, rate):
        rate = int(rate)
        if rate == self._baud:
            return
        self._check()
        val = divisor(rate, self.version)
        self._ctrl_out(REQ_WRITE_REG, REG_DIVISOR << 8 | REG_PRESCALER, val)
        if self.version >= 0x30:
            self._ctrl_out(REQ_WRITE_REG, REG_LCR2 << 8 | REG_LCR, LCR_8N1_RX_TX)
        self._baud = rate

    @property
    def in_waiting(self):
        with self._lock:
            if not self._buf:
                self._check_locked()
            return len(self._buf)

    def read(self, size=1):
        end = time.monotonic() + (self.timeout or 0)
        with self._data:
            while len(self._buf) < size and self._err is None:
                left = end - time.monotonic()
                if left <= 0:
                    break
                self._data.wait(left)
            if not self._buf:
                self._check_locked()
            out = bytes(self._buf[:size])
            del self._buf[:size]
            return out

    def write(self, data):
        self._check()
        data = bytes(data)
        buf = ctypes.create_string_buffer(data, len(data))
        done = ctypes.c_int(0)
        rc = self._lib.libusb_bulk_transfer(self._h, EP_OUT, buf, len(data), ctypes.byref(done),
                                            max(1000, len(data) // 5))
        if rc != 0:
            self._fail("write: %s" % _err(rc))
        return done.value

    def flush(self):
        self._check()

    def reset_input_buffer(self):
        with self._lock:
            self._buf.clear()

    def close(self):
        if self._stop:
            return
        self._stop = True
        if self._events is not None and self._events.is_alive() \
                and threading.current_thread() is not self._events:
            self._events.join(timeout=1.0)
        self._teardown()
        # The kernel driver is intentionally NOT re-attached: its probe would re-initialise the
        # chip, which turns a running scope off.  It binds again on the next power-on.

    # -- internals
    def _ctrl_out(self, req, value, index):
        rc = self._lib.libusb_control_transfer(self._h, 0x40, req, value, index, None, 0, 500)
        if rc < 0:
            self._fail("control: %s" % _err(rc))

    def _start_reads(self):
        self._cb = _CB(self._on_read)          # keep a reference: libusb calls it from C
        for _ in range(QUEUE):
            t = self._lib.libusb_alloc_transfer(0)
            if not t:
                raise Ch340Error("libusb_alloc_transfer failed")
            buf = (ctypes.c_ubyte * PKT)()
            tr = t.contents
            tr.dev_handle = self._h
            tr.flags = 0
            tr.endpoint = EP_IN
            tr.type = TRANSFER_TYPE_BULK
            tr.timeout = 0
            tr.length = PKT
            tr.callback = self._cb
            tr.user_data = None
            tr.buffer = ctypes.cast(buf, ctypes.c_void_p)
            self._xfers.append((t, buf))
            rc = self._lib.libusb_submit_transfer(t)
            if rc != 0:
                raise Ch340Error("cannot queue reads: %s" % _err(rc))
            self._pending += 1

    def _on_read(self, tp):
        tr = tp.contents
        status, n = tr.status, tr.actual_length
        if n > 0:
            chunk = ctypes.string_at(tr.buffer, n)
            with self._data:
                self._buf += chunk
                self._data.notify_all()
        if status == TRANSFER_COMPLETED and not self._stop:
            if self._lib.libusb_submit_transfer(tp) == 0:
                return
        self._pending -= 1
        if status not in (TRANSFER_COMPLETED, TRANSFER_CANCELLED) and not self._stop:
            with self._data:
                if self._err is None:
                    self._err = "read status %d" % status
                self._data.notify_all()

    def _event_loop(self):
        tv = _Timeval(0, 50000)
        while not self._stop and self._pending > 0:
            rc = self._lib.libusb_handle_events_timeout_completed(self._ctx, ctypes.byref(tv), None)
            if rc not in (0, ERROR_TIMEOUT, ERROR_INTERRUPTED):
                with self._data:
                    if self._err is None:
                        self._err = "events: %s" % _err(rc)
                    self._data.notify_all()
                break
        if self._pending == 0 and not self._stop:
            with self._data:
                if self._err is None:
                    self._err = "device gone"
                self._data.notify_all()

    def _teardown(self):
        lib = self._lib
        if self._xfers:
            for t, _ in self._xfers:
                lib.libusb_cancel_transfer(t)
            end = time.monotonic() + 1.0
            tv = _Timeval(0, 20000)
            while self._pending > 0 and time.monotonic() < end:
                lib.libusb_handle_events_timeout_completed(self._ctx, ctypes.byref(tv), None)
            if self._pending == 0:
                for t, _ in self._xfers:
                    lib.libusb_free_transfer(t)
            self._xfers = []
        if self._h:
            lib.libusb_release_interface(self._h, 0)
            lib.libusb_close(self._h)
            self._h = None
        if self._ctx and self._pending == 0:
            lib.libusb_exit(self._ctx)
            self._ctx = ctypes.c_void_p()

    def _check(self):
        with self._lock:
            self._check_locked()

    def _check_locked(self):
        if self._h is None or self._stop:
            raise Ch340Error("CH340 closed")
        if self._err is not None:
            raise Ch340Error("CH340 lost: %s" % self._err)

    def _fail(self, why):
        with self._data:
            if self._err is None:
                self._err = why
            self._data.notify_all()
        raise Ch340Error("CH340 lost: %s" % why)
