"""Core data models, state machine, persistence, and chime synthesis for 黑白漫画风闹钟."""

from __future__ import annotations

import io
import json
import math
import os
import shutil
import struct
import time
import traceback
import uuid
import wave
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Iterable

APP_NAME = "黑白漫画风闹钟"
APP_VERSION = "v1.3.1"
DATA_FILENAME = "alarms.json"
CRASH_LOG_FILENAME = "crash_report.log"
DEFAULT_AUDIO_FILE = "assets/default_alarm.wav"

ALARM_KINDS = ("countdown", "interval", "fixed")
ALARM_STATUSES = ("running", "paused", "waiting_ack", "completed")
REPEAT_RULES = ("once", "daily", "weekdays", "weekends", "custom")
DAY_NAMES = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
DAY_SHORT_NAMES = ("一", "二", "三", "四", "五", "六", "日")

REPEAT_RULE_LABELS = {
    "once": "仅一次",
    "daily": "每日",
    "weekdays": "工作日（周一至周五）",
    "weekends": "周末（周六、周日）",
    "custom": "自定义星期",
}

REPEAT_RULE_SHORT_LABELS = {
    "once": "仅一次",
    "daily": "每日",
    "weekdays": "工作日",
    "weekends": "周末",
    "custom": "自定义",
}

STATUS_LABELS = {
    "waiting_ack": "待确认",
    "running": "进行中",
    "paused": "已暂停",
    "completed": "已完成",
}

STATUS_LABELS_FIXED = {
    "waiting_ack": "待确认",
    "running": "已启用",
    "paused": "未启用",
    "completed": "已完成",
}


def append_crash_log(log_path: Path, message: str) -> None:
    """Append an error entry to crash_report.log only when an error occurs."""
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(f"[{stamp}] {message.rstrip()}\n\n")
    except OSError:
        pass


def format_duration_cn(seconds: int | float) -> str:
    """Format duration into Chinese natural text such as '1小时' or '1小时30分钟'."""
    total = max(0, int(round(seconds)))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    parts: list[str] = []
    if hours:
        parts.append(f"{hours}小时")
    if minutes:
        parts.append(f"{minutes}分钟")
    if secs or not parts:
        parts.append(f"{secs}秒")
    return "".join(parts)


def format_clock_remaining(seconds: float) -> str:
    """Format remaining seconds for list cards."""
    total = max(0, math.ceil(seconds)) if seconds > 0 else 0
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def format_dial_countdown(seconds: float) -> str:
    """Format remaining seconds for the top dial bottom-right cell.

    < 1 hour: MM:SS
    >= 1 hour: H:MM
    """
    total = max(0, math.ceil(seconds)) if seconds > 0 else 0
    if total >= 3600:
        hours = total // 3600
        minutes = (total % 3600) // 60
        return f"{hours}:{minutes:02d}"
    minutes, secs = divmod(total, 60)
    return f"{minutes:02d}:{secs:02d}"


DEFAULT_REMINDER_MESSAGE = "\u65f6\u95f4\u5230\u4e86(\u0e51\u2022\u0300\u3142\u2022\u0301)\u0648\u2727"


def default_message_for_alarm(kind: str, duration_sec: int, note: str = "") -> str:
    """Build toast/display reminder text according to spec."""
    clean_note = (note or "").strip()
    if clean_note:
        return clean_note
    return DEFAULT_REMINDER_MESSAGE


def matches_repeat_rule(repeat_rule: str, custom_days: Iterable[int], weekday: int) -> bool:
    """Return whether a weekday (0=Mon..6=Sun) matches the given repeat rule."""
    if repeat_rule in ("once", "daily"):
        return True
    if repeat_rule == "weekdays":
        return 0 <= weekday <= 4
    if repeat_rule == "weekends":
        return weekday in (5, 6)
    if repeat_rule == "custom":
        return weekday in set(custom_days)
    return False


def format_repeat_summary(repeat_rule: str, custom_days: Iterable[int]) -> str:
    """Short human-readable summary for a fixed alarm repeat rule."""
    if repeat_rule != "custom":
        return REPEAT_RULE_SHORT_LABELS.get(repeat_rule, "仅一次")
    days = sorted({int(d) for d in custom_days if 0 <= int(d) <= 6})
    if not days:
        return "未选星期"
    if days == [0, 1, 2, 3, 4]:
        return "工作日"
    if days == [5, 6]:
        return "周末"
    if len(days) == 7:
        return "每日"
    return "周" + "".join(DAY_SHORT_NAMES[d] for d in days)


