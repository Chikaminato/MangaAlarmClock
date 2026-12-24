# 黑白漫画风闹钟（Quick Alarm Desktop） v1.3.0

极简黑白漫画分镜风格的 Windows 桌面小闹钟（基于 PySide6）。支持多路倒计时、循环间隔提醒、定点闹钟（仅一次 / 每日 / 工作日 / 周末 / 自定义星期）、自定义铃声、系统托盘与开机静默自启。

## v1.3.0 亮点

- **正式响铃强制循环 + 3 分钟兜底**：到点响铃会自动无缝循环播放（无论内置默认音还是自定义铃声），直到点击「知道了」；若超过 3 分钟无人确认，会自动停止声音并保留待确认提醒弹窗（界面「试听」仍只播一遍）。
- **自定义铃声管理**：支持在界面内选择本地音频、试听/停止、一键恢复默认，并自动处理文件缺失、空文件或格式不支持时的回退与提示；停止试听后立即释放文件句柄。
- **稳定性与兼容性增强**：强化配置 JSON 异常值兜底，修复窗口缩放时超长铃声名截断与提示行显隐跳动问题。

## 默认铃声与开源许可

本项目的默认铃声「纯白瓷 · 基准」（`assets/default_alarm.wav`）由 [tools/make_default_alarm.py](tools/make_default_alarm.py) 使用纯 Python 标准库原创合成（`44100 Hz` / `16-bit` PCM / 单声道 / `3.96s`），**不包含任何第三方 MP3**，随本项目以 **MIT 协议**（见 [LICENSE](LICENSE)）开源。

如需重新生成默认铃声：

```bash
python tools/make_default_alarm.py
```

## 自定义铃声

支持两种方式自定义闹钟铃声（兼容源码运行与 PyInstaller 打包后的 `.exe`）：

1. **界面内直接选择（推荐）**：
   - 在主界面右下角「铃声设置」面板中点击 **「选择铃声」**，选择本地音频文件（支持 `.wav` / `.mp3` / `.ogg` / `.flac` / `.m4a`）；
   - 点击 **「试听 / 停止」** 即可试听当前铃声（单次播放）；
   - 点击 **「恢复默认」** 可一键切回内置「纯白瓷」默认铃声（不会被同级 `custom_alarm.*` 覆盖）。
2. **放置同名文件**：
   - 也可将音频命名为 `custom_alarm.mp3`（或 `.wav` / `.ogg`）放在程序同级可写目录（源码目录或 `.exe` 所在目录）或 `assets/` 目录下；首次未手动指定时会自动优先使用。

若自定义音频被移动、删除、为空或格式不支持，程序会自动回退播放内置 `assets/default_alarm.wav` 并在「铃声设置」内显示轻量提示。

配置优先级如下：
1. `alarm_sound_mode == "custom"` 且 `custom_alarm_path` 文件有效 → 播放自定义文件；
2. `alarm_sound_mode == "default"` → 强制使用内置 `assets/default_alarm.wav`；
3. 其余情况（`"auto"`）→ 若程序同级或 `assets/` 存在 `custom_alarm.mp3` / `.wav` / `.ogg` 则优先使用，否则使用内置 `assets/default_alarm.wav`。

## 常用命令

```bash
# 运行程序
python alarm_main.py

# 离屏自检测试
python alarm_main.py --self-test

# 重新生成「纯白瓷」默认铃声
python tools/make_default_alarm.py
```

## 开源协议

[MIT License](LICENSE) © 2026 MinatoChika
