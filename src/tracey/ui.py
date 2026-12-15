import logging
from itertools import chain, count
from pathlib import Path
from typing import Any

from PySide6.QtCore import QPoint, QSignalBlocker, Qt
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
    QMessageBox,
    QProgressBar,
    QSizePolicy,
    QStackedWidget,
    QTabBar,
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

SCENE_NAME = "Scene"
OTHER_RUNNING_HINT = "Another scene is exporting, wait for it to finish first"


class Scene:
    """A tab of the window: its own files, profile and batch on an ExportPage."""

    def __init__(self, name: str):
        self.name = name
        self.profile = ExportProfile()
        self.page: ExportPage
        self.profiles_seen = -1  # MainWindow.profiles_version its rows show


class MainWindow(QMainWindow):
    def __init__(self, store: Store):
        super().__init__()
        self.store = store
        self.profiles: list[ExportProfile] = []
        self.scenes: list[Scene] = []
        self.scene: Scene | None = None
        self.scene_count = 0
        self.profiles_version = 0  # goes up whenever the saved profiles are read
        self.message = ""
        self.message_is_error = False
        self.loading = False
        self.log_dialog: LogDialog | None = None
        self.unseen_problems = sum(1 for e in log_ui.buffer.entries() if e.is_problem())

        self.setWindowTitle(APP_NAME)
        self.resize(1360, 860)
        self.setAcceptDrops(True)
        QShortcut(QKeySequence(Qt.Key.Key_Escape), self, self.close)
        QShortcut(QKeySequence.StandardKey.AddTab, self, self.new_scene)
        log_ui.buffer.added.connect(self.on_log_added)
        log_ui.buffer.cleared.connect(self.on_log_cleared)

        self.stack = QStackedWidget()
        content = QWidget()
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(16, 16, 16, 16)
        content_layout.addWidget(self.stack, 1)

        root = QWidget()
        root.setObjectName("root")
        root_layout = QVBoxLayout(root)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(0)
        root_layout.addWidget(self.build_header())
        root_layout.addWidget(self.build_scene_bar())
        root_layout.addWidget(content, 1)
        root_layout.addWidget(self.build_footer())
        self.setCentralWidget(root)

        self.fill_profiles()
        self.new_scene()

    @property
    def page(self) -> ExportPage:
        assert self.scene is not None
        return self.scene.page

    @property
    def profile(self) -> ExportProfile:
        assert self.scene is not None
        return self.scene.profile

    @profile.setter
    def profile(self, profile: ExportProfile) -> None:
        assert self.scene is not None
        self.scene.profile = profile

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
        self.cancel_button.clicked.connect(lambda: self.page.cancel())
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

    def build_scene_bar(self) -> QFrame:
        self.tabs = QTabBar()
        self.tabs.setProperty("role", "scenes")
        self.tabs.setDrawBase(False)
        self.tabs.setExpanding(False)
        self.tabs.setMovable(True)
        self.tabs.setUsesScrollButtons(True)
        self.tabs.setElideMode(Qt.TextElideMode.ElideRight)
        self.tabs.setToolTip(
            "Each scene keeps its own files and settings, Run Batch exports the"
            " open one. Double-click to rename."
        )
        self.tabs.currentChanged.connect(self.on_tab_changed)
        self.tabs.tabMoved.connect(self.on_tab_moved)
        self.tabs.tabBarDoubleClicked.connect(self.rename_scene)
        self.tabs.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tabs.customContextMenuRequested.connect(self.scene_menu)

        add = QToolButton()
        add.setText("+")
        add.setProperty("role", "more")
        shortcut = QKeySequence(QKeySequence.StandardKey.AddTab).toString(
            QKeySequence.SequenceFormat.NativeText
        )
        add.setToolTip(f"New scene, with no files and the same profile ({shortcut})")
        add.clicked.connect(self.new_scene)
        self.add_scene_button = add

        bar = QFrame()
        bar.setProperty("role", "scenebar")
        layout = QHBoxLayout(bar)
        layout.setContentsMargins(16, 10, 16, 0)
        layout.setSpacing(6)
        layout.addWidget(self.tabs, 0, Qt.AlignmentFlag.AlignBottom)
        layout.addWidget(add, 0, Qt.AlignmentFlag.AlignBottom)
        layout.addStretch()
        return bar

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

    def other_running(self) -> bool:
        return any(s.page.running() for s in self.scenes if s is not self.scene)

    def run_batch(self) -> None:
        if self.other_running():
            return
        self.message = ""
        self.page.start()

    def refresh(self) -> None:
        if self.scene is None:
            return
        page = self.page
        running = page.running()
        blocked = not running and self.other_running()
        self.run_button.setEnabled(page.can_run() and not blocked)
        self.run_button.setToolTip(OTHER_RUNNING_HINT if blocked else page.run_hint())
        self.cancel_button.setVisible(running)
        self.cancel_button.setEnabled(not page.cancelling)
        self.settings_button.setEnabled(not running and not blocked)
        text = self.message or page.status()
        error = self.message_is_error if self.message else page.has_failures()
        set_role(self.status, "error" if error else "muted")
        self.status.setText(text)
        self.status.setToolTip(f"{text}\n\nClick to show the log")
        self.update_log_badge()
        progress = page.progress()
        self.overall.setValue(progress)
        self.overall_label.setText(f"{progress}%")
        self.update_tabs()

    # --- scenes --------------------------------------------------------------

    def new_scene(self) -> None:
        """Opens a scene with no files and the profile selected in the open scene."""
        profile = self.inherited_profile()
        self.scene_count += 1
        scene = Scene(f"{SCENE_NAME} {self.scene_count}")
        page = ExportPage(
            lambda field, value: self.edit(scene, field, value),
            lambda: scene.profile,
            lambda: self.profiles,
        )
        scene.page = page
        page.changed.connect(self.refresh)
        page.show_log.connect(lambda: self.open_log(problems=True))
        page.notice.connect(self.on_notice)

        scene.profiles_seen = self.profiles_version  # its rows are built below
        self.scenes.append(scene)
        self.stack.addWidget(page)
        with QSignalBlocker(self.tabs):
            index = self.tabs.addTab(scene.name)
            self.tabs.setCurrentIndex(index)
        self.scene = scene
        self.stack.setCurrentWidget(page)
        self.message = ""
        self.load_profile(profile)
        self.update_close_buttons()
        self.refresh()

    def inherited_profile(self) -> ExportProfile:
        p = self.scene.profile if self.scene is not None else ExportProfile()
        selected = next((s for s in self.profiles if p.id and s.id == p.id), None)
        if selected is not None:
            return selected
        return self.profiles[0] if self.profiles else ExportProfile()

    def on_tab_changed(self, index: int) -> None:
        if 0 <= index < len(self.scenes) and self.scenes[index] is not self.scene:
            self.activate(self.scenes[index])

    def on_tab_moved(self, source: int, target: int) -> None:
        self.scenes.insert(target, self.scenes.pop(source))

    def activate(self, scene: Scene) -> None:
        self.scene = scene
        self.stack.setCurrentWidget(scene.page)
        self.message = ""
        # profiles may have been saved, renamed or deleted in another scene
        if scene.profiles_seen != self.profiles_version:
            scene.profiles_seen = self.profiles_version
            scene.page.refresh_sources()
        p = scene.profile
        saved = next((s for s in self.profiles if p.id and s.id == p.id), None)
        if saved is None:
            p.id = 0
        else:
            p.name = saved.name
        self.sync_combo()
        self.refresh()

    def close_scene(self, scene: Scene) -> None:
        if len(self.scenes) < 2 or scene not in self.scenes:
            return
        page = scene.page
        if page.running():
            self.show_error(f"{scene.name} is exporting, cancel it before closing it")
            return
        if page.sources:
            count = len(page.sources)
            answer = QMessageBox.question(
                self,
                "Close Scene",
                f'Close "{scene.name}"? Its {count} file{"s" * (count != 1)} and'
                " settings are dropped, saved profiles stay.",
            )
            if answer != QMessageBox.StandardButton.Yes:
                return

        index = self.scenes.index(scene)
        self.scenes.pop(index)
        self.tabs.removeTab(index)  # shows a neighbour, if it was open
        self.stack.removeWidget(page)
        page.stop()
        page.deleteLater()
        self.update_close_buttons()
        self.refresh()

    def rename_scene(self, index: int) -> None:
        if not 0 <= index < len(self.scenes):
            return
        scene = self.scenes[index]
        name, ok = QInputDialog.getText(
            self, "Rename Scene", "Scene name", QLineEdit.EchoMode.Normal, scene.name
        )
        if ok and name.strip():
            scene.name = name.strip()
            self.update_tabs()

    def scene_menu(self, position: QPoint) -> None:
        index = self.tabs.tabAt(position)
        if index < 0:
            return
        scene = self.scenes[index]
        menu = QMenu(self)
        menu.addAction("Rename…", lambda: self.rename_scene(index))
        close = menu.addAction("Close", lambda: self.close_scene(scene))
        close.setEnabled(len(self.scenes) > 1 and not scene.page.running())
        menu.exec(self.tabs.mapToGlobal(position))

    def update_close_buttons(self) -> None:
        closable = len(self.scenes) > 1
        side = QTabBar.ButtonPosition.RightSide
        for index, scene in enumerate(self.scenes):
            current = self.tabs.tabButton(index, side)
            if not closable:
                if current is not None:
                    self.tabs.setTabButton(index, side, None)
                    current.deleteLater()
                continue
            if current is None:
                close = QToolButton()
                close.setText("×")
                close.setProperty("role", "remove")
                close.setToolTip("Close the scene")
                close.clicked.connect(lambda _=False, s=scene: self.close_scene(s))
                self.tabs.setTabButton(index, side, close)

    def update_tabs(self) -> None:
        for index, scene in enumerate(self.scenes):
            page = scene.page
            text = scene.name
            if page.running():
                text += f"  ·  {page.progress()}%"
            self.tabs.setTabText(index, text)
            count = len(page.sources)
            files = f"{count} file{'s' * (count != 1)}" if count else "No files"
            self.tabs.setTabToolTip(
                index, f"{scene.name}: {files}, {scene.profile.name}"
            )
            button = self.tabs.tabButton(index, QTabBar.ButtonPosition.RightSide)
            if button is not None:
                button.setEnabled(not page.running())

    def on_notice(self, message: str) -> None:
        self.note(message)
        self.refresh()

    # --- profiles ------------------------------------------------------------

    def edit(self, scene: Scene, field: str, value: Any) -> None:
        if not self.loading:
            setattr(scene.profile, field, value)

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
        # the open scene shows them right away, the others when they are opened
        self.profiles_version += 1
        if self.scene is not None:
            self.scene.profiles_seen = self.profiles_version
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
        for scene in self.scenes:
            scene.page.forget_saved_profiles()
            scene.profile.id = 0  # ids of the other database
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
        for scene in self.scenes:
            scene.page.stop()
        event.accept()
