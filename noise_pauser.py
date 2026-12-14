"""Classroom Noise Pauser — monitors room mic level and pauses/resumes Firefox video."""

from __future__ import annotations

import asyncio
import ctypes
import json
import math
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, ttk
from typing import Any, Callable, Optional

import numpy as np
import sounddevice as sd

from speaker_filter import SpeakerEchoEngine, make_calibration_signal

try:
    import pyaudiowpatch as pyaudio

    PYAUDIO_WPATCH_OK = True
except Exception:
    pyaudio = None  # type: ignore[assignment]
    PYAUDIO_WPATCH_OK = False

try:
    from winrt.windows.media.control import (
        GlobalSystemMediaTransportControlsSessionManager as MgrCls,
        GlobalSystemMediaTransportControlsSessionPlaybackStatus as Status,
    )

    WINRT_IMPORT_OK = True
except Exception:
    MgrCls = None  # type: ignore[assignment]
    Status = None  # type: ignore[assignment]
    WINRT_IMPORT_OK = False


APP_DIR = Path(__file__).resolve().parent
SETTINGS_PATH = APP_DIR / "settings.json"

MIN_DB = -80.0
MAX_DB = 0.0
UI_TICK_MS = 100
SMTC_POLL_INTERVAL_S = 0.5
PAUSE_GRACE_S = 1.2
CHROMA_KEY = "#010203"

# Standard Windows desktop Firefox AppUserModelID hash
FIREFOX_AUMID_HINT = "308046b0af4a39cb"

VK_MEDIA_PLAY_PAUSE = 0xB3
KEYEVENTF_KEYUP = 0x0002

DEFAULT_SETTINGS: dict[str, Any] = {
    "threshold_db": -30.0,
    "trigger_time": 0.5,
    "resume_delay": 10.0,
    "enabled": True,
    "auto_resume": True,
    "ignore_speakers": True,
    "speaker_margin_db": 9.0,
    "dark_mode": False,
    "overlay_mode": False,
    "device": None,
    "always_on_top": True,
    "speaker_model": None,
}

LIGHT_THEME: dict[str, str] = {
    "bg": "#f8fafc",
    "surface": "#f1f5f9",
    "fg": "#0f172a",
    "muted": "#475569",
    "border": "#cbd5e1",
    "input_bg": "#ffffff",
    "meter_bg": "#0f172a",
    "meter_track": "#1e293b",
    "meter_outline": "#334155",
    "tick": "#64748b",
    "tick_text": "#94a3b8",
    "green": "#15803d",
    "amber": "#d97706",
    "red": "#dc2626",
    "err": "#b91c1c",
}

DARK_THEME: dict[str, str] = {
    "bg": "#0b1120",
    "surface": "#111827",
    "fg": "#f1f5f9",
    "muted": "#94a3b8",
    "border": "#334155",
    "input_bg": "#1e293b",
    "meter_bg": "#020617",
    "meter_track": "#1e293b",
    "meter_outline": "#475569",
    "tick": "#64748b",
    "tick_text": "#cbd5e1",
    "green": "#4ade80",
    "amber": "#fbbf24",
    "red": "#f87171",
    "err": "#fca5a5",
}


def db_to_ratio(db: float) -> float:
    """Convert dBFS in [MIN_DB, MAX_DB] to normalized [0.0, 1.0]."""
    clamped = max(MIN_DB, min(MAX_DB, db))
    return (clamped - MIN_DB) / (MAX_DB - MIN_DB)


def ratio_to_db(ratio: float) -> float:
    """Convert normalized [0.0, 1.0] to dBFS in [MIN_DB, MAX_DB]."""
    clamped = max(0.0, min(1.0, ratio))
    return MIN_DB + clamped * (MAX_DB - MIN_DB)


def rms_to_db(rms: float) -> float:
    """Convert linear RMS amplitude to clamped dBFS."""
    db = 20.0 * math.log10(max(rms, 1e-10))
    return max(MIN_DB, min(MAX_DB, db))


def send_media_play_pause_key() -> None:
    """Send a synthetic Windows Play/Pause media key press and release."""
    user32 = ctypes.windll.user32
    user32.keybd_event(VK_MEDIA_PLAY_PAUSE, 0, 0, 0)
    user32.keybd_event(VK_MEDIA_PLAY_PAUSE, 0, KEYEVENTF_KEYUP, 0)


