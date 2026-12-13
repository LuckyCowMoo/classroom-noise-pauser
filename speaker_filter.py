"""Speaker-bleed removal for the classroom noise meter.

The computer's own audio usually reaches the microphone through far-away,
low-quality speakers (often a TV over HDMI). That path adds a large delay,
heavy tone colouring, distortion and lots of room echo, so a simple
"mic level minus speaker level" comparison does not work. This module does the
following instead (similar to the residual-echo suppressor in video-call apps):

1. The exact audio Windows sends to the speakers is captured with WASAPI
   loopback (the "reference").
2. Mic and reference are split into ~20 log-spaced frequency bands
   (125 Hz - 6 kHz) every 16 ms.
3. The acoustic delay (output buffering + TV/HDMI processing + distance) is
   measured continuously by cross-correlating the *onsets* of both signals.
4. Room echo is modelled in the energy domain: the speaker energy that reaches
   the mic is a mix of direct sound and an exponentially decaying,
   *accumulating* reverberant field. Echo length (RT60) and direct/echo
   balance are fitted to the room.
5. A per-band speaker->mic gain is learned from robust statistics, which
   captures the colouring of cheap speakers and the room.
6. The predicted speaker energy (times a safety margin) is removed band by
   band. What is left is the noise made by the classroom.

A one-off calibration plays short bursts of test noise through the speakers so
delay, echo and per-band gain can be measured accurately. After that the model
keeps adapting (e.g. when the TV volume changes).
"""

from __future__ import annotations

import itertools
import math
import threading
import time
import warnings
from typing import Any, Optional

import numpy as np
from scipy.signal import lfilter

HOP_S = 0.016
HISTORY_S = 20.0
DELAY_WINDOW_S = 6.0
GAIN_WINDOW_S = 6.0  # recent window for per-band gain (fast reaction to TV volume changes)
USE_SHORT_WINDOW = True
GAIN_SMOOTH = 0.8
GAIN_SMOOTH_UP = 0.45
REFIT_WHEN_CALIBRATED = False
MIN_LAG_S = -0.10
MAX_LAG_S = 1.20
DEFAULT_DELAY_S = 0.15
DEFAULT_RT60_S = 0.6
DEFAULT_ALPHA = 0.8
RT60_CANDIDATES_S = (0.25, 0.4, 0.6, 0.8, 1.0, 1.3, 1.7)
ALPHA_CANDIDATES = (0.3, 0.5, 0.7, 0.85, 0.95)
JITTER_FRAMES = 2
BAND_LO_HZ = 125.0
BAND_HI_HZ = 6000.0
N_BANDS = 20
LEVEL_FRAMES = 6
SMOOTH_S = 0.12  # energy smoothing before subtraction (averages out echo flutter)
DEFAULT_MARGIN_DB = 9.0
REF_STALE_S = 0.15
REF_ACTIVE_POWER = 10 ** -6.5  # -65 dBFS total reference power
REF_SILENT_POWER = 10 ** -7.5  # -75 dBFS
MODEL_UPDATE_S = 0.5
STRUCTURE_EVERY = 10  # model updates between room-echo refits (uncalibrated)
ADAPT_PERCENTILE = 40.0
CAL_PERCENTILE = 50.0
EPS = 1e-14
MIN_DB = -80.0


def power_to_db(p: float) -> float:
    return max(MIN_DB, min(0.0, 10.0 * math.log10(max(float(p), 1e-12))))


def rt60_to_decay(rt60_s: float, frame_s: float) -> float:
    """Per-frame power decay factor for a given reverberation time."""
    return 10.0 ** (-6.0 * frame_s / max(0.05, rt60_s))