def synthesize_chime_wav_bytes() -> bytes:
    """Synthesize a gentle multi-note decaying wind-chime WAV in memory."""
    sample_rate = 22050
    total_duration = 2.6
    num_samples = int(sample_rate * total_duration)
    # Gentle pentatonic wind-chime notes: (freq_hz, start_sec, decay_rate, amp)
    notes = (
        (523.25, 0.00, 2.2, 0.30),  # C5
        (659.25, 0.16, 2.1, 0.26),  # E5
        (783.99, 0.34, 2.0, 0.24),  # G5
        (987.77, 0.54, 1.9, 0.20),  # B5
        (1046.50, 0.78, 1.6, 0.24),  # C6
    )
    attack_sec = 0.012
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        frames = bytearray()
        for i in range(num_samples):
            t = i / sample_rate
            sample = 0.0
            for freq, start, decay, amp in notes:
                dt = t - start
                if dt < 0.0:
                    continue
                env = min(1.0, dt / attack_sec) * math.exp(-decay * dt)
                tone = (
                    math.sin(2.0 * math.pi * freq * dt)
                    + 0.22 * math.sin(2.0 * math.pi * freq * 2.0 * dt) * math.exp(-3.5 * dt)
                    + 0.08 * math.sin(2.0 * math.pi * freq * 3.0 * dt) * math.exp(-5.0 * dt)
                )
                sample += amp * env * tone
            # Soft tail fade-out on final 0.15s
            if t > total_duration - 0.15:
                sample *= max(0.0, (total_duration - t) / 0.15)
            clamped = max(-0.92, min(0.92, sample))
            frames += struct.pack("<h", int(clamped * 32767.0))
        wf.writeframes(bytes(frames))
    return buf.getvalue()


ALARM_SOUND_MODES = ("default", "auto", "custom")