class MediaController:
    """Controls media playback via Windows SMTC with media-key fallback."""

    def __init__(self) -> None:
        self.smtc_available: bool = WINRT_IMPORT_OK
        self._lock = threading.Lock()
        self._cached_is_playing: Optional[bool] = None
        self._cached_has_session: bool = False
        self._cached_session_label: str = ""
        self._fallback_playing: bool = True
        self._stop_event = threading.Event()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None

        if self.smtc_available:
            self._loop = asyncio.new_event_loop()
            self._thread = threading.Thread(
                target=self._run_loop, name="SMTCWorker", daemon=True
            )
            self._thread.start()
            asyncio.run_coroutine_threadsafe(self._poll_loop(), self._loop)

    def _run_loop(self) -> None:
        assert self._loop is not None
        asyncio.set_event_loop(self._loop)
        self._loop.run_forever()

    async def _get_session(self):
        mgr = await MgrCls.request_async()
        sessions = list(mgr.get_sessions())
        for session in sessions:
            aumid = (session.source_app_user_model_id or "").lower()
            if "firefox" in aumid or FIREFOX_AUMID_HINT in aumid:
                return session, True
        current = mgr.get_current_session()
        if current is not None:
            aumid = (current.source_app_user_model_id or "").lower()
            is_ff = "firefox" in aumid or FIREFOX_AUMID_HINT in aumid
            return current, is_ff
        return None, False

    async def _poll_once(self) -> None:
        try:
            session, is_ff = await self._get_session()
            if session is None:
                with self._lock:
                    self._cached_has_session = False
                    self._cached_is_playing = None
                    self._cached_session_label = ""
                return
            info = session.get_playback_info()
            playing = info.playback_status == Status.PLAYING
            label = "Firefox" if is_ff else (session.source_app_user_model_id or "Media")
            with self._lock:
                self._cached_has_session = True
                self._cached_is_playing = playing
                self._cached_session_label = label
        except Exception:
            with self._lock:
                self.smtc_available = False
                self._cached_has_session = False
                self._cached_is_playing = None

    async def _poll_loop(self) -> None:
        while not self._stop_event.is_set():
            if not self.smtc_available:
                break
            await self._poll_once()
            await asyncio.sleep(SMTC_POLL_INTERVAL_S)

    async def _pause_async(self) -> bool:
        try:
            session, _ = await self._get_session()
            if session is not None:
                ok = await session.try_pause_async()
                await self._poll_once()
                if ok:
                    return True
        except Exception:
            with self._lock:
                self.smtc_available = False
        return False

    async def _play_async(self) -> bool:
        try:
            session, _ = await self._get_session()
            if session is not None:
                ok = await session.try_play_async()
                await self._poll_once()
                if ok:
                    return True
        except Exception:
            with self._lock:
                self.smtc_available = False
        return False

    def is_playing(self) -> bool:
        """Return cached playback state (SMTC if active, else fallback state)."""
        with self._lock:
            if self.smtc_available and self._cached_has_session:
                return bool(self._cached_is_playing)
            return self._fallback_playing

    def using_smtc_session(self) -> bool:
        with self._lock:
            return self.smtc_available and self._cached_has_session

    def mode_text(self) -> str:
        with self._lock:
            if self.smtc_available:
                if self._cached_has_session:
                    if self._cached_session_label == "Firefox":
                        return "Control: Firefox media session"
                    return f"Control: media session ({self._cached_session_label})"
                return "Control: Firefox media session (waiting for video)"
            return "Control: media key (fallback)"

    def pause(self) -> None:
        if self.smtc_available and self._loop is not None:
            fut = asyncio.run_coroutine_threadsafe(self._pause_async(), self._loop)
            try:
                if fut.result(timeout=1.5):
                    with self._lock:
                        self._fallback_playing = False
                    return
            except Exception:
                pass
        send_media_play_pause_key()
        with self._lock:
            self._fallback_playing = False

    def play(self) -> None:
        if self.smtc_available and self._loop is not None:
            fut = asyncio.run_coroutine_threadsafe(self._play_async(), self._loop)
            try:
                if fut.result(timeout=1.5):
                    with self._lock:
                        self._fallback_playing = True
                    return
            except Exception:
                pass
        send_media_play_pause_key()
        with self._lock:
            self._fallback_playing = True

    def toggle_test(self) -> None:
        if self.is_playing():
            self.pause()
        else:
            self.play()

    def mark_resumed_manually(self) -> None:
        with self._lock:
            self._fallback_playing = True

    def close(self) -> None:
        self._stop_event.set()
        if self._loop is not None and self._loop.is_running():
            self._loop.call_soon_threadsafe(self._loop.stop)


class AudioMonitor:
    """Captures microphone audio via sounddevice and feeds the echo engine."""

    def __init__(
        self,
        on_samples: Optional[Callable[[np.ndarray], None]] = None,
        on_configured: Optional[Callable[[int], None]] = None,
    ) -> None:
        self._lock = threading.Lock()
        self._raw_rms: float = 0.0
        self._stream: Optional[sd.InputStream] = None
        self._on_samples = on_samples
        self._on_configured = on_configured
        self.samplerate: int = 48000
        self.error_message: Optional[str] = None

    def _callback(self, indata, frames, time_info, status) -> None:  # noqa: ARG002
        if indata is None or len(indata) == 0:
            return
        arr = np.asarray(indata, dtype=np.float32)
        mono = arr.mean(axis=1) if arr.ndim > 1 and arr.shape[1] > 1 else arr.reshape(-1)
        rms = float(np.sqrt(np.mean(np.square(mono))))
        with self._lock:
            self._raw_rms = rms
        if self._on_samples is not None:
            self._on_samples(mono)

    def get_raw_rms(self) -> float:
        with self._lock:
            return self._raw_rms

    @staticmethod
    def list_input_devices() -> list[tuple[Optional[int], str]]:
        """Return list of (device_index, display_label) including System Default."""
        result: list[tuple[Optional[int], str]] = [(None, "System Default Microphone")]
        try:
            hostapis = sd.query_hostapis()
            devices = sd.query_devices()
            for idx, dev in enumerate(devices):
                if dev.get("max_input_channels", 0) > 0:
                    api_idx = dev.get("hostapi", 0)
                    api_name = (
                        hostapis[api_idx]["name"]
                        if 0 <= api_idx < len(hostapis)
                        else ""
                    )
                    label = f"[{idx}] {dev['name']}"
                    if api_name:
                        label += f" ({api_name})"
                    result.append((idx, label))
        except Exception:
            pass
        return result

    def start(self, device_index: Optional[int]) -> None:
        self.stop()
        self.error_message = None

        rates_to_try: list[int] = []
        max_ch = 1
        try:
            dev_info = (
                sd.query_devices(device_index, "input")
                if device_index is not None
                else sd.query_devices(kind="input")
            )
            default_sr = int(dev_info.get("default_samplerate", 48000))
            max_ch = max(1, int(dev_info.get("max_input_channels", 1)))
            rates_to_try.append(default_sr)
        except Exception:
            pass
        for sr in (48000, 44100, 16000):
            if sr not in rates_to_try:
                rates_to_try.append(sr)

        channels_to_try = [1] if max_ch == 1 else [1, min(2, max_ch)]
        last_err: Optional[Exception] = None
        for sr in rates_to_try:
            blocksize = max(256, int(sr * 0.016))
            for ch in channels_to_try:
                try:
                    stream = sd.InputStream(
                        device=device_index,
                        channels=ch,
                        samplerate=sr,
                        blocksize=blocksize,
                        callback=self._callback,
                    )
                    stream.start()
                    self._stream = stream
                    self.samplerate = sr
                    if self._on_configured is not None:
                        self._on_configured(sr)
                    return
                except Exception as exc:
                    last_err = exc

        self.error_message = f"Mic error: {last_err}" if last_err else "Mic unavailable"

    def stop(self) -> None:
        if self._stream is not None:
            try:
                self._stream.stop()
                self._stream.close()
            except Exception:
                pass
            self._stream = None