class LinearResampler:
    """Streaming resampler (moving-average anti-alias + linear interpolation)."""

    def __init__(self, src_rate: float, dst_rate: float) -> None:
        self.step = float(src_rate) / float(dst_rate)
        self.pos = 0.0
        self.prev = 0.0
        self.aa = int(round(self.step)) if self.step >= 1.5 else 1
        self._aa_tail = np.zeros(max(0, self.aa - 1))

    def process(self, x: np.ndarray) -> np.ndarray:
        x = np.asarray(x, dtype=np.float64)
        if x.size == 0:
            return x
        if self.aa > 1:
            ext = np.concatenate((self._aa_tail, x))
            x = np.convolve(ext, np.ones(self.aa) / self.aa, mode="valid")
            self._aa_tail = ext[-(self.aa - 1):]
        buf = np.concatenate(([self.prev], x))
        last = len(buf) - 1
        ts = np.arange(self.pos, last, self.step)
        if ts.size:
            out = np.interp(ts, np.arange(len(buf)), buf)
            nxt = ts[-1] + self.step
        else:
            out = np.zeros(0)
            nxt = self.pos
        self.pos = nxt - last
        self.prev = buf[-1]
        return out


def _shift(x: np.ndarray, s: int) -> np.ndarray:
    """y[t] = x[t - s] (zero outside range)."""
    t_len = x.shape[0]
    y = np.zeros_like(x)
    if abs(s) >= t_len:
        return y
    if s >= 0:
        y[s:] = x[: t_len - s]
    else:
        y[: t_len + s] = x[-s:]
    return y


def delayed_direct(ref: np.ndarray, delay: int, jitter: int = JITTER_FRAMES) -> np.ndarray:
    """Delay reference band powers, taking the max over +-jitter frames."""
    direct = np.zeros_like(ref)
    for j in range(-jitter, jitter + 1):
        s = max(0, delay - j)  # real time can't look into the future
        direct = np.maximum(direct, _shift(ref, s))
    return direct


def reverb_model(direct: np.ndarray, decay: float, alpha: float) -> np.ndarray:
    """Energy reaching the mic: (1-alpha)*direct + alpha*accumulated echo field."""
    field = lfilter([1.0 - decay], [1.0, -decay], direct, axis=0)
    return (1.0 - alpha) * direct + alpha * field


def estimate_delay(
    mic: np.ndarray, ref: np.ndarray, min_lag: int, max_lag: int, min_corr: float
) -> Optional[tuple[int, float]]:
    """Find mic-vs-reference lag (frames) by correlating onset envelopes."""
    t_len = len(mic)
    if t_len < 60:
        return None
    re = np.log10(ref.sum(axis=1) + 1e-12)
    me = np.log10(mic.sum(axis=1) + 1e-12)
    if np.mean(re > math.log10(REF_ACTIVE_POWER)) < 0.25:
        return None
    re = np.maximum(re, -7.0)
    me = np.maximum(me, np.percentile(me, 10))
    # Onsets only: room echo smears offsets at the mic, but onsets stay sharp.
    dr = np.maximum(np.diff(re), 0.0)
    dm = np.maximum(np.diff(me), 0.0)
    dr = dr - dr.mean()
    dm = dm - dm.mean()
    n = len(dm)
    best_lag, best_c = None, -1.0
    for lag in range(min_lag, max_lag + 1):
        if lag >= 0:
            a, b = dm[lag:], dr[: n - lag]
        else:
            a, b = dm[: n + lag], dr[-lag:]
        if len(a) < 50:
            continue
        denom = float(np.linalg.norm(a) * np.linalg.norm(b))
        if denom <= 1e-12:
            continue
        c = float(np.dot(a, b)) / denom
        if c > best_c:
            best_lag, best_c = lag, c
    if best_lag is None or best_c < min_corr:
        return None
    return best_lag, best_c


def estimate_gain(
    mic: np.ndarray, model: np.ndarray, noise_floor: np.ndarray, percentile: float
) -> tuple[np.ndarray, np.ndarray]:
    """Per-band log10 speaker->mic gain (robust percentile of mic/model ratio)."""
    total = model.sum(axis=1, keepdims=True)
    active = (model > 1e-11) & (total > REF_ACTIVE_POWER)
    mic_clean = np.maximum(mic - noise_floor, EPS)
    ratio = np.where(active, np.log10(mic_clean / np.maximum(model, EPS)), np.nan)
    count = active.sum(axis=0)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        q = np.nanpercentile(ratio, percentile, axis=0)
    return q, count


