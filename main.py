from __future__ import annotations

import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass, asdict, replace
from pathlib import Path
from typing import Any

import requests
import websocket

from PySide6.QtCore import (
    Qt,
    QObject,
    Signal,
    Slot,
    QThread,
    QTimer,
    QRect,
    QPoint,
    QEasingCurve,
    QPropertyAnimation,
    QUrl,
)
from PySide6.QtNetwork import (
    QNetworkAccessManager,
    QNetworkRequest,
)
from PySide6.QtGui import (
    QColor,
    QCursor,
    QPainter,
    QPen,
    QPixmap,
)
from PySide6.QtWidgets import (
    QApplication,
    QWidget,
    QLabel,
    QPushButton,
    QHBoxLayout,
    QVBoxLayout,
    QFrame,
    QSlider,
    QMenu,
    QColorDialog,
    QSpinBox,
    QDoubleSpinBox,
    QCheckBox,
    QDialog,
    QFormLayout,
    QDialogButtonBox,
    QMessageBox,
)


APP_NAME = "Yandex Dynamic Island"
CONFIG_PATH = Path(os.getenv("APPDATA") or Path.home() / ".config") / "YandexDynamicIsland" / "settings.json"
CDP_PORT = 9222
CDP_LIST_URL = f"http://127.0.0.1:{CDP_PORT}/json/list"


# ============================================================
# DATA MODELS
# ============================================================

@dataclass
class Track:
    title: str = ""
    artist: str = ""
    cover: str = ""
    duration: float = 0.0
    position: float = 0.0
    is_playing: bool = False
    track_id: str = ""

    def normalized(self) -> "Track":
        return Track(
            title=self.title.strip() or "Нет композиции",
            artist=self.artist.strip() or "Неизвестный исполнитель",
            cover=self.cover.strip(),
            duration=max(0.0, float(self.duration or 0)),
            position=max(0.0, float(self.position or 0)),
            is_playing=bool(self.is_playing),
            track_id=str(self.track_id or ""),
        )


