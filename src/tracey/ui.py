import logging
from itertools import chain, count
from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtGui import (
    QCloseEvent,
    QDragEnterEvent,
    QDropEvent,
    QKeySequence,
    QShortcut,
)
from PySide6.QtWidgets import (
    QComboBox,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QProgressBar,
    QSizePolicy,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from tracey import APP_NAME, APP_VERSION, log_ui, theme
from tracey.export_ui import ExportPage
from tracey.log_ui import LogDialog
from tracey.settings_ui import SettingsDialog
from tracey.store import ExportProfile, Store, StoreError
from tracey.theme import set_role
from tracey.widgets import ClickLabel, button, label


class MainWindow(QMainWindow):
    def __init__(self, store: Store):
        super().__init__()
        self.store = store
        self.profiles: list[ExportProfile] = []
        self.profile = ExportProfile()
        self.message = ""
        self.message_is_error = False
        self.loading = False
        self.log_dialog: LogDialog | None = None
        self.unseen_problems = sum(1 for e in log_ui.buffer.entries() if e.is_problem())

        self.setWindowTitle(APP_NAME)
        self.resize(1360, 860)
        self.setAcceptDrops(True)
        QShortcut(QKeySequence(Qt.Key.Key_Escape), self, self.close)

        self.page = ExportPage(self.edit, lambda: self.profile, lambda: self.profiles)
        self.page.changed.connect(self.refresh)
        self.page.show_log.connect(lambda: self.open_log(problems=True))
        log_ui.buffer.added.connect(self.on_log_added)
        log_ui.buffer.cleared.connect(self.on_log_cleared)

        content = QWidget()
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(16, 16, 16, 16)
        content_layout.addWidget(self.page, 1)

        root = QWidget()
        root.setObjectName("root")
        root_layout = QVBoxLayout(root)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(0)
        root_layout.addWidget(self.build_header())
        root_layout.addWidget(content, 1)
        root_layout.addWidget(self.build_footer())
        self.setCentralWidget(root)

        self.reload_profiles(0)

    def build_header(self) -> QFrame:
        logo = QLabel()
        logo.setPixmap(theme.logo(32, self.devicePixelRatioF()))

        width = self.fontMetrics().height() * 11
        self.profile_combo = QComboBox()
        self.profile_combo.setPlaceholderText("Unsaved profile")
        self.profile_combo.setFixedWidth(width)
        self.profile_combo.setToolTip("Saved profiles")
        self.profile_combo.activated.connect(self.select_profile)

        save_button = button("Save", "ghost")
        save_button.setToolTip("Save the profile")
        save_button.clicked.connect(self.save_profile)

        menu = QMenu(self)
        menu.addAction("New profile", self.new_profile)
        menu.addAction("Save as…", self.save_profile_as)
        self.duplicate_action = menu.addAction("Duplicate", self.duplicate_profile)
        self.rename_action = menu.addAction("Rename…", self.rename_profile)
        menu.addSeparator()
        self.delete_action = menu.addAction("Delete", self.delete_profile)
        menu.aboutToShow.connect(self.update_profile_menu)

        more_button = QToolButton()
        more_button.setText("⋯")
        more_button.setProperty("role", "more")
        more_button.setToolTip("More profile actions")
        more_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        more_button.setMenu(menu)

        self.settings_button = button("Settings", "ghost")
        self.settings_button.setToolTip("Choose where profiles are stored")
        self.settings_button.clicked.connect(self.open_settings)

        self.cancel_button = button("Cancel", "danger")
        self.cancel_button.clicked.connect(self.page.cancel)
        self.run_button = button("Run Batch", "accent")
        self.run_button.clicked.connect(self.run_batch)

        header = QFrame()
        header.setProperty("role", "topbar")
        layout = QHBoxLayout(header)
        layout.setContentsMargins(16, 10, 16, 10)
        layout.setSpacing(10)
        layout.addWidget(logo)
        layout.addWidget(label(f"{APP_NAME} - {APP_VERSION}", "apptitle"))
        layout.addStretch()
        for widget in (
            self.settings_button,
            self.divider(),
            self.profile_combo,
            save_button,
            more_button,
            self.divider(),
            self.cancel_button,
            self.run_button,
        ):
            layout.addWidget(widget)
        return header

    def divider(self) -> QFrame:
        divider = QFrame()
        divider.setProperty("role", "separator")
        divider.setFixedSize(1, 24)
        return divider

    def build_footer(self) -> QFrame:
        self.status = ClickLabel()
        self.status.setProperty("role", "muted")
        self.status.set_clickable(True)
        self.status.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred
        )
        self.status.clicked.connect(
            lambda: self.open_log(problems=self.status.property("role") == "error")
        )

        self.log_badge = ClickLabel()
        self.log_badge.setProperty("role", "logbadge")
        self.log_badge.set_clickable(True)
        self.log_badge.setToolTip("Problems were logged, click to see them")
        self.log_badge.clicked.connect(lambda: self.open_log(problems=True))
        self.overall = QProgressBar()
        self.overall.setRange(0, 100)
        self.overall.setFixedWidth(280)
        self.overall_label = label("", "muted")
        self.overall_label.setFixedWidth(36)
        self.overall_label.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )

        footer = QFrame()
        footer.setProperty("role", "footer")
        layout = QHBoxLayout(footer)
        layout.setContentsMargins(16, 8, 16, 8)
        layout.setSpacing(12)
        layout.addWidget(self.log_badge)
        layout.addWidget(self.status, 1)
        layout.addWidget(self.overall)
        layout.addWidget(self.overall_label)
        return footer

    # --- batch ---------------------------------------------------------------

    def run_batch(self) -> None:
        self.message = ""
        self.page.start()

    def refresh(self) -> None:
        page = self.page
        running = page.running()
        self.run_button.setEnabled(page.can_run())
        self.run_button.setToolTip(page.run_hint())
        self.cancel_button.setVisible(running)
        self.cancel_button.setEnabled(not page.cancelling)
        self.settings_button.setEnabled(not running)
        text = self.message or page.status()
        error = self.message_is_error if self.message else page.has_failures()
        set_role(self.status, "error" if error else "muted")
        self.status.setText(text)
        self.status.setToolTip(f"{text}\n\nClick to show the log")
        self.update_log_badge()
        progress = page.progress()
        self.overall.setValue(progress)
        self.overall_label.setText(f"{progress}%")

    # --- profiles ------------------------------------------------------------

    def edit(self, field: str, value: Any) -> None:
        if not self.loading:
            setattr(self.profile, field, value)

    def load_profile(self, profile: ExportProfile) -> None:
        self.profile = profile.copy()
        p = self.profile

        self.loading = True
        self.page.load_profile(p)
        self.loading = False

        self.sync_combo()
        self.page.refresh_formats()

    def sync_combo(self) -> None:
        p = self.profile
        index = next(
            (i for i, saved in enumerate(self.profiles) if p.id and saved.id == p.id),
            -1,
        )
        self.profile_combo.setCurrentIndex(index)

    def fill_profiles(self) -> None:
        try:
            self.profiles = self.store.get_profiles()
        except StoreError as e:
            self.profiles = []
            self.show_error(f"Could not load profiles from {self.store.db_path}: {e}")
        self.profile_combo.clear()
        for p in self.profiles:
            self.profile_combo.addItem(p.name)

    def reload_profiles(self, select_id: int) -> None:
        self.fill_profiles()
        selected = next((p for p in self.profiles if p.id == select_id), None)
        if selected is None:
            selected = self.profiles[0] if self.profiles else ExportProfile()
        self.load_profile(selected)

    def select_profile(self, index: int) -> None:
        self.message = ""
        self.load_profile(self.profiles[index])

    def new_profile(self) -> None:
        self.message = ""
        self.load_profile(ExportProfile())

    def ask_name(self, title: str, name: str) -> str:
        name, ok = QInputDialog.getText(
            self, title, "Profile name", QLineEdit.EchoMode.Normal, name
        )
        return name.strip() if ok else ""

    def update_profile_menu(self) -> None:
        saved = self.profile.id != 0
        self.duplicate_action.setEnabled(saved)
        self.rename_action.setEnabled(saved)
        self.delete_action.setEnabled(saved)

    def save_profile(self) -> None:
        p = self.profile
        if p.id == 0:
            self.save_profile_as()
            return

        try:
            self.store.update_profile(p)
        except StoreError as e:
            self.show_error(f'Could not save "{p.name}": {e}')
            return

        self.note(f'Saved "{p.name}"')
        self.reload_profiles(p.id)

    def save_profile_as(self) -> None:
        name = self.ask_name("Save Profile", self.profile.name)
        if not name:
            return

        p = self.profile.copy()
        p.id = 0
        p.name = name
        try:
            created = self.store.create_profile(p)
        except StoreError as e:
            self.show_error(f'Could not save "{name}": {e}')
            return

        self.note(f'Saved "{name}"')
        self.reload_profiles(created)

    def duplicate_profile(self) -> None:
        saved = next((s for s in self.profiles if s.id == self.profile.id), None)
        if saved is None:
            return

        # copies the stored profile, like picking it from the list would
        taken = {s.name for s in self.profiles}
        names = chain(
            [f"{saved.name} copy"], (f"{saved.name} copy {n}" for n in count(2))
        )
        p = saved.copy()
        p.id = 0
        p.name = next(n for n in names if n not in taken)
        try:
            created = self.store.create_profile(p)
        except StoreError as e:
            self.show_error(f'Could not duplicate "{saved.name}": {e}')
            return

        self.note(f'Duplicated as "{p.name}"')
        self.reload_profiles(created)

    def rename_profile(self) -> None:
        p = self.profile
        saved = next((s for s in self.profiles if s.id == p.id), None)
        if saved is None:
            return
        name = self.ask_name("Rename Profile", p.name)
        if not name or name == p.name:
            return

        # rename only the stored profile, unsaved edits stay unsaved
        old_name = saved.name
        saved.name = name
        try:
            self.store.update_profile(saved)
        except StoreError as e:
            saved.name = old_name
            self.show_error(f'Could not rename "{old_name}": {e}')
            return

        p.name = name
        self.note(f'Renamed to "{name}"')
        self.fill_profiles()
        self.sync_combo()
        self.page.refresh_sources()  # the file rows show the new name

    def delete_profile(self) -> None:
        p = self.profile
        if p.id != 0:
            try:
                self.store.delete_profile(p)
            except StoreError as e:
                self.show_error(f'Could not delete "{p.name}": {e}')
                return

        self.note(f'Deleted "{p.name}"')
        self.reload_profiles(0)

    def open_settings(self) -> None:
        dialog = SettingsDialog(self.store.db_path, self)
        if not dialog.exec() or dialog.store is None:
            return

        if dialog.store.db_path.resolve() == self.store.db_path.resolve():
            return

        self.store = dialog.store
        self.page.forget_saved_profiles()
        self.note(f"Using database {self.store.db_path}")
        self.reload_profiles(0)

    def note(self, message: str) -> None:
        self.message = message
        self.message_is_error = False

    def show_error(self, message: str) -> None:
        self.message = message
        self.message_is_error = True
        self.refresh()

    # --- log -----------------------------------------------------------------

    def open_log(self, problems: bool = False) -> None:
        if self.log_dialog is None:
            self.log_dialog = LogDialog(self)
        self.unseen_problems = 0
        self.update_log_badge()
        self.log_dialog.present(problems)

    def on_log_added(self, entry: log_ui.Entry) -> None:
        if entry.level >= logging.CRITICAL:
            self.show_error(f"Unexpected error: {entry.message}")
        if not entry.is_problem():
            return
        if self.log_dialog is None or not self.log_dialog.isVisible():
            self.unseen_problems += 1
        self.update_log_badge()

    def on_log_cleared(self) -> None:
        self.unseen_problems = 0
        self.update_log_badge()

    def update_log_badge(self) -> None:
        count = self.unseen_problems
        self.log_badge.setText(f"{count} problem{'s' * (count != 1)}")
        self.log_badge.setVisible(count > 0)

    # --- window --------------------------------------------------------------

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event: QDropEvent) -> None:
        paths = [
            Path(url.toLocalFile())
            for url in event.mimeData().urls()
            if url.isLocalFile()
        ]
        event.acceptProposedAction()
        self.message = ""
        self.page.add_dropped(paths)

    def closeEvent(self, event: QCloseEvent) -> None:
        self.page.stop()
        event.accept()
