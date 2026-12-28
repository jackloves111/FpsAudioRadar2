#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
=====================================================================
 FPS 听障辅助音频雷达 2.1 — 声源方位箭头版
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
import numpy as np
import pyaudiowpatch as pyaudio
from collections import deque

from PyQt5.QtWidgets import (QApplication, QWidget, QSystemTrayIcon,
                             QMenu, QAction, QStyle, QDialog, QFormLayout,
                             QDoubleSpinBox, QPushButton, QVBoxLayout, QLabel,
                             QComboBox, QHBoxLayout, QCheckBox)
from PyQt5.QtCore    import Qt, QTimer, QPointF, QRectF
from PyQt5.QtGui     import (QPainter, QColor, QPen, QBrush, QFont,
                             QPolygonF, QIcon)

from hrtf_localizer import BinauralLocalizer, azimuth_to_clock, wrap_azimuth

# ============================ 点击穿透 (Windows) ============================
IS_WINDOWS = platform.system() == "Windows"
if IS_WINDOWS:
    import ctypes
    from ctypes import wintypes
    _GWL_EXSTYLE       = -20
    _WS_EX_LAYERED     = 0x00080000
    _WS_EX_TRANSPARENT = 0x00000020
    _user32            = ctypes.windll.user32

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

# ===== 运行时可配置参数 =====
CONFIG = {
    "sensitivity":      SENSITIVITY,
    "snr_threshold":    SNR_THRESHOLD,
    "noise_gate":       NOISE_GATE,
    "event_lifetime":   EVENT_LIFETIME,
    "arrow_size":       1.0,           # 箭头大小倍率
    "show_clock_label": True,          # 显示“几点”文字
    "crosshair_style":  "cross",       # cross / dot / off
    "crosshair_size":   10,            # 准星尺寸（像素）
    "crosshair_color":  "#FF5252",     # 准星颜色
    "device_index":     None,          # None = 自动选择默认回环
}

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
        if (now - self._last_log_time > 0.6) or (est["clock"] != self._last_log_clock):
            self._last_log_time = now
            self._last_log_clock = est["clock"]
            print(f"[方位] {est['clock']}点 ({azimuth:+.0f}°) | "
                  f"拟合残差={est['loss']:.2f} 余量={est['margin']:.2f} | "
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
        self.click_through = True
        self.setWindowOpacity(self.opacity)
        self.status_msg    = ""
        self._label_font = QFont("Microsoft YaHei UI")
        self._label_font.setPixelSize(11)
        self._label_font.setBold(True)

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

    def restart_audio(self):
        """重启音频捕获（切换设备后调用）"""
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
        self._draw_arrows(p, cx, cy)
        self._draw_crosshair(p, cx, cy)
        p.end()

    def _draw_crosshair(self, p, cx, cy):
        """可选的屏幕中心准星：十字/圆点/关闭（不属于雷达，不表示远近）"""
        style = CONFIG.get("crosshair_style", "cross")
        if style == "off":
            return
        size = CONFIG.get("crosshair_size", 10)
        color = QColor(CONFIG.get("crosshair_color", "#66BB6A"))
        color.setAlpha(230)

        if style == "dot":
            p.setBrush(color)
            p.setPen(Qt.NoPen)
            p.drawEllipse(QPointF(cx, cy), size * 0.4, size * 0.4)
        elif style == "cross":
            gap = size * 0.25
            arm = size
            pen = QPen(color, 2)
            p.setPen(pen)
            p.drawLine(QPointF(cx, cy - gap), QPointF(cx, cy - gap - arm))
            p.drawLine(QPointF(cx, cy + gap), QPointF(cx, cy + gap + arm))
            p.drawLine(QPointF(cx - gap, cy), QPointF(cx - gap - arm, cy))
            p.drawLine(QPointF(cx + gap, cy), QPointF(cx + gap + arm, cy))
            p.setBrush(color)
            p.setPen(Qt.NoPen)
            p.drawEllipse(QPointF(cx, cy), 1.2, 1.2)

    def _arrow_point(self, cx, cy, ux, uy, vx, vy, local_x, local_y):
        """局部坐标：local_x 沿箭头指向（远离圆心），local_y 为侧向。"""
        base_x = cx + ARROW_RADIUS * ux
        base_y = cy + ARROW_RADIUS * uy
        return QPointF(base_x + local_x * ux + local_y * vx,
                       base_y + local_x * uy + local_y * vy)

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
        alpha = int(max(0, min(255, 238 * fade * confidence)))

        L = 13.0 * scale
        W = 8.5 * scale
        pts = [
            self._arrow_point(cx, cy, ux, uy, vx, vy, L, 0.0),          # 箭头尖（朝外）
            self._arrow_point(cx, cy, ux, uy, vx, vy, -L * 0.55, W),
            self._arrow_point(cx, cy, ux, uy, vx, vy, -L * 0.15, 0.0),
            self._arrow_point(cx, cy, ux, uy, vx, vy, -L * 0.55, -W),
        ]
        poly = QPolygonF(pts)

        # 外发光（提升亮背景/暗背景下的可见度）
        glow = QColor(base)
        glow.setAlpha(int(alpha * 0.22))
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(glow, 7.0 * scale, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        p.drawPolygon(poly)

        # 深色描边 + 彩色填充
        p.setPen(QPen(QColor(0, 0, 0, int(185 * fade * confidence)),
                      2.6 * scale, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        fill = QColor(base)
        fill.setAlpha(alpha)
        p.setBrush(QBrush(fill))
        p.drawPolygon(poly)

        # 中心高光小三角，让箭头更醒目
        if scale >= 0.6:
            hi = QColor(255, 255, 255, int(85 * fade * confidence))
            p.setPen(Qt.NoPen)
            p.setBrush(QBrush(hi))
            inner = QPolygonF([
                self._arrow_point(cx, cy, ux, uy, vx, vy, L * 0.78, 0.0),
                self._arrow_point(cx, cy, ux, uy, vx, vy, -L * 0.08, W * 0.38),
                self._arrow_point(cx, cy, ux, uy, vx, vy, -L * 0.08, -W * 0.38),
            ])
            p.drawPolygon(inner)

        # 钟点文字（例如 2点），随箭头一起转，始终显示最近的钟点
        if CONFIG.get("show_clock_label", True):
            label = f"{clock}点"
            p.setFont(self._label_font)
            fm = p.fontMetrics()
            tw = fm.horizontalAdvance(label)
            th = fm.height()
            label_r = ARROW_RADIUS - 32.0 * scale
            tx = cx + label_r * ux
            ty = cy + label_r * uy
            rect = QRectF(tx - tw / 2.0, ty - th / 2.0, tw, th)
            p.setPen(QColor(0, 0, 0, int(190 * fade * confidence)))
            p.drawText(rect.translated(1, 1), Qt.AlignCenter, label)
            label_color = QColor(base)
            label_color.setAlpha(int(245 * fade * confidence))
            p.setPen(label_color)
            p.drawText(rect, Qt.AlignCenter, label)


# ============================ 设置对话框 ============================
class SettingsDialog(QDialog):
    FIELDS = [
        ("sensitivity",    "灵敏度",        0.5, 2.5, 0.1, 2),
        ("snr_threshold",  "信噪比阈值",    1.0, 5.0, 0.1, 2),
        ("noise_gate",     "噪声门下限",    0.001, 0.05, 0.001, 4),
        ("event_lifetime", "箭头存活(秒)",  0.1, 3.0, 0.05, 2),
        ("arrow_size",     "箭头大小",      0.5, 2.5, 0.1, 1),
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

        # 预设按钮
        preset_row = QHBoxLayout()
        for level in ("低", "中", "高"):
            btn = QPushButton(f"预设:{level}")
            btn.clicked.connect(lambda checked, lv=level: self._apply_preset(lv))
            preset_row.addWidget(btn)
        form.addRow("一键预设:", preset_row)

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

        # 数值框
        for key, label, lo, hi, step, decimals in self.FIELDS:
            sp = QDoubleSpinBox()
            sp.setRange(lo, hi)
            sp.setSingleStep(step)
            sp.setDecimals(decimals)
            sp.setValue(CONFIG[key])
            self.spins[key] = sp
            form.addRow(label + ":", sp)

        layout.addLayout(form)

        hint = QLabel("箭头只表示大致方位（12 个钟点），不表示远近。\n"
                      "修改后点应用实时生效；切换设备需点应用后重启音频。")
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

    def _apply(self):
        CONFIG["crosshair_style"] = self.crosshair_combo.currentData()
        CONFIG["crosshair_size"] = self.crosshair_size_spin.value()
        CONFIG["crosshair_color"] = self.crosshair_color_combo.currentData()
        CONFIG["show_clock_label"] = self.clock_checkbox.isChecked()
        CONFIG["device_index"] = self.device_combo.currentData()
        for key, *_ in self.FIELDS:
            CONFIG[key] = self.spins[key].value()

    def _apply_and_close(self):
        self._apply()
        self.accept()


# ============================ 入口 ============================
def main():
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)

    radar = RadarWidget()
    radar.show()

    # ---------- 系统托盘 ----------
    tray = QSystemTrayIcon()
    tray.setIcon(app.style().standardIcon(QStyle.SP_ComputerIcon))
    tray.setToolTip("FPS 音频雷达 · 声源方位箭头")

    menu = QMenu()

    act_toggle = QAction("切换点击穿透 (当前: 开)", menu)
    def _on_toggle():
        on = radar.toggle_click_through()
        act_toggle.setText(f"切换点击穿透 (当前: {'开' if on else '关'})")
    act_toggle.triggered.connect(_on_toggle)
    menu.addAction(act_toggle)

    act_hide = QAction("显示/隐藏箭头", menu)
    act_hide.triggered.connect(lambda: radar.setVisible(not radar.isVisible()))
    menu.addAction(act_hide)

    # 准星样式
    crosshair_menu = menu.addMenu("准星样式")
    crosshair_actions = {}
    def _make_crosshair_switch(key):
        def _switch():
            CONFIG["crosshair_style"] = key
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
        radar.update()
    act_clock.triggered.connect(_on_clock_toggle)
    menu.addAction(act_clock)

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

    sys.exit(app.exec_())


if __name__ == "__main__":
    main()