@dataclass
class Settings:
    background_color: str = "#101116"
    main_text_color: str = "#FFFFFF"
    title_color: str = "#FFFFFF"
    artist_color: str = "#A8ACB8"
    lyrics_color: str = "#FFFFFF"
    outline_color: str = "#2B2E38"
    opacity: float = 0.94
    island_width: int = 500
    glow_enabled: bool = True
    always_on_top: bool = True

    @classmethod
    def load(cls) -> "Settings":
        try:
            if CONFIG_PATH.exists():
                data = json.loads(CONFIG_PATH.read_text("utf-8"))
                values = asdict(cls())
                values.update(data)
                return cls(**values)
        except Exception:
            pass
        return cls()

    def save(self) -> None:
        CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        CONFIG_PATH.write_text(
            json.dumps(asdict(self), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )


@dataclass
class LyricLine:
    timestamp: float
    text: str


# ============================================================
# HELPERS
# ============================================================

def safe_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except Exception:
        return default


def parse_lyrics(text: str) -> list[LyricLine]:
    result: list[LyricLine] = []

    if not text:
        return result

    pattern = re.compile(r"\[(\d{1,2}):(\d{2})(?:\.(\d{1,3}))?\]")

    for raw_line in text.splitlines():
        line = raw_line.strip()
        stamps = list(pattern.finditer(line))
        if not stamps:
            continue

        lyric_text = line[stamps[-1].end():].strip()

        for match in stamps:
            minutes = int(match.group(1))
            seconds = int(match.group(2))
            fraction = match.group(3) or "0"

            if len(fraction) == 1:
                milliseconds = int(fraction) * 100
            elif len(fraction) == 2:
                milliseconds = int(fraction) * 10
            else:
                milliseconds = int(fraction[:3])

            result.append(
                LyricLine(
                    timestamp=minutes * 60 + seconds + milliseconds / 1000,
                    text=lyric_text,
                )
            )

    result.sort(key=lambda item: item.timestamp)
    return result


def format_time(seconds: float) -> str:
    seconds = max(0, int(seconds))
    minutes, seconds = divmod(seconds, 60)
    return f"{minutes}:{seconds:02d}"


def default_cover(size: int = 58) -> QPixmap:
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.GlobalColor.transparent)

    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)

    gradient_color_1 = QColor("#6D5DFB")
    gradient_color_2 = QColor("#E95EAA")

    painter.setBrush(gradient_color_1)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.drawRoundedRect(0, 0, size, size, 17, 17)

    painter.setBrush(gradient_color_2)
    painter.drawEllipse(size // 3, -size // 5, size, size)

    painter.setPen(QPen(QColor(255, 255, 255, 210), 2))
    painter.drawEllipse(size // 3, size // 3, size // 3, size // 3)

    painter.end()
    return pixmap


# ============================================================
# CDP CLIENT
# ============================================================

class CDPClient:
    def __init__(self) -> None:
        self.ws = None
        self.message_id = 0
        self.lock = threading.Lock()

    def find_target(self) -> str | None:
        try:
            request = urllib.request.Request(CDP_LIST_URL, method="GET")
            with urllib.request.urlopen(request, timeout=2) as response:
                targets = json.loads(response.read().decode("utf-8"))

            candidates = []

            for target in targets:
                target_type = target.get("type", "")
                target_url = target.get("url", "")
                title = target.get("title", "")

                if target_type != "page":
                    continue

                score = 0

                if target_url.startswith("music-application://"):
                    score += 100

                if "Яндекс Музыка" in title:
                    score += 50

                if target.get("webSocketDebuggerUrl"):
                    score += 10

                candidates.append((score, target))

            if not candidates:
                return None

            candidates.sort(key=lambda item: item[0], reverse=True)
            return candidates[0][1].get("webSocketDebuggerUrl")

        except Exception:
            return None

    def connect(self) -> bool:
        self.close()

        websocket_url = self.find_target()

        if not websocket_url:
            return False

        try:
            self.ws = websocket.create_connection(
                websocket_url,
                timeout=3,
                enable_multithread=True,
            )
            self.ws.settimeout(3)

            self.call("Runtime.enable")
            self.call("Page.enable")
            self.call("DOM.enable")

            return True

        except Exception:
            self.close()
            return False

    def close(self) -> None:
        try:
            if self.ws:
                self.ws.close()
        except Exception:
            pass
        finally:
            self.ws = None

    def call(self, method: str, params: dict | None = None) -> dict:
        if not self.ws:
            raise ConnectionError("CDP WebSocket is not connected")

        with self.lock:
            self.message_id += 1
            current_id = self.message_id

            payload = {
                "id": current_id,
                "method": method,
                "params": params or {},
            }

            self.ws.send(json.dumps(payload))

            deadline = time.time() + 3

            while time.time() < deadline:
                raw = self.ws.recv()
                message = json.loads(raw)

                if message.get("id") == current_id:
                    return message

        raise TimeoutError(f"CDP response timeout: {method}")

    def evaluate(self, expression: str) -> Any:
        response = self.call(
            "Runtime.evaluate",
            {
                "expression": expression,
                "returnByValue": True,
                "awaitPromise": True,
            },
        )

        result = response.get("result", {}).get("result", {})
        return result.get("value")

    def click(self, selectors: list[str]) -> bool:
        selector_json = json.dumps(selectors, ensure_ascii=False)

        expression = f"""
        (() => {{
            const selectors = {selector_json};

            for (const selector of selectors) {{
                const element = document.querySelector(selector);

                if (element) {{
                    element.click();
                    return true;
                }}
            }}

            return false;
        }})()
        """

        try:
            return bool(self.evaluate(expression))
        except Exception:
            return False


# ============================================================
# PLAYER WORKER
# ============================================================

class PlayerWorker(QObject):
    track_changed = Signal(object)
    connection_changed = Signal(bool, str)
    worker_error = Signal(str)

    def __init__(self) -> None:
        super().__init__()
        self.client = CDPClient()
        self.running = True
        self.commands: queue.Queue[str] = queue.Queue()
        self.last_signature = ""

    @Slot()
    def run(self) -> None:
        while self.running:
            try:
                self.process_commands()

                if not self.client.ws:
                    connected = self.client.connect()

                    if connected:
                        self.connection_changed.emit(
                            True,
                            "Подключено к Яндекс Музыке",
                        )
                    else:
                        self.connection_changed.emit(
                            False,
                            "Ожидание Яндекс Музыки",
                        )
                        time.sleep(2)
                        continue

                track = self.read_track()

                if track:
                    signature = json.dumps(asdict(track), ensure_ascii=False)

                    if signature != self.last_signature:
                        self.last_signature = signature
                        self.track_changed.emit(track)

                time.sleep(0.8)

            except Exception as error:
                self.client.close()
                self.connection_changed.emit(
                    False,
                    "Соединение с Яндекс Музыкой потеряно",
                )
                self.worker_error.emit(str(error))
                time.sleep(2)

    def process_commands(self) -> None:
        while True:
            try:
                command = self.commands.get_nowait()
            except queue.Empty:
                return

            if command == "play_pause":
                self.client.click(
                    [
                        '[aria-label*="Пауза"]',
                        '[aria-label*="Воспроизвести"]',
                        '[title*="Пауза"]',
                        '[title*="Воспроизвести"]',
                        'button[data-testid*="play"]',
                        'button[data-testid*="pause"]',
                    ]
                )

            elif command == "next":
                self.client.click(
                    [
                        '[aria-label*="Следующ"]',
                        '[title*="Следующ"]',
                        'button[data-testid*="next"]',
                    ]
                )

            elif command == "previous":
                self.client.click(
                    [
                        '[aria-label*="Предыдущ"]',
                        '[title*="Предыдущ"]',
                        'button[data-testid*="prev"]',
                    ]
                )

    def send_command(self, command: str) -> None:
        self.commands.put(command)

    def read_track(self) -> Track | None:
        expression = r"""
        (() => {
            const clean = value => (value || "").replace(/\s+/g, " ").trim();

            const firstText = selectors => {
                for (const selector of selectors) {
                    const element = document.querySelector(selector);
                    if (element) {
                        const value = clean(
                            element.innerText ||
                            element.textContent ||
                            element.getAttribute("aria-label") ||
                            ""
                        );
                        if (value) return value;
                    }
                }
                return "";
            };

            const firstAttribute = (selectors, attribute) => {
                for (const selector of selectors) {
                    const element = document.querySelector(selector);
                    if (element) {
                        const value = element.getAttribute(attribute);
                        if (value) return value;
                    }
                }
                return "";
            };

            const audio = document.querySelector("audio, video");

            const title = firstText([
                '[data-testid="track-title"]',
                '[data-testid*="track-title"]',
                '[class*="track-title"]',
                '[class*="TrackTitle"]',
                '[class*="title"]',
                '[class*="Title"]',
                '[aria-label*="Название"]'
            ]);

            const artist = firstText([
                '[data-testid="track-artist"]',
                '[data-testid*="track-artist"]',
                '[class*="track-artist"]',
                '[class*="TrackArtist"]',
                '[class*="artist"]',
                '[class*="Artist"]',
                '[aria-label*="Исполнитель"]'
            ]);

            const cover = firstAttribute([
                '[data-testid="track-cover"] img',
                '[data-testid*="cover"] img',
                '[class*="track-cover"] img',
                '[class*="TrackCover"] img',
                'img[src*="avatars"]',
                'img[src*="music"]',
                'img'
            ], "src");

            const bodyText = clean(document.body.innerText || "");
            const isPlaying =
                !!audio &&
                !audio.paused &&
                !audio.ended;

            let mediaTitle = "";
            let mediaArtist = "";
            let mediaArtwork = "";

            try {
                if (navigator.mediaSession && navigator.mediaSession.metadata) {
                    mediaTitle = navigator.mediaSession.metadata.title || "";
                    mediaArtist = navigator.mediaSession.metadata.artist || "";

                    const artwork = navigator.mediaSession.metadata.artwork;
                    if (artwork && artwork.length) {
                        mediaArtwork = artwork[artwork.length - 1].src || "";
                    }
                }
            } catch (e) {}

            return {
                title: title || mediaTitle,
                artist: artist || mediaArtist,
                cover: cover || mediaArtwork,
                duration: audio ? audio.duration : 0,
                position: audio ? audio.currentTime : 0,
                is_playing: isPlaying,
                track_id: ""
            };
        })()
        """

        data = self.client.evaluate(expression)

        if not isinstance(data, dict):
            return None

        track = Track(
            title=str(data.get("title", "")),
            artist=str(data.get("artist", "")),
            cover=str(data.get("cover", "")),
            duration=safe_float(data.get("duration")),
            position=safe_float(data.get("position")),
            is_playing=bool(data.get("is_playing")),
            track_id=str(data.get("track_id", "")),
        )

        return track.normalized()

    def stop(self) -> None:
        self.running = False
        self.client.close()


# ============================================================
# LYRICS WORKER
# ============================================================

class LyricsWorker(QObject):
    lyrics_ready = Signal(str, object)
    lyrics_failed = Signal(str)

    def __init__(self) -> None:
        super().__init__()
        self.current_key = ""

    @Slot(str, str)
    def find_lyrics(self, title: str, artist: str) -> None:
        key = f"{artist}|{title}".lower()

        if key == self.current_key:
            return

        self.current_key = key

        try:
            response = requests.get(
                "https://lrclib.net/api/get",
                params={
                    "track_name": title,
                    "artist_name": artist,
                },
                timeout=8,
                headers={
                    "User-Agent": "YandexDynamicIsland/1.0",
                },
            )

            if response.status_code != 200:
                self.lyrics_failed.emit("Текст не найден")
                return

            data = response.json()
            synced = data.get("syncedLyrics") or ""

            if not synced:
                self.lyrics_failed.emit("Синхронизированный текст отсутствует")
                return

            parsed = parse_lyrics(synced)

            if not parsed:
                self.lyrics_failed.emit("Не удалось разобрать текст")
                return

            self.lyrics_ready.emit(key, parsed)

        except Exception as error:
            self.lyrics_failed.emit(str(error))


# ============================================================
# SETTINGS DIALOG
# ============================================================

class SettingsDialog(QDialog):
    def __init__(self, settings: Settings, parent: QWidget | None = None) -> None:
        super().__init__(parent)

        self.settings = settings
        self.setWindowTitle("Настройки Dynamic Island")
        self.setModal(True)
        self.setMinimumWidth(360)

        self.background_button = QPushButton()
        self.title_button = QPushButton()
        self.artist_button = QPushButton()
        self.lyrics_button = QPushButton()
        self.outline_button = QPushButton()

        self.opacity_spin = QDoubleSpinBox()
        self.opacity_spin.setRange(0.35, 1.0)
        self.opacity_spin.setSingleStep(0.01)
        self.opacity_spin.setValue(settings.opacity)

        self.width_spin = QSpinBox()
        self.width_spin.setRange(360, 900)
        self.width_spin.setValue(settings.island_width)

        self.glow_check = QCheckBox("Свечение от обложки")
        self.glow_check.setChecked(settings.glow_enabled)

        self.top_check = QCheckBox("Поверх остальных окон")
        self.top_check.setChecked(settings.always_on_top)

        self.set_button_color(self.background_button, settings.background_color)
        self.set_button_color(self.title_button, settings.title_color)
        self.set_button_color(self.artist_button, settings.artist_color)
        self.set_button_color(self.lyrics_button, settings.lyrics_color)
        self.set_button_color(self.outline_button, settings.outline_color)

        self.background_button.clicked.connect(
            lambda: self.choose_color("background_color", self.background_button)
        )
        self.title_button.clicked.connect(
            lambda: self.choose_color("title_color", self.title_button)
        )
        self.artist_button.clicked.connect(
            lambda: self.choose_color("artist_color", self.artist_button)
        )
        self.lyrics_button.clicked.connect(
            lambda: self.choose_color("lyrics_color", self.lyrics_button)
        )
        self.outline_button.clicked.connect(
            lambda: self.choose_color("outline_color", self.outline_button)
        )

        form = QFormLayout()
        form.addRow("Фон:", self.background_button)
        form.addRow("Цвет названия:", self.title_button)
        form.addRow("Цвет исполнителя:", self.artist_button)
        form.addRow("Цвет текста:", self.lyrics_button)
        form.addRow("Цвет обводки:", self.outline_button)
        form.addRow("Прозрачность:", self.opacity_spin)
        form.addRow("Ширина островка:", self.width_spin)
        form.addRow("", self.glow_check)
        form.addRow("", self.top_check)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(buttons)

    def set_button_color(self, button: QPushButton, color: str) -> None:
        button.setText(color)
        button.setStyleSheet(
            f"""
            QPushButton {{
                background: {color};
                color: white;
                border: 1px solid #454957;
                border-radius: 8px;
                padding: 6px;
                text-align: left;
            }}
            """
        )

    def choose_color(self, field: str, button: QPushButton) -> None:
        current = getattr(self.settings, field)
        color = QColorDialog.getColor(QColor(current), self)

        if color.isValid():
            value = color.name().upper()
            setattr(self.settings, field, value)
            self.set_button_color(button, value)

    def get_settings(self) -> Settings:
        self.settings.opacity = self.opacity_spin.value()
        self.settings.island_width = self.width_spin.value()
        self.settings.glow_enabled = self.glow_check.isChecked()
        self.settings.always_on_top = self.top_check.isChecked()
        return self.settings


# ============================================================
# MAIN UI
# ============================================================

class DynamicIsland(QWidget):
    lyrics_requested = Signal(str, str)

    def __init__(self) -> None:
        super().__init__()

        self.settings = Settings.load()
        self.track = Track()
        self.lyrics: list[LyricLine] = []
        self.last_lyrics_key = ""
        self.expanded = False
        self.drag_position: QPoint | None = None
        self.animation: QPropertyAnimation | None = None
        self.current_cover_url = ""

        self.network = QNetworkAccessManager(self)
        self.network.finished.connect(self.cover_downloaded)

        self.setWindowTitle(APP_NAME)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )

        if self.settings.always_on_top:
            self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)

        self.setMinimumWidth(self.settings.island_width)
        self.setMaximumWidth(self.settings.island_width)
        self.setFixedHeight(82)

        self.build_ui()
        self.apply_style()
        self.install_drag_handlers()

        screen = QApplication.primaryScreen()
        if screen:
            geometry = screen.availableGeometry()
            x = geometry.x() + (geometry.width() - self.width()) // 2
            y = geometry.y() + 35
            self.move(x, y)

        self.position_timer = QTimer(self)
        self.position_timer.timeout.connect(self.update_lyrics_position)
        self.position_timer.start(250)

        self.status_timer = QTimer(self)
        self.status_timer.timeout.connect(self.hide_status)
        self.status_timer.setSingleShot(True)

    # --------------------------------------------------------
    # UI
    # --------------------------------------------------------

    def build_ui(self) -> None:
        self.root = QFrame(self)
        self.root.setObjectName("Root")

        self.cover_label = QLabel()
        self.cover_label.setFixedSize(58, 58)
        self.cover_label.setPixmap(default_cover())
        self.cover_label.setScaledContents(True)
        self.cover_label.setObjectName("Cover")

        self.title_label = QLabel("Нет композиции")
        self.title_label.setObjectName("Title")
        self.title_label.setMaximumWidth(230)
        self.title_label.setTextFormat(Qt.TextFormat.PlainText)

        self.artist_label = QLabel("Ожидание Яндекс Музыки")
        self.artist_label.setObjectName("Artist")
        self.artist_label.setMaximumWidth(230)

        text_layout = QVBoxLayout()
        text_layout.setSpacing(2)
        text_layout.setContentsMargins(0, 0, 0, 0)
        text_layout.addWidget(self.title_label)
        text_layout.addWidget(self.artist_label)

        self.back_button = self.create_button("‹", "Предыдущий трек")
        self.play_button = self.create_button("▶", "Воспроизведение")
        self.next_button = self.create_button("›", "Следующий трек")
        self.more_button = self.create_button("•••", "Дополнительные действия")

        self.back_button.clicked.connect(
            lambda: self.send_player_command("previous")
        )
        self.play_button.clicked.connect(
            lambda: self.send_player_command("play_pause")
        )
        self.next_button.clicked.connect(
            lambda: self.send_player_command("next")
        )
        self.more_button.clicked.connect(self.show_menu)

        controls = QHBoxLayout()
        controls.setSpacing(3)
        controls.setContentsMargins(0, 0, 0, 0)
        controls.addWidget(self.back_button)
        controls.addWidget(self.play_button)
        controls.addWidget(self.next_button)
        controls.addWidget(self.more_button)

        top_layout = QHBoxLayout()
        top_layout.setSpacing(12)
        top_layout.setContentsMargins(13, 11, 13, 8)
        top_layout.addWidget(self.cover_label)
        top_layout.addLayout(text_layout, 1)
        top_layout.addLayout(controls)

        self.progress = QSlider(Qt.Orientation.Horizontal)
        self.progress.setObjectName("Progress")
        self.progress.setRange(0, 1000)
        self.progress.setEnabled(False)

        self.lyrics_label = QLabel("")
        self.lyrics_label.setObjectName("Lyrics")
        self.lyrics_label.setAlignment(
            Qt.AlignmentFlag.AlignCenter
            | Qt.AlignmentFlag.AlignVCenter
        )
        self.lyrics_label.setWordWrap(True)
        self.lyrics_label.setMinimumHeight(80)

        self.lyrics_hint = QLabel("Нажмите на островок, чтобы открыть текст")
        self.lyrics_hint.setObjectName("LyricsHint")
        self.lyrics_hint.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.status_label = QLabel("")
        self.status_label.setObjectName("Status")
        self.status_label.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.content_layout = QVBoxLayout(self.root)
        self.content_layout.setSpacing(0)
        self.content_layout.setContentsMargins(0, 0, 0, 0)
        self.content_layout.addLayout(top_layout)
        self.content_layout.addWidget(self.progress)
        self.content_layout.addWidget(self.lyrics_label)
        self.content_layout.addWidget(self.lyrics_hint)
        self.content_layout.addWidget(self.status_label)

        self.main_layout = QVBoxLayout(self)
        self.main_layout.setContentsMargins(0, 0, 0, 0)
        self.main_layout.addWidget(self.root)

        self.lyrics_label.hide()
        self.progress.hide()
        self.lyrics_hint.hide()
        self.status_label.hide()

        self.root.mousePressEvent = self.root_mouse_press

    def create_button(self, text: str, tooltip: str) -> QPushButton:
        button = QPushButton(text)
        button.setToolTip(tooltip)
        button.setFixedSize(30, 30)
        button.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        button.setObjectName("ControlButton")
        return button

    def apply_style(self) -> None:
        background = self.settings.background_color
        outline = self.settings.outline_color
        title_color = self.settings.title_color
        artist_color = self.settings.artist_color
        lyrics_color = self.settings.lyrics_color

        self.setWindowOpacity(self.settings.opacity)

        self.setStyleSheet(
            f"""
            QWidget {{
                font-family: "Segoe UI";
            }}

            QFrame#Root {{
                background-color: {background};
                border: 1px solid {outline};
                border-radius: 42px;
            }}

            QLabel#Cover {{
                border-radius: 17px;
                background: #242735;
            }}

            QLabel#Title {{
                color: {title_color};
                font-size: 13px;
                font-weight: 600;
            }}

            QLabel#Artist {{
                color: {artist_color};
                font-size: 11px;
                font-weight: 400;
            }}

            QPushButton#ControlButton {{
                background: transparent;
                color: #D9DCE8;
                border: none;
                border-radius: 15px;
                font-size: 17px;
                font-weight: 500;
            }}

            QPushButton#ControlButton:hover {{
                background: rgba(255, 255, 255, 25);
                color: white;
            }}

            QPushButton#ControlButton:pressed {{
                background: rgba(255, 255, 255, 45);
            }}

            QSlider#Progress {{
                margin-left: 25px;
                margin-right: 25px;
                height: 4px;
            }}

            QSlider#Progress::groove:horizontal {{
                background: rgba(255, 255, 255, 30);
                height: 3px;
                border-radius: 2px;
            }}

            QSlider#Progress::handle:horizontal {{
                width: 0px;
                margin: 0px;
            }}

            QSlider#Progress::sub-page:horizontal {{
                background: rgba(255, 255, 255, 150);
                border-radius: 2px;
            }}

            QLabel#Lyrics {{
                color: {lyrics_color};
                font-size: 16px;
                font-weight: 600;
                padding: 15px 30px 5px 30px;
            }}

            QLabel#LyricsHint {{
                color: {artist_color};
                font-size: 11px;
                padding-bottom: 12px;
            }}

            QLabel#Status {{
                color: #888D9C;
                font-size: 10px;
                padding: 0 20px 10px 20px;
            }}
            """
        )

    # --------------------------------------------------------
    # DRAGGING
    # --------------------------------------------------------

    def install_drag_handlers(self) -> None:
        widgets = [
            self,
            self.root,
            self.cover_label,
            self.title_label,
            self.artist_label,
            self.lyrics_label,
            self.lyrics_hint,
            self.status_label,
        ]

        for widget in widgets:
            widget.installEventFilter(self)

    def eventFilter(self, watched: QObject, event: Any) -> bool:
        if isinstance(watched, (QPushButton, QSlider)):
            return super().eventFilter(watched, event)

        if event.type() == event.Type.MouseButtonPress:
            if event.button() == Qt.MouseButton.LeftButton:
                self.drag_position = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
                return False

        elif event.type() == event.Type.MouseMove:
            if (
                self.drag_position is not None
                and event.buttons() & Qt.MouseButton.LeftButton
            ):
                self.move(event.globalPosition().toPoint() - self.drag_position)
                return True

        elif event.type() == event.Type.MouseButtonRelease:
            if event.button() == Qt.MouseButton.LeftButton:
                self.drag_position = None

        return super().eventFilter(watched, event)

    def mousePressEvent(self, event: Any) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.drag_position = (
                event.globalPosition().toPoint()
                - self.frameGeometry().topLeft()
            )
            event.accept()
        else:
            super().mousePressEvent(event)

    def mouseMoveEvent(self, event: Any) -> None:
        if (
            self.drag_position is not None
            and event.buttons() & Qt.MouseButton.LeftButton
        ):
            self.move(event.globalPosition().toPoint() - self.drag_position)
            event.accept()
        else:
            super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: Any) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.drag_position = None
            event.accept()
        else:
            super().mouseReleaseEvent(event)

    def root_mouse_press(self, event: Any) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.toggle_expanded()

    # --------------------------------------------------------
    # EXPANDING
    # --------------------------------------------------------

    def toggle_expanded(self) -> None:
        self.expanded = not self.expanded

        target_height = 82 if not self.expanded else 230

        self.lyrics_label.setVisible(self.expanded)
        self.lyrics_hint.setVisible(self.expanded)
        self.progress.setVisible(self.expanded)

        if self.expanded and not self.lyrics:
            self.lyrics_hint.setText("Синхронизированный текст не найден")

        start_rect = self.geometry()
        end_rect = QRect(
            start_rect.x(),
            start_rect.y(),
            self.width(),
            target_height,
        )

        self.animation = QPropertyAnimation(self, b"geometry")
        self.animation.setDuration(260)
        self.animation.setStartValue(start_rect)
        self.animation.setEndValue(end_rect)
        self.animation.setEasingCurve(QEasingCurve.Type.OutCubic)
        self.animation.start()

    # --------------------------------------------------------
    # PLAYER
    # --------------------------------------------------------

    def send_player_command(self, command: str) -> None:
        if hasattr(self, "player_worker"):
            self.player_worker.send_command(command)

    def set_track(self, track: Track) -> None:
        old_track_key = f"{self.track.artist}|{self.track.title}"
        new_track_key = f"{track.artist}|{track.title}"

        self.track = track

        self.title_label.setText(track.title)
        self.artist_label.setText(track.artist)

        self.play_button.setText("❚❚" if track.is_playing else "▶")
        self.play_button.setToolTip(
            "Пауза" if track.is_playing else "Воспроизвести"
        )

        if track.duration > 0:
            value = int((track.position / track.duration) * 1000)
            self.progress.setValue(max(0, min(1000, value)))

        if track.cover and track.cover != self.current_cover_url:
            self.load_cover(track.cover)

        if old_track_key != new_track_key:
            self.request_lyrics(track)

    def request_lyrics(self, track: Track) -> None:
        self.lyrics = []
        self.last_lyrics_key = f"{track.artist}|{track.title}".lower()
        self.lyrics_label.clear()
        self.lyrics_requested.emit(track.title, track.artist)

    def update_lyrics(self, key: str, lyrics: list[LyricLine]) -> None:
        if key != self.last_lyrics_key:
            return

        self.lyrics = lyrics

        if self.expanded:
            self.lyrics_hint.hide()
            self.lyrics_label.show()

        self.update_lyrics_position()

    def update_lyrics_position(self) -> None:
        if not self.lyrics:
            return

        current = self.track.position
        active_index = 0

        for index, line in enumerate(self.lyrics):
            if line.timestamp <= current:
                active_index = index
            else:
                break

        current_line = self.lyrics[active_index].text

        if not current_line:
            current_line = "♪"

        self.lyrics_label.setText(current_line)

    # --------------------------------------------------------
    # COVER
    # --------------------------------------------------------

    def load_cover(self, url: str) -> None:
        self.current_cover_url = url

        try:
            request = QNetworkRequest(QUrl(url))
            self.network.get(request)
        except Exception:
            self.cover_label.setPixmap(default_cover())

    def cover_downloaded(self, reply: Any) -> None:
        try:
            if reply.request().url().toString() != self.current_cover_url:
                return

            if reply.error():
                self.cover_label.setPixmap(default_cover())
                return

            data = reply.readAll()
            pixmap = QPixmap()
            pixmap.loadFromData(data)

            if pixmap.isNull():
                self.cover_label.setPixmap(default_cover())
                return

            self.cover_label.setPixmap(
                pixmap.scaled(
                    58,
                    58,
                    Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                    Qt.TransformationMode.SmoothTransformation,
                )
            )

        except Exception:
            self.cover_label.setPixmap(default_cover())
        finally:
            reply.deleteLater()

    # --------------------------------------------------------
    # MENU / SETTINGS
    # --------------------------------------------------------

    def show_menu(self) -> None:
        menu = QMenu(self)
        menu.setStyleSheet(
            """
            QMenu {
                background: #1B1D25;
                color: white;
                border: 1px solid #343744;
                border-radius: 10px;
                padding: 5px;
            }

            QMenu::item {
                padding: 8px 28px 8px 14px;
                border-radius: 6px;
            }

            QMenu::item:selected {
                background: #343744;
            }
            """
        )

        settings_action = menu.addAction("Настройки")
        menu.addSeparator()
        expand_action = menu.addAction(
            "Свернуть" if self.expanded else "Открыть текст"
        )
        menu.addAction("Выйти").triggered.connect(QApplication.quit)

        selected = menu.exec(QCursor.pos())

        if selected == settings_action:
            self.open_settings()
        elif selected == expand_action:
            self.toggle_expanded()

    def open_settings(self) -> None:
        dialog = SettingsDialog(replace(self.settings), self)

        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.settings = dialog.get_settings()
            self.settings.save()

            self.setMinimumWidth(self.settings.island_width)
            self.setMaximumWidth(self.settings.island_width)
            self.resize(self.settings.island_width, self.height())

            if self.settings.always_on_top:
                self.setWindowFlag(
                    Qt.WindowType.WindowStaysOnTopHint,
                    True,
                )
            else:
                self.setWindowFlag(
                    Qt.WindowType.WindowStaysOnTopHint,
                    False,
                )

            self.show()
            self.apply_style()

    def show_status(self, text: str) -> None:
        self.status_label.setText(text)
        self.status_label.show()
        self.status_timer.start(3500)

    def hide_status(self) -> None:
        self.status_label.hide()