@dataclass
class AppConfig:
    """Persistent audio and app preferences."""

    audio_file: str = DEFAULT_AUDIO_FILE
    audio_start_sec: float = 0.0
    audio_end_sec: float = 16.0
    audio_loop: bool = True
    audio_volume: int = 80
    audio_muted: bool = False
    alarm_sound_mode: str = "auto"
    custom_alarm_path: str = ""
    window_x: int | None = None
    window_y: int | None = None
    window_w: int = 920
    window_h: int = 600
    last_mode: int = 0
    last_countdown_sec: int = 3600
    last_interval_checked: bool = False
    tray_hide_hint_shown: bool = False

    def to_dict(self) -> dict[str, Any]:
        mode = self.alarm_sound_mode if self.alarm_sound_mode in ALARM_SOUND_MODES else "auto"
        return {
            "audio_file": str(self.audio_file),
            "audio_start_sec": float(self.audio_start_sec),
            "audio_end_sec": float(self.audio_end_sec),
            "audio_loop": bool(self.audio_loop),
            "audio_volume": int(max(0, min(100, self.audio_volume))),
            "audio_muted": bool(self.audio_muted),
            "alarm_sound_mode": mode,
            "custom_alarm_path": str(self.custom_alarm_path or "").strip(),
            "window_x": int(self.window_x) if self.window_x is not None else None,
            "window_y": int(self.window_y) if self.window_y is not None else None,
            "window_w": int(max(860, self.window_w)),
            "window_h": int(max(560, self.window_h)),
            "last_mode": 1 if int(self.last_mode) == 1 else 0,
            "last_countdown_sec": int(max(1, self.last_countdown_sec)),
            "last_interval_checked": bool(self.last_interval_checked),
            "tray_hide_hint_shown": bool(self.tray_hide_hint_shown),
        }

    @classmethod
    def from_dict(cls, data: Any) -> "AppConfig":
        if not isinstance(data, dict):
            raise ValueError("config must be a JSON object")

        def _parse_bool(val: Any, default: bool = False) -> bool:
            if isinstance(val, bool):
                return val
            if isinstance(val, (int, float)):
                return bool(val)
            if isinstance(val, str):
                lower = val.strip().lower()
                if lower in ("true", "1", "yes", "on"):
                    return True
                if lower in ("false", "0", "no", "off", ""):
                    return False
            return default

        audio_file = data.get("audio_file", DEFAULT_AUDIO_FILE)
        if not isinstance(audio_file, str):
            audio_file = DEFAULT_AUDIO_FILE
        start_raw = data.get("audio_start_sec", 0.0)
        end_raw = data.get("audio_end_sec", 16.0)
        vol_raw = data.get("audio_volume", 80)
        loop_raw = data.get("audio_loop", True)
        muted_raw = data.get("audio_muted", False)
        mode_raw = data.get("alarm_sound_mode", "auto")
        custom_raw = data.get("custom_alarm_path", "")

        try:
            start_f = float(start_raw)
            start_sec = max(0.0, start_f) if math.isfinite(start_f) else 0.0
        except (TypeError, ValueError, OverflowError):
            start_sec = 0.0
        try:
            end_f = float(end_raw)
            end_sec = end_f if math.isfinite(end_f) else 16.0
        except (TypeError, ValueError, OverflowError):
            end_sec = 16.0
        try:
            vol_f = float(vol_raw)
            volume = int(max(0, min(100, round(vol_f)))) if math.isfinite(vol_f) else 80
        except (TypeError, ValueError, OverflowError):
            volume = 80
        sound_mode = mode_raw if isinstance(mode_raw, str) and mode_raw in ALARM_SOUND_MODES else "auto"
        custom_path = custom_raw.strip() if isinstance(custom_raw, str) else ""

        def _parse_int(val: Any, default: int) -> int:
            try:
                f = float(val)
                return int(round(f)) if math.isfinite(f) else default
            except (TypeError, ValueError, OverflowError):
                return default

        def _parse_opt_int(val: Any) -> int | None:
            if val is None:
                return None
            try:
                f = float(val)
                return int(round(f)) if math.isfinite(f) else None
            except (TypeError, ValueError, OverflowError):
                return None

        win_x = _parse_opt_int(data.get("window_x"))
        win_y = _parse_opt_int(data.get("window_y"))
        win_w = max(860, _parse_int(data.get("window_w", 920), 920))
        win_h = max(560, _parse_int(data.get("window_h", 600), 600))
        last_mode = 1 if _parse_int(data.get("last_mode", 0), 0) == 1 else 0
        last_cd_sec = max(1, _parse_int(data.get("last_countdown_sec", 3600), 3600))
        last_interval = _parse_bool(data.get("last_interval_checked", False), False)
        tray_hint_shown = _parse_bool(data.get("tray_hide_hint_shown", False), False)

        return cls(
            audio_file=audio_file,
            audio_start_sec=start_sec,
            audio_end_sec=end_sec,
            audio_loop=_parse_bool(loop_raw, True),
            audio_volume=volume,
            audio_muted=_parse_bool(muted_raw, False),
            alarm_sound_mode=sound_mode,
            custom_alarm_path=custom_path,
            window_x=win_x,
            window_y=win_y,
            window_w=win_w,
            window_h=win_h,
            last_mode=last_mode,
            last_countdown_sec=last_cd_sec,
            last_interval_checked=last_interval,
            tray_hide_hint_shown=tray_hint_shown,
        )

    def resolve_audio_path(self, base_dir: Path) -> Path:
        p = Path(self.audio_file)
        if p.is_absolute():
            return p
        return base_dir / p


