# -*- coding: utf-8 -*-
"""双耳 HRTF 连续方位估计（纯 Python / NumPy，运行时无额外依赖）。

输入是游戏已经做过双耳 HRTF 渲染的 48 kHz 立体声输出。
把短时 STFT 的 2x2 双耳空间协方差，与公开的 MIT KEMAR 水平面 HRTF
模板做归一化投影匹配，得到 360° 方位角：

    0° = 正前，+90° = 正右，±180° = 正后，-90° = 正左

只靠双耳信号做前后分离属于统计/物理线索，不是硬保证；在混响、
多声源重叠或游戏 HRTF 与模板差异较大时会退化。

HRTF 数据：Gardner & Martin (1995), "HRTF measurements of a KEMAR",
JASA 97, 3907-3908（MIT Media Lab，无使用限制，见 data/hrtf/README.txt）。
方法参考：
  - Gerhard et al., ICA 2019, "HRTF-based source localization ..." (投影残差)
  - 公开研究仓库 lllzl555/game-sound-localization 的谱形加权思路
"""

from __future__ import annotations

import math
from collections import deque
from pathlib import Path

import numpy as np


DATA_PATH = Path(__file__).resolve().parent / "data" / "hrtf" / "mit_kemar_large_pinna_48k.npz"

# ----- 分析参数（时间类参数按采样率换算） -----
WINDOW_MS = 40.0
HOP_MS = 10.0
# 只保留最近约 0.5 秒：人物移动/转身时，旧的方位要尽快被冲掉。
# 1 秒窗口更稳，但会让新旧方向混合、箭头更新明显滞后。
HISTORY_MS = 500.0
LOW_HZ = 200.0
HIGH_HZ = 12000.0
MIN_DBFS = -65.0
ACTIVITY_RISE_DB = 6.0
FLOOR_QUANTILE = 0.2
MIN_ACTIVE_FRAMES = 5
SPECTRAL_WEIGHT = 0.15
SHAPE_MAX_HZ = 11000.0
SHAPE_MIN_HZ = 4000.0


def wrap_azimuth(deg: float) -> float:
    """把角度归一化到 [-180, 180)；本模块 0=正前、+90=正右、-90=正左。"""
    return (float(deg) + 180.0) % 360.0 - 180.0


def azimuth_to_clock(deg: float) -> int:
    """方位角 → 时钟方向（12 点正前、3 点正右、6 点正后、9 点正左）。"""
    hour = int(round(wrap_azimuth(deg) / 30.0)) % 12
    return 12 if hour == 0 else hour


def clock_to_azimuth(hour: int) -> float:
    """时钟方向 → 方位角（12 点 → 0°，3 点 → +90°，6 点 → 180°）。"""
    hour = int(hour) % 12
    return wrap_azimuth(hour * 30.0)


def _gaussian_smooth_rows(x: np.ndarray, sigma: float, axis: int = -2) -> np.ndarray:
    """沿频率轴做简单高斯平滑（边界复制），不依赖 SciPy。"""
    if sigma <= 0.1:
        return x
    radius = max(1, int(math.ceil(sigma * 3.0)))
    offsets = np.arange(-radius, radius + 1, dtype=np.float64)
    kernel = np.exp(-0.5 * (offsets / sigma) ** 2)
    kernel /= kernel.sum()
    x = np.moveaxis(x, axis, -1)
    pad = np.pad(x, [(0, 0)] * (x.ndim - 1) + [(radius, radius)], mode="edge")
    out = np.zeros_like(x, dtype=np.float64)
    for i, w in enumerate(kernel):
        out += w * pad[..., i:i + x.shape[-1]]
    return np.moveaxis(out, -1, axis)