# ============================================================
# STARTUP
# ============================================================

def find_yandex_music_executable() -> Path | None:
    local_app_data = Path(os.getenv("LOCALAPPDATA", ""))

    candidates = [
        local_app_data / "Programs" / "YandexMusic" / "Яндекс Музыка.exe",
        local_app_data / "Programs" / "YandexMusic" / "Yandex Music.exe",
        local_app_data / "Yandex" / "YandexMusic" / "Яндекс Музыка.exe",
    ]

    for candidate in candidates:
        if candidate.exists():
            return candidate

    return None


def start_yandex_music_with_cdp() -> bool:
    executable = find_yandex_music_executable()

    if not executable:
        return False

    try:
        subprocess.Popen(
            [
                str(executable),
                f"--remote-debugging-port={CDP_PORT}",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True
    except Exception:
        return False


DEMO_DURATION = 180.0
DEMO_LYRICS = [
    (0.0, "♪"),
    (2.0, "Это демо-режим Dynamic Island"),
    (7.0, "Трек, текст и прогресс — локальные"),
    (12.0, "Нажми на островок, чтобы свернуть"),
    (17.0, "♪"),
]


def run_demo(island: DynamicIsland) -> None:
    started = time.time()

    def tick() -> None:
        island.set_track(
            Track(
                title="Demo Track",
                artist="Demo Artist",
                duration=DEMO_DURATION,
                position=(time.time() - started) % DEMO_DURATION,
                is_playing=True,
            )
        )

    tick()
    island.lyrics = [LyricLine(timestamp=t, text=text) for t, text in DEMO_LYRICS]
    island.last_lyrics_key = "demo artist|demo track"

    island.demo_timer = QTimer()
    island.demo_timer.timeout.connect(tick)
    island.demo_timer.start(500)


def main() -> None:
    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setQuitOnLastWindowClosed(True)

    app.setStyle("Fusion")

    island = DynamicIsland()
    island.show()

    if "--demo" in sys.argv:
        run_demo(island)
        sys.exit(app.exec())

    player_thread = QThread()
    player_worker = PlayerWorker()

    player_worker.moveToThread(player_thread)
    player_thread.started.connect(player_worker.run)

    player_worker.track_changed.connect(island.set_track)
    player_worker.connection_changed.connect(
        lambda connected, message: island.show_status(message)
    )

    island.player_worker = player_worker
    island.player_thread = player_thread

    lyrics_thread = QThread()
    lyrics_worker = LyricsWorker()

    lyrics_worker.moveToThread(lyrics_thread)
    island.lyrics_requested.connect(lyrics_worker.find_lyrics)
    lyrics_worker.lyrics_ready.connect(
        lambda key, lyrics: island.update_lyrics(key, lyrics)
    )
    lyrics_worker.lyrics_failed.connect(
        lambda message: island.lyrics_hint.setText(message)
    )

    island.lyrics_worker = lyrics_worker
    island.lyrics_thread = lyrics_thread

    if not player_worker.client.find_target():
        start_yandex_music_with_cdp()

    player_thread.start()
    lyrics_thread.start()

    def shutdown() -> None:
        player_worker.stop()
        player_thread.quit()
        player_thread.wait(3000)

        lyrics_thread.quit()
        lyrics_thread.wait(3000)

    app.aboutToQuit.connect(shutdown)

    sys.exit(app.exec())


if __name__ == "__main__":
    main()
