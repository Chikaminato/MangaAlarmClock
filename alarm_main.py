"""Entry point, single-instance IPC, tray controller, crash hook, and offscreen self-test for 黑白漫画风闹钟."""

from __future__ import annotations

import ctypes
import json
import os
import sys
import tempfile
import threading
import traceback
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

if getattr(sys, "frozen", False):
    APP_DIR = Path(sys.executable).resolve().parent
    RESOURCE_DIR = Path(getattr(sys, "_MEIPASS", APP_DIR))
else:
    APP_DIR = Path(__file__).resolve().parent
    RESOURCE_DIR = APP_DIR

ASSETS_DIR = RESOURCE_DIR / "assets"
DATA_PATH = APP_DIR / "alarms.json"
CRASH_LOG_PATH = APP_DIR / "crash_report.log"
LAUNCHER_VBS_PATH = APP_DIR / "start_silent.vbs"

MUTEX_NAME = "Local\\QuickAlarmDesktop_SingleInstance_v1"
IPC_NAME = "QuickAlarmDesktop_IPC_v1"
ERROR_ALREADY_EXISTS = 183


def _install_exception_hooks() -> None:
    from alarm_core import append_crash_log

    def handle_sys_exc(exc_type, exc_value, exc_tb) -> None:
        text = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        append_crash_log(CRASH_LOG_PATH, f"Uncaught exception:\n{text}")
        sys.__excepthook__(exc_type, exc_value, exc_tb)

    def handle_thread_exc(args: threading.ExceptHookArgs) -> None:
        text = "".join(traceback.format_exception(args.exc_type, args.exc_value, args.exc_traceback))
        append_crash_log(CRASH_LOG_PATH, f"Uncaught thread exception ({args.thread}):\n{text}")

    sys.excepthook = handle_sys_exc
    threading.excepthook = handle_thread_exc


def _acquire_single_instance_mutex() -> tuple[int | None, bool]:
    """Acquire Windows named mutex. Returns (handle_or_None, already_running)."""
    if sys.platform != "win32":
        return None, False
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_bool

    handle = kernel32.CreateMutexW(None, False, MUTEX_NAME)
    last_err = ctypes.get_last_error()
    if last_err == ERROR_ALREADY_EXISTS:
        # Immediately close duplicate handle and do not retain it.
        if handle:
            kernel32.CloseHandle(handle)
        return None, True
    return handle, False


def _release_mutex(handle) -> None:
    if handle and sys.platform == "win32":
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            kernel32.CloseHandle.restype = ctypes.c_bool
            kernel32.CloseHandle(handle)
        except Exception:
            pass


def _notify_existing_instance() -> bool:
    from PySide6.QtNetwork import QLocalSocket

    sock = QLocalSocket()
    sock.connectToServer(IPC_NAME)
    if sock.waitForConnected(800):
        sock.write(b"SHOW\n")
        sock.flush()
        sock.waitForBytesWritten(500)
        sock.disconnectFromServer()
        return True
    return False