@dataclass
class AlarmItem:
    """Single countdown, repeating interval, or fixed-time alarm."""

    id: str
    kind: str
    note: str = ""
    duration_sec: int = 3600
    remaining_sec: float = 3600.0
    end_mono: float | None = None  # Memory-only; never persisted
    status: str = "running"
    hour: int = 8
    minute: int = 0
    repeat_rule: str = "once"
    custom_days: list[int] = field(default_factory=list)
    enabled: bool = True
    last_triggered_date: str | None = None
    triggered_at: str = ""
    created_at: str = ""
    round_count: int = 0

    def display_message(self) -> str:
        return default_message_for_alarm(self.kind, self.duration_sec, self.note)

    def source_label(self) -> str:
        if self.kind == "interval":
            return "循环倒计时"
        if self.kind == "fixed":
            return "定点闹钟"
        return "倒计时"

    def status_label(self) -> str:
        if self.kind == "fixed":
            if self.status == "waiting_ack":
                return STATUS_LABELS_FIXED["waiting_ack"]
            if self.status == "completed":
                return STATUS_LABELS_FIXED["completed"]
            return STATUS_LABELS_FIXED["running"] if self.enabled else STATUS_LABELS_FIXED["paused"]
        return STATUS_LABELS.get(self.status, self.status)

    def repeat_label(self) -> str:
        if self.kind != "fixed":
            return "循环间隔" if self.kind == "interval" else "一次性"
        return format_repeat_summary(self.repeat_rule, self.custom_days)

    def current_remaining(self, mono: float | None = None) -> float:
        if self.kind not in ("countdown", "interval"):
            return 0.0
        if self.status == "running" and self.end_mono is not None and mono is not None:
            return max(0.0, self.end_mono - mono)
        return max(0.0, float(self.remaining_sec))

    def progress(self, mono: float | None = None) -> float:
        """Elapsed fraction in [0.0, 1.0] for countdown/interval items."""
        if self.kind not in ("countdown", "interval") or self.duration_sec <= 0:
            return 0.0
        if self.status in ("waiting_ack", "completed"):
            return 1.0
        rem = self.current_remaining(mono)
        frac = 1.0 - (rem / float(self.duration_sec))
        return max(0.0, min(1.0, frac))

    def sort_rank(self) -> int:
        if self.status == "waiting_ack":
            return 0
        if self.status == "completed":
            return 3
        if self.kind == "fixed":
            return 1 if self.enabled else 2
        return 1 if self.status == "running" else 2

    def to_dict(self, mono: float | None = None, for_persist: bool = True) -> dict[str, Any]:
        rem = self.current_remaining(mono)
        status = self.status
        if for_persist and self.kind in ("countdown", "interval") and status == "running":
            # Persist running countdowns as paused so restart resumes manually.
            status = "paused"
        return {
            "id": self.id,
            "kind": self.kind,
            "note": self.note,
            "duration_sec": int(self.duration_sec),
            "remaining_sec": round(rem, 3),
            "status": status,
            "hour": int(self.hour),
            "minute": int(self.minute),
            "repeat_rule": self.repeat_rule,
            "custom_days": sorted({int(d) for d in self.custom_days if 0 <= int(d) <= 6}),
            "enabled": bool(self.enabled),
            "last_triggered_date": self.last_triggered_date,
            "triggered_at": self.triggered_at,
            "created_at": self.created_at,
            "round_count": int(self.round_count),
        }

    @classmethod
    def from_dict(cls, data: Any) -> "AlarmItem":
        if not isinstance(data, dict):
            raise ValueError("AlarmItem must be a JSON object")
        alarm_id = data.get("id")
        kind = data.get("kind")
        status = data.get("status")
        if not isinstance(alarm_id, str) or not alarm_id.strip():
            raise ValueError("Missing or invalid alarm id")
        if kind not in ALARM_KINDS:
            raise ValueError(f"Invalid alarm kind: {kind!r}")
        if status not in ALARM_STATUSES:
            raise ValueError(f"Invalid alarm status: {status!r}")

        note = data.get("note", "")
        if not isinstance(note, str):
            raise ValueError("note must be a string")

        duration_sec = int(data.get("duration_sec", 3600))
        if duration_sec < 0:
            raise ValueError("duration_sec must be non-negative")
        remaining_sec = max(0.0, float(data.get("remaining_sec", duration_sec)))

        hour = int(data.get("hour", 8))
        minute = int(data.get("minute", 0))
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            raise ValueError(f"Invalid fixed alarm time {hour}:{minute}")

        repeat_rule = data.get("repeat_rule", "once")
        if repeat_rule not in REPEAT_RULES:
            raise ValueError(f"Invalid repeat_rule: {repeat_rule!r}")

        custom_days_raw = data.get("custom_days", [])
        if not isinstance(custom_days_raw, list):
            raise ValueError("custom_days must be a list")
        custom_days = sorted({int(d) for d in custom_days_raw if 0 <= int(d) <= 6})

        enabled = data.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ValueError("enabled must be a boolean")

        last_triggered_date = data.get("last_triggered_date")
        if last_triggered_date is not None and not isinstance(last_triggered_date, str):
            raise ValueError("last_triggered_date must be string or null")

        triggered_at = data.get("triggered_at", "")
        created_at = data.get("created_at", "")
        round_count = int(data.get("round_count", 0))

        # Restored countdown/interval items always enter paused state because end_mono is transient.
        if kind in ("countdown", "interval") and status == "running":
            status = "paused"

        return cls(
            id=alarm_id,
            kind=kind,
            note=note,
            duration_sec=duration_sec,
            remaining_sec=remaining_sec,
            end_mono=None,
            status=status,
            hour=hour,
            minute=minute,
            repeat_rule=repeat_rule,
            custom_days=custom_days,
            enabled=enabled,
            last_triggered_date=last_triggered_date,
            triggered_at=triggered_at if isinstance(triggered_at, str) else "",
            created_at=created_at if isinstance(created_at, str) else "",
            round_count=max(0, round_count),
        )