class BinauralLocalizer:
    """滚动 STFT + HRTF 投影，估计双声道（HRTF 已渲染）声源的方位角。

    典型用法::

        loc = BinauralLocalizer(48000)
        loc.push(block)              # block: float[n, 2] / int16 转 float 后的音频
        result = loc.estimate()      # dict 或 None

    ``estimate()`` 使用最近约 0.5 秒内高于活动门限的帧做空间协方差投影。
    """

    def __init__(self, sample_rate: int = 48000, data_path: Path | str | None = None,
                 history_ms: float = HISTORY_MS):
        self.sample_rate = int(sample_rate)
        self.window = max(8, int(round(self.sample_rate * WINDOW_MS / 1000.0)))
        self.hop = max(1, int(round(self.sample_rate * HOP_MS / 1000.0)))
        self.nfft = 1 << (self.window - 1).bit_length()
        self.taper = np.hanning(self.window)
        self.freqs = np.fft.rfftfreq(self.nfft, 1.0 / self.sample_rate)
        self.max_frames = max(MIN_ACTIVE_FRAMES, int(round(float(history_ms) / HOP_MS)))

        self._load_hrtf(Path(data_path) if data_path else DATA_PATH)
        self._init_shape_tools()
        self.reset()

    # ------------------------------------------------------------------ HRTF
    def _load_hrtf(self, path: Path):
        data = np.load(path)
        angles = np.asarray(data["angles_deg"], dtype=np.float64)
        hrir = np.asarray(data["hrir"], dtype=np.float64)  # [A, 2, N] @ 48 kHz
        src_rate = int(data["sample_rate"])
        if self.sample_rate != src_rate:
            # 极轻量的采样率适配：线性重采样 HRIR。对 48k 设备不会走到这里。
            src_n = hrir.shape[-1]
            dst_n = max(8, int(round(src_n * self.sample_rate / src_rate)))
            src_x = np.arange(src_n, dtype=np.float64)
            dst_x = np.linspace(0.0, src_n - 1.0, dst_n)
            out = np.empty(hrir.shape[:-1] + (dst_n,), dtype=np.float64)
            for i in range(hrir.shape[0]):
                for ear in range(2):
                    out[i, ear] = np.interp(dst_x, src_x, hrir[i, ear])
            hrir = out
        # SOFA 频率响应（在 nfft 点上）；只用于模板，不做实时 FFT。
        h = np.fft.rfft(hrir, n=self.nfft, axis=-1)  # [A, 2, F]
        order = np.argsort(angles)
        self.angles = angles[order]
        h = h[order]
        self.hrtf = h
        # 每个频点的双耳模板向量单独归一化（长度无关的投影匹配）
        norm = np.sqrt(np.maximum(np.sum(np.abs(h) ** 2, axis=1), 1e-30))  # [A, F]
        q = h / norm[:, None, :]
        # q[angle, ear, freq]
        self.t_left = np.abs(q[:, 0, :]) ** 2             # [A, F]
        self.t_right = np.abs(q[:, 1, :]) ** 2            # [A, F]
        self.t_cross = np.conj(q[:, 0, :]) * q[:, 1, :]  # [A, F]
        self.t_power = np.stack([np.abs(h[:, 0, :]) ** 2,
                                 np.abs(h[:, 1, :]) ** 2], axis=-1)  # [A, F, 2]
        self.hrtf_loaded = True

    def _init_shape_tools(self):
        """为耳廓谱形线索准备 DCT 矩阵（频率 <= 11 kHz，只保留 2~8 号系数）。"""
        self._shape_mask = self.freqs <= SHAPE_MAX_HZ
        self._shape_compare = self.freqs[self._shape_mask] >= SHAPE_MIN_HZ
        n = int(np.count_nonzero(self._shape_mask))
        self._dct_rows = self._dct_matrix_rows(n, 2, 8)
        self._shape_sigma = 450.0 / (self.freqs[1] - self.freqs[0])
        # 预计算 HRTF 模板的谱形 [A, n_shape_freq, 2]
        p = np.moveaxis(self.t_power, 1, 1)  # [A,F,2]
        self.t_shapes = self._spectral_shape(p)

    @staticmethod
    def _dct_matrix_rows(n: int, first: int, last: int) -> np.ndarray:
        """返回正交 DCT-II 的第 first..last 行。shape [last-first+1, n]。"""
        k = np.arange(first, last + 1, dtype=np.float64)[:, None]
        j = np.arange(n, dtype=np.float64)[None, :]
        rows = np.cos(np.pi * (j + 0.5) * k / n) * math.sqrt(2.0 / n)
        return rows

    def _spectral_shape(self, power: np.ndarray) -> np.ndarray:
        """power: [..., F, 2] → 归一化谱形 [..., n_shape_freq, 2]."""
        p = power[..., self._shape_mask, :]
        floor = np.maximum(np.max(p, axis=-2, keepdims=True) * 1e-8, 1e-30)
        logmag = 0.5 * np.log(np.maximum(p, floor))
        smooth = _gaussian_smooth_rows(logmag, self._shape_sigma, axis=-2)
        if smooth.ndim == 2:
            coef = self._dct_rows @ smooth                    # [7, 2]
            shape = self._dct_rows.T @ coef                   # [n, 2]
        else:
            # [A, F, 2]
            coef = np.einsum("kf,afc->akc", self._dct_rows, smooth)
            shape = np.einsum("kf,akc->afc", self._dct_rows, coef)
        shape = shape[..., self._shape_compare, :]
        scale = np.sqrt(np.mean(shape ** 2, axis=-2, keepdims=True))
        return shape / np.maximum(scale, 1e-10)

    # -------------------------------------------------------------- streaming
    def reset(self):
        self._buffer = np.empty((0, 2), dtype=np.float64)
        self._frames = deque(maxlen=self.max_frames)
        self._frame_counter = 0
        self._last_estimate_frame = -1

    def push(self, block: np.ndarray) -> None:
        """送入一块立体声音频（float，形状 [n,2]，范围约 -1..1）。"""
        block = np.asarray(block, dtype=np.float64)
        if block.ndim != 2 or block.shape[1] < 2:
            return
        if block.shape[1] > 2:
            block = block[:, :2]
        block = np.nan_to_num(block, nan=0.0, posinf=0.0, neginf=0.0)
        self._buffer = np.concatenate((self._buffer, block), axis=0)
        while self._buffer.shape[0] >= self.window:
            x = self._buffer[:self.window]
            self._frames.append(self._extract_frame(x))
            self._frame_counter += 1
            self._buffer = self._buffer[self.hop:]

    def _extract_frame(self, x: np.ndarray):
        powers = np.mean(x * x, axis=0)
        total = float(np.sum(powers))
        rms_db = 10.0 * np.log10(np.maximum(powers, 1e-24))
        energy = total / 2.0
        valid = bool(np.all(np.isfinite(x))) and (10.0 * math.log10(max(energy, 1e-24)) >= MIN_DBFS)
        spectrum = np.fft.rfft(x * self.taper[:, None], n=self.nfft, axis=0)
        return {
            "energy": float(energy),
            "rms_l_db": float(rms_db[0]),
            "rms_r_db": float(rms_db[1]),
            "valid": valid,
            "spectrum": spectrum,
            "frame": self._frame_counter,
        }

    # ---------------------------------------------------------------- estimate
    def estimate(self, min_new_frames: int = 0) -> dict | None:
        """用当前滚动历史估计方位。没有足够信息或结果太差返回 None。

        ``min_new_frames`` > 0 可用于限频；默认每次调用都估算。
        """
        frames = list(self._frames)
        if not frames:
            return None
        if min_new_frames and (self._frame_counter - self._last_estimate_frame) < min_new_frames:
            return None
        if self._frame_counter - frames[-1]["frame"] > 4:
            pass  # 历史仍在滚动范围内
        valid_flags = np.array([f["valid"] for f in frames], dtype=bool)
        if int(np.count_nonzero(valid_flags)) < MIN_ACTIVE_FRAMES:
            return None
        energy = np.array([f["energy"] for f in frames], dtype=np.float64)
        floor = float(np.quantile(energy[valid_flags], FLOOR_QUANTILE))
        gate = max(10.0 ** (MIN_DBFS / 10.0), floor * 10.0 ** (ACTIVITY_RISE_DB / 10.0))
        active = np.flatnonzero(valid_flags & (energy >= gate))
        steady = len(active) < MIN_ACTIVE_FRAMES
        if steady:
            active = np.flatnonzero(valid_flags)
        spectra = np.stack([frames[i]["spectrum"] for i in active])  # [T,F,2]
        covariance = np.einsum("tfc,tfd->fcd", spectra, spectra.conj()) / len(spectra)
        trace = np.maximum(np.trace(covariance, axis1=1, axis2=2).real, 1e-30)
        coherence = np.clip(
            np.abs(covariance[:, 0, 1]) ** 2 /
            np.maximum(covariance[:, 0, 0].real * covariance[:, 1, 1].real, 1e-30), 0.0, 1.0)
        if not steady:
            quiet = np.stack([frames[i]["spectrum"] for i in range(len(frames))
                              if valid_flags[i] and energy[i] <= floor])
            if len(quiet):
                noise_power = np.mean(np.sum(np.abs(quiet) ** 2, axis=-1), axis=0)
                snr_weight = np.clip(1.0 - noise_power / trace, 0.0, 1.0)
            else:
                snr_weight = np.ones_like(trace)
        else:
            snr_weight = np.ones_like(trace)
        freqs = self.freqs
        raw_trace = np.sum(np.diagonal(covariance, axis1=1, axis2=2).real, axis=1)
        mask = ((freqs >= LOW_HZ) & (freqs <= HIGH_HZ) &
                (raw_trace >= np.max(raw_trace) * 1e-5))
        weights = coherence * snr_weight * mask
        octave = np.floor(np.log2(np.maximum(freqs, 1.0) / LOW_HZ)).astype(int)
        for band in np.unique(octave[mask]):
            selected = mask & (octave == band)
            weights[selected] /= max(int(np.count_nonzero(selected)), 1)
        if np.sum(weights) <= 1e-8 or np.count_nonzero(weights > 1e-8) < 4:
            return None
        weights /= np.sum(weights)
        normalized = covariance / trace[:, None, None]
        weighted_left = normalized[:, 0, 0].real * weights
        weighted_right = normalized[:, 1, 1].real * weights
        weighted_cross = normalized[:, 0, 1] * weights
        interaural = np.clip(
            1.0 - (self.t_left @ weighted_left + self.t_right @ weighted_right +
                   2.0 * (self.t_cross @ weighted_cross).real), 0.0, 1.0)
        # ---- 居中 / 非空间化自声线索 ----
        # 自身脚步/枪声常是居中的 2D 音效：左右声道几乎相同 → side≈0。
        # 真正经过 HRTF 的侧向声 side/mid 通常远大于 0。
        # 纯正前(0°)的 HRTF 也是左右对称的，所以也会被一起判为居中。
        diag_sum = covariance[:, 0, 0].real + covariance[:, 1, 1].real
        mid_power = float(np.sum(0.25 * (diag_sum + 2.0 * covariance[:, 0, 1].real)[mask]))
        side_power = float(np.sum(0.25 * (diag_sum - 2.0 * covariance[:, 0, 1].real)[mask]))
        side_mid_ratio = max(0.0, side_power) / (max(0.0, mid_power) + 1e-30)
        # ---- 耳廓谱形线索（弱权重） ----
        obs_power = np.stack([covariance[:, 0, 0].real, covariance[:, 1, 1].real], axis=-1)
        obs_shape = self._spectral_shape(obs_power)
        spectral = np.mean((self.t_shapes - obs_shape[None]) ** 2, axis=(1, 2)) / 4.0
        total_loss = interaural + SPECTRAL_WEIGHT * spectral
        best_idx = int(np.argmin(total_loss))
        best_angle = float(self.angles[best_idx])
        best_loss = float(total_loss[best_idx])

        # 前端半球 vs 后端半球的最低残差（仅作为置信度参考，不是概率）
        front_idx = int(np.argmin(np.where(np.abs(self.angles) <= 90.0, total_loss, np.inf)))
        back_idx = int(np.argmin(np.where(np.abs(self.angles) > 90.0, total_loss, np.inf)))
        other_loss = float(total_loss[back_idx] if (abs(best_angle) <= 90.0) else total_loss[front_idx])
        margin = float(max(0.0, (other_loss - best_loss) / max(other_loss, 1e-12)))
        accepted = bool(best_loss <= 0.35 and margin >= 0.08)

        self._last_estimate_frame = self._frame_counter
        return {
            "azimuth_deg": wrap_azimuth(best_angle),
            "clock": azimuth_to_clock(best_angle),
            "loss": best_loss,
            "interaural_loss": float(interaural[best_idx]),
            "spectral_loss": float(spectral[best_idx]),
            "margin": margin,
            "accepted": accepted,
            "status": "ok" if accepted else ("ambiguous" if best_loss <= 0.35 else "poor_fit"),
            "active_frames": int(len(active)),
            "valid_frames": int(np.count_nonzero(valid_flags)),
            "total_frames": len(frames),
            "steady": steady,
            "weighted_coherence": float(np.sum(coherence * weights)),
            "side_mid_ratio": float(side_mid_ratio),
            "front_angle": float(self.angles[front_idx]),
            "back_angle": float(self.angles[back_idx]),
            "front_loss": float(total_loss[front_idx]),
            "back_loss": float(total_loss[back_idx]),
            "energy": float(np.mean(energy[active])),
            "frame": int(frames[-1]["frame"]),
        }