class LoopbackMonitor:
    """Captures Windows speaker output via WASAPI loopback and feeds the echo engine."""

    def __init__(self, engine: Optional[SpeakerEchoEngine] = None) -> None:
        self._engine = engine
        self._pa: Any = None
        self._stream: Any = None
        self._channels: int = 2
        self._rate: int = 48000
        self.available: bool = False
        self.status_text: str = "Speaker loopback unavailable"

    def _callback(self, in_data, frame_count, time_info, status):  # noqa: ARG002
        if in_data and self._engine is not None:
            arr = np.frombuffer(in_data, dtype=np.float32)
            if arr.size > 0:
                if self._channels > 1:
                    usable = (arr.size // self._channels) * self._channels
                    mono = arr[:usable].reshape(-1, self._channels).mean(axis=1)
                else:
                    mono = arr
                self._engine.push_ref(mono, self._rate)
        return (None, pyaudio.paContinue)

    def start(self) -> None:
        self.stop()
        if not PYAUDIO_WPATCH_OK:
            self.available = False
            self.status_text = "Speaker loopback unavailable (pyaudiowpatch missing)"
            if self._engine is not None:
                self._engine.loopback_active = False
            return

        try:
            pa = pyaudio.PyAudio()
            wasapi = pa.get_host_api_info_by_type(pyaudio.paWASAPI)
            default_spk = pa.get_device_info_by_index(wasapi["defaultOutputDevice"])
            target = default_spk
            if not default_spk.get("isLoopbackDevice", False):
                target = None
                for lb in pa.get_loopback_device_info_generator():
                    if default_spk["name"] in lb["name"]:
                        target = lb
                        break
            if target is None:
                pa.terminate()
                self.available = False
                self.status_text = "No speaker loopback device found"
                if self._engine is not None:
                    self._engine.loopback_active = False
                return

            self._channels = max(1, int(target["maxInputChannels"]))
            self._rate = int(target["defaultSampleRate"])
            frames = max(256, int(self._rate * 0.01))
            stream = pa.open(
                format=pyaudio.paFloat32,
                channels=self._channels,
                rate=self._rate,
                frames_per_buffer=frames,
                input=True,
                input_device_index=target["index"],
                stream_callback=self._callback,
            )
            stream.start_stream()
            self._pa = pa
            self._stream = stream
            self.available = True
            self.status_text = "Ignoring computer speakers"
            if self._engine is not None:
                self._engine.loopback_active = True
        except Exception as exc:
            self.stop()
            self.available = False
            self.status_text = f"Speaker loopback off ({exc})"

    def stop(self) -> None:
        if self._engine is not None:
            self._engine.loopback_active = False
        if self._stream is not None:
            try:
                self._stream.stop_stream()
                self._stream.close()
            except Exception:
                pass
            self._stream = None
        if self._pa is not None:
            try:
                self._pa.terminate()
            except Exception:
                pass
            self._pa = None


class NoisePauserApp:
    """Tkinter GUI and noise-gating state machine."""

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("Classroom Noise Meter")
        self.root.geometry("760x610")
        self.root.minsize(620, 550)

        self.settings = self._load_settings()
        self.echo_engine = SpeakerEchoEngine(start_worker=True)
        self.echo_engine.load_state(self.settings.get("speaker_model"))
        self.media = MediaController()
        self.audio = AudioMonitor(
            on_samples=self.echo_engine.process_mic,
            on_configured=self.echo_engine.configure,
        )
        self.loopback = LoopbackMonitor(engine=self.echo_engine)

        # Runtime state
        self.smoothed_db: float = MIN_DB
        self.peak_db: float = MIN_DB
        self.peak_hold_until: float = 0.0
        self.loud_since: Optional[float] = None
        self.quiet_since: Optional[float] = None
        self.paused_by_app: bool = False
        self.last_pause_action_at: float = 0.0
        self._dragging_meter: bool = False
        self._syncing_slider: bool = False
        self._calibrating_ui: bool = False
        self.overlay_mode: bool = bool(self.settings.get("overlay_mode", False))
        self._normal_geometry: str = "760x610"
        self._drag_offset_x: int = 0
        self._drag_offset_y: int = 0

        # Tk variables
        self.threshold_var = tk.DoubleVar(value=float(self.settings["threshold_db"]))
        self.enabled_var = tk.BooleanVar(value=bool(self.settings["enabled"]))
        self.auto_resume_var = tk.BooleanVar(value=bool(self.settings["auto_resume"]))
        self.ignore_speakers_var = tk.BooleanVar(
            value=bool(self.settings["ignore_speakers"])
        )
        self.speaker_margin_var = tk.DoubleVar(
            value=float(self.settings.get("speaker_margin_db", 9.0))
        )
        self.dark_mode_var = tk.BooleanVar(value=bool(self.settings["dark_mode"]))
        self.resume_delay_var = tk.DoubleVar(value=float(self.settings["resume_delay"]))
        self.trigger_time_var = tk.DoubleVar(value=float(self.settings["trigger_time"]))
        self.always_on_top_var = tk.BooleanVar(
            value=bool(self.settings["always_on_top"])
        )
        self.mic_var = tk.StringVar()

        self.echo_engine.enabled = bool(self.ignore_speakers_var.get())
        self.echo_engine.over = 10.0 ** (float(self.speaker_margin_var.get()) / 10.0)

        self._devices = self.audio.list_input_devices()
        self._label_to_idx = {label: idx for idx, label in self._devices}

        self.style = ttk.Style(self.root)
        self.style.theme_use("clam")

        self._build_ui()
        self._apply_theme()
        self._apply_always_on_top()
        self._select_saved_device()
        self._start_selected_mic()
        if self.ignore_speakers_var.get():
            self.loopback.start()
        if self.overlay_mode:
            self._apply_overlay_mode()

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(UI_TICK_MS, self._tick)

    def _theme(self) -> dict[str, str]:
        return DARK_THEME if self.dark_mode_var.get() else LIGHT_THEME

    def _load_settings(self) -> dict[str, Any]:
        merged = dict(DEFAULT_SETTINGS)
        if SETTINGS_PATH.exists():
            try:
                data = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    merged.update(data)
            except Exception:
                pass
        return merged

    def _save_settings(self) -> None:
        try:
            resume_val = float(self.resume_delay_var.get())
        except Exception:
            resume_val = DEFAULT_SETTINGS["resume_delay"]
        try:
            trigger_val = float(self.trigger_time_var.get())
        except Exception:
            trigger_val = DEFAULT_SETTINGS["trigger_time"]

        try:
            margin_val = max(0.0, min(18.0, float(self.speaker_margin_var.get())))
        except Exception:
            margin_val = float(DEFAULT_SETTINGS["speaker_margin_db"])

        data = {
            "threshold_db": round(float(self.threshold_var.get()), 1),
            "trigger_time": max(0.0, round(trigger_val, 2)),
            "resume_delay": max(1.0, round(resume_val, 1)),
            "enabled": bool(self.enabled_var.get()),
            "auto_resume": bool(self.auto_resume_var.get()),
            "ignore_speakers": bool(self.ignore_speakers_var.get()),
            "speaker_margin_db": round(margin_val, 1),
            "dark_mode": bool(self.dark_mode_var.get()),
            "overlay_mode": bool(self.overlay_mode),
            "device": self.mic_var.get() or None,
            "always_on_top": bool(self.always_on_top_var.get()),
            "speaker_model": self.echo_engine.export_state(),
        }
        try:
            SETTINGS_PATH.write_text(json.dumps(data, indent=2), encoding="utf-8")
        except Exception:
            pass

    def _build_ui(self) -> None:
        self.outer = ttk.Frame(self.root, padding=16)
        self.outer.pack(fill=tk.BOTH, expand=True)

        # Top row (Full mode): Large classroom-visible status/countdown + dB + Hide button
        self.top_frame = ttk.Frame(self.outer)
        self.top_frame.pack(fill=tk.X, pady=(0, 10))

        self.status_label = tk.Label(
            self.top_frame,
            text="Listening",
            font=("Segoe UI", 26, "bold"),
            anchor="w",
        )
        self.status_label.pack(side=tk.LEFT, fill=tk.X, expand=True)

        self.db_label = tk.Label(
            self.top_frame,
            text="-80.0 dB",
            font=("Consolas", 22, "bold"),
            anchor="e",
        )
        self.db_label.pack(side=tk.RIGHT)

        # Compact overlay header (Overlay mode only)
        self.overlay_bar = tk.Frame(self.outer, bg=CHROMA_KEY)

        self.overlay_status_canvas = tk.Canvas(
            self.overlay_bar,
            height=54,
            bg=CHROMA_KEY,
            highlightthickness=0,
            cursor="fleur",
        )
        self.overlay_status_canvas.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.overlay_status_canvas.bind("<Configure>", lambda _e: self._draw_overlay_status())
        self.overlay_status_canvas.bind("<Button-1>", self._start_window_drag)
        self.overlay_status_canvas.bind("<B1-Motion>", self._on_window_drag)

        pill_frame = tk.Frame(self.overlay_bar, bg=CHROMA_KEY)
        pill_frame.pack(side=tk.RIGHT, anchor="ne", pady=(2, 0))

        self.drag_handle = tk.Label(
            pill_frame,
            text="Move",
            bg="#1e293b",
            fg="#e2e8f0",
            font=("Segoe UI", 9, "bold"),
            padx=9,
            pady=4,
            cursor="fleur",
        )
        self.drag_handle.pack(side=tk.LEFT, padx=(0, 6))
        self.drag_handle.bind("<Button-1>", self._start_window_drag)
        self.drag_handle.bind("<B1-Motion>", self._on_window_drag)

        self.show_controls_btn = tk.Button(
            pill_frame,
            text="Show Controls",
            bg="#1e293b",
            fg="#f8fafc",
            activebackground="#334155",
            activeforeground="#ffffff",
            relief="flat",
            bd=0,
            font=("Segoe UI", 9, "bold"),
            padx=10,
            pady=4,
            cursor="hand2",
            command=self._toggle_overlay_mode,
        )
        self.show_controls_btn.pack(side=tk.LEFT)

        # Thicker Meter Canvas for classroom visibility (visible in both modes)
        self.meter_canvas = tk.Canvas(
            self.outer,
            height=116,
            highlightthickness=1,
            cursor="sb_h_double_arrow",
        )
        self.meter_canvas.pack(fill=tk.X, pady=(0, 8))
        self.meter_canvas.bind("<Configure>", lambda _e: self._draw_meter())
        self.meter_canvas.bind("<Button-1>", self._on_meter_click)
        self.meter_canvas.bind("<B1-Motion>", self._on_meter_drag)
        self.meter_canvas.bind("<ButtonRelease-1>", self._on_meter_release)
        self.meter_canvas.bind("<Button-3>", self._start_window_drag)
        self.meter_canvas.bind("<B3-Motion>", self._on_window_drag)

        # Collapsible controls container (hidden in overlay mode)
        self.controls_container = ttk.Frame(self.outer)
        self.controls_container.pack(fill=tk.X)

        # Cutoff slider row
        slider_frame = ttk.Frame(self.controls_container)
        slider_frame.pack(fill=tk.X, pady=(0, 12))

        ttk.Label(slider_frame, text="Cutoff:").pack(side=tk.LEFT)
        self.threshold_scale = ttk.Scale(
            slider_frame,
            from_=MIN_DB,
            to=MAX_DB,
            orient=tk.HORIZONTAL,
            variable=self.threshold_var,
            command=self._on_slider_change,
        )
        self.threshold_scale.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=8)

        self.cutoff_value_label = ttk.Label(
            slider_frame,
            text=f"{self.threshold_var.get():.0f} dB",
            width=8,
            anchor="e",
        )
        self.cutoff_value_label.pack(side=tk.RIGHT)

        # Controls grid
        controls = ttk.LabelFrame(self.controls_container, text="Controls", padding=10)
        controls.pack(fill=tk.X, pady=(0, 10))
        controls.columnconfigure(1, weight=1)
        controls.columnconfigure(3, weight=1)

        ttk.Checkbutton(
            controls,
            text="Monitoring enabled",
            variable=self.enabled_var,
            command=self._on_setting_change,
        ).grid(row=0, column=0, columnspan=2, sticky="w", pady=3)

        ttk.Checkbutton(
            controls,
            text="Auto-resume when quiet",
            variable=self.auto_resume_var,
            command=self._on_setting_change,
        ).grid(row=0, column=2, columnspan=2, sticky="w", pady=3)

        ttk.Label(controls, text="Resume delay (s):").grid(
            row=1, column=0, sticky="w", pady=4, padx=(0, 6)
        )
        self.resume_spin = ttk.Spinbox(
            controls,
            from_=1,
            to=120,
            increment=1,
            width=7,
            textvariable=self.resume_delay_var,
            command=self._on_setting_change,
        )
        self.resume_spin.grid(row=1, column=1, sticky="w", pady=4)
        self.resume_spin.bind("<FocusOut>", lambda _e: self._on_setting_change())

        ttk.Label(controls, text="Trigger time (s):").grid(
            row=1, column=2, sticky="w", pady=4, padx=(12, 6)
        )
        self.trigger_spin = ttk.Spinbox(
            controls,
            from_=0.0,
            to=5.0,
            increment=0.1,
            width=7,
            textvariable=self.trigger_time_var,
            command=self._on_setting_change,
        )
        self.trigger_spin.grid(row=1, column=3, sticky="w", pady=4)
        self.trigger_spin.bind("<FocusOut>", lambda _e: self._on_setting_change())

        ttk.Label(controls, text="Microphone:").grid(
            row=2, column=0, sticky="w", pady=4, padx=(0, 6)
        )
        self.mic_combo = ttk.Combobox(
            controls,
            textvariable=self.mic_var,
            values=[label for _, label in self._devices],
            state="readonly",
        )
        self.mic_combo.grid(row=2, column=1, columnspan=3, sticky="ew", pady=4)
        self.mic_combo.bind("<<ComboboxSelected>>", self._on_mic_changed)

        ttk.Checkbutton(
            controls,
            text="Ignore computer speakers",
            variable=self.ignore_speakers_var,
            command=self._on_ignore_speakers_changed,
        ).grid(row=3, column=0, columnspan=2, sticky="w", pady=(6, 0))

        ttk.Label(controls, text="Speaker margin (dB):").grid(
            row=3, column=2, sticky="w", pady=(6, 0), padx=(12, 6)
        )
        self.margin_spin = ttk.Spinbox(
            controls,
            from_=0.0,
            to=18.0,
            increment=1.0,
            width=7,
            textvariable=self.speaker_margin_var,
            command=self._on_margin_changed,
        )
        self.margin_spin.grid(row=3, column=3, sticky="w", pady=(6, 0))
        self.margin_spin.bind("<FocusOut>", lambda _e: self._on_margin_changed())

        ttk.Checkbutton(
            controls,
            text="Always on top",
            variable=self.always_on_top_var,
            command=self._on_always_on_top_changed,
        ).grid(row=4, column=0, columnspan=2, sticky="w", pady=(6, 0))

        ttk.Checkbutton(
            controls,
            text="Dark mode",
            variable=self.dark_mode_var,
            command=self._on_dark_mode_changed,
        ).grid(row=4, column=2, columnspan=2, sticky="w", pady=(6, 0))

        # Action buttons row
        btn_frame = ttk.Frame(self.controls_container)
        btn_frame.pack(fill=tk.X, pady=(0, 8))

        ttk.Button(
            btn_frame,
            text="Test Pause / Play",
            command=self._on_test_toggle,
        ).pack(side=tk.LEFT)

        self.manual_resume_btn = ttk.Button(
            btn_frame,
            text="I resumed it",
            command=self._on_manual_resume_reset,
        )
        self.manual_resume_btn.pack(side=tk.LEFT, padx=(8, 0))

        self.calibrate_btn = ttk.Button(
            btn_frame,
            text="Calibrate Speakers",
            command=self._on_calibrate_speakers,
        )
        self.calibrate_btn.pack(side=tk.RIGHT)

        # Footer status: SMTC vs fallback + speaker filter + mic errors
        footer = ttk.Frame(self.controls_container)
        footer.pack(fill=tk.X)

        footer_top = ttk.Frame(footer)
        footer_top.pack(fill=tk.X)

        self.mode_label = ttk.Label(footer_top, text=self.media.mode_text())
        self.mode_label.pack(side=tk.LEFT, anchor="w")

        self.mic_err_label = ttk.Label(footer_top, text="")
        self.mic_err_label.pack(side=tk.RIGHT, anchor="e")

        self.speaker_label = ttk.Label(footer, text="")
        self.speaker_label.pack(fill=tk.X, anchor="w", pady=(2, 0))

        # Large bottom-center button to enter transparent overlay mode
        bottom_center = ttk.Frame(self.controls_container)
        bottom_center.pack(fill=tk.X, pady=(12, 0))

        self.hide_controls_btn = ttk.Button(
            bottom_center,
            text="Hide Controls (Overlay Mode)",
            style="Large.TButton",
            command=self._toggle_overlay_mode,
        )
        self.hide_controls_btn.pack(anchor="center")

    def _apply_theme(self) -> None:
        t = self._theme()
        win_bg = CHROMA_KEY if self.overlay_mode else t["bg"]
        self.root.configure(bg=win_bg)
        self.style.configure(".", background=win_bg, foreground=t["fg"])
        self.style.configure("TFrame", background=win_bg)
        self.style.configure("TLabel", background=t["bg"], foreground=t["fg"])
        self.style.configure("TLabelframe", background=t["bg"], bordercolor=t["border"])
        self.style.configure("TLabelframe.Label", background=t["bg"], foreground=t["fg"])
        self.style.configure(
            "TCheckbutton", background=t["bg"], foreground=t["fg"]
        )
        self.style.map(
            "TCheckbutton",
            background=[("active", t["bg"])],
            foreground=[("active", t["fg"])],
        )
        self.style.configure(
            "TButton",
            background=t["surface"],
            foreground=t["fg"],
            bordercolor=t["border"],
            padding=(10, 4),
        )
        self.style.map(
            "TButton",
            background=[("active", t["border"])],
        )
        self.style.configure(
            "Large.TButton",
            background=t["surface"],
            foreground=t["fg"],
            bordercolor=t["border"],
            font=("Segoe UI", 12, "bold"),
            padding=(28, 10),
        )
        self.style.map(
            "Large.TButton",
            background=[("active", t["border"])],
        )
        self.style.configure(
            "TSpinbox",
            fieldbackground=t["input_bg"],
            background=t["surface"],
            foreground=t["fg"],
            arrowcolor=t["fg"],
        )
        self.style.configure(
            "TCombobox",
            fieldbackground=t["input_bg"],
            background=t["surface"],
            foreground=t["fg"],
            arrowcolor=t["fg"],
        )
        self.style.map(
            "TCombobox",
            fieldbackground=[("readonly", t["input_bg"])],
            selectbackground=[("readonly", t["input_bg"])],
            selectforeground=[("readonly", t["fg"])],
        )
        self.style.configure(
            "TScale",
            background=t["bg"],
            troughcolor=t["surface"],
        )

        self.status_label.configure(bg=t["bg"])
        self.db_label.configure(bg=t["bg"], fg=t["fg"])
        self.meter_canvas.configure(
            bg=CHROMA_KEY if self.overlay_mode else t["meter_bg"],
            highlightbackground=t["meter_outline"],
        )
        self.mode_label.configure(foreground=t["muted"])
        self.speaker_label.configure(foreground=t["muted"])
        self.mic_err_label.configure(foreground=t["err"])
        self._draw_meter()
        if self.overlay_mode:
            self._draw_overlay_status()

    def _toggle_overlay_mode(self) -> None:
        self.overlay_mode = not self.overlay_mode
        self._apply_overlay_mode()
        self._save_settings()

    def _apply_overlay_mode(self) -> None:
        self.root.update_idletasks()
        if self.overlay_mode:
            if not self.root.overrideredirect():
                self._normal_geometry = self.root.geometry()
            cur_w = max(560, self.root.winfo_width() if self.root.winfo_width() > 200 else 720)
            cur_x = self.root.winfo_x()
            cur_y = self.root.winfo_y()

            self.top_frame.pack_forget()
            self.controls_container.pack_forget()
            self.overlay_bar.pack(fill=tk.X, pady=(0, 4), before=self.meter_canvas)
            self.outer.configure(padding=8)
            self.meter_canvas.configure(height=92, highlightthickness=0)

            self.root.overrideredirect(True)
            self.root.update_idletasks()
            self.root.attributes("-transparentcolor", CHROMA_KEY)
            self.root.attributes("-topmost", True)
            self.root.minsize(420, 145)
            self.root.geometry(f"{cur_w}x168+{cur_x}+{cur_y}")
        else:
            self.overlay_bar.pack_forget()
            self.root.attributes("-transparentcolor", "")
            self.root.overrideredirect(False)
            self.root.update_idletasks()
            self._apply_always_on_top()

            self.outer.configure(padding=16)
            self.meter_canvas.configure(height=116, highlightthickness=1)
            self.top_frame.pack(fill=tk.X, pady=(0, 10), before=self.meter_canvas)
            self.controls_container.pack(fill=tk.X)
            self.root.minsize(620, 550)
            self.root.geometry(self._normal_geometry)
        self._apply_theme()

    def _start_window_drag(self, event) -> None:
        if not self.overlay_mode:
            return
        self._drag_offset_x = event.x_root - self.root.winfo_x()
        self._drag_offset_y = event.y_root - self.root.winfo_y()

    def _on_window_drag(self, event) -> None:
        if not self.overlay_mode:
            return
        x = event.x_root - self._drag_offset_x
        y = event.y_root - self._drag_offset_y
        self.root.geometry(f"+{x}+{y}")

    def _draw_overlay_status(
        self, text: str = "", color: str = "#fbbf24", size: int = 32
    ) -> None:
        c = self.overlay_status_canvas
        c.delete("all")
        if not text:
            return
        w = max(20, c.winfo_width())
        h = max(20, c.winfo_height())
        font = ("Segoe UI", size, "bold")
        # Crisp dark outline so text stays legible over bright video frames
        for dx, dy in ((-2, 0), (2, 0), (0, -2), (0, 2), (-1, -1), (1, 1)):
            c.create_text(
                8 + dx, h // 2 + dy, text=text, fill="#020617", font=font, anchor="w"
            )
        c.create_text(8, h // 2, text=text, fill=color, font=font, anchor="w")

    def _select_saved_device(self) -> None:
        saved = self.settings.get("device")
        labels = [label for _, label in self._devices]
        if saved in labels:
            self.mic_var.set(saved)
        elif labels:
            self.mic_var.set(labels[0])

    def _start_selected_mic(self) -> None:
        label = self.mic_var.get()
        idx = self._label_to_idx.get(label, None)
        self.audio.start(idx)
        self.mic_err_label.config(text=self.audio.error_message or "")

    def _apply_always_on_top(self) -> None:
        topmost = True if self.overlay_mode else bool(self.always_on_top_var.get())
        self.root.attributes("-topmost", topmost)

    def _on_always_on_top_changed(self) -> None:
        self._apply_always_on_top()
        self._save_settings()

    def _on_dark_mode_changed(self) -> None:
        self._apply_theme()
        self._save_settings()

    def _on_ignore_speakers_changed(self) -> None:
        enabled = bool(self.ignore_speakers_var.get())
        self.echo_engine.enabled = enabled
        if enabled:
            self.loopback.start()
        else:
            self.loopback.stop()
        self._save_settings()

    def _on_margin_changed(self) -> None:
        margin_db = max(0.0, min(18.0, self._safe_float(self.speaker_margin_var, 9.0, 0.0)))
        self.echo_engine.over = 10.0 ** (margin_db / 10.0)
        self._save_settings()

    def _on_calibrate_speakers(self) -> None:
        if self._calibrating_ui:
            return
        if not self.ignore_speakers_var.get():
            messagebox.showwarning(
                "Calibrate Speakers",
                "Please enable 'Ignore computer speakers' first.",
                parent=self.root,
            )
            return
        if not self.loopback.available:
            messagebox.showwarning(
                "Calibrate Speakers",
                f"Cannot calibrate: {self.loopback.status_text}",
                parent=self.root,
            )
            return
        if self.echo_engine.fs is None:
            messagebox.showwarning(
                "Calibrate Speakers",
                "Cannot calibrate: microphone is not active.",
                parent=self.root,
            )
            return

        proceed = messagebox.askyesno(
            "Calibrate Speakers",
            "This will play ~8 seconds of test sound through your speakers to measure "
            "speaker delay, tone, and room echo.\n\n"
            "Please pause any video and keep the classroom quiet during calibration.\n\n"
            "Start calibration now?",
            parent=self.root,
        )
        if not proceed:
            return

        self._calibrating_ui = True
        self.calibrate_btn.config(text="Calibrating (8 s)...")
        self.calibrate_btn.state(["disabled"])
        threading.Thread(target=self._run_calibration_worker, daemon=True).start()

    def _run_calibration_worker(self) -> None:
        ok = False
        msg = "Calibration failed"
        try:
            self.echo_engine.begin_calibration()
            time.sleep(0.5)
            out_rate = 48000
            try:
                out_info = sd.query_devices(kind="output")
                out_rate = int(out_info.get("default_samplerate", 48000))
            except Exception:
                pass
            sig = make_calibration_signal(out_rate, seconds=8.0)
            sd.play(sig, samplerate=out_rate)
            sd.wait()
            time.sleep(1.0)
            ok, msg = self.echo_engine.finish_calibration()
        except Exception as exc:
            self.echo_engine.cancel_calibration()
            ok = False
            msg = f"Calibration failed: {exc}"
        self.root.after(0, lambda: self._on_calibration_finished(ok, msg))

    def _on_calibration_finished(self, ok: bool, msg: str) -> None:
        self._calibrating_ui = False
        self.calibrate_btn.config(text="Calibrate Speakers")
        self.calibrate_btn.state(["!disabled"])
        self._save_settings()
        if ok:
            messagebox.showinfo("Calibration Complete", msg, parent=self.root)
        else:
            messagebox.showwarning("Calibration Failed", msg, parent=self.root)

    def _on_setting_change(self) -> None:
        self._save_settings()

    def _on_mic_changed(self, _event=None) -> None:
        self._start_selected_mic()
        self._save_settings()

    def _on_slider_change(self, _value: str) -> None:
        if self._syncing_slider:
            return
        db = float(self.threshold_var.get())
        self.cutoff_value_label.config(text=f"{db:.0f} dB")
        self._draw_meter()
        self._save_settings()

    def _set_threshold_from_canvas_x(self, x: int) -> None:
        width = max(1, self.meter_canvas.winfo_width())
        pad = 12
        usable = max(1, width - 2 * pad)
        ratio = (x - pad) / usable
        db = round(ratio_to_db(ratio), 1)
        self._syncing_slider = True
        self.threshold_var.set(db)
        self._syncing_slider = False
        self.cutoff_value_label.config(text=f"{db:.0f} dB")
        self._draw_meter()

    def _on_meter_click(self, event) -> None:
        self._dragging_meter = True
        self._set_threshold_from_canvas_x(event.x)

    def _on_meter_drag(self, event) -> None:
        if self._dragging_meter:
            self._set_threshold_from_canvas_x(event.x)

    def _on_meter_release(self, _event) -> None:
        if self._dragging_meter:
            self._dragging_meter = False
            self._save_settings()

    def _on_test_toggle(self) -> None:
        self.media.toggle_test()
        self.paused_by_app = False
        self.quiet_since = None
        self.loud_since = None

    def _on_manual_resume_reset(self) -> None:
        self.media.mark_resumed_manually()
        self.paused_by_app = False
        self.quiet_since = None
        self.loud_since = None

    def _draw_meter(self) -> None:
        t = self._theme()
        c = self.meter_canvas
        c.delete("all")
        w = max(20, c.winfo_width())
        h = max(20, c.winfo_height())
        pad = 12
        bar_w = max(10, w - 2 * pad)
        bar_top = 22 if self.overlay_mode else 24
        bar_bottom = (h - 6) if self.overlay_mode else (h - 22)

        # Background track + optional dB scale ticks
        c.create_rectangle(
            pad,
            bar_top,
            pad + bar_w,
            bar_bottom,
            fill=t["meter_track"],
            outline=t["meter_outline"],
            width=2,
        )
        if not self.overlay_mode:
            for tick_db in range(-80, 1, 10):
                tx = pad + db_to_ratio(float(tick_db)) * bar_w
                c.create_line(tx, bar_bottom, tx, bar_bottom + 5, fill=t["tick"])
                if tick_db in (-80, -60, -40, -20, 0):
                    c.create_text(
                        tx,
                        bar_bottom + 13,
                        text=f"{tick_db}",
                        fill=t["tick_text"],
                        font=("Segoe UI", 9, "bold"),
                    )

        thresh = float(self.threshold_var.get())
        level = self.smoothed_db

        # Colored segmented bar up to current smoothed level
        yellow_start_db = max(MIN_DB, thresh - 10.0)
        segments = [
            (MIN_DB, yellow_start_db, "#22c55e"),  # green
            (yellow_start_db, thresh, "#eab308"),  # yellow
            (thresh, MAX_DB, "#ef4444"),  # red
        ]
        for seg_start, seg_end, color in segments:
            if level <= seg_start or seg_end <= seg_start:
                continue
            x0 = pad + db_to_ratio(seg_start) * bar_w
            x1 = pad + db_to_ratio(min(level, seg_end)) * bar_w
            if x1 > x0:
                c.create_rectangle(
                    x0, bar_top + 3, x1, bar_bottom - 3, fill=color, outline=""
                )

        # Peak hold marker
        if self.peak_db > MIN_DB + 0.5:
            px = pad + db_to_ratio(self.peak_db) * bar_w
            c.create_line(px, bar_top + 2, px, bar_bottom - 2, fill="#f8fafc", width=3)

        # Cutoff vertical line + label
        cx = pad + db_to_ratio(thresh) * bar_w
        c.create_line(cx, bar_top - 5, cx, bar_bottom + 3, fill="#ffffff", width=6)
        c.create_line(cx, bar_top - 5, cx, bar_bottom + 3, fill="#ef4444", width=3)
        lx = min(max(cx, pad + 40), w - pad - 40)
        if self.overlay_mode:
            for dx, dy in ((-1, 0), (1, 0), (0, -1), (0, 1)):
                c.create_text(
                    lx + dx,
                    11 + dy,
                    text=f"Cutoff {thresh:.0f} dB",
                    fill="#020617",
                    font=("Segoe UI", 10, "bold"),
                )
        c.create_text(
            lx,
            11 if self.overlay_mode else 12,
            text=f"Cutoff {thresh:.0f} dB",
            fill="#fca5a5",
            font=("Segoe UI", 10, "bold"),
        )

    def _safe_float(self, var: tk.DoubleVar, default: float, minimum: float) -> float:
        try:
            return max(minimum, float(var.get()))
        except Exception:
            return default

    def _tick(self) -> None:
        now = time.monotonic()
        t = self._theme()
        room_db, mic_raw_db, _echo_db = self.echo_engine.get_levels()
        raw_db = room_db if self.echo_engine.fs is not None else rms_to_db(self.audio.get_raw_rms())

        # Fast attack, slower release smoothing
        if raw_db > self.smoothed_db:
            self.smoothed_db = self.smoothed_db * 0.4 + raw_db * 0.6
        else:
            self.smoothed_db = self.smoothed_db * 0.85 + raw_db * 0.15

        if self.smoothed_db >= self.peak_db or now >= self.peak_hold_until:
            if self.smoothed_db >= self.peak_db:
                self.peak_db = self.smoothed_db
                self.peak_hold_until = now + 1.0
            else:
                self.peak_db = max(MIN_DB, self.peak_db - 0.8)

        threshold = float(self.threshold_var.get())
        trigger_time = self._safe_float(self.trigger_time_var, 0.5, 0.0)
        resume_delay = self._safe_float(self.resume_delay_var, 10.0, 1.0)
        enabled = bool(self.enabled_var.get())
        auto_resume = bool(self.auto_resume_var.get())

        is_loud = self.smoothed_db > threshold

        # Check if user manually resumed via Firefox while SMTC is active
        if (
            self.paused_by_app
            and self.media.using_smtc_session()
            and (now - self.last_pause_action_at) > PAUSE_GRACE_S
            and self.media.is_playing()
        ):
            self.paused_by_app = False
            self.quiet_since = None

        status_text = "Listening"
        status_color = t["green"]
        status_size = 24

        if not enabled:
            self.loud_since = None
            self.quiet_since = None
            self.paused_by_app = False
            status_text = "Monitoring off"
            status_color = t["muted"]
        elif self._calibrating_ui:
            self.loud_since = None
            self.quiet_since = None
            status_text = "Calibrating speakers..."
            status_color = t["amber"]
            status_size = 24
        elif self.paused_by_app:
            if is_loud:
                self.quiet_since = None
                status_text = "PAUSED – too loud!"
                status_color = t["red"]
                status_size = 32
            else:
                if self.quiet_since is None:
                    self.quiet_since = now
                quiet_elapsed = now - self.quiet_since
                if auto_resume:
                    remaining = max(0.0, resume_delay - quiet_elapsed)
                    if remaining <= 0.0:
                        self.media.play()
                        self.paused_by_app = False
                        self.quiet_since = None
                        self.loud_since = None
                        status_text = "Listening"
                        status_color = t["green"]
                    else:
                        status_text = f"Resuming in {math.ceil(remaining)} s"
                        status_color = t["amber"]
                        status_size = 34
                else:
                    status_text = "PAUSED (manual resume)"
                    status_color = t["red"]
                    status_size = 28
        else:
            if is_loud:
                if self.loud_since is None:
                    self.loud_since = now
                if (now - self.loud_since) >= trigger_time:
                    if self.media.is_playing():
                        self.media.pause()
                        self.paused_by_app = True
                        self.last_pause_action_at = now
                        self.quiet_since = None
                        status_text = "PAUSED – too loud!"
                        status_color = t["red"]
                        status_size = 32
                    else:
                        status_text = "Too loud (already paused)"
                        status_color = t["amber"]
                        status_size = 24
                else:
                    status_text = "Noise rising..."
                    status_color = t["amber"]
            else:
                self.loud_since = None
                status_text = "Listening"
                status_color = t["green"]

        # Update UI elements
        self.status_label.config(
            text=status_text,
            fg=status_color,
            font=("Segoe UI", status_size, "bold"),
        )
        self.db_label.config(text=f"{self.smoothed_db:5.1f} dB")
        self.mode_label.config(text=self.media.mode_text())
        speaker_info = self.echo_engine.status_text()
        if (
            self.ignore_speakers_var.get()
            and self.echo_engine.loopback_active
            and self.echo_engine.fs is not None
        ):
            speaker_info += f"  (mic raw: {mic_raw_db:.0f} dB)"
        self.speaker_label.config(text=speaker_info)
        self.mic_err_label.config(text=self.audio.error_message or "")

        if self.media.using_smtc_session():
            self.manual_resume_btn.state(["disabled"])
        else:
            self.manual_resume_btn.state(["!disabled"])

        self._draw_meter()
        if self.overlay_mode:
            if self.paused_by_app:
                ov_color = "#f87171" if status_color == t["red"] else "#fbbf24"
                self._draw_overlay_status(status_text, ov_color, min(status_size, 32))
            elif not enabled:
                self._draw_overlay_status("Monitoring off", "#cbd5e1", 20)
            elif self._calibrating_ui:
                self._draw_overlay_status("Calibrating speakers...", "#fbbf24", 20)
            else:
                self._draw_overlay_status("")
        self.root.after(UI_TICK_MS, self._tick)

    def _on_close(self) -> None:
        self._save_settings()
        self.audio.stop()
        self.loopback.stop()
        self.echo_engine.close()
        self.media.close()
        self.root.destroy()


def main() -> None:
    root = tk.Tk()
    NoisePauserApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