class AlarmAppController:
    """Wires AlarmStore, AlarmMainWindow, AlarmAudioPlayer, AlarmToast, tray, and IPC."""

    def __init__(self, app, mutex_handle) -> None:
        from PySide6.QtCore import QTimer
        from PySide6.QtGui import QAction
        from PySide6.QtNetwork import QLocalServer
        from PySide6.QtWidgets import QMenu, QSystemTrayIcon

        from alarm_core import AlarmStore
        from alarm_ui import (
            DISPLAY_APP_NAME,
            AlarmAudioPlayer,
            AlarmMainWindow,
            AutoStartManager,
            build_unified_alarm_icon,
            load_unified_alarm_pixmap,
        )

        self.app = app
        self.mutex_handle = mutex_handle
        self._shutting_down = False
        self._toasts: dict[str, object] = {}

        self.store = AlarmStore(DATA_PATH, crash_log_path=CRASH_LOG_PATH)
        self.store.load()

        self.icon_pixmap = load_unified_alarm_pixmap(ASSETS_DIR, size=256)
        self.app_icon = build_unified_alarm_icon(ASSETS_DIR)
        self.app.setWindowIcon(self.app_icon)

        self.autostart = AutoStartManager(LAUNCHER_VBS_PATH)
        self.audio = AlarmAudioPlayer(APP_DIR, assets_dir=ASSETS_DIR, parent=self.app)
        self.audio.playback_changed.connect(self._on_audio_playback_changed)

        self.window = AlarmMainWindow(
            store=self.store,
            icon_pixmap=self.icon_pixmap,
            app_icon=self.app_icon,
            autostart_enabled=self.autostart.is_enabled(),
            on_ack_callback=self.acknowledge_alarm,
            assets_dir=ASSETS_DIR,
        )
        self.audio.audio_notice.connect(self.window.show_audio_notice)
        self.window.state_changed.connect(self._on_state_changed)
        self.window.config_changed.connect(self._on_config_changed)
        self.window.mute_toggled.connect(self.set_muted)
        self.window.autostart_toggled.connect(self.set_autostart)
        self.window.preview_requested.connect(self._on_preview_requested)
        self.window.ringtone_selected.connect(self._on_ringtone_selected)
        self.window.ringtone_reset_requested.connect(self._on_ringtone_reset)
        self.window.hidden_to_tray.connect(self._on_hidden_to_tray)

        # System tray setup
        self._last_tray_tooltip_ts = 0.0
        self._last_tray_tooltip_text = ""
        self.tray = QSystemTrayIcon(self.app_icon, self.app)
        self.tray.setToolTip(DISPLAY_APP_NAME)
        self.tray_menu = QMenu()
        self.action_show = QAction("显示/隐藏主面板", self.tray_menu)
        self.action_show.triggered.connect(self.toggle_main_window)

        self.quick_timer_menu = self.tray_menu.addMenu("⏱ 快速计时")
        for label, secs in (("15 分钟", 900), ("30 分钟", 1800), ("1 小时", 3600), ("2 小时", 7200)):
            qa = QAction(label, self.quick_timer_menu)
            qa.triggered.connect(lambda _=False, s=secs: self._quick_start_countdown(s))
            self.quick_timer_menu.addAction(qa)

        self.action_ack_all = QAction("关闭所有提醒", self.tray_menu)
        self.action_ack_all.setEnabled(self.store.has_waiting_ack())
        self.action_ack_all.triggered.connect(self.acknowledge_all_alarms)

        self.action_mute = QAction("静音", self.tray_menu)
        self.action_mute.setCheckable(True)
        self.action_mute.setChecked(self.store.config.audio_muted)
        self.action_mute.triggered.connect(self.set_muted)
        self.action_autostart = QAction("开机静默自启", self.tray_menu)
        self.action_autostart.setCheckable(True)
        self.action_autostart.setChecked(self.autostart.is_enabled())
        self.action_autostart.triggered.connect(self.set_autostart)
        self.action_quit = QAction("退出", self.tray_menu)
        self.action_quit.triggered.connect(self.quit_app)

        self.tray_menu.addAction(self.action_show)
        self.tray_menu.addAction(self.action_ack_all)
        self.tray_menu.addSeparator()
        self.tray_menu.addMenu(self.quick_timer_menu)
        self.tray_menu.addSeparator()
        self.tray_menu.addAction(self.action_mute)
        self.tray_menu.addAction(self.action_autostart)
        self.tray_menu.addSeparator()
        self.tray_menu.addAction(self.action_quit)
        self.tray.setContextMenu(self.tray_menu)
        self.tray.activated.connect(self._on_tray_activated)
        self.tray.show()
        self._update_tray_status(force=True)

        # Single-instance IPC server (only after holding mutex)
        QLocalServer.removeServer(IPC_NAME)
        self.ipc_server = QLocalServer(self.app)
        self.ipc_server.newConnection.connect(self._on_ipc_connection)
        self.ipc_server.listen(IPC_NAME)

        # Debounced save timer for high-frequency config updates (slider, window drag, steppers)
        self._save_timer = QTimer(self.app)
        self._save_timer.setSingleShot(True)
        self._save_timer.setInterval(400)
        self._save_timer.timeout.connect(self._flush_save)

        # Main tick timer (250ms for crisp countdowns, clock dial, and trigger detection)
        self.tick_timer = QTimer(self.app)
        self.tick_timer.setInterval(250)
        self.tick_timer.timeout.connect(self._on_tick)
        self.tick_timer.start()

        # Restore any waiting_ack toasts if loaded from disk
        for item in self.store.waiting_ack_alarms():
            self._spawn_toast(item)

        self.show_main_window()
        QTimer.singleShot(120, self.show_main_window)

    def _on_ipc_connection(self) -> None:
        while self.ipc_server.hasPendingConnections():
            sock = self.ipc_server.nextPendingConnection()
            if sock is None:
                continue
            sock.readyRead.connect(lambda s=sock: self._read_ipc_message(s))
            sock.disconnected.connect(sock.deleteLater)

    def _read_ipc_message(self, sock) -> None:
        data = bytes(sock.readAll())
        if b"SHOW" in data:
            self.show_main_window()

    def _on_tray_activated(self, reason) -> None:
        from PySide6.QtWidgets import QSystemTrayIcon

        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            self.toggle_main_window()
        elif reason == QSystemTrayIcon.ActivationReason.DoubleClick:
            # Windows fires Trigger before DoubleClick; DoubleClick only ensures visible to avoid flicker.
            self.show_main_window()

    def _on_hidden_to_tray(self) -> None:
        from PySide6.QtWidgets import QSystemTrayIcon

        from alarm_ui import DISPLAY_APP_NAME

        if not self.store.config.tray_hide_hint_shown:
            self.store.config.tray_hide_hint_shown = True
            self.tray.showMessage(
                DISPLAY_APP_NAME,
                "我躲在托盘里啦，点击托盘图标可重新打开。",
                QSystemTrayIcon.MessageIcon.Information,
                3000,
            )
            self._flush_save()

    def _quick_start_countdown(self, seconds: int) -> None:
        self.store.add_countdown(seconds, note="", is_interval=False, start_now=True)
        self.window.refresh_list()
        self.window.refresh_dial()
        self._update_tray_status(force=True)
        self._flush_save()

    def acknowledge_all_alarms(self) -> None:
        waiting = list(self.store.waiting_ack_alarms())
        if not waiting:
            return
        for item in waiting:
            self.store.acknowledge(item.id)
            self._dismiss_toast(item.id)
        if not self.store.has_waiting_ack():
            self.audio.stop()
        self._layout_toasts()
        self.window.refresh_list()
        self.window.refresh_dial()
        self._update_tray_status(force=True)
        self._flush_save()

    def _update_tray_status(self, force: bool = False) -> None:
        from alarm_core import format_dial_countdown
        from alarm_ui import DISPLAY_APP_NAME

        waiting_count = len(self.store.waiting_ack_alarms())
        self.action_ack_all.setEnabled(waiting_count > 0)

        mono = self.store.mono_fn()
        if not force and (mono - self._last_tray_tooltip_ts) < 1.0:
            return
        self._last_tray_tooltip_ts = mono

        if waiting_count > 0:
            tip = f"🔔 {waiting_count} 个提醒待确认"
        else:
            parts: list[str] = []
            nxt = self.store.next_alarm_hhmm()
            if nxt != "--:--":
                parts.append(f"下个闹铃 {nxt}")
            rem = self.store.nearest_countdown_remaining()
            if rem is not None:
                parts.append(f"计时 {format_dial_countdown(rem)}")
            tip = " · ".join(parts) if parts else DISPLAY_APP_NAME

        if tip != self._last_tray_tooltip_text:
            self._last_tray_tooltip_text = tip
            self.tray.setToolTip(tip)

    def show_main_window(self) -> None:
        from PySide6.QtCore import Qt

        self.window.setWindowState(
            (self.window.windowState() & ~Qt.WindowState.WindowMinimized)
            | Qt.WindowState.WindowActive
        )
        self.window.showNormal()
        if sys.platform == "win32":
            try:
                hwnd = int(self.window.winId())
                if hwnd:
                    user32 = ctypes.WinDLL("user32", use_last_error=True)
                    user32.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
                    user32.ShowWindow.restype = ctypes.c_bool
                    user32.IsIconic.argtypes = [ctypes.c_void_p]
                    user32.IsIconic.restype = ctypes.c_bool
                    user32.SetForegroundWindow.argtypes = [ctypes.c_void_p]
                    user32.SetForegroundWindow.restype = ctypes.c_bool
                    # Override wscript.exe's SW_HIDE startup flag so the main window opens visibly.
                    sw_cmd = 9 if user32.IsIconic(hwnd) else 1  # SW_RESTORE : SW_SHOWNORMAL
                    user32.ShowWindow(hwnd, sw_cmd)
                    user32.SetForegroundWindow(hwnd)
            except Exception:
                pass
        self.window.raise_()
        self.window.activateWindow()

    def toggle_main_window(self) -> None:
        if self.window.isVisible() and not self.window.isMinimized():
            self.window.hide()
        else:
            self.show_main_window()

    def set_muted(self, muted: bool) -> None:
        muted = bool(muted)
        self.store.config.audio_muted = muted
        self.audio.apply_volume(self.store.config.audio_volume, muted)
        if muted and self.audio.is_playing:
            self.audio.stop()
        self.action_mute.setChecked(muted)
        self.window.sync_audio_controls()
        self._flush_save()

    def set_autostart(self, enabled: bool) -> None:
        enabled = bool(enabled)
        self.autostart.set_enabled(enabled)
        actual = self.autostart.is_enabled()
        self.action_autostart.setChecked(actual)
        self.window.sync_autostart_checkbox(actual)

    def _schedule_save(self) -> None:
        self._save_timer.start()

    def _flush_save(self) -> None:
        if self._save_timer.isActive():
            self._save_timer.stop()
        self.store.save()

    def _on_config_changed(self) -> None:
        self.audio.apply_volume(self.store.config.audio_volume, self.store.config.audio_muted)
        self._schedule_save()

    def _on_state_changed(self) -> None:
        self._sync_toasts_with_store()
        self._update_tray_status(force=True)
        self._flush_save()

    def _dismiss_toast(self, alarm_id: str) -> None:
        toast = self._toasts.pop(alarm_id, None)
        if toast is None:
            return
        try:
            toast.closed_signal.disconnect(self._on_toast_closed)
        except Exception:
            pass
        toast.close()

    def _sync_toasts_with_store(self) -> None:
        """Close orphan toasts (alarm deleted / edited / no longer waiting_ack) and stop a stale ring."""
        waiting_ids = {a.id for a in self.store.waiting_ack_alarms()}
        stale_ids = [aid for aid in self._toasts if aid not in waiting_ids]
        for aid in stale_ids:
            self._dismiss_toast(aid)
        if not waiting_ids and self.audio.is_alarm_ringing:
            self.audio.stop()
        if stale_ids:
            self._layout_toasts()

    def _on_preview_requested(self, start: bool) -> None:
        if start:
            self.window.clear_audio_notice()
            self.audio.play(self.store.config, preview=True)
        else:
            self.audio.stop()

    def _on_ringtone_selected(self, file_path: str) -> None:
        self.audio.stop()
        self.store.config.alarm_sound_mode = "custom"
        self.store.config.custom_alarm_path = str(file_path).strip()
        self.window.clear_audio_notice()
        self.window.sync_audio_controls()
        self._flush_save()
        self.audio.play(self.store.config, preview=True)

    def _on_ringtone_reset(self) -> None:
        self.audio.stop()
        self.store.config.alarm_sound_mode = "default"
        self.store.config.custom_alarm_path = ""
        self.window.clear_audio_notice()
        self.window.sync_audio_controls()
        self._flush_save()

    def _on_audio_playback_changed(self, playing: bool) -> None:
        self.window.set_preview_playing(playing)

    def _on_tick(self) -> None:
        if self._shutting_down:
            return
        newly_triggered = self.store.tick()
        if newly_triggered:
            self.window.refresh_list()
            for item in newly_triggered:
                self._spawn_toast(item)
            if not self.store.config.audio_muted:
                self.audio.play(self.store.config, preview=False)
            self._update_tray_status(force=True)
            self._flush_save()
        else:
            self.window.refresh_live_rows()
            self._update_tray_status(force=False)
        self.window.refresh_dial()

    def _spawn_toast(self, item) -> None:
        from alarm_ui import AlarmToast

        if item.id in self._toasts:
            return
        toast = AlarmToast(
            alarm_id=item.id,
            source_label=item.source_label(),
            trigger_time=item.triggered_at or datetime.now().strftime("%H:%M:%S"),
            message=item.display_message(),
            icon_pixmap=self.icon_pixmap,
            on_ack=self.acknowledge_alarm,
        )
        toast.closed_signal.connect(self._on_toast_closed)
        self._toasts[item.id] = toast
        toast.show()
        self._layout_toasts()

    def _on_toast_closed(self, alarm_id: str) -> None:
        self._toasts.pop(alarm_id, None)
        self._layout_toasts()

    def _layout_toasts(self) -> None:
        screen = self.app.primaryScreen()
        if screen is None:
            return
        avail = screen.availableGeometry()
        margin_right = 14
        margin_bottom = 14
        gap = 8
        y_cursor = avail.bottom() - margin_bottom
        for toast in list(self._toasts.values()):
            toast.adjustSize()
            tw = toast.width()
            th = toast.height()
            x = avail.right() - tw - margin_right
            y = y_cursor - th
            toast.move(x, max(avail.top() + 8, y))
            y_cursor = y - gap

    def acknowledge_alarm(self, alarm_id: str) -> None:
        self.store.acknowledge(alarm_id)
        if not self.store.has_waiting_ack():
            self.audio.stop()
        self._dismiss_toast(alarm_id)
        self._layout_toasts()
        self.window.refresh_list()
        self.window.refresh_dial()
        self._update_tray_status(force=True)
        self._flush_save()

    def quit_app(self) -> None:
        if self._shutting_down:
            return
        self._shutting_down = True
        try:
            self.tick_timer.stop()
            if self._save_timer.isActive():
                self._save_timer.stop()
            self.audio.stop()
            self.ipc_server.close()
            for toast in list(self._toasts.values()):
                try:
                    toast.closed_signal.disconnect(self._on_toast_closed)
                except Exception:
                    pass
                toast.close()
            self._toasts.clear()
            self.tray.hide()
            self.window.prepare_quit()
            self.window.close()
            if not self.store.corrupt_guard:
                self.store.save()
        finally:
            _release_mutex(self.mutex_handle)
            self.mutex_handle = None
            self.app.quit()