def fit_error(
    mic: np.ndarray, model: np.ndarray, noise_floor: np.ndarray, log_gain: np.ndarray
) -> float:
    """Mean log error between measured mic energy and predicted speaker energy."""
    floor = 0.25 * noise_floor + 1e-11
    mic_clean = np.maximum(mic - noise_floor, 0.0)
    pred = (10.0 ** log_gain) * model
    a = np.log10(np.maximum(mic_clean, floor))
    b = np.log10(np.maximum(pred, floor))
    sel = (mic_clean > floor) | (pred > floor)
    if sel.sum() < 50:
        return float("inf")
    return float(np.mean(np.minimum(np.abs(a - b)[sel], 2.0)))


def fit_room(
    mic: np.ndarray,
    ref: np.ndarray,
    delay: int,
    frame_s: float,
    noise_floor: np.ndarray,
    percentile: float,
    min_count: int,
) -> Optional[dict[str, Any]]:
    """Grid-search echo length and direct/echo balance; return best model."""
    direct = delayed_direct(ref, delay)
    best: Optional[dict[str, Any]] = None
    for rt, alpha in itertools.product(RT60_CANDIDATES_S, ALPHA_CANDIDATES):
        decay = rt60_to_decay(rt, frame_s)
        model = reverb_model(direct, decay, alpha)
        quiet = model.sum(axis=1) < REF_SILENT_POWER
        nf = np.percentile(mic[quiet], 20, axis=0) if quiet.sum() >= 10 else noise_floor
        q, cnt = estimate_gain(mic, model, nf, percentile)
        ok = (cnt >= min_count) & np.isfinite(q)
        if ok.sum() < 3:
            continue
        log_h = np.where(ok, q, float(np.median(q[ok])))
        err = fit_error(mic, model, nf, log_h)
        if best is None or err < best["err"]:
            best = {"err": err, "rt60": rt, "alpha": alpha, "log_h": log_h, "nf": nf, "model": model}
    return best


def make_calibration_signal(sample_rate: int, seconds: float = 8.0, seed: int = 7) -> np.ndarray:
    """Pink-noise bursts with random on/off timing (stereo float32)."""
    rng = np.random.default_rng(seed)
    n = int(sample_rate * seconds)
    spec = np.fft.rfft(rng.standard_normal(n))
    freqs = np.fft.rfftfreq(n, 1.0 / sample_rate)
    shape = np.zeros_like(freqs)
    band = (freqs >= 100.0) & (freqs <= 7000.0)
    shape[band] = 1.0 / np.sqrt(freqs[band])
    pink = np.fft.irfft(spec * shape, n)
    pink /= np.sqrt(np.mean(pink ** 2)) + 1e-12
    pink *= 0.12

    gate = np.zeros(n)
    pos = int(0.4 * sample_rate)
    on = True
    while pos < n - int(0.4 * sample_rate):
        dur = int(rng.uniform(0.12, 0.6) * sample_rate)
        if on:
            gate[pos : pos + dur] = 1.0
        pos += dur
        on = not on
    ramp = np.hanning(2 * int(0.01 * sample_rate) + 1)
    gate = np.convolve(gate, ramp / ramp.sum(), mode="same")
    sig = np.clip(pink * gate, -0.9, 0.9).astype(np.float32)
    return np.column_stack([sig, sig])


