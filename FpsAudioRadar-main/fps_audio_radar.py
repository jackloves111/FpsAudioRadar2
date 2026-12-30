#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
=====================================================================
 FPS 听障辅助音频雷达 2.2.3 — 声源方位箭头版
=====================================================================
 功能：捕获系统输出音频（WASAPI 回环），实时分析声源方位，
       在屏幕中央只显示“指向声源方向”的箭头和钟点（1~12点）。
       不显示雷达圆环，也不再用声音大小表示远近。
       立体声（游戏 HRTF 双耳渲染）→ 用 MIT KEMAR HRTF 模板做 360° 匹配；
       4 / 5.1 / 7.1 声道 → 按声道能量做 360° 向量定位。
 依赖：pip install -r requirements.txt
 运行：python fps_audio_radar.py
 操作：托盘菜单切换点击穿透后可拖动窗口 / 滚轮调透明度
=====================================================================
"""

import sys
import math
import time
import threading
import platform
import os
import json
from pathlib import Path
import numpy as np
import pyaudiowpatch as pyaudio
from collections import deque

from PyQt5.QtWidgets import (QApplication, QWidget, QSystemTrayIcon,
                             QMenu, QAction, QStyle, QDialog, QFormLayout,
                             QDoubleSpinBox, QPushButton, QVBoxLayout, QLabel,
                             QComboBox, QHBoxLayout, QCheckBox, QToolButton)
from PyQt5.QtCore    import Qt, QTimer, QPointF, QRectF, QAbstractNativeEventFilter
from PyQt5.QtGui     import (QPainter, QColor, QPen, QBrush, QFont,
                             QPolygonF, QLinearGradient, QIcon)

from hrtf_localizer import BinauralLocalizer, azimuth_to_clock, wrap_azimuth

APP_VERSION = "2.2.3"

# ============================ 点击穿透 (Windows) ============================
IS_WINDOWS = platform.system() == "Windows"
if IS_WINDOWS:
    import ctypes
    from ctypes import wintypes
    _GWL_EXSTYLE       = -20
    _WS_EX_LAYERED     = 0x00080000
    _WS_EX_TRANSPARENT = 0x00000020
    _user32            = ctypes.windll.user32
    # 全局热键 Ctrl+F12
    _WM_HOTKEY         = 0x0312
    _MOD_CONTROL       = 0x0002
    _MOD_NOREPEAT      = 0x4000
    _VK_F12            = 0x7B
    _HOTKEY_ID_TOGGLE  = 0x46503231
    try:
        _user32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int,
                                           wintypes.UINT, wintypes.UINT]
        _user32.RegisterHotKey.restype = wintypes.BOOL
        _user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
        _user32.UnregisterHotKey.restype = wintypes.BOOL
    except Exception:
        pass

def set_click_through(hwnd, enable):
    """让窗口鼠标事件穿透到下层窗口（enable=True）或恢复正常（False）"""
    if not IS_WINDOWS or not hwnd:
        return
    styles = _user32.GetWindowLongW(hwnd, _GWL_EXSTYLE)
    if enable:
        styles |= _WS_EX_LAYERED | _WS_EX_TRANSPARENT
    else:
        styles &= ~_WS_EX_TRANSPARENT
    _user32.SetWindowLongW(hwnd, _GWL_EXSTYLE, styles)


class ToggleHotkeyFilter(QAbstractNativeEventFilter):
    """接收注册到本线程的 WM_HOTKEY（Ctrl+F12 全局生效，游戏在前台也行）。"""

    def __init__(self, callback):
        super().__init__()
        self.callback = callback

    def nativeEventFilter(self, eventType, message):
        if IS_WINDOWS and eventType in (b"windows_generic_MSG", b"windows_dispatcher_MSG"):
            try:
                msg = wintypes.MSG.from_address(int(message))
                if msg.message == _WM_HOTKEY and int(msg.wParam) == _HOTKEY_ID_TOGGLE:
                    self.callback()
                    return True, 0
            except Exception as e:
                print(f"[热键] 处理失败: {e}")
        return False, 0


def register_toggle_hotkey():
    if not IS_WINDOWS:
        return False
    ok = _user32.RegisterHotKey(None, _HOTKEY_ID_TOGGLE,
                                _MOD_CONTROL | _MOD_NOREPEAT, _VK_F12)
    if ok:
        print("[热键] 已注册 Ctrl+F12：开启/关闭功能")
    else:
        print("[热键] Ctrl+F12 注册失败（可能被其它程序占用）；仍可用托盘菜单开关")
    return bool(ok)


def unregister_toggle_hotkey():
    if IS_WINDOWS:
        try:
            _user32.UnregisterHotKey(None, _HOTKEY_ID_TOGGLE)
        except Exception:
            pass

# ============================ 全局配置 ============================
SAMPLE_RATE    = 48000
BLOCK_SIZE     = 2048
WIN_W          = 372           # 透明覆盖窗口边长
WIN_H          = WIN_W
ARROW_RADIUS   = 140.0         # 箭头所在的固定半径（只表示方向，不表示远近）
EVENT_LIFETIME = 0.5           # 声音停止后箭头最多残留 0.5 秒
LOCALIZER_UPDATE_FRAMES = 4    # 约每 40ms 重新解算一次（10ms/帧）
ARROW_ANIM_TAU = 0.08          # 箭头转向平滑的时间常数（秒）
ARROW_MAX_TURN_SPEED = 480.0   # 最大转动角速度（度/秒），避免大转角一帧跳过去
ARROW_FADE_IN  = 0.04          # 新箭头出现时的淡入时间（秒）
RETARGET_MAX_GAP = 0.22        # 超过此间隔没有新方向就视为新的声音
NOISE_GATE     = 0.008
SENSITIVITY    = 1.3
SNR_THRESHOLD  = 1.8
CENTERED_SIDE_MAX = 0.10       # side/mid 能量比低于此值 → 视为居中声（自声）过滤

# ===== 运行时可配置参数 =====
CONFIG = {
    "sensitivity":      SENSITIVITY,
    "snr_threshold":    SNR_THRESHOLD,
    "noise_gate":       NOISE_GATE,
    "event_lifetime":   EVENT_LIFETIME,
    "arrow_size":       1.0,           # 箭头大小倍率
    "show_clock_label": True,          # 显示“几点”文字
    "filter_centered":  True,          # 过滤居中的自声（正前方也会一起被过滤）
    "reject_low_confidence": True,     # 前后模糊/拟合差的方向不显示箭头
    "crosshair_style":  "cross",       # cross / dot / off
    "crosshair_size":   10,            # 准星尺寸（像素）
    "crosshair_color":  "#FF5252",     # 准星颜色
    "center_dot_size":  4.0,           # 中心圆点半径（像素，0=不画）
    "click_through":    True,          # 鼠标穿透（在托盘切换）
    "device_index":     None,          # None = 自动选择默认回环
}

# 用于「重启后保留设置」：只保存 CONFIG 中的用户设置，不保存临时开关状态
CONFIG_DEFAULTS = dict(CONFIG)
_CONFIG_RANGES = {
    "sensitivity": (0.5, 2.5),
    "snr_threshold": (1.0, 5.0),
    "noise_gate": (0.001, 0.05),
    "event_lifetime": (0.1, 3.0),
    "arrow_size": (0.5, 2.5),
    "crosshair_size": (4, 30),
    "center_dot_size": (0.0, 16.0),
}


def config_path():
    """%APPDATA%\\FpsAudioRadar2\\settings.json；可用 FPS_RADAR_CONFIG 覆盖（测试用）。"""
    override = os.environ.get("FPS_RADAR_CONFIG")
    if override:
        return Path(override).expanduser()
    base = os.environ.get("APPDATA") or str(Path.home())
    return Path(base) / "FpsAudioRadar2" / "settings.json"


def load_config():
    """启动时读取上次保存的设置；坏文件/缺文件时保留默认值。"""
    path = config_path()
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        print(f"[配置] 未找到设置文件，使用默认值: {path}")
        return False
    except Exception as e:
        print(f"[配置] 读取设置失败，使用默认值: {e}")
        return False
    if not isinstance(data, dict):
        print("[配置] 设置文件格式不对，使用默认值")
        return False
    loaded = 0
    for key, val in data.items():
        if key not in CONFIG:
            continue
        default = CONFIG_DEFAULTS[key]
        if isinstance(default, bool):
            if isinstance(val, bool):
                CONFIG[key] = val
                loaded += 1
        elif key in _CONFIG_RANGES:
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                lo, hi = _CONFIG_RANGES[key]
                if lo <= float(val) <= hi:
                    CONFIG[key] = (int(val) if isinstance(default, int) else float(val))
                    loaded += 1
        elif key == "crosshair_style":
            if val in CROSSHAIR_NAMES:
                CONFIG[key] = val
                loaded += 1
        elif key == "crosshair_color":
            if isinstance(val, str) and len(val) == 7 and val.startswith("#"):
                try:
                    int(val[1:], 16)
                    CONFIG[key] = val
                    loaded += 1
                except ValueError:
                    pass
        elif key == "device_index":
            if val is None or (isinstance(val, int) and not isinstance(val, bool)):
                CONFIG[key] = val
                loaded += 1
    print(f"[配置] 已加载 {loaded} 项设置: {path}")
    return True


def save_config():
    """把当前 CONFIG 写入设置文件（原子替换，失败不影响运行）。"""
    path = config_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        data = {key: CONFIG.get(key) for key in CONFIG_DEFAULTS}
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
        return True
    except Exception as e:
        print(f"[配置] 保存失败: {e}")
        return False


def ensure_std_streams():
    """PyInstaller --windowed 下没有控制台（stdout/stderr 为 None），重定向到日志文件。"""
    if sys.stdout is not None and sys.stderr is not None:
        return
    try:
        base = os.environ.get("LOCALAPPDATA") or os.environ.get("TEMP") or str(Path.home())
        log_dir = Path(base) / "FpsAudioRadar2"
        log_dir.mkdir(parents=True, exist_ok=True)
        stream = open(log_dir / "radar.log", "a", encoding="utf-8", buffering=1)
    except Exception:
        stream = open(os.devnull, "w", encoding="utf-8")
    if sys.stdout is None:
        sys.stdout = stream
    if sys.stderr is None:
        sys.stderr = stream

# 低/中/高 一键预设
PRESETS = {
    "低": {"sensitivity": 0.8,  "snr_threshold": 2.5, "noise_gate": 0.015},
    "中": {"sensitivity": 1.3,  "snr_threshold": 1.8, "noise_gate": 0.008},
    "高": {"sensitivity": 2.0,  "snr_threshold": 1.2, "noise_gate": 0.003},
}

CROSSHAIR_NAMES = {"cross": "十字准星", "dot": "圆点准星", "off": "关闭准星"}
CROSSHAIR_COLORS = [
    ("#66BB6A", "绿色"),
    ("#FF5252", "红色"),
    ("#448AFF", "蓝色"),
    ("#FFD740", "黄色"),
    ("#FFFFFF", "白色"),
    ("#18FFFF", "青色"),
    ("#FF9100", "橙色"),
    ("#E040FB", "紫色"),
]

# 声音类型
SOUND_TYPES = [
    {"key": "explosion", "name": "爆炸", "color": "#FF6D00", "freq": (20, 120),  "transient": False},
    {"key": "footstep",  "name": "脚步", "color": "#40C4FF", "freq": (70, 300),  "transient": False},
    {"key": "gunshot",   "name": "枪响", "color": "#FF1744", "freq": (150, 5000),"transient": True},
    {"key": "door",      "name": "开门", "color": "#E040FB", "freq": (280, 2600),"transient": False},
    {"key": "unknown",   "name": "其他", "color": "#B0BEC5", "freq": (0, 20000), "transient": False},
]

def type_info(key):
    for s in SOUND_TYPES:
        if s["key"] == key:
            return s
    return SOUND_TYPES[-1]

# 7.1 声道角度映射（游戏方位角，度，0°=正前，顺时针为正）
# 标准布局: FL, FR, C, LFE, SL, SR, BL, BR
CHANNEL_ANGLES_71 = {
    0: 315.0,   # FL 左前
    1: 45.0,    # FR 右前
    2: 0.0,     # C  中置(正前)
    3: None,    # LFE 低音炮(无方向)
    4: 270.0,   # SL 左环绕(正左)
    5: 90.0,    # SR 右环绕(正右)
    6: 225.0,   # BL 左后
    7: 135.0,   # BR 右后
}

# 5.1 声道角度映射: FL, FR, C, LFE, SL, SR
CHANNEL_ANGLES_51 = {
    0: 315.0, 1: 45.0, 2: 0.0, 3: None, 4: 270.0, 5: 90.0,
}

# 四声道角度映射: FL, FR, BL, BR
CHANNEL_ANGLES_4 = {
    0: 315.0, 1: 45.0, 2: 225.0, 3: 135.0,
}


# ============================ 音频分析 ============================
class AudioAnalyzer:
    def __init__(self, on_event):
        self.on_event    = on_event
        self.p           = None
        self.stream      = None
        self.running     = False
        self.rms_hist    = deque(maxlen=60)
        self.noise_floor = CONFIG["noise_gate"]
        self.noise_alpha = 0.96
        self.sample_rate = SAMPLE_RATE
        self.channels    = 2
        self.device_name = ""
        self.is_loopback = False
        self.smoothed_angle = 90.0    # 多声道方位角平滑(数学极坐标,度)
        self.dir_smooth_alpha = 0.35
        self.angle_initialized = False
        self.localizer = None
        self.localizer_error = ""
        self._last_log_time = 0.0
        self._last_log_clock = None
        self._last_filter_log_time = 0.0

    def _prepare_localizer(self):
        """双声道模式：加载 HRTF 模板（约 60ms，一次性）。"""
        self.localizer = None
        self.localizer_error = ""
        if self.channels != 2:
            return
        try:
            self.localizer = BinauralLocalizer(self.sample_rate)
            print(f"[方位] HRTF 双耳 360° 定位已启用 "
                  f"({self.sample_rate}Hz, {len(self.localizer.angles)} 个模板方向)")
        except Exception as e:
            self.localizer_error = str(e)
            print(f"[方位] HRTF 定位模型加载失败，双声道模式无法显示箭头: {e}")

    def _callback(self, in_data, frame_count, time_info, status):
        """pyaudiowpatch 回调：in_data 是原始字节"""
        audio = np.frombuffer(in_data, dtype=np.int16).astype(np.float64) / 32768.0
        if self.channels > 1:
            audio = audio.reshape(-1, self.channels)
        else:
            audio = audio.reshape(-1, 1)
        result = self._analyze(audio)
        if result is not None:
            self.on_event(result)
        return (None, pyaudio.paContinue)

    def _compute_angle_multichannel(self, block):
        """
        多声道(4/5.1/7.1) 360° 方位角计算。
        利用各声道能量加权向量和，返回 angle (0..360°，0=正右，90=正前)
        以及总能量 rms。
        坐标系：数学极坐标，0°=右，90°=上(前)，逆时针为正。
        """
        ch = block.shape[1]
        rms_per_ch = []
        for c in range(ch):
            rms_per_ch.append(float(np.sqrt(np.mean(block[:, c] ** 2))))

        # 选择声道角度表
        if ch >= 8:
            angle_map = CHANNEL_ANGLES_71
        elif ch >= 6:
            angle_map = CHANNEL_ANGLES_51
        elif ch >= 4:
            angle_map = CHANNEL_ANGLES_4
        else:
            return None, 0.0  # 不足4声道，走双耳 HRTF 模式

        # 加权向量和（游戏方位角：0°=正前，顺时针）
        # 转换为数学极坐标：math_angle = 90 - game_angle
        sum_x = 0.0  # 数学坐标 x (右)
        sum_y = 0.0  # 数学坐标 y (上/前)
        total_e = 0.0

        for c in range(ch):
            ang_game = angle_map.get(c)
            if ang_game is None:
                continue  # LFE 跳过
            e = rms_per_ch[c]
            if e < 1e-6:
                continue
            # 游戏角(0=前,顺时针) → 数学角(0=右,逆时针)
            math_ang = math.radians(90.0 - ang_game)
            sum_x += e * math.cos(math_ang)
            sum_y += e * math.sin(math_ang)
            total_e += e

        if total_e < 1e-6:
            return None, 0.0

        # 向量和角度（数学极坐标，度）
        angle_deg = math.degrees(math.atan2(sum_y, sum_x))
        if angle_deg < 0:
            angle_deg += 360.0

        # 向量模长 / 总能量 = 方向集中度 (0..1)
        concentration = math.sqrt(sum_x ** 2 + sum_y ** 2) / (total_e + 1e-9)
        concentration = float(np.clip(concentration, 0.0, 1.0))

        # 指数平滑方位角（处理角度环绕），首次直接赋值
        if not self.angle_initialized:
            self.smoothed_angle = angle_deg
            self.angle_initialized = True
        else:
            prev = self.smoothed_angle
            diff = angle_deg - prev
            while diff > 180:
                diff -= 360
            while diff < -180:
                diff += 360
            self.smoothed_angle = prev + diff * self.dir_smooth_alpha
            if self.smoothed_angle < 0:
                self.smoothed_angle += 360
            elif self.smoothed_angle >= 360:
                self.smoothed_angle -= 360

        rms = total_e / max(1, ch)
        return self.smoothed_angle, rms, concentration

    def _analyze(self, block):
        if block.ndim < 2 or block.shape[1] < 2:
            return None

        ch = block.shape[1]
        multi = ch >= 4
        angle = None
        concentration = 1.0

        if ch == 2:
            # 无论当前是否超过触发门限，都把音频送进滚动 STFT 历史，
            # 这样活动检测才能用安静帧估底噪。
            if self.localizer is not None:
                self.localizer.push(block)
            left, right = block[:, 0], block[:, 1]
            rms_l = float(np.sqrt(np.mean(left ** 2)))
            rms_r = float(np.sqrt(np.mean(right ** 2)))
            rms = (rms_l + rms_r) / 2.0
        elif multi:
            result = self._compute_angle_multichannel(block)
            if result[0] is None:
                return None
            angle, rms, concentration = result
        else:
            return None

        # ---- 自适应噪声底噪 ----
        if rms < self.noise_floor * 4.0:
            self.noise_floor = (self.noise_floor * self.noise_alpha
                                + rms * (1.0 - self.noise_alpha))
        self.noise_floor = max(self.noise_floor, CONFIG["noise_gate"] * 0.3)

        # ---- 信噪比触发 ----
        threshold = self.noise_floor * CONFIG["snr_threshold"] / CONFIG["sensitivity"]
        if rms < threshold:
            return None

        # 瞬态检测
        self.rms_hist.append(rms)
        transient_ratio = 1.0
        if len(self.rms_hist) >= 12:
            avg = float(np.mean(list(self.rms_hist)[:-6]))
            if avg > 1e-6:
                transient_ratio = rms / avg

        # 频谱 + 类型分类（用前两声道混合做单声道分析）
        mono = (block[:, 0] + block[:, 1]) / 2.0
        n = len(mono)
        fft_mag = np.abs(np.fft.rfft(mono * np.hanning(n)))
        freqs = np.fft.rfftfreq(n, 1.0 / self.sample_rate)
        total_e = float(np.sum(fft_mag)) + 1e-9

        def band_energy(lo, hi):
            m = (freqs >= lo) & (freqs <= hi)
            return float(np.sum(fft_mag[m])) if np.any(m) else 0.0

        best_key, best_score = "unknown", 0.0
        for st in SOUND_TYPES[:-1]:
            ratio = band_energy(*st["freq"]) / total_e
            score = ratio * (1.6 if st["transient"] and transient_ratio > 2.2 else 1.0)
            if score > best_score:
                best_score, best_key = score, st["key"]

        snr = rms / (self.noise_floor + 1e-9)
        intensity = float(np.clip((snr - CONFIG["snr_threshold"]) / 6.0, 0.0, 1.0))

        if multi:
            # 多声道：方向集中度也影响强度（仅影响透明度，不影响距离/半径）
            intensity = intensity * (0.5 + 0.5 * concentration)
            azimuth = wrap_azimuth(90.0 - angle)   # math角 → 0=前, +90=右
            return {
                "azimuth": float(azimuth),
                "clock": azimuth_to_clock(azimuth),
                "type": best_key,
                "intensity": float(intensity),
                "accepted": True,
                "loss": 0.0,
                "margin": 1.0,
                "time": time.time(),
                "channels": ch,
            }

        # ---- 双声道（游戏 HRTF 双耳渲染）：HRTF 模板匹配 360° ----
        if self.localizer is None:
            return None
        est = self.localizer.estimate(min_new_frames=LOCALIZER_UPDATE_FRAMES)
        if est is None:
            return None

        azimuth = float(est["azimuth_deg"])
        now = time.time()
        side_ratio = float(est.get("side_mid_ratio", 1.0))
        # 自身脚步/枪声常是居中的 2D 音效：左右几乎相同，side≈0。
        # 这种声音没有可利用的方位线索，不再把它硬判成 6 点/12 点。
        if CONFIG.get("filter_centered", True) and side_ratio < CENTERED_SIDE_MAX:
            if now - self._last_filter_log_time > 0.6:
                self._last_filter_log_time = now
                print(f"[过滤] 居中自声 (侧/中能量比={side_ratio:.4f} < "
                      f"{CENTERED_SIDE_MAX:.2f})，不显示箭头")
            return None
        if CONFIG.get("reject_low_confidence", True) and not est["accepted"]:
            if now - self._last_filter_log_time > 0.6:
                self._last_filter_log_time = now
                print(f"[过滤] 低置信方位 (拟合残差={est['loss']:.2f} 余量={est['margin']:.2f} "
                      f"{est['status']})，不显示箭头")
            return None
        if (now - self._last_log_time > 0.6) or (est["clock"] != self._last_log_clock):
            self._last_log_time = now
            self._last_log_clock = est["clock"]
            print(f"[方位] {est['clock']}点 ({azimuth:+.0f}°) | "
                  f"拟合残差={est['loss']:.2f} 余量={est['margin']:.2f} | "
                  f"侧中比={side_ratio:.3f} | "
                  f"{est['status']} | {best_key}")

        return {
            "azimuth": azimuth,
            "clock": int(est["clock"]),
            "type": best_key,
            "intensity": float(intensity),
            "accepted": bool(est["accepted"]),
            "loss": float(est["loss"]),
            "margin": float(est["margin"]),
            "time": now,
            "channels": ch,
        }

    def _open_stream(self, dev_idx, channels, rate, label):
        """通用打开流方法"""
        self.channels = max(2, channels)
        self.sample_rate = int(rate)
        self._prepare_localizer()
        self.stream = self.p.open(
            format=pyaudio.paInt16,
            channels=self.channels,
            rate=self.sample_rate,
            frames_per_buffer=BLOCK_SIZE,
            input=True,
            input_device_index=dev_idx,
            stream_callback=self._callback,
        )
        self.stream.start_stream()
        self.running = True
        print(f"[音频] 系统音频捕获已启动 ({label})")
        print(f"[音频] 采样率: {self.sample_rate}, 通道: {self.channels}")
        return True

    def _get_loopback_devices(self):
        """获取所有可用的 WASAPI 回环设备列表"""
        devices = []
        try:
            # 方法1: get_loopback_device_info_generator
            if hasattr(self.p, "get_loopback_device_info_generator"):
                for lb in self.p.get_loopback_device_info_generator():
                    devices.append(lb)
        except Exception:
            pass

        if not devices:
            # 方法2: 遍历设备列表找 loopback
            try:
                for i in range(self.p.get_device_count()):
                    dev = self.p.get_device_info_by_index(i)
                    name = dev["name"].lower()
                    if "loopback" in name and dev.get("maxInputChannels", 0) >= 2:
                        devices.append(dev)
            except Exception:
                pass
        return devices

    def start(self):
        try:
            self.p = pyaudio.PyAudio()
        except Exception as e:
            print(f"[音频] pyaudiowpatch 初始化失败: {e}")
            return False

        # 如果用户指定了设备
        if CONFIG.get("device_index") is not None:
            try:
                dev = self.p.get_device_info_by_index(CONFIG["device_index"])
                ch = max(2, dev.get("maxInputChannels", dev.get("maxOutputChannels", 2)))
                rate = int(dev["defaultSampleRate"])
                self.device_name = dev["name"]
                self.is_loopback = "loopback" in dev["name"].lower()
                return self._open_stream(CONFIG["device_index"], ch, rate, f"指定: {dev['name']}")
            except Exception as e:
                print(f"[音频] 指定设备打开失败: {e}，尝试自动选择")

        # ---- 策略1: get_default_wasapi_loopback (pyaudiowpatch 标准API) ----
        try:
            if hasattr(self.p, "get_default_wasapi_loopback"):
                lb = self.p.get_default_wasapi_loopback()
                ch = max(2, lb.get("maxInputChannels", 2))
                rate = int(lb["defaultSampleRate"])
                self.device_name = lb["name"]
                self.is_loopback = True
                return self._open_stream(lb["index"], ch, rate, f"默认回环: {lb['name']}")
        except Exception as e:
            print(f"[音频] get_default_wasapi_loopback 失败: {e}")

        # ---- 策略2: as_loopback 参数（新版 pyaudiowpatch）----
        try:
            wasapi_info = self.p.get_host_api_info_by_type(pyaudio.paWASAPI)
            dev_idx = wasapi_info["defaultOutputDevice"]
            dev_info = self.p.get_device_info_by_index(dev_idx)
            ch = max(2, dev_info.get("maxOutputChannels", 2))
            rate = int(dev_info["defaultSampleRate"])
            print(f"[音频] 尝试 as_loopback: {dev_info['name']}")
            self.channels = ch
            self.sample_rate = rate
            self._prepare_localizer()
            self.stream = self.p.open(
                format=pyaudio.paInt16,
                channels=ch,
                rate=rate,
                frames_per_buffer=BLOCK_SIZE,
                input=True,
                input_device_index=dev_idx,
                as_loopback=True,
                stream_callback=self._callback,
            )
            self.stream.start_stream()
            self.running = True
            self.device_name = dev_info["name"]
            self.is_loopback = True
            print(f"[音频] 系统音频捕获已启动 (as_loopback: {dev_info['name']})")
            return True
        except Exception as e:
            print(f"[音频] as_loopback 失败: {e}")

        # ---- 策略3: 枚举回环设备 ----
        try:
            devices = self._get_loopback_devices()
            if devices:
                lb = devices[0]
                ch = max(2, lb.get("maxInputChannels", 2))
                rate = int(lb["defaultSampleRate"])
                self.device_name = lb["name"]
                self.is_loopback = True
                return self._open_stream(lb["index"], ch, rate, f"枚举回环: {lb['name']}")
        except Exception as e:
            print(f"[音频] 回环枚举失败: {e}")

        # ---- 策略4: 默认输入设备（降级）----
        try:
            self.channels = 2
            self.sample_rate = SAMPLE_RATE
            self._prepare_localizer()
            self.stream = self.p.open(
                format=pyaudio.paInt16,
                channels=2,
                rate=SAMPLE_RATE,
                frames_per_buffer=BLOCK_SIZE,
                input=True,
                stream_callback=self._callback,
            )
            self.stream.start_stream()
            self.running = True
            self.device_name = "默认输入设备"
            self.is_loopback = False
            print("[音频] 已降级到默认输入设备（可能是麦克风，录不到游戏声）")
            return True
        except Exception as e:
            print(f"[音频] 启动失败: {e}")
            return False

    def stop(self):
        self.running = False
        if self.stream:
            try:
                self.stream.stop_stream()
                self.stream.close()
            except Exception:
                pass
            self.stream = None
        if self.p:
            try:
                self.p.terminate()
            except Exception:
                pass
            self.p = None
        self.localizer = None

    def get_status(self):
        """返回音频状态描述"""
        if not self.running:
            return "音频未启动"
        ch_name = {2: "立体声", 4: "四声道", 6: "5.1", 8: "7.1"}.get(self.channels, f"{self.channels}声道")
        lb_tag = "回环" if self.is_loopback else "输入"
        return f"{self.device_name[:22]} | {ch_name} | {self.sample_rate//1000}k Hz | {lb_tag}"


# ============================ 方位箭头覆盖窗口 ============================
class RadarWidget(QWidget):
    def __init__(self):
        super().__init__()
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setFixedSize(WIN_W, WIN_H)

        screen = QApplication.primaryScreen().geometry()
        self.move((screen.width() - WIN_W) // 2,
                  (screen.height() - WIN_H) // 2)

        self.arrow         = None
        self.lock          = threading.Lock()
        self.opacity       = 0.95
        self.click_through = bool(CONFIG.get("click_through", True))
        self.setWindowOpacity(self.opacity)
        self.status_msg    = ""
        self.enabled       = True
        self._label_font = QFont("Microsoft YaHei UI")
        self._label_font.setPixelSize(11)
        self._label_font.setBold(True)
        self._toast_font = QFont("Microsoft YaHei UI")
        self._toast_font.setPixelSize(12)
        self._toast_font.setBold(True)
        self.toast = None
        self._toast_serial = 0

        self._last_tick_time = time.time()

        self.analyzer = AudioAnalyzer(self._on_audio_event)
        if not self.analyzer.start():
            self.status_msg = "音频捕获失败"

        self.timer = QTimer(self)
        self.timer.timeout.connect(self._tick)
        self.timer.start(30)

        self.drag_pos = None

    # ---------- 音频事件 ----------
    def _on_audio_event(self, event):
        if not self.enabled:
            return
        now = event.get("time", time.time())
        life = max(0.05, float(CONFIG["event_lifetime"]))
        az = wrap_azimuth(float(event["azimuth"]))
        with self.lock:
            arrow = self.arrow
            gap = None if arrow is None else now - arrow["time"]
            # 没有箭头 / 箭头已经过期 / 沉默了一小段：这是一个新的声音，
            # 直接在最新方向出现。
            if arrow is None or gap >= life or gap > RETARGET_MAX_GAP:
                self.arrow = {
                    "display_az": az,
                    "target_az": az,
                    "type": event.get("type", "unknown"),
                    "intensity": float(event.get("intensity", 0.0)),
                    "accepted": bool(event.get("accepted", True)),
                    "time": now,
                    "appear_time": now,
                }
            else:
                # 声音还在持续：不新开箭头，只更新目标方向。
                # 显示角 display_az 由 _tick() 平滑转向 target_az。
                arrow["target_az"] = az
                arrow["time"] = now
                arrow["type"] = event.get("type", arrow.get("type", "unknown"))
                arrow["accepted"] = bool(event.get("accepted", True))
                arrow["intensity"] = float(event.get("intensity", 0.0))

    def _tick(self):
        if not self.enabled:
            return
        now = time.time()
        life = max(0.05, float(CONFIG["event_lifetime"]))
        with self.lock:
            arrow = self.arrow
            if arrow is not None:
                if now - arrow["time"] >= life:
                    self.arrow = None
                else:
                    dt = min(0.12, max(0.0, now - self._last_tick_time))
                    delta = wrap_azimuth(arrow["target_az"] - arrow["display_az"])
                    if abs(delta) > 0.01:
                        # 指数趋近：大转角先快后慢，经过钟点边界时不会跳变
                        k = 1.0 - math.exp(-dt / ARROW_ANIM_TAU)
                        step = delta * k
                        max_step = ARROW_MAX_TURN_SPEED * dt
                        step = max(-max_step, min(max_step, step))
                        arrow["display_az"] = wrap_azimuth(arrow["display_az"] + step)
                        rest = wrap_azimuth(arrow["target_az"] - arrow["display_az"])
                        if abs(rest) < 0.3:
                            arrow["display_az"] = arrow["target_az"]
        self._last_tick_time = now
        self.update()

    # ---------- 交互 ----------
    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            self.drag_pos = e.globalPos() - self.frameGeometry().topLeft()
            e.accept()
        elif e.button() == Qt.RightButton:
            self.close()

    def mouseMoveEvent(self, e):
        if e.buttons() == Qt.LeftButton and self.drag_pos is not None:
            self.move(e.globalPos() - self.drag_pos)
            e.accept()

    def mouseReleaseEvent(self, e):
        self.drag_pos = None

    def wheelEvent(self, e):
        delta = 0.05 if e.angleDelta().y() > 0 else -0.05
        self.opacity = max(0.2, min(1.0, self.opacity + delta))
        self.setWindowOpacity(self.opacity)

    def showEvent(self, e):
        super().showEvent(e)
        self._apply_click_through()

    def _apply_click_through(self):
        hwnd = int(self.winId())
        set_click_through(hwnd, self.click_through)

    def toggle_click_through(self):
        self.click_through = not self.click_through
        self._apply_click_through()
        return self.click_through

    def set_enabled(self, enabled):
        """总开关：关闭时停止音频回环、方位解算和30ms绘制定时器。"""
        enabled = bool(enabled)
        if enabled == self.enabled:
            return
        self.enabled = enabled
        if enabled:
            self._last_tick_time = time.time()
            with self.lock:
                self.arrow = None
            # 重新开始捕获前重置噪声底和日志限频状态
            self.analyzer.noise_floor = CONFIG["noise_gate"]
            self.analyzer.rms_hist.clear()
            self.analyzer.angle_initialized = False
            self.analyzer.smoothed_angle = 90.0
            self.analyzer._last_log_time = 0.0
            self.analyzer._last_log_clock = None
            self.analyzer._last_filter_log_time = 0.0
            if not self.analyzer.start():
                self.status_msg = "音频捕获失败"
            else:
                self.status_msg = ""
            self.timer.start(30)
            self.setVisible(True)
            self.update()
            print("[功能] 已开启：音频捕获、方位解算和箭头显示已恢复 (Ctrl+F12 关闭)")
            self.show_toast("已开启 · Ctrl+F12 关闭", "#4ADE80", 1.6)
        else:
            self.timer.stop()
            with self.lock:
                self.arrow = None
            self.analyzer.stop()
            self.setVisible(False)
            print("[功能] 已关闭：音频捕获、方位解算和绘制已停止 (Ctrl+F12 开启)")
            # 关闭后仍短暂显示提示，到期后自动隐藏窗口
            self.show_toast("已关闭 · Ctrl+F12 开启", "#FFB74D", 2.0)
            return
        self.update()

    def show_toast(self, text, accent="#4ADE80", duration=1.6):
        """在屏幕中央下方短暂显示开关提示（不参与音频分析）。"""
        self._toast_serial += 1
        serial = self._toast_serial
        now = time.time()
        self.toast = {"text": text, "accent": QColor(accent),
                      "until": now + duration, "serial": serial}
        if not self.enabled:
            self.setVisible(True)
        self.update()
        QTimer.singleShot(max(50, int(duration * 1000) + 20),
                          lambda: self._expire_toast(serial))

    def _expire_toast(self, serial):
        if self.toast is None or self.toast.get("serial") != serial:
            return
        self.toast = None
        if not self.enabled:
            self.setVisible(False)
        self.update()

    def toggle_enabled(self):
        self.set_enabled(not self.enabled)
        return self.enabled

    def restart_audio(self):
        """重启音频捕获（切换设备后调用）"""
        if not self.enabled:
            return
        self.analyzer.stop()
        time.sleep(0.1)
        if not self.analyzer.start():
            self.status_msg = "音频捕获失败"
        else:
            self.status_msg = ""

    def closeEvent(self, e):
        self.analyzer.stop()
        super().closeEvent(e)

    # ---------- 绘制 ----------
    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        cx = WIN_W / 2.0
        cy = WIN_H / 2.0
        if self.enabled:
            self._draw_arrows(p, cx, cy)
            self._draw_crosshair(p, cx, cy)
        self._draw_toast(p, cx, cy)
        p.end()

    def _draw_toast(self, p, cx, cy):
        """屏幕中央下方的开启/关闭 HUD 提示胶囊。"""
        toast = self.toast
        if toast is None or time.time() >= toast["until"]:
            return
        text = toast["text"]
        accent = QColor(toast["accent"])
        p.setFont(self._toast_font)
        fm = p.fontMetrics()
        tw = fm.horizontalAdvance(text)
        th = fm.height()
        pad_x, pad_y = 15.0, 6.0
        dot_d, gap = 6.0, 8.0
        w = tw + pad_x * 2 + dot_d + gap
        h = th + pad_y * 2
        rect = QRectF(cx - w / 2.0, cy + 30.0, w, h)
        # 外发光
        p.setPen(QPen(QColor(accent.red(), accent.green(), accent.blue(), 45), 5.0))
        p.setBrush(Qt.NoBrush)
        p.drawRoundedRect(rect.adjusted(-1, -1, 1, 1), h / 2.0, h / 2.0)
        # 深色胶囊 + 类型色描边
        p.setPen(QPen(QColor(accent.red(), accent.green(), accent.blue(), 190), 1.2))
        p.setBrush(QColor(5, 11, 18, 225))
        p.drawRoundedRect(rect, h / 2.0, h / 2.0)
        # 左侧强调点
        p.setPen(Qt.NoPen)
        p.setBrush(accent)
        p.drawEllipse(QPointF(rect.left() + pad_x + dot_d / 2.0, rect.center().y()),
                      dot_d / 2.0, dot_d / 2.0)
        # 文字
        p.setPen(QColor(245, 250, 255, 250))
        p.drawText(QRectF(rect.left() + pad_x + dot_d + gap, rect.top(),
                          tw + 2.0, h), Qt.AlignVCenter | Qt.AlignLeft, text)

    def _draw_crosshair(self, p, cx, cy):
        """可选的屏幕中心准星：十字/圆点/关闭（不属于雷达，不表示远近）"""
        style = CONFIG.get("crosshair_style", "cross")
        if style == "off":
            return
        size = CONFIG.get("crosshair_size", 10)
        dot_r = max(0.0, float(CONFIG.get("center_dot_size", 4.0)))
        color = QColor(CONFIG.get("crosshair_color", "#66BB6A"))
        color.setAlpha(230)

        if style == "dot":
            self._draw_center_dot(p, cx, cy, color,
                                  max(size * 0.4, dot_r))
        elif style == "cross":
            gap = max(size * 0.25, (dot_r + 2.0) if dot_r > 0 else 0.0)
            arm = size
            pen = QPen(color, 2)
            p.setPen(pen)
            p.drawLine(QPointF(cx, cy - gap), QPointF(cx, cy - gap - arm))
            p.drawLine(QPointF(cx, cy + gap), QPointF(cx, cy + gap + arm))
            p.drawLine(QPointF(cx - gap, cy), QPointF(cx - gap - arm, cy))
            p.drawLine(QPointF(cx + gap, cy), QPointF(cx + gap + arm, cy))
            if dot_r > 0:
                self._draw_center_dot(p, cx, cy, color, dot_r)

    def _draw_center_dot(self, p, cx, cy, color, radius):
        """中心的高可见圆点：柔光 + 黑色描边 + 亮色填充 + 白色高光。"""
        if radius <= 0:
            return
        # 半透明外发光：让高分辨率/复杂背景上也能一眼看到中心
        glow = QColor(color)
        glow.setAlpha(74)
        p.setPen(Qt.NoPen)
        p.setBrush(glow)
        p.drawEllipse(QPointF(cx, cy), radius * 1.75, radius * 1.75)

        # 黑色描边 + 亮色主体
        p.setPen(QPen(QColor(0, 0, 0, 210),
                      max(1.5, radius * 0.42), Qt.SolidLine))
        fill = QColor(color)
        fill.setAlpha(255)
        p.setBrush(fill)
        p.drawEllipse(QPointF(cx, cy), radius, radius)

        # 左上角白色高光，让圆点更亮、更醒目
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(255, 255, 255, 175))
        p.drawEllipse(QPointF(cx - radius * 0.30, cy - radius * 0.30),
                      radius * 0.30, radius * 0.30)

    def _arrow_point(self, cx, cy, ux, uy, vx, vy, local_x, local_y):
        """局部坐标：local_x 沿箭头指向（远离圆心），local_y 为侧向。"""
        base_x = cx + ARROW_RADIUS * ux
        base_y = cy + ARROW_RADIUS * uy
        return QPointF(base_x + local_x * ux + local_y * vx,
                       base_y + local_x * uy + local_y * vy)

    def _polar_point(self, cx, cy, radius, angle_rad):
        """极坐标：angle_rad 0=正前（屏幕上方），顺时针为正。"""
        return QPointF(cx + radius * math.sin(angle_rad),
                       cy - radius * math.cos(angle_rad))

    def _crescent_polygon(self, cx, cy, angle_rad, radius, half_span_rad,
                          half_thick, steps=36):
        """现代 FPS 指示弧：中间厚、两端收尖的月牙形拖尾。"""
        outer, inner = [], []
        for i in range(steps + 1):
            t = -1.0 + 2.0 * i / steps
            ang = angle_rad + t * half_span_rad
            taper = max(0.0, math.cos(t * math.pi * 0.5)) ** 0.8
            thick = half_thick * taper
            outer.append(self._polar_point(cx, cy, radius + thick, ang))
            inner.append(self._polar_point(cx, cy, radius - thick, ang))
        return QPolygonF(outer + list(reversed(inner)))

    def _draw_arrows(self, p, cx, cy):
        now = time.time()
        life = max(0.05, float(CONFIG["event_lifetime"]))
        scale = max(0.3, float(CONFIG.get("arrow_size", 1.0)))
        with self.lock:
            arrow = None if self.arrow is None else dict(self.arrow)

        if arrow is None:
            return
        age = now - arrow["time"]
        if age >= life:
            return
        fade = 1.0 - age / life
        # 新出现时 40ms 淡入
        fade *= max(0.0, min(1.0, (now - arrow.get("appear_time", arrow["time"])) / ARROW_FADE_IN))
        if fade <= 0:
            return

        display_deg = arrow["display_az"]      # 连续角度，随 _tick 平滑转动
        az = math.radians(display_deg)         # 0°=正前, +90°=正右
        # 屏幕坐标：正前=上，正右=右
        ux = math.sin(az)
        uy = -math.cos(az)
        vx = -uy
        vy = ux
        clock = azimuth_to_clock(display_deg)

        st = type_info(arrow.get("type", "unknown"))
        base = QColor(st["color"])
        # 低置信只降低不透明度，不改变位置/大小，避免被误当作距离
        confidence = 1.0 if arrow.get("accepted", True) else 0.68
        strength = fade * confidence
        alpha = int(max(0, min(255, 238 * strength)))

        # ---------- 现代 FPS 方位指示器 ----------
        # 结构：柔和外光 + 两端收尖的弧形拖尾 + 带高光的箭头 + HUD 钟点胶囊
        half_span = math.radians(14.0)

        # 1) 外发光：两层逐渐收窄的月牙，模拟 HUD 的柔光
        for glow_thick, glow_alpha in ((6.3 * scale, 24), (4.6 * scale, 38)):
            glow_poly = self._crescent_polygon(
                cx, cy, az, ARROW_RADIUS, half_span * 1.08, glow_thick)
            glow_color = QColor(base)
            glow_color.setAlpha(int(glow_alpha * strength))
            p.setPen(Qt.NoPen)
            p.setBrush(QBrush(glow_color))
            p.drawPolygon(glow_poly)

        # 2) 弧形拖尾主体（月牙，中间厚、两端收尖）
        crescent = self._crescent_polygon(
            cx, cy, az, ARROW_RADIUS, half_span, 3.6 * scale)
        p.setPen(QPen(QColor(0, 0, 0, int(90 * strength)),
                      1.2 * scale, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        trail = QColor(base)
        trail.setAlpha(int(alpha * 0.66))
        p.setBrush(QBrush(trail))
        p.drawPolygon(crescent)

        # 弧形中央的白色细高光，让拖尾有层次
        core = self._crescent_polygon(
            cx, cy, az, ARROW_RADIUS, half_span * 0.60, 0.95 * scale)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(255, 255, 255, int(alpha * 0.48)))
        p.drawPolygon(core)

        # 3) 箭头：更修长的箭簇 + 渐变填充 + 白芯高光
        L = 21.0 * scale
        W = 10.5 * scale
        pts = [
            self._arrow_point(cx, cy, ux, uy, vx, vy, L, 0.0),
            self._arrow_point(cx, cy, ux, uy, vx, vy, -L * 0.40, W),
            self._arrow_point(cx, cy, ux, uy, vx, vy, -L * 0.08, 0.0),
            self._arrow_point(cx, cy, ux, uy, vx, vy, -L * 0.40, -W),
        ]
        poly = QPolygonF(pts)

        # 箭头外发光
        arrow_glow = QColor(base)
        arrow_glow.setAlpha(int(alpha * 0.20))
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(arrow_glow, 8.0 * scale, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        p.drawPolygon(poly)

        # 渐变色：尾部偏深、箭尖更亮
        grad = QLinearGradient(
            self._arrow_point(cx, cy, ux, uy, vx, vy, -L * 0.4, 0.0),
            self._arrow_point(cx, cy, ux, uy, vx, vy, L, 0.0))
        tail_color = QColor(base).darker(112)
        tail_color.setAlpha(int(alpha * 0.86))
        tip_color = QColor(base).lighter(128)
        tip_color.setAlpha(alpha)
        grad.setColorAt(0.0, tail_color)
        grad.setColorAt(0.62, QColor(base).lighter(108))
        grad.setColorAt(1.0, tip_color)

        p.setPen(QPen(QColor(0, 0, 0, int(185 * strength)),
                      2.1 * scale, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        p.setBrush(QBrush(grad))
        p.drawPolygon(poly)

        # 白芯高光（小三角）
        if scale >= 0.6:
            hi = QColor(255, 255, 255, int(alpha * 0.32))
            p.setPen(Qt.NoPen)
            p.setBrush(QBrush(hi))
            inner = QPolygonF([
                self._arrow_point(cx, cy, ux, uy, vx, vy, L * 0.72, 0.0),
                self._arrow_point(cx, cy, ux, uy, vx, vy, -L * 0.02, W * 0.30),
                self._arrow_point(cx, cy, ux, uy, vx, vy, -L * 0.02, -W * 0.30),
            ])
            p.drawPolygon(inner)

        # 4) 钟点文字：深色 HUD 胶囊 + 类型色描边
        if CONFIG.get("show_clock_label", True):
            label = f"{clock}点"
            p.setFont(self._label_font)
            fm = p.fontMetrics()
            tw = fm.horizontalAdvance(label)
            th = fm.height()
            label_r = ARROW_RADIUS - 36.0 * scale
            tx = cx + label_r * ux
            ty = cy + label_r * uy
            pill_w = tw + 14.0
            pill_h = th + 4.0
            pill = QRectF(tx - pill_w / 2.0, ty - pill_h / 2.0, pill_w, pill_h)
            border = QColor(base)
            border.setAlpha(int(150 * strength))
            p.setPen(QPen(border, 1.1, Qt.SolidLine))
            p.setBrush(QColor(4, 10, 16, int(158 * strength)))
            p.drawRoundedRect(pill, pill_h / 2.0, pill_h / 2.0)
            text_color = QColor(245, 250, 255)
            text_color.setAlpha(int(245 * strength))
            p.setPen(text_color)
            p.drawText(pill, Qt.AlignCenter, label)


# ============================ 设置对话框 ============================
class SettingsDialog(QDialog):
    FIELDS = [
        ("sensitivity",    "灵敏度",        0.5, 2.5, 0.1, 2),
        ("snr_threshold",  "信噪比阈值",    1.0, 5.0, 0.1, 2),
        ("noise_gate",     "噪声门下限",    0.001, 0.05, 0.001, 4),
        ("event_lifetime", "箭头存活(秒)",  0.1, 3.0, 0.05, 2),
        ("arrow_size",     "箭头大小",      0.5, 2.5, 0.1, 1),
        ("center_dot_size", "中心圆点(半径px)", 0.0, 16.0, 0.5, 1),
    ]

    def __init__(self, parent=None, analyzer=None):
        super().__init__(parent)
        self.analyzer = analyzer
        self.setWindowTitle("声源箭头设置")
        self.setWindowFlags(self.windowFlags() | Qt.WindowStaysOnTopHint)
        self.setMinimumWidth(340)

        layout = QVBoxLayout()
        form = QFormLayout()
        self.spins = {}

        # 音频设备选择
        self.device_combo = QComboBox()
        self._populate_devices()
        form.addRow("音频设备:", self.device_combo)

        # 准星样式选择
        self.crosshair_combo = QComboBox()
        for key, name in CROSSHAIR_NAMES.items():
            self.crosshair_combo.addItem(name, key)
        idx = self.crosshair_combo.findData(CONFIG.get("crosshair_style", "cross"))
        if idx >= 0:
            self.crosshair_combo.setCurrentIndex(idx)
        form.addRow("准星样式:", self.crosshair_combo)

        # 准星大小
        self.crosshair_size_spin = QDoubleSpinBox()
        self.crosshair_size_spin.setRange(4, 30)
        self.crosshair_size_spin.setSingleStep(1)
        self.crosshair_size_spin.setDecimals(0)
        self.crosshair_size_spin.setValue(CONFIG.get("crosshair_size", 10))
        form.addRow("准星大小:", self.crosshair_size_spin)

        # 准星颜色
        self.crosshair_color_combo = QComboBox()
        for hex_val, name in CROSSHAIR_COLORS:
            self.crosshair_color_combo.addItem(name, hex_val)
        idx = self.crosshair_color_combo.findData(CONFIG.get("crosshair_color", "#FF5252"))
        if idx >= 0:
            self.crosshair_color_combo.setCurrentIndex(idx)
        form.addRow("准星颜色:", self.crosshair_color_combo)

        # 钟点文字开关
        self.clock_checkbox = QCheckBox("显示钟点文字（例如 2点）")
        self.clock_checkbox.setChecked(bool(CONFIG.get("show_clock_label", True)))
        form.addRow("", self.clock_checkbox)

        # 居中自声过滤
        self.centered_checkbox = QCheckBox("过滤居中的自声（正前方的敌人也会一起被过滤）")
        self.centered_checkbox.setChecked(bool(CONFIG.get("filter_centered", True)))
        form.addRow("", self.centered_checkbox)

        # 低置信度不显示
        self.confidence_checkbox = QCheckBox("低置信不显示（前后模糊或拟合差时不猜方向）")
        self.confidence_checkbox.setChecked(bool(CONFIG.get("reject_low_confidence", True)))
        form.addRow("", self.confidence_checkbox)

        # 预设按钮：真正显示当前生效的档位（打开对话框时按参数回显）
        self.preset_buttons = {}
        preset_row = QHBoxLayout()
        for level in ("低", "中", "高"):
            btn = QPushButton(level)
            btn.setCheckable(True)
            btn.setAutoDefault(False)
            btn.setDefault(False)
            btn.setFocusPolicy(Qt.NoFocus)
            btn.setMinimumHeight(30)
            btn.setStyleSheet(
                "QPushButton { padding: 5px 16px; }"
                "QPushButton:checked { background-color: #2E7D32; color: #FFFFFF; "
                "border: 1.5px solid #81C784; border-radius: 5px; font-weight: bold; }"
            )
            btn.clicked.connect(lambda checked=False, lv=level: self._apply_preset(lv))
            self.preset_buttons[level] = btn
            preset_row.addWidget(btn)
        form.addRow("一键预设:", preset_row)

        self.preset_status = QLabel()
        self.preset_status.setStyleSheet("font-weight: bold;")
        form.addRow("当前预设:", self.preset_status)

        preset_hint = QLabel(
            "低  →  安静环境，防误触发\n"
            "中  →  通用平衡，默认推荐\n"
            "高  →  嘈杂环境，捕捉远声"
        )
        preset_hint.setStyleSheet(
            "color:#7cb342; font-size:15px; line-height:1.6; "
            "padding:4px 14px; background:rgba(27,94,32,0.15); "
            "border-radius:4px;"
        )
        form.addRow("", preset_hint)
        form.addRow(QLabel(""))

        # 高级参数：默认折叠，用户一般不需要逐个调整
        self.advanced_toggle = QToolButton()
        self.advanced_toggle.setCheckable(True)
        self.advanced_toggle.setChecked(False)
        self.advanced_toggle.setAutoRaise(True)
        self.advanced_toggle.setArrowType(Qt.RightArrow)
        self.advanced_toggle.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        self.advanced_toggle.setText("高级参数（点击展开）")
        self.advanced_toggle.setStyleSheet(
            "QToolButton { border: none; padding: 6px 0; color: #7cb342; font-weight: bold; }"
        )
        form.addRow(self.advanced_toggle)

        self.advanced_widget = QWidget()
        advanced_form = QFormLayout(self.advanced_widget)
        advanced_form.setContentsMargins(14, 0, 0, 0)
        for key, label, lo, hi, step, decimals in self.FIELDS:
            sp = QDoubleSpinBox()
            sp.setRange(lo, hi)
            sp.setSingleStep(step)
            sp.setDecimals(decimals)
            sp.setValue(CONFIG[key])
            self.spins[key] = sp
            advanced_form.addRow(label + ":", sp)
            sp.valueChanged.connect(lambda _v: self._sync_preset_state())
        self.advanced_widget.setVisible(False)
        form.addRow(self.advanced_widget)
        self.advanced_toggle.toggled.connect(self._toggle_advanced)

        layout.addLayout(form)

        hint = QLabel("箭头只表示大致方位（12 个钟点），不表示远近。\n"
                      "修改后点应用实时生效并保存；切换设备需点应用后重启音频。")
        hint.setStyleSheet("color:#888; font-size:11px;")
        layout.addWidget(hint)

        btn_layout = QFormLayout()
        btn_apply = QPushButton("应用")
        btn_apply.clicked.connect(self._apply)
        btn_ok = QPushButton("确定")
        btn_ok.clicked.connect(self._apply_and_close)
        btn_layout.addRow(btn_apply, btn_ok)
        layout.addLayout(btn_layout)

        self.setLayout(layout)
        self._sync_preset_state()

    def _toggle_advanced(self, expanded):
        self.advanced_widget.setVisible(bool(expanded))
        self.advanced_toggle.setArrowType(Qt.DownArrow if expanded else Qt.RightArrow)
        self.advanced_toggle.setText("高级参数（点击收起）" if expanded else "高级参数（点击展开）")
        self.adjustSize()

    def _current_preset(self):
        """按当前灵敏度/阈值/噪声门数值判断生效的预设；不匹配则返回自定义。"""
        for level, preset in PRESETS.items():
            if all(abs(self.spins[k].value() - float(v)) < 1e-9
                   for k, v in preset.items() if k in self.spins):
                return level
        return None

    def _sync_preset_state(self):
        current = self._current_preset()
        for level, btn in self.preset_buttons.items():
            btn.setChecked(level == current)
        if current is None:
            self.preset_status.setText("自定义（手动参数）")
        else:
            self.preset_status.setText(current)

    def _populate_devices(self):
        self.device_combo.addItem("自动选择(默认回环)", None)
        if self.analyzer and self.analyzer.p:
            try:
                for i in range(self.analyzer.p.get_device_count()):
                    dev = self.analyzer.p.get_device_info_by_index(i)
                    ch = dev.get("maxInputChannels", dev.get("maxOutputChannels", 0))
                    if ch >= 2:
                        name = dev["name"]
                        if len(name) > 40:
                            name = name[:37] + "..."
                        self.device_combo.addItem(f"{name} ({ch}ch)", dev["index"])
            except Exception:
                pass
        # 选中当前
        cur = CONFIG.get("device_index")
        if cur is not None:
            idx = self.device_combo.findData(cur)
            if idx >= 0:
                self.device_combo.setCurrentIndex(idx)

    def _apply_preset(self, level):
        preset = PRESETS.get(level, {})
        for key, val in preset.items():
            if key in self.spins:
                self.spins[key].setValue(val)
        self._sync_preset_state()

    def _apply(self):
        CONFIG["crosshair_style"] = self.crosshair_combo.currentData()
        CONFIG["crosshair_size"] = self.crosshair_size_spin.value()
        CONFIG["crosshair_color"] = self.crosshair_color_combo.currentData()
        CONFIG["show_clock_label"] = self.clock_checkbox.isChecked()
        CONFIG["filter_centered"] = self.centered_checkbox.isChecked()
        CONFIG["reject_low_confidence"] = self.confidence_checkbox.isChecked()
        CONFIG["device_index"] = self.device_combo.currentData()
        for key, *_ in self.FIELDS:
            CONFIG[key] = self.spins[key].value()
        save_config()

    def _apply_and_close(self):
        self._apply()
        self.accept()


# ============================ 入口 ============================
def main():
    ensure_std_streams()
    load_config()
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    print(f"[版本] FPS 音频雷达 v{APP_VERSION}")

    radar = RadarWidget()
    radar.show()

    # ---------- 系统托盘 ----------
    tray = QSystemTrayIcon()
    tray.setIcon(app.style().standardIcon(QStyle.SP_ComputerIcon))
    tray.setToolTip(f"FPS 音频雷达 v{APP_VERSION} · 声源方位箭头")

    menu = QMenu()

    act_enable = QAction("功能已开启（Ctrl+F12 关闭）", menu, checkable=True)
    act_enable.setChecked(True)
    menu.addAction(act_enable)

    def _refresh_enabled_ui():
        if radar.enabled:
            act_enable.setChecked(True)
            act_enable.setText("功能已开启（Ctrl+F12 关闭）")
            tray.setToolTip(f"FPS 音频雷达 v{APP_VERSION} · 声源方位箭头（Ctrl+F12 开关）")
        else:
            act_enable.setChecked(False)
            act_enable.setText("功能已关闭（Ctrl+F12 开启）")
            tray.setToolTip(f"FPS 音频雷达 v{APP_VERSION} · 已关闭（Ctrl+F12 开启）")
        act_hide.setEnabled(radar.enabled)

    def _set_enabled(enabled):
        radar.set_enabled(bool(enabled))
        _refresh_enabled_ui()

    def _toggle_enabled():
        radar.toggle_enabled()
        _refresh_enabled_ui()

    act_enable.triggered.connect(_set_enabled)

    act_toggle = QAction(
        f"切换点击穿透 (当前: {'开' if radar.click_through else '关'})", menu)
    def _on_toggle():
        on = radar.toggle_click_through()
        CONFIG["click_through"] = bool(on)
        save_config()
        act_toggle.setText(f"切换点击穿透 (当前: {'开' if on else '关'})")
    act_toggle.triggered.connect(_on_toggle)
    menu.addAction(act_toggle)

    act_hide = QAction("临时隐藏箭头（仍在分析）", menu)
    def _toggle_hide():
        if radar.enabled:
            radar.setVisible(not radar.isVisible())
    act_hide.triggered.connect(_toggle_hide)
    menu.addAction(act_hide)

    # 准星样式
    crosshair_menu = menu.addMenu("准星样式")
    crosshair_actions = {}
    def _make_crosshair_switch(key):
        def _switch():
            CONFIG["crosshair_style"] = key
            save_config()
            radar.update()
            for k, act in crosshair_actions.items():
                act.setChecked(k == key)
        return _switch
    for key, name in CROSSHAIR_NAMES.items():
        act = QAction(name, crosshair_menu, checkable=True)
        act.setChecked(CONFIG.get("crosshair_style", "cross") == key)
        act.triggered.connect(_make_crosshair_switch(key))
        crosshair_actions[key] = act
        crosshair_menu.addAction(act)

    act_clock = QAction("显示钟点文字", menu, checkable=True)
    act_clock.setChecked(bool(CONFIG.get("show_clock_label", True)))
    def _on_clock_toggle(checked):
        CONFIG["show_clock_label"] = bool(checked)
        save_config()
        radar.update()
    act_clock.triggered.connect(_on_clock_toggle)
    menu.addAction(act_clock)

    act_centered = QAction("过滤居中自声", menu, checkable=True)
    act_centered.setChecked(bool(CONFIG.get("filter_centered", True)))
    def _on_centered_toggle(checked):
        CONFIG["filter_centered"] = bool(checked)
        save_config()
    act_centered.triggered.connect(_on_centered_toggle)
    menu.addAction(act_centered)

    act_confidence = QAction("低置信不显示", menu, checkable=True)
    act_confidence.setChecked(bool(CONFIG.get("reject_low_confidence", True)))
    def _on_confidence_toggle(checked):
        CONFIG["reject_low_confidence"] = bool(checked)
        save_config()
    act_confidence.triggered.connect(_on_confidence_toggle)
    menu.addAction(act_confidence)

    # 重启音频
    act_restart = QAction("重启音频捕获", menu)
    act_restart.triggered.connect(lambda: radar.restart_audio())
    menu.addAction(act_restart)

    act_settings = QAction("设置...", menu)
    def _open_settings():
        old_device = CONFIG.get("device_index")
        dlg = SettingsDialog(analyzer=radar.analyzer)
        if dlg.exec_():
            radar.update()
            # 只有设备改变时才重启音频
            if CONFIG.get("device_index") != old_device:
                radar.restart_audio()
    act_settings.triggered.connect(_open_settings)
    menu.addAction(act_settings)

    menu.addSeparator()

    act_quit = QAction("退出", menu)
    act_quit.triggered.connect(app.quit)
    menu.addAction(act_quit)

    tray.setContextMenu(menu)
    tray.show()

    hotkey_filter = None
    if IS_WINDOWS:
        hotkey_filter = ToggleHotkeyFilter(_toggle_enabled)
        app.installNativeEventFilter(hotkey_filter)
        register_toggle_hotkey()
        app.aboutToQuit.connect(unregister_toggle_hotkey)
    _refresh_enabled_ui()

    sys.exit(app.exec_())


if __name__ == "__main__":
    main()