# ---------------------------------------------------------------------------
# Offscreen self-test suite (--self-test)
# ---------------------------------------------------------------------------
def run_self_test() -> int:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"

    import shiboken6
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QColor, QImage, QPainter, QPen
    from PySide6.QtWidgets import QApplication, QPushButton

    from alarm_core import APP_VERSION, AlarmStore, AppConfig, default_message_for_alarm
    from alarm_ui import (
        AlarmAudioPlayer,
        AlarmToast,
        ComicClockDialWidget,
        flood_fill_outer_white_to_transparent,
        render_vector_alarm_pixmap,
    )

    app = QApplication.instance() or QApplication(["MangaAlarmClock-selftest"])
    print(f"=== Self-test ({APP_VERSION}) ===")
    results: list[tuple[str, bool, str]] = []

    def check(name: str, fn) -> None:
        try:
            fn()
            results.append((name, True, ""))
            print(f"[PASS] {name}")
        except Exception as exc:
            tb = traceback.extract_tb(exc.__traceback__)
            loc = f" (line {tb[-1].lineno})" if tb else ""
            results.append((name, False, f"{type(exc).__name__}{loc}: {exc}"))
            print(f"[FAIL] {name}: {type(exc).__name__}{loc}: {exc}")

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)

        # 1. Default & custom reminder copy rules
        def test_copy_rules() -> None:
            default_msg = "\u65f6\u95f4\u5230\u4e86(\u0e51\u2022\u0300\u3142\u2022\u0301)\u0648\u2727"
            assert default_message_for_alarm("countdown", 3600, "") == default_msg
            assert default_message_for_alarm("countdown", 900, "") == default_msg
            assert default_message_for_alarm("interval", 5400, "") == default_msg
            assert default_message_for_alarm("countdown", 45, "   ") == default_msg
            assert default_message_for_alarm("countdown", 3600, "喝水") == "喝水"
            assert default_message_for_alarm("fixed", 0, "") == default_msg
            assert default_message_for_alarm("fixed", 0, "开会") == "开会"

        check("1. 默认与自定义备注解析", test_copy_rules)

        # 2. Concurrent countdowns, progress, pause/resume, reset, restart persistence
        def test_countdown_lifecycle() -> None:
            now_val = [datetime(2026, 12, 23, 10, 0, 0)]
            mono_val = [100.0]
            p = tmp / "t2_alarms.json"
            store = AlarmStore(p, now_fn=lambda: now_val[0], mono_fn=lambda: mono_val[0])
            a1 = store.add_countdown(100, note="任务A", start_now=True)
            a2 = store.add_countdown(200, note="任务B", start_now=True)

            mono_val[0] = 125.0
            store.tick()
            assert abs(a1.current_remaining(mono_val[0]) - 75.0) < 1e-6
            assert abs(a1.progress(mono_val[0]) - 0.25) < 1e-6
            assert abs(a2.current_remaining(mono_val[0]) - 175.0) < 1e-6

            store.toggle_pause(a1.id)
            assert a1.status == "paused"
            mono_val[0] = 140.0
            assert abs(a1.current_remaining(mono_val[0]) - 75.0) < 1e-6

            store.toggle_pause(a1.id)
            assert a1.status == "running"
            mono_val[0] = 150.0
            store.tick()
            assert abs(a1.current_remaining(mono_val[0]) - 65.0) < 1e-6

            assert store.save() is True
            reloaded = AlarmStore(p, now_fn=lambda: now_val[0], mono_fn=lambda: 500.0)
            assert reloaded.load() is True
            ra1 = reloaded.get(a1.id)
            assert ra1 is not None and ra1.status == "paused"
            assert abs(ra1.remaining_sec - 65.0) < 0.01

            reloaded.reset_item(a1.id)
            assert ra1.status == "paused" and ra1.remaining_sec == 100.0

        check("2. 倒计时并发/进度/暂停继续/重置/重启恢复为暂停态", test_countdown_lifecycle)

        # 3. Interval countdown only recalculates after clicking '知道了'
        def test_interval_ack_recalc() -> None:
            now_val = [datetime(2026, 12, 23, 10, 0, 0)]
            mono_val = [0.0]
            store = AlarmStore(tmp / "t3.json", now_fn=lambda: now_val[0], mono_fn=lambda: mono_val[0])
            iv = store.add_countdown(7200, note="起来活动", is_interval=True, start_now=True)
            mono_val[0] = 7200.0
            trig = store.tick()
            assert len(trig) == 1 and trig[0].id == iv.id
            assert iv.status == "waiting_ack"

            mono_val[0] = 7500.0
            trig2 = store.tick()
            assert len(trig2) == 0
            assert iv.status == "waiting_ack" and iv.end_mono is None

            store.acknowledge(iv.id)
            assert iv.status == "running"
            assert iv.end_mono == 14700.0

        check("3. 循环间隔倒计时点完「知道了」再重算", test_interval_ack_recalc)

        # 4. One-shot countdown & once fixed alarm -> completed (kept), restartable, batch delete
        def test_completed_and_batch_delete() -> None:
            now_val = [datetime(2026, 12, 23, 8, 0, 0)]
            mono_val = [0.0]
            store = AlarmStore(tmp / "t4.json", now_fn=lambda: now_val[0], mono_fn=lambda: mono_val[0])
            cd = store.add_countdown(10, note="泡茶", start_now=True)
            fx = store.add_fixed(8, 0, note="吃早饭", repeat_rule="once")
            keep = store.add_countdown(600, note="保留项", start_now=True)

            mono_val[0] = 10.0
            store.tick()
            assert cd.status == "waiting_ack" and fx.status == "waiting_ack"
            store.acknowledge(cd.id)
            store.acknowledge(fx.id)
            assert cd.status == "completed" and fx.status == "completed"
            assert store.get(cd.id) is not None and store.get(fx.id) is not None

            store.restart(cd.id)
            assert cd.status == "running" and cd.end_mono == 20.0
            store.restart(fx.id)
            assert fx.status == "running" and fx.enabled is True and fx.last_triggered_date is None

            deleted = store.delete_alarms([cd.id])
            assert deleted == 1
            assert store.get(cd.id) is None
            assert store.get(fx.id) is not None and store.get(keep.id) is not None

        check("4. 一次性倒计时/仅一次闹钟完成保留/重开/批量删除", test_completed_and_batch_delete)

        # 5. Fixed alarm repeat rules, dedup, edit clears dedup, midnight rollover, >60s window
        def test_fixed_repeat_rules() -> None:
            # 2026-12-23 is Wednesday (weekday == 2)
            now_val = [datetime(2026, 12, 23, 9, 0, 10)]
            mono_val = [0.0]
            store = AlarmStore(tmp / "t5.json", now_fn=lambda: now_val[0], mono_fn=lambda: mono_val[0])
            a_daily = store.add_fixed(9, 0, note="每日", repeat_rule="daily")
            a_work = store.add_fixed(9, 0, note="工作日", repeat_rule="weekdays")
            a_end = store.add_fixed(9, 0, note="周末", repeat_rule="weekends")
            a_cust = store.add_fixed(9, 0, note="周三周日", repeat_rule="custom", custom_days=[2, 6])
            a_late = store.add_fixed(8, 58, note="逾期不响", repeat_rule="daily")

            trig = {a.id for a in store.tick()}
            assert trig == {a_daily.id, a_work.id, a_cust.id}
            assert a_end.id not in trig and a_late.id not in trig

            # Acknowledge repeating alarms keeps them armed
            for aid in (a_daily.id, a_work.id, a_cust.id):
                store.acknowledge(aid)
            assert a_daily.enabled is True and a_daily.status == "running"

            # Same-day dedup prevents re-trigger
            assert store.tick() == []

            # Editing time clears dedup
            store.update_fixed(a_daily.id, 9, 0, note="每日改", repeat_rule="daily")
            assert a_daily.last_triggered_date is None
            trig2 = {a.id for a in store.tick()}
            assert a_daily.id in trig2
            store.acknowledge(a_daily.id)

            # Midnight rollover -> Thursday (weekday == 3)
            now_val[0] = datetime(2026, 12, 24, 0, 0, 5)
            store.tick()
            assert a_daily.last_triggered_date is None
            assert a_work.last_triggered_date is None
            assert a_cust.last_triggered_date is None

            now_val[0] = datetime(2026, 12, 24, 9, 0, 5)
            trig_thu = {a.id for a in store.tick()}
            assert trig_thu == {a_daily.id, a_work.id}
            for aid in trig_thu:
                store.acknowledge(aid)

            # Saturday (weekday == 5) triggers weekends + daily only
            now_val[0] = datetime(2026, 12, 26, 9, 0, 5)
            trig_sat = {a.id for a in store.tick()}
            assert trig_sat == {a_daily.id, a_end.id}
            for aid in trig_sat:
                store.acknowledge(aid)

            # >60s overdue window does not burst
            now_val[0] = datetime(2026, 12, 27, 9, 1, 5)
            assert store.tick() == []

        check("5. 定点闹钟重复规则/当天去重/编辑解除/跨午夜/逾期60s不响", test_fixed_repeat_rules)

        # 6. Atomic JSON write, failed os.replace preserves original, corrupt JSON .bak guard
        def test_json_safety() -> None:
            p = tmp / "t6.json"
            crash_p = tmp / "t6_crash.log"
            store = AlarmStore(p, crash_log_path=crash_p)
            store.add_countdown(120, note="原始数据")
            assert store.save() is True
            original = p.read_text(encoding="utf-8")

            store.add_countdown(300, note="写入失败项")
            with patch("alarm_core.os.replace", side_effect=PermissionError("locked")):
                assert store.save() is False
            assert p.read_text(encoding="utf-8") == original
            assert not p.with_name("t6.json.tmp").exists()

            # Corrupt JSON triggers .bak and corrupt_guard blocks silent overwrite
            p.write_text("{broken json!!!", encoding="utf-8")
            corrupt_store = AlarmStore(p, crash_log_path=crash_p)
            assert corrupt_store.load() is False
            assert corrupt_store.corrupt_guard is True
            assert corrupt_store.backup_path is not None and corrupt_store.backup_path.exists()
            assert corrupt_store.save() is False
            assert p.read_text(encoding="utf-8") == "{broken json!!!"
            assert crash_p.exists()

        check("6. JSON原子写入/replace失败保原文件/损坏备份保护不覆写", test_json_safety)

        # 7. Audio config parsing & missing MP3 fallback to built-in WAV
        def test_audio_fallback() -> None:
            cfg = AppConfig.from_dict(
                {
                    "audio_file": "assets/non_existent_ringtone.mp3",
                    "audio_start_sec": 0.5,
                    "audio_end_sec": 16.0,
                    "audio_loop": False,
                    "audio_volume": 120,
                    "audio_muted": False,
                }
            )
            assert cfg.audio_volume == 100
            player = AlarmAudioPlayer(tmp)
            ok = player.play(cfg, preview=True)
            assert ok is True
            assert player.used_fallback is True
            assert player.last_backend == "wav"
            player.stop()
            assert not player.is_playing

        check("7. 音频配置解析与缺文件回退内置WAV", test_audio_fallback)

        # 8. BFS outer-white removal preserving enclosed white interior
        def test_icon_bfs() -> None:
            img = QImage(64, 64, QImage.Format.Format_RGBA8888)
            img.fill(QColor(255, 255, 255, 255))
            painter = QPainter(img)
            painter.setPen(QPen(QColor(17, 17, 17, 255), 4))
            painter.setBrush(QColor(255, 255, 255, 255))
            painter.drawRect(16, 16, 32, 32)
            painter.end()

            out = flood_fill_outer_white_to_transparent(img, threshold=245)
            # Corner must be transparent
            assert out.pixelColor(2, 2).alpha() == 0
            # Border ink stays opaque
            assert out.pixelColor(16, 32).alpha() == 255
            # Enclosed interior remains opaque pure white
            inner = out.pixelColor(32, 32)
            assert inner.alpha() == 255 and inner.red() == 255 and inner.green() == 255 and inner.blue() == 255

        check("8. 图标外围纯白转透明BFS与封闭内部纯白保留", test_icon_bfs)

        # 9. Offscreen Qt widgets: dial grab(), toast single button, WA_DeleteOnClose, _acted guard, timer stopped
        def test_offscreen_widgets() -> None:
            dial = ComicClockDialWidget()
            dial.resize(400, 172)
            dial.set_state(datetime(2026, 12, 23, 18, 30), "20:00", 545.0, ringing=True, muted=False)
            pm = dial.grab()
            assert not pm.isNull() and pm.width() > 0 and pm.height() > 0
            dial.stop_timers()
            assert not dial._anim_timer.isActive()
            dial.deleteLater()

            calls: list[str] = []
            toast = AlarmToast(
                alarm_id="demo-1",
                source_label="倒计时",
                trigger_time="18:30:00",
                message="1小时计时结束啦！",
                icon_pixmap=render_vector_alarm_pixmap(64),
                on_ack=lambda aid: calls.append(aid),
            )
            btns = toast.findChildren(QPushButton)
            assert len(btns) == 1 and btns[0].text() == "知道了"
            assert toast.testAttribute(Qt.WidgetAttribute.WA_DeleteOnClose) is True

            toast.show()
            app.processEvents()
            # Double-click reentrancy guard: clicking twice invokes callback only once
            btns[0].click()
            toast._on_ack_clicked()
            assert calls == ["demo-1"]
            assert not toast._anim_timer.isActive()
            app.processEvents()
            assert shiboken6.isValid(toast) is False

        check("9. 离屏控件渲染/气泡单按钮/WA_DeleteOnClose/防双击重入/停定时器", test_offscreen_widgets)

    failed = [r for r in results if not r[1]]
    print(f"\nSelf-test ({APP_VERSION}) summary: {len(results) - len(failed)}/{len(results)} passed.")
    return 0 if not failed else 1


