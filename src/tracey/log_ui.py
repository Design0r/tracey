import logging
import sys
import threading
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from html import escape
from types import TracebackType

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtGui import (
    QFontDatabase,
    QGuiApplication,
    QTextBlockFormat,
    QTextCharFormat,
    QTextCursor,
)
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QHBoxLayout,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from tracey import theme
from tracey.widgets import button, label

MAX_ENTRIES = 5000

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Entry:
    time: datetime
    level: int
    source: str
    message: str
    details: str = ""

    @property
    def level_name(self) -> str:
        return logging.getLevelName(self.level)

    def is_problem(self) -> bool:
        return self.level >= logging.WARNING

    def plain(self) -> str:
        line = (
            f"[{self.time:%Y-%m-%d %H:%M:%S}][{self.source}]"
            f"[{self.level_name}] {self.message}"
        )
        return f"{line}\n{self.details}" if self.details else line


class LogBuffer(QObject):
    added = Signal(object)
    cleared = Signal()

    def __init__(self):
        super().__init__()
        self.lock = threading.Lock()
        self.store: deque[Entry] = deque(maxlen=MAX_ENTRIES)

    def add(self, entry: Entry) -> None:
        with self.lock:
            self.store.append(entry)
        self.added.emit(entry)

    def entries(self) -> list[Entry]:
        with self.lock:
            return list(self.store)

    def clear(self) -> None:
        with self.lock:
            self.store.clear()
        self.cleared.emit()


class BufferHandler(logging.Handler):
    def __init__(self, buffer: LogBuffer):
        super().__init__(logging.INFO)
        self.buffer = buffer

    def emit(self, record: logging.LogRecord) -> None:
        try:
            details = exception_text(record) if record.exc_info else ""
            entry = Entry(
                datetime.fromtimestamp(record.created),
                record.levelno,
                record.name,
                record.getMessage(),
                details,
            )
        except TypeError, ValueError:
            self.handleError(record)
            return
        self.buffer.add(entry)


def exception_text(record: logging.LogRecord) -> str:
    return logging.Formatter().formatException(record.exc_info).rstrip()


buffer = LogBuffer()


def log_unhandled(
    kind: type[BaseException],
    value: BaseException,
    trace: TracebackType | None,
) -> None:
    if issubclass(kind, KeyboardInterrupt):
        sys.__excepthook__(kind, value, trace)
        return
    log.critical(
        "%s: %s" if str(value) else "%s",
        kind.__name__,
        *([str(value)] if str(value) else []),
        exc_info=(kind, value, trace),
    )


def log_unhandled_thread(args: threading.ExceptHookArgs) -> None:
    if args.exc_value is not None:
        log_unhandled(args.exc_type, args.exc_value, args.exc_traceback)


def install() -> None:
    logging.getLogger().addHandler(BufferHandler(buffer))
    sys.excepthook = log_unhandled
    threading.excepthook = log_unhandled_thread


LEVEL_COLORS = {
    logging.DEBUG: "faint",
    logging.INFO: "muted",
    logging.WARNING: "warning",
    logging.ERROR: "danger",
    logging.CRITICAL: "danger",
}

FILTERS = [
    ("All messages", logging.NOTSET),
    ("Warnings and errors", logging.WARNING),
    ("Errors only", logging.ERROR),
]


