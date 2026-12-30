# FPS 听障辅助音频雷达 2.2.3 · 现代 FPS HUD 方位箭头

给听障玩家的 FPS 声音方向辅助工具：实时捕获系统输出音频，用透明悬浮层在屏幕中央显示
指向声源方向的箭头和钟点。**只表示方向，不显示远近。**

![现代 FPS 箭头样式预览](FpsAudioRadar-main/docs/arrow_preview.png)

![Ctrl+F12 开关提示预览](FpsAudioRadar-main/docs/toggle_toast_preview.png)

![中心圆点预览](FpsAudioRadar-main/docs/center_dot_preview.png)

## 2.2.3 本次更新：设置对话框更清晰

- **当前预设正确回显**：低 / 中 / 高按钮会按当前参数单选高亮，并显示「当前预设：中」；
  手动改数值会显示「自定义（手动参数）」
- **高级参数默认折叠**：灵敏度、阈值、噪声门、箭头存活/大小、中心圆点等数值参数收进
  「高级参数（点击展开）」，平时不占地方；点开后才显示

## 2.2.2 本次更新：单文件 EXE

- **`FPS_Audio_Radar.exe`** 已放在主目录（约 52 MB，PyInstaller onefile + windowed）
- 单个 EXE 自包含 PyQt5、NumPy、pyaudiowpatch 与 HRTF 模板，**不需要安装 Python 或 .venv**
- 设置仍保存在 `%APPDATA%\FpsAudioRadar2\settings.json`，与 Python 版共用
- 无控制台日志写入 `%LOCALAPPDATA%\FpsAudioRadar2\radar.log`
- 已实测 EXE：WASAPI 回环启动、HRTF 加载、窗口显示、Ctrl+F12 开关均正常

## 2.2.1 本次更新

- **设置持久化**：托盘菜单、设置对话框里的改动会保存到 `%APPDATA%\FpsAudioRadar2\settings.json`，
  重启自动恢复（灵敏度、阈值、过滤开关、准星样式/颜色/大小、中心圆点、箭头大小、音频设备、点击穿透等）
- **中心醒目圆点**：准星中心增加发光 + 黑色描边 + 白色高光的圆点，默认半径 4px（直径约 8px）；
  设置里新增「中心圆点(半径px)」0~16 可调，0=关闭（十字样式）
- 坏配置/越界值自动忽略并回退默认；Ctrl+F12 的临时开启/关闭状态不保存，重启默认开启

## 2.2.0 本次更新

### 界面
- **现代 FPS HUD 箭头**：发光月牙拖尾（中间厚、两端收尖）+ 渐变箭簇 + 白芯高光；
  钟点文字是深色圆角胶囊 + 类型色描边
- **单箭头平滑转动**：90° 约 0.2 秒、150° 约 0.35 秒转到位；不再旧点位消失、新点位出现
- 颜色表示类型：枪响红、脚步蓝、爆炸橙、开门紫、其他灰
- 响应速度：0.5 秒方向历史窗；约 40ms 解算一次；箭头默认存活 0.5 秒

### 定位与过滤
- **双耳 HRTF 360°**：立体声（三角洲开启 HRTF 后的耳机输出）经 STFT 双耳协方差
  与 MIT KEMAR 水平面 72 个方向的 HRTF 模板投影匹配；4/5.1/7.1 声道沿用声道能量向量定位
- **过滤居中自声**：`side/mid < 0.10` 的居中 2D 音效（自己的脚步/枪声等）不再被
  显示成 6点/12点；代价是正前方的敌人也会一起被过滤
- **低置信不显示**：前后模糊（margin < 0.08）或拟合差（loss > 0.35）的方向不显示
- 两项过滤均可在托盘菜单/设置里单独开关；控制台会打印 `[过滤]`、`[方位]`、`侧中比`

### 快捷键与 CPU
- **Ctrl+F12**（系统级全局热键，游戏在前台也生效）：一键开启/关闭整个功能
- **关闭时完整停止**：隐藏覆盖层、停止 30ms 绘制定时器、停止并关闭 WASAPI 回环流、
  释放本地化器；只剩等待热键的 Qt 事件循环
- 实测：开启约 156ms CPU/2秒 → 关闭并等提示消失后 0ms CPU/2秒
- 切换时屏幕中央下方显示 HUD 提示：绿色「已开启 · Ctrl+F12 关闭」（1.6 秒）/
  橙色「已关闭 · Ctrl+F12 开启」（2.0 秒后自动隐藏）
- 托盘菜单顶部同步显示当前状态；原来的「临时隐藏箭头（仍在分析）」不会停止分析

## 快速开始

1. **直接双击主目录的 `FPS_Audio_Radar.exe`**（单文件，无需 Python）
2. 开发/调试：双击 `启动.bat`（自动使用 `FpsAudioRadar-main\.venv`），或在 `FpsAudioRadar-main` 中运行 `python fps_audio_radar.py`
3. 三角洲内音频建议：输出模式选耳机，HRTF 开启（基于对象的双耳声）

## 主要限制（请先看）

- 双声道的正前/正后只能靠微弱的耳廓谱形线索区分；混响、遮挡、闷响、脚步很轻、
  多人同时发声时可能判错。合成信号测试 12/12 通过不代表真实对局精度
- 只能读取系统音频回环，不读内存、不注入、不看画面、不模拟键鼠；无法给出真实坐标或米数距离
- 过滤居中自声会顺带过滤正前方；低置信不显示会过滤一部分较远/较轻的细节声
- 请自行确认游戏条款

详细说明：[FpsAudioRadar-main/README.md](FpsAudioRadar-main/README.md)
更新日志：[FpsAudioRadar-main/CHANGELOG.md](FpsAudioRadar-main/CHANGELOG.md)
HRTF 数据许可：[FpsAudioRadar-main/data/hrtf/README.txt](FpsAudioRadar-main/data/hrtf/README.txt)