class SpeakerEchoEngine:
    """Real-time room level with the computer's own speaker sound removed."""

    def __init__(self, start_worker: bool = True) -> None:
        self._lock = threading.RLock()
        self.fs: Optional[int] = None
        self.enabled = True  # "ignore computer speakers"
        self.loopback_active = False
        self.over = 10.0 ** (DEFAULT_MARGIN_DB / 10.0)  # safety margin (power)
        self.adapt = True
        self.calibrating = False
        self.calibrated = False
        self.rt60 = DEFAULT_RT60_S
        self.alpha = DEFAULT_ALPHA
        self.last_corr = 0.0
        self._config_id = 0
        self._cycle = 0
        self._saved_state: Optional[dict[str, Any]] = None
        self._resampler: Optional[LinearResampler] = None
        self._resampler_key: Optional[tuple[int, int]] = None
        self._ref_last_time = 0.0
        self._delay_votes: list[int] = []
        self._cal_start = 0
        self._stop = threading.Event()
        self._worker: Optional[threading.Thread] = None
        if start_worker:
            self._worker = threading.Thread(target=self._worker_loop, name="SpeakerModel", daemon=True)
            self._worker.start()

    # ------------------------------------------------------------------ setup
    def configure(self, fs: int) -> None:
        with self._lock:
            self._config_id += 1
            self.fs = int(fs)
            self.hop = max(64, int(round(self.fs * HOP_S)))
            self.n_fft = 2 * self.hop
            self.frame_s = self.hop / self.fs
            self.window = np.hanning(self.n_fft)
            self.power_scale = 2.0 / (self.n_fft * float(np.sum(self.window ** 2)))
            freqs = np.fft.rfftfreq(self.n_fft, 1.0 / self.fs)
            edges = np.geomspace(BAND_LO_HZ, min(BAND_HI_HZ, 0.45 * self.fs), N_BANDS + 1)
            cols = []
            for lo, hi in zip(edges[:-1], edges[1:]):
                sel = (freqs >= lo) & (freqs < hi)
                if sel.any():
                    cols.append(sel.astype(np.float64))
            self.band_mat = np.stack(cols, axis=1)
            self.n_bands = self.band_mat.shape[1]
            self.hist_len = int(round(HISTORY_S / self.frame_s))
            self.min_lag = int(math.floor(MIN_LAG_S / self.frame_s))
            self.max_lag = int(math.ceil(MAX_LAG_S / self.frame_s))

            self.H = np.ones(self.n_bands)
            self.noise_floor = np.zeros(self.n_bands)
            self.delay_frames = int(round(DEFAULT_DELAY_S / self.frame_s))
            self.rt60 = DEFAULT_RT60_S
            self.alpha = DEFAULT_ALPHA
            self.calibrated = False
            self._delay_votes = []
            self._cycle = 0
            self._set_decay()
            self._resampler_key = None
            self._reset_histories()
            self._apply_saved_state()

    def _set_decay(self) -> None:
        self.decay = rt60_to_decay(self.rt60, self.frame_s)

    def _reset_histories(self) -> None:
        L, B = self.hist_len, self.n_bands
        self.M_hist = np.zeros((L, B))
        self.R_hist = np.zeros((L, B))
        self.room_p = np.zeros(L)
        self.raw_p = np.zeros(L)
        self.echo_p = np.zeros(L)
        self.count = 0
        self.mic_buf = np.zeros(self.n_fft)
        self._pending = np.zeros(0)
        self.ref_ring = np.zeros(self.fs * 2)
        self.ref_w = 0
        self.field_state = np.zeros(B)
        self.M_smooth = np.zeros(B)
        self.E_smooth = np.zeros(B)
        self.smooth_coef = math.exp(-self.frame_s / SMOOTH_S) if SMOOTH_S > 0 else 0.0

    def load_state(self, state: Optional[dict[str, Any]]) -> None:
        with self._lock:
            self._saved_state = state if isinstance(state, dict) else None
            if self.fs is not None:
                self._apply_saved_state()

    def _apply_saved_state(self) -> None:
        st = self._saved_state
        if not st:
            return
        try:
            if int(st.get("fs", 0)) != self.fs or len(st.get("H", [])) != self.n_bands:
                return
            self.H = np.asarray(st["H"], dtype=np.float64)
            self.delay_frames = int(st.get("delay_frames", self.delay_frames))
            self.rt60 = float(st.get("rt60", DEFAULT_RT60_S))
            self.alpha = float(st.get("alpha", DEFAULT_ALPHA))
            self.calibrated = bool(st.get("calibrated", False))
            self._delay_votes = [self.delay_frames] * 3
            self._set_decay()
        except Exception:
            pass

    def export_state(self) -> Optional[dict[str, Any]]:
        with self._lock:
            if self.fs is None:
                return self._saved_state
            return {
                "fs": self.fs,
                "H": [float(v) for v in self.H],
                "delay_frames": int(self.delay_frames),
                "rt60": float(self.rt60),
                "alpha": float(self.alpha),
                "calibrated": bool(self.calibrated),
            }

    # ------------------------------------------------------------ audio input
    def push_ref(self, samples: np.ndarray, rate: int) -> None:
        """Feed speaker (loopback) audio, mono float."""
        with self._lock:
            if self.fs is None:
                return
            if int(rate) != self.fs:
                key = (int(rate), self.fs)
                if key != self._resampler_key:
                    self._resampler = LinearResampler(rate, self.fs)
                    self._resampler_key = key
                x = self._resampler.process(samples)
            else:
                x = np.asarray(samples, dtype=np.float64)
            ring = self.ref_ring
            size = len(ring)
            n = len(x)
            if n >= size:
                ring[:] = x[-size:]
                self.ref_w = 0
            elif n:
                end = self.ref_w + n
                if end <= size:
                    ring[self.ref_w : end] = x
                else:
                    first = size - self.ref_w
                    ring[self.ref_w :] = x[:first]
                    ring[: n - first] = x[first:]
                self.ref_w = end % size
            self._ref_last_time = time.perf_counter()

    def process_mic(self, samples: np.ndarray) -> None:
        """Feed microphone audio, mono float."""
        with self._lock:
            if self.fs is None:
                return
            self._pending = np.concatenate((self._pending, np.asarray(samples, dtype=np.float64)))
            hop = self.hop
            while len(self._pending) >= hop:
                chunk = self._pending[:hop]
                self._pending = self._pending[hop:]
                self.mic_buf[:-hop] = self.mic_buf[hop:].copy()
                self.mic_buf[-hop:] = chunk
                self._process_frame()

    def _band_powers(self, x: np.ndarray) -> np.ndarray:
        spec = np.fft.rfft(x * self.window)
        return ((spec.real ** 2 + spec.imag ** 2) @ self.band_mat) * self.power_scale

    def _latest_ref(self) -> np.ndarray:
        idx = (self.ref_w - self.n_fft + np.arange(self.n_fft)) % len(self.ref_ring)
        return self.ref_ring[idx]

    def _process_frame(self) -> None:
        M = self._band_powers(self.mic_buf)
        fresh = self.loopback_active and (time.perf_counter() - self._ref_last_time) < REF_STALE_S
        R = self._band_powers(self._latest_ref()) if fresh else np.zeros(self.n_bands)
        L = self.hist_len
        t = self.count
        i = t % L
        self.M_hist[i] = M
        self.R_hist[i] = R

        d = self.delay_frames
        lo = max(t - d - JITTER_FRAMES, t - L + 1, 0)
        hi = min(t - d + JITTER_FRAMES, t)
        if hi >= lo:
            direct = self.R_hist[np.arange(lo, hi + 1) % L].max(axis=0)
        else:
            direct = np.zeros(self.n_bands)
        self.field_state = self.decay * self.field_state + (1.0 - self.decay) * direct
        model = (1.0 - self.alpha) * direct + self.alpha * self.field_state
        E = self.H * model

        a = self.smooth_coef
        self.M_smooth = a * self.M_smooth + (1.0 - a) * M
        self.E_smooth = a * self.E_smooth + (1.0 - a) * E
        if self.enabled and self.loopback_active:
            resid = np.maximum(self.M_smooth - self.over * self.E_smooth, 0.0)
        else:
            resid = M
        raw = float(self.M_smooth.sum()) if (self.enabled and self.loopback_active) else float(M.sum())
        echo_sum = float(self.E_smooth.sum()) if (self.enabled and self.loopback_active) else float(E.sum())
        self.room_p[i] = min(float(resid.sum()), raw)
        self.raw_p[i] = raw
        self.echo_p[i] = min(echo_sum, raw)
        self.count = t + 1

    # ---------------------------------------------------------------- outputs
    def get_levels(self) -> tuple[float, float, float]:
        """(room_db, raw_mic_db, estimated_speaker_db) over the last ~100 ms."""
        with self._lock:
            if self.fs is None or self.count == 0:
                return MIN_DB, MIN_DB, MIN_DB
            k = min(LEVEL_FRAMES, self.count)
            idx = np.arange(self.count - k, self.count) % self.hist_len
            return (
                power_to_db(self.room_p[idx].mean()),
                power_to_db(self.raw_p[idx].mean()),
                power_to_db(self.echo_p[idx].mean()),
            )

    def status_text(self) -> str:
        with self._lock:
            if not self.enabled:
                return "Speaker filter off"
            if not self.loopback_active:
                return "Speaker filter unavailable (no loopback)"
            if self.calibrating:
                return "Speaker filter: calibrating..."
            if self.fs is None:
                return "Speaker filter: waiting for mic"
            d_ms = self.delay_frames * self.frame_s * 1000.0
            state = "calibrated" if self.calibrated else "learning - calibrate for best results"
            return f"Speaker filter: delay {d_ms:.0f} ms, room echo {self.rt60:.1f} s, {state}"

    # ------------------------------------------------------------- learning
    def _snapshot(self, max_frames: int) -> tuple[np.ndarray, np.ndarray]:
        t_len = max(0, min(self.count, self.hist_len, max_frames))
        idx = np.arange(self.count - t_len, self.count) % self.hist_len
        return self.M_hist[idx].copy(), self.R_hist[idx].copy()

    def _worker_loop(self) -> None:
        while not self._stop.wait(MODEL_UPDATE_S):
            try:
                self.update_model()
            except Exception:
                pass

    def update_model(self) -> None:
        """One background learning step (delay, noise floor, room echo, gain)."""
        with self._lock:
            if self.fs is None or self.calibrating or not self.loopback_active:
                return
            cfg = self._config_id
            M, R = self._snapshot(self.hist_len)
            d = self.delay_frames
            log_h = np.log10(np.maximum(self.H, EPS))
            nf = self.noise_floor.copy()
            votes = list(self._delay_votes)
            rt60, alpha = self.rt60, self.alpha
            frame_s = self.frame_s
            min_lag, max_lag = self.min_lag, self.max_lag
            win = int(round(DELAY_WINDOW_S / frame_s))
            adapt = self.adapt
            gain_win = int(round(GAIN_WINDOW_S / frame_s))
            refit_room = (REFIT_WHEN_CALIBRATED or not self.calibrated) and (
                self._cycle % STRUCTURE_EVERY == STRUCTURE_EVERY - 1
            )
            self._cycle += 1
        if len(M) < 120:
            return

        corr = None
        res = estimate_delay(M[-win:], R[-win:], min_lag, max_lag, 0.25)
        if res is not None:
            votes = (votes + [res[0]])[-7:]
            d = int(round(float(np.median(votes))))
            corr = res[1]

        decay = rt60_to_decay(rt60, frame_s)
        model = reverb_model(delayed_direct(R, d), decay, alpha)
        quiet = model.sum(axis=1) < REF_SILENT_POWER
        if quiet.sum() >= 30:
            est = np.percentile(M[quiet], 20, axis=0)
            nf = est if not nf.any() else 0.8 * nf + 0.2 * est

        if adapt and refit_room:
            fit = fit_room(M, R, d, frame_s, nf, ADAPT_PERCENTILE, 60)
            if fit is not None:
                rt60, alpha = fit["rt60"], fit["alpha"]
                decay = rt60_to_decay(rt60, frame_s)
                model = fit["model"]

        if adapt:
            # Long window = stable estimate; short window = reacts quickly when the
            # speaker volume goes up (e.g. TV remote). Take the safer (higher) one.
            q_long, cnt_long = estimate_gain(M, model, nf, ADAPT_PERCENTILE)
            q_short, cnt_short = estimate_gain(M[-gain_win:], model[-gain_win:], nf, ADAPT_PERCENTILE)
            q = q_long.copy()
            short_ok = (cnt_short >= 40) & np.isfinite(q_short) & USE_SHORT_WINDOW
            q[short_ok] = np.fmax(q_long[short_ok], q_short[short_ok])
            ok = ((cnt_long >= 40) | short_ok) & np.isfinite(q)
            if ok.any():
                # Asymmetric: follow louder speakers quickly, quieter ones slowly.
                coef = np.where(q > log_h, GAIN_SMOOTH_UP, GAIN_SMOOTH)
                log_h[ok] = coef[ok] * log_h[ok] + (1.0 - coef[ok]) * q[ok]
        log_h = np.clip(log_h, -8.0, 3.0)

        with self._lock:
            if cfg != self._config_id or self.calibrating:
                return
            self.delay_frames = d
            self._delay_votes = votes
            self.noise_floor = nf
            self.H = 10.0 ** log_h
            if (rt60, alpha) != (self.rt60, self.alpha):
                self.rt60, self.alpha = rt60, alpha
                self._set_decay()
            if corr is not None:
                self.last_corr = corr

    # ----------------------------------------------------------- calibration
    def begin_calibration(self) -> None:
        with self._lock:
            self.calibrating = True
            self._cal_start = self.count

    def cancel_calibration(self) -> None:
        with self._lock:
            self.calibrating = False

    def finish_calibration(self) -> tuple[bool, str]:
        """Analyse the test-noise recording. Returns (success, message)."""
        try:
            with self._lock:
                if self.fs is None:
                    return False, "Calibration failed: microphone not running"
                if not self.loopback_active:
                    return False, "Calibration failed: speaker loopback unavailable"
                cfg = self._config_id
                M, R = self._snapshot(self.count - self._cal_start)
                nf_prev = self.noise_floor.copy()
                frame_s = self.frame_s
                min_lag, max_lag = self.min_lag, self.max_lag
            if len(M) < 150:
                return False, "Calibration failed: recording too short"
            if np.mean(R.sum(axis=1) > REF_ACTIVE_POWER) < 0.15:
                return False, "Calibration failed: the test sound didn't reach the speakers"

            res = estimate_delay(M, R, min_lag, max_lag, 0.3)
            if res is None:
                return False, (
                    "Calibration failed: the mic couldn't hear the test sound. "
                    "Turn the speakers up and try again."
                )
            lag, corr = res

            fit = fit_room(M, R, lag, frame_s, nf_prev, CAL_PERCENTILE, 15)
            if fit is None:
                return False, "Calibration failed: the mic barely heard the test sound"

            model, log_h, nf = fit["model"], fit["log_h"], fit["nf"]
            active = model.sum(axis=1) > REF_ACTIVE_POWER
            pred = ((10.0 ** log_h) * model).sum(axis=1)
            snr = float(np.median(pred[active])) / max(float(nf.sum()), 1e-12)
            if snr < 2.0:
                return False, (
                    "Calibration failed: the test sound was too quiet at the mic. "
                    "Turn the speakers up and keep the room quiet."
                )

            with self._lock:
                if cfg != self._config_id:
                    return False, "Calibration failed: microphone changed during calibration"
                self.H = 10.0 ** np.clip(log_h, -8.0, 3.0)
                self.noise_floor = nf
                self.delay_frames = int(lag)
                self._delay_votes = [int(lag)] * 5
                self.rt60 = float(fit["rt60"])
                self.alpha = float(fit["alpha"])
                self._set_decay()
                self.calibrated = True
                self.last_corr = corr
            return True, (
                f"Calibrated: delay {lag * frame_s * 1000:.0f} ms, room echo {fit['rt60']:.1f} s, "
                f"speakers {10 * math.log10(snr):.0f} dB above background"
            )
        finally:
            with self._lock:
                self.calibrating = False

    def close(self) -> None:
        self._stop.set()