def next_fixed_occurrence(item: AlarmItem, now: datetime) -> datetime | None:
    """Compute the next upcoming datetime for an armed fixed alarm."""
    if item.kind != "fixed" or not item.enabled or item.status == "completed":
        return None
    if item.repeat_rule == "custom" and not item.custom_days:
        return None
    today_str = now.strftime("%Y-%m-%d")
    for offset in range(0, 8):
        day_dt = now + timedelta(days=offset)
        day_str = day_dt.strftime("%Y-%m-%d")
        if item.last_triggered_date == day_str:
            continue
        if not matches_repeat_rule(item.repeat_rule, item.custom_days, day_dt.weekday()):
            continue
        cand = day_dt.replace(hour=item.hour, minute=item.minute, second=0, microsecond=0)
        if offset == 0 and cand < now:
            # Allow display if still within 60s trigger window
            if (now - cand).total_seconds() <= 60.0 and item.last_triggered_date != today_str:
                return cand
            continue
        return cand
    return None


class AlarmStore:
    """Manages alarms, app config, injectable clocks, state transitions, and atomic JSON I/O."""

    def __init__(
        self,
        data_path: Path,
        now_fn: Callable[[], datetime] | None = None,
        mono_fn: Callable[[], float] | None = None,
        crash_log_path: Path | None = None,
    ) -> None:
        self.data_path = Path(data_path)
        self.crash_log_path = Path(crash_log_path) if crash_log_path else self.data_path.parent / CRASH_LOG_FILENAME
        self.now_fn = now_fn or datetime.now
        self.mono_fn = mono_fn or time.monotonic
        self.alarms: list[AlarmItem] = []
        self.config: AppConfig = AppConfig()
        self.corrupt_guard: bool = False
        self.corrupt_message: str = ""
        self.backup_path: Path | None = None
        self._last_date_str: str | None = self.now_fn().strftime("%Y-%m-%d")

    def _make_corrupt_backup_path(self) -> Path:
        base_bak = self.data_path.with_name(f"{self.data_path.name}.bak")
        if not base_bak.exists():
            return base_bak
        stamp = self.now_fn().strftime("%Y%m%d-%H%M%S")
        candidate = self.data_path.with_name(f"{self.data_path.name}.corrupt-{stamp}.bak")
        counter = 1
        while candidate.exists():
            candidate = self.data_path.with_name(f"{self.data_path.name}.corrupt-{stamp}-{counter}.bak")
            counter += 1
        return candidate

    def load(self) -> bool:
        """Load alarms and config from JSON. Protects corrupted files without overwriting them."""
        self.corrupt_guard = False
        self.corrupt_message = ""
        self.backup_path = None
        if not self.data_path.exists():
            self.alarms = []
            self.config = AppConfig()
            return True

        try:
            raw_text = self.data_path.read_text(encoding="utf-8")
            payload = json.loads(raw_text)
            if not isinstance(payload, dict):
                raise ValueError("Root JSON value must be an object")
            if "alarms" not in payload or not isinstance(payload["alarms"], list):
                raise ValueError("Missing or invalid 'alarms' array")
            loaded_config = AppConfig.from_dict(payload["config"]) if "config" in payload else AppConfig()
            loaded_alarms = [AlarmItem.from_dict(entry) for entry in payload["alarms"]]
            # Ensure unique IDs
            seen_ids: set[str] = set()
            for item in loaded_alarms:
                if item.id in seen_ids:
                    raise ValueError(f"Duplicate alarm id: {item.id}")
                seen_ids.add(item.id)
        except Exception as exc:
            bak_path = self._make_corrupt_backup_path()
            try:
                shutil.copy2(self.data_path, bak_path)
                self.backup_path = bak_path
            except OSError:
                self.backup_path = None
            self.corrupt_guard = True
            bak_note = bak_path.name if self.backup_path else "备份失败"
            self.corrupt_message = f"检测到配置文件损坏，已保护备份（{bak_note}），自动保存已暂停。"
            self.alarms = []
            self.config = AppConfig()
            append_crash_log(
                self.crash_log_path,
                f"Failed to load {self.data_path}: {exc}\n{traceback.format_exc()}",
            )
            return False

        self.config = loaded_config
        self.alarms = loaded_alarms
        self._last_date_str = self.now_fn().strftime("%Y-%m-%d")
        return True

    def save(self, force: bool = False) -> bool:
        """Atomically persist config and alarms to JSON using temp file + fsync + os.replace."""
        if self.corrupt_guard and not force:
            return False

        mono = self.mono_fn()
        payload = {
            "version": 1,
            "config": self.config.to_dict(),
            "alarms": [item.to_dict(mono=mono, for_persist=True) for item in self.alarms],
        }
        serialized = json.dumps(payload, ensure_ascii=False, indent=2)

        try:
            self.data_path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            append_crash_log(self.crash_log_path, f"mkdir failed for {self.data_path.parent}: {exc}")
            return False

        tmp_path = self.data_path.with_name(f"{self.data_path.name}.tmp")
        last_err: Exception | None = None
        try:
            with open(tmp_path, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(serialized)
                fh.flush()
                os.fsync(fh.fileno())
            for attempt in range(5):
                try:
                    os.replace(tmp_path, self.data_path)
                    return True
                except (PermissionError, OSError) as exc:
                    last_err = exc
                    if attempt < 4:
                        time.sleep(0.02 * (attempt + 1))
        except (PermissionError, OSError) as exc:
            last_err = exc
        finally:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass

        if last_err is not None:
            append_crash_log(
                self.crash_log_path,
                f"Atomic save failed for {self.data_path}: {last_err}",
            )
        return False

    def reset_corrupt_guard(self) -> bool:
        """Explicitly clear corrupt_guard and save current state."""
        self.corrupt_guard = False
        self.corrupt_message = ""
        return self.save(force=True)

    def get(self, alarm_id: str) -> AlarmItem | None:
        for item in self.alarms:
            if item.id == alarm_id:
                return item
        return None

    def add_countdown(
        self,
        duration_sec: int,
        note: str = "",
        is_interval: bool = False,
        start_now: bool = True,
    ) -> AlarmItem:
        dur = max(1, int(duration_sec))
        now = self.now_fn()
        mono = self.mono_fn()
        item = AlarmItem(
            id=uuid.uuid4().hex[:12],
            kind="interval" if is_interval else "countdown",
            note=(note or "").strip(),
            duration_sec=dur,
            remaining_sec=float(dur),
            end_mono=(mono + dur) if start_now else None,
            status="running" if start_now else "paused",
            created_at=now.isoformat(timespec="seconds"),
        )
        self.alarms.append(item)
        return item

    def add_fixed(
        self,
        hour: int,
        minute: int,
        note: str = "",
        repeat_rule: str = "once",
        custom_days: Iterable[int] | None = None,
        enabled: bool = True,
    ) -> AlarmItem:
        if repeat_rule not in REPEAT_RULES:
            repeat_rule = "once"
        days = sorted({int(d) for d in (custom_days or []) if 0 <= int(d) <= 6})
        now = self.now_fn()
        item = AlarmItem(
            id=uuid.uuid4().hex[:12],
            kind="fixed",
            note=(note or "").strip(),
            duration_sec=0,
            remaining_sec=0.0,
            end_mono=None,
            status="running" if enabled else "paused",
            hour=max(0, min(23, int(hour))),
            minute=max(0, min(59, int(minute))),
            repeat_rule=repeat_rule,
            custom_days=days,
            enabled=bool(enabled),
            last_triggered_date=None,
            created_at=now.isoformat(timespec="seconds"),
        )
        self.alarms.append(item)
        return item

    def update_countdown(
        self,
        alarm_id: str,
        duration_sec: int,
        note: str = "",
        is_interval: bool = False,
        restart: bool = True,
    ) -> AlarmItem | None:
        item = self.get(alarm_id)
        if item is None:
            return None
        dur = max(1, int(duration_sec))
        mono = self.mono_fn()
        item.kind = "interval" if is_interval else "countdown"
        item.note = (note or "").strip()
        item.duration_sec = dur
        item.remaining_sec = float(dur)
        item.triggered_at = ""
        if restart:
            item.status = "running"
            item.end_mono = mono + dur
        else:
            item.status = "paused"
            item.end_mono = None
        return item

    def update_fixed(
        self,
        alarm_id: str,
        hour: int,
        minute: int,
        note: str = "",
        repeat_rule: str = "once",
        custom_days: Iterable[int] | None = None,
    ) -> AlarmItem | None:
        item = self.get(alarm_id)
        if item is None:
            return None
        if repeat_rule not in REPEAT_RULES:
            repeat_rule = "once"
        item.kind = "fixed"
        item.hour = max(0, min(23, int(hour)))
        item.minute = max(0, min(59, int(minute)))
        item.note = (note or "").strip()
        item.repeat_rule = repeat_rule
        item.custom_days = sorted({int(d) for d in (custom_days or []) if 0 <= int(d) <= 6})
        # Editing alarm time clears same-day deduplication so it can fire again if eligible.
        item.last_triggered_date = None
        item.triggered_at = ""
        if item.status in ("completed", "waiting_ack"):
            item.enabled = True
            item.status = "running"
        else:
            item.status = "running" if item.enabled else "paused"
        return item

    def toggle_pause(self, alarm_id: str) -> AlarmItem | None:
        item = self.get(alarm_id)
        if item is None or item.status == "waiting_ack":
            return item
        mono = self.mono_fn()
        if item.kind in ("countdown", "interval"):
            if item.status == "running":
                item.remaining_sec = item.current_remaining(mono)
                item.end_mono = None
                item.status = "paused"
            elif item.status == "paused":
                if item.remaining_sec <= 0.0:
                    item.remaining_sec = float(item.duration_sec)
                item.end_mono = mono + item.remaining_sec
                item.status = "running"
            elif item.status == "completed":
                return self.restart(alarm_id)
        else:
            if item.status == "completed":
                return self.restart(alarm_id)
            item.enabled = not item.enabled
            item.status = "running" if item.enabled else "paused"
        return item

    def restart(self, alarm_id: str) -> AlarmItem | None:
        item = self.get(alarm_id)
        if item is None:
            return None
        mono = self.mono_fn()
        if item.kind in ("countdown", "interval"):
            item.remaining_sec = float(item.duration_sec)
            item.end_mono = mono + item.duration_sec
            item.status = "running"
            item.triggered_at = ""
        else:
            item.enabled = True
            item.status = "running"
            item.last_triggered_date = None
            item.triggered_at = ""
        return item

    def reset_item(self, alarm_id: str) -> AlarmItem | None:
        item = self.get(alarm_id)
        if item is None:
            return None
        if item.kind in ("countdown", "interval"):
            item.remaining_sec = float(item.duration_sec)
            item.end_mono = None
            item.status = "paused"
            item.triggered_at = ""
        else:
            item.last_triggered_date = None
            item.triggered_at = ""
            item.status = "running" if item.enabled else "paused"
        return item

    def acknowledge(self, alarm_id: str) -> AlarmItem | None:
        """Handle clicking '知道了' on an active reminder."""
        item = self.get(alarm_id)
        if item is None:
            return None
        if item.status != "waiting_ack":
            return item
        mono = self.mono_fn()
        if item.kind == "interval":
            # Only start counting the next round from the moment the user clicks '知道了'.
            item.remaining_sec = float(item.duration_sec)
            item.end_mono = mono + item.duration_sec
            item.status = "running"
            item.triggered_at = ""
            item.round_count += 1
        elif item.kind == "countdown":
            item.remaining_sec = 0.0
            item.end_mono = None
            item.status = "completed"
        else:
            if item.repeat_rule == "once":
                item.enabled = False
                item.status = "completed"
            else:
                # Repeating fixed alarms remain armed for the next matching day.
                item.enabled = True
                item.status = "running"
        return item

    def delete_alarm(self, alarm_id: str) -> bool:
        before = len(self.alarms)
        self.alarms = [a for a in self.alarms if a.id != alarm_id]
        return len(self.alarms) < before

    def delete_alarms(self, alarm_ids: Iterable[str]) -> int:
        targets = set(alarm_ids)
        if not targets:
            return 0
        before = len(self.alarms)
        self.alarms = [a for a in self.alarms if a.id not in targets]
        return before - len(self.alarms)

    def completed_ids(self) -> list[str]:
        return [a.id for a in self.alarms if a.status == "completed"]

    def tick(self) -> list[AlarmItem]:
        """Advance clocks, detect midnight rollover, and return newly triggered alarms."""
        now = self.now_fn()
        mono = self.mono_fn()
        today_str = now.strftime("%Y-%m-%d")

        # Midnight rollover: clear stale same-day dedup flags on repeating alarms.
        if self._last_date_str != today_str:
            self._last_date_str = today_str
            for item in self.alarms:
                if item.kind == "fixed" and item.last_triggered_date and item.last_triggered_date != today_str:
                    item.last_triggered_date = None

        triggered: list[AlarmItem] = []
        for item in self.alarms:
            if item.kind in ("countdown", "interval"):
                if item.status == "running":
                    if item.end_mono is None:
                        item.end_mono = mono + max(0.0, item.remaining_sec)
                    rem = item.end_mono - mono
                    if rem <= 0.0:
                        item.remaining_sec = 0.0
                        item.end_mono = None
                        item.status = "waiting_ack"
                        item.triggered_at = now.strftime("%H:%M:%S")
                        triggered.append(item)
                    else:
                        item.remaining_sec = rem
            elif item.kind == "fixed":
                if item.enabled and item.status == "running":
                    if item.last_triggered_date == today_str:
                        continue
                    if not matches_repeat_rule(item.repeat_rule, item.custom_days, now.weekday()):
                        continue
                    scheduled = now.replace(
                        hour=item.hour,
                        minute=item.minute,
                        second=0,
                        microsecond=0,
                    )
                    delta_sec = (now - scheduled).total_seconds()
                    # Trigger window: [0s, 60s]; overdue > 60s never bursts.
                    if 0.0 <= delta_sec <= 60.0:
                        item.last_triggered_date = today_str
                        item.status = "waiting_ack"
                        item.triggered_at = now.strftime("%H:%M:%S")
                        triggered.append(item)
        return triggered

    def sorted_alarms(self) -> list[AlarmItem]:
        now = self.now_fn()
        mono = self.mono_fn()

        def sort_key(item: AlarmItem) -> tuple[int, float, str, str]:
            rank = item.sort_rank()
            if item.kind in ("countdown", "interval"):
                tie = item.current_remaining(mono)
            else:
                nxt = next_fixed_occurrence(item, now)
                tie = (nxt - now).total_seconds() if nxt is not None else float("inf")
            return (rank, tie, item.created_at, item.id)

        return sorted(self.alarms, key=sort_key)

    def has_waiting_ack(self) -> bool:
        return any(a.status == "waiting_ack" for a in self.alarms)

    def waiting_ack_alarms(self) -> list[AlarmItem]:
        return [a for a in self.alarms if a.status == "waiting_ack"]

    def nearest_countdown_remaining(self) -> float | None:
        mono = self.mono_fn()
        running = [
            a.current_remaining(mono)
            for a in self.alarms
            if a.kind in ("countdown", "interval") and a.status == "running"
        ]
        return min(running) if running else None

    def next_alarm_hhmm(self) -> str:
        """Return nearest upcoming alarm/reminder HH:MM, or '--:--'."""
        now = self.now_fn()
        mono = self.mono_fn()
        candidates: list[datetime] = []
        for item in self.alarms:
            if item.kind == "fixed":
                occ = next_fixed_occurrence(item, now)
                if occ is not None:
                    candidates.append(occ)
            elif item.kind in ("countdown", "interval") and item.status == "running":
                rem = item.current_remaining(mono)
                candidates.append(now + timedelta(seconds=rem))
        if not candidates:
            return "--:--"
        earliest = min(candidates)
        return earliest.strftime("%H:%M")