def _set_windows_app_id() -> None:
    """Set explicit AppUserModelID before QApplication so Windows taskbar uses our icon."""
    if sys.platform != "win32":
        return
    try:
        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        shell32.SetCurrentProcessExplicitAppUserModelID.argtypes = [ctypes.c_wchar_p]
        shell32.SetCurrentProcessExplicitAppUserModelID.restype = ctypes.c_long
        shell32.SetCurrentProcessExplicitAppUserModelID("QuickAlarmDesktop.Timer.v1")
    except Exception:
        pass


def main() -> int:
    if "--self-test" in sys.argv:
        return run_self_test()

    _install_exception_hooks()

    mutex_handle, already_running = _acquire_single_instance_mutex()
    if already_running:
        from PySide6.QtCore import QCoreApplication

        _ = QCoreApplication(sys.argv)
        _notify_existing_instance()
        return 0

    _set_windows_app_id()

    from PySide6.QtWidgets import QApplication

    from alarm_ui import DISPLAY_APP_NAME, build_unified_alarm_icon

    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    app.setApplicationName(DISPLAY_APP_NAME)
    app.setApplicationDisplayName(DISPLAY_APP_NAME)
    app.setWindowIcon(build_unified_alarm_icon(ASSETS_DIR))

    controller = AlarmAppController(app, mutex_handle)
    app.aboutToQuit.connect(controller.quit_app)
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