class LogDialog(QDialog):
    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setWindowTitle("Log")
        self.resize(900, 520)
        self.setModal(False)
        self.empty = True

        self.filter_combo = QComboBox()
        for text, _ in FILTERS:
            self.filter_combo.addItem(text)
        self.filter_combo.setToolTip("Which messages to show")
        self.filter_combo.currentIndexChanged.connect(self.render)

        self.summary = label("", "muted")

        copy_button = button("Copy", "ghost")
        copy_button.setToolTip("Copy the shown messages to the clipboard")
        copy_button.clicked.connect(self.copy)

        clear_button = button("Clear", "ghost")
        clear_button.setToolTip("Remove all messages")
        clear_button.clicked.connect(buffer.clear)

        top = QHBoxLayout()
        top.setSpacing(8)
        top.addWidget(self.filter_combo)
        top.addWidget(self.summary, 1)
        top.addWidget(copy_button)
        top.addWidget(clear_button)

        self.view = QTextEdit()
        self.view.setReadOnly(True)
        self.view.setProperty("role", "log")
        self.view.setLineWrapMode(QTextEdit.LineWrapMode.WidgetWidth)
        self.view.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
            | Qt.TextInteractionFlag.TextSelectableByKeyboard
        )
        font = QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)
        font.setPixelSize(12)
        self.view.setFont(font)

        close_button = button("Close", "accent")
        close_button.setDefault(True)
        close_button.clicked.connect(self.close)

        bottom = QHBoxLayout()
        bottom.addStretch()
        bottom.addWidget(close_button)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)
        layout.addLayout(top)
        layout.addWidget(self.view, 1)
        layout.addLayout(bottom)

        buffer.added.connect(self.on_added)
        buffer.cleared.connect(self.render)

    def minimum_level(self) -> int:
        return FILTERS[max(self.filter_combo.currentIndex(), 0)][1]

    def shown(self) -> list[Entry]:
        level = self.minimum_level()
        return [e for e in buffer.entries() if e.level >= level]

    def show_problems(self) -> None:
        self.filter_combo.setCurrentIndex(1)

    def entry_html(self, entry: Entry) -> str:
        level_color = theme.tokens.get(LEVEL_COLORS.get(entry.level, "muted"))
        message_color = (
            theme.tokens["danger"]
            if entry.level >= logging.ERROR
            else theme.tokens["text"]
        )
        html = (
            f'<span style="color:{theme.tokens["faint"]}">'
            f"{entry.time:%H:%M:%S}</span>&nbsp;&nbsp;"
            f'<span style="color:{level_color}; font-weight:600">'
            f"{escape(entry.level_name).ljust(8).replace(' ', '&nbsp;')}</span>&nbsp;"
            f'<span style="color:{message_color}">{escape(entry.message)}</span>'
            f'&nbsp;&nbsp;<span style="color:{theme.tokens["faint"]}">'
            f"{escape(entry.source)}</span>"
        )
        if entry.details:
            html += (
                f'<pre style="color:{theme.tokens["muted"]}; margin:2px 0 6px 16px; white-space:pre-wrap">'
                f"{escape(entry.details)}</pre>"
            )
        return f"<div>{html}</div>"

    def update_summary(self) -> None:
        entries = buffer.entries()
        errors = sum(1 for e in entries if e.level >= logging.ERROR)
        warnings = sum(1 for e in entries if e.level == logging.WARNING)
        parts = []
        if errors:
            parts.append(f"{errors} error{'s' * (errors != 1)}")
        if warnings:
            parts.append(f"{warnings} warning{'s' * (warnings != 1)}")
        self.summary.setText(", ".join(parts) if parts else "No problems")

    def render(self) -> None:
        entries = self.shown()
        self.empty = not entries
        if entries:
            self.view.setHtml("".join(self.entry_html(e) for e in entries))
        else:
            self.view.setHtml(
                f'<span style="color:{theme.tokens["muted"]}">Nothing to show.</span>'
            )
        self.view.moveCursor(QTextCursor.MoveOperation.End)
        self.view.ensureCursorVisible()
        self.update_summary()

    def on_added(self, entry: Entry) -> None:
        if not self.isVisible():
            return
        if entry.level < self.minimum_level():
            self.update_summary()
            return
        if self.empty:
            self.render()
            return
        bar = self.view.verticalScrollBar()
        at_bottom = bar.value() >= bar.maximum() - 4
        cursor = QTextCursor(self.view.document())
        cursor.movePosition(QTextCursor.MoveOperation.End)
        cursor.insertBlock(QTextBlockFormat(), QTextCharFormat())
        cursor.insertHtml(self.entry_html(entry))
        if at_bottom:
            bar.setValue(bar.maximum())
        self.update_summary()

    def copy(self) -> None:
        text = "\n".join(e.plain() for e in self.shown())
        QGuiApplication.clipboard().setText(text)

    def present(self, problems: bool = False) -> None:
        if problems:
            self.filter_combo.blockSignals(True)
            self.show_problems()
            self.filter_combo.blockSignals(False)
        self.render()
        self.show()
        self.raise_()
        self.activateWindow()
