"""Qt 6 interface of the Tsunami NG desktop file manager, for KDE Plasma and other Qt
desktops; tsunami-ng-gui starts it. Works with PySide6 or PyQt6."""
import os
from pathlib import Path, PurePosixPath
import signal
import sys

from tsunami_desktop import (BOOKMARK_FIELDS, BOOKMARK_HINT, DELETE_DETAIL, FOLDER_INFO, ICON, PALETTES,
                             RATE_SLIDER_STEPS, rate_from_slider, rate_meaning, slider_from_rate,
                             QUEUE_BUTTON, JOB_LISTS, ROOT_INFO, SITE_FIELDS, SITE_HINT, SITE_RANK,
                             THEME_CHOICES, TOOLKIT_CHOICES, VERIFIED_COLOURS, DesktopFileManager,
                             delete_prompt, describe_bookmark, find_rows, find_status, list_actions, next_found, sorted_listing,
                             qt_binding, site_draft, status_text)
from tsunami_manager import MAX_RATE_LIMIT, MIN_RATE_LIMIT, PRIORITIES, file_size, modified_time, printable
from tsunami_platform import WINDOWS, shell_icon
from tsunami_profiles import Bookmark, Connection, Site, SiteTree, check_name

if qt_binding() == "PyQt6":
    from PyQt6 import QtCore, QtGui, QtWidgets
    Signal = QtCore.pyqtSignal
else:
    from PySide6 import QtCore, QtGui, QtWidgets
    Signal = QtCore.Signal

Qt = QtCore.Qt
W = QtWidgets
SP = W.QStyle.StandardPixmap

# Theme icon names, with the style's own icon where the desktop has no icon theme.
ICONS = {
    "download": ("go-down", SP.SP_ArrowDown), "upload": ("go-up", SP.SP_ArrowUp),
    "up": ("go-up", SP.SP_FileDialogToParent), "folder": ("folder", SP.SP_DirIcon),
    "file": ("text-x-generic", SP.SP_FileIcon), "connect": ("network-connect", SP.SP_DialogApplyButton),
    "sites": ("folder-remote", SP.SP_DriveNetIcon), "bookmarks": ("bookmarks", SP.SP_DirLinkIcon),
    "refresh": ("view-refresh", SP.SP_BrowserReload), "cancel": ("process-stop", SP.SP_BrowserStop),
    "menu": ("application-menu", SP.SP_TitleBarMenuButton), "site": ("network-server", SP.SP_ComputerIcon),
    "bookmark": ("bookmark-new", SP.SP_DirLinkIcon), "root": ("bookmarks", SP.SP_DirHomeIcon),
    "media-playback-pause": ("media-playback-pause", SP.SP_MediaPause),
    "media-playback-start": ("media-playback-start", SP.SP_MediaPlay),
}


def windows_icon(suffix="", directory=False):
    """Explorer's icon for a file name suffix or a folder, as Windows has no icon theme; a null
    icon if it gives none."""
    found = QtGui.QIcon()
    if hasattr(QtGui.QImage, "fromHICON"):
        for large in (False, True):     # the large one is for scaled displays
            image = shell_icon(suffix, directory, large, QtGui.QImage.fromHICON)
            if image is not None and not image.isNull():
                found.addPixmap(QtGui.QPixmap.fromImage(image))
    return found


ICON_CACHE = {}     # icons by name, for the style in use: a long listing asks for "folder" thousands of times


def icon(name):
    found = ICON_CACHE.get(name)
    if found is None:
        theme, fallback = ICONS[name]
        found = windows_icon(directory=True) if WINDOWS and name == "folder" else QtGui.QIcon()
        if found.isNull():
            found = QtGui.QIcon.fromTheme(theme)
        if found.isNull() and theme == "application-menu":
            found = QtGui.QIcon.fromTheme("open-menu")
        found = ICON_CACHE[name] = found if not found.isNull() else W.QApplication.style().standardIcon(fallback)
    return found


FILE_ICONS = {}     # icons by MIME type name (on Windows by suffix), so a long listing looks each type up once


def file_icon(entry):
    """An icon for a file list row: a folder, or the theme's icon for the type the name suggests."""
    if entry.directory:
        return icon("folder")
    if WINDOWS:
        suffix = os.path.splitext(entry.name)[1].lower()
        found = FILE_ICONS.get(suffix)
        if found is None:
            found = windows_icon(suffix)
            found = FILE_ICONS[suffix] = found if not found.isNull() else icon("file")
        return found
    mime = QtCore.QMimeDatabase().mimeTypeForFile(entry.name, QtCore.QMimeDatabase.MatchMode.MatchExtension)
    found = FILE_ICONS.get(mime.name())
    if found is None:
        found = QtGui.QIcon.fromTheme(mime.iconName())
        if found.isNull():
            found = QtGui.QIcon.fromTheme(mime.genericIconName())
        if found.isNull():
            found = icon("file")
        FILE_ICONS[mime.name()] = found
    return found


def button(text, action, icon_name=None):
    widget = W.QPushButton(text)
    if icon_name:
        widget.setIcon(icon(icon_name))
    widget.clicked.connect(lambda _checked=False: action())
    return widget


def caption(text, buddy=None, name=None):
    widget = W.QLabel(text)
    if buddy is not None:
        widget.setBuddy(buddy)
    if name:
        widget.setObjectName(name)
    return widget


def line_edit(text="", placeholder="", width=None):
    widget = W.QLineEdit(text)
    widget.setPlaceholderText(placeholder)
    if width:
        widget.setMinimumWidth(width)
    return widget


def ask_name(parent, title, action, text="", changed_only=False):
    """Ask for a file or folder name; returns None when cancelled."""
    dialog = W.QDialog(parent)
    dialog.setWindowTitle(title)
    layout = W.QVBoxLayout(dialog)
    entry = line_edit(text, width=320)
    layout.addWidget(caption("Name", entry))
    layout.addWidget(entry)
    buttons = W.QDialogButtonBox(W.QDialogButtonBox.StandardButton.Cancel)
    ok = buttons.addButton(action, W.QDialogButtonBox.ButtonRole.AcceptRole)
    ok.setDefault(True)
    buttons.accepted.connect(dialog.accept)
    buttons.rejected.connect(dialog.reject)
    layout.addWidget(buttons)

    def update(_text=None):
        ok.setEnabled(bool(entry.text().strip()) and not (changed_only and entry.text() == text))
    entry.textChanged.connect(update)
    update()
    # Select the name without its extension, as file managers do.
    stem = text.rfind(".")
    entry.setSelection(0, stem if stem > 0 else len(text))
    entry.setFocus()
    return entry.text() if dialog.exec() == W.QDialog.DialogCode.Accepted else None


def ask_rate_limits(parent, download, upload):
    """Ask for the most a download and an upload may use, in KB/s; returns (download, upload),
    or None when cancelled. Each has a slider and a box kept in step as either changes."""
    dialog = W.QDialog(parent)
    dialog.setWindowTitle("Limit transfer rate")
    layout = W.QVBoxLayout(dialog)
    layout.addWidget(W.QLabel("The most each Tsunami transfer may use. Changes apply from the next file."))
    grid = W.QGridLayout()
    grid.setHorizontalSpacing(10)
    layout.addLayout(grid)
    boxes = []
    for row, (title, value) in enumerate((("Download", download), ("Upload", upload))):
        slider = W.QSlider(Qt.Orientation.Horizontal)
        slider.setRange(0, RATE_SLIDER_STEPS)
        slider.setPageStep(RATE_SLIDER_STEPS // 20)
        slider.setMinimumWidth(300)
        box = W.QSpinBox()
        box.setRange(MIN_RATE_LIMIT, MAX_RATE_LIMIT)
        box.setSingleStep(100)
        box.setGroupSeparatorShown(True)
        box.setSuffix(" KB/s")
        meaning = W.QLabel()
        meaning.setEnabled(False)       # drawn dimmed, as a note
        syncing = [False]

        def from_slider(position, box=box, syncing=syncing):
            if not syncing[0]:
                syncing[0] = True
                box.setValue(rate_from_slider(position))
                syncing[0] = False

        def from_box(value, slider=slider, meaning=meaning, syncing=syncing):
            # valueChanged comes with each digit typed, so the slider follows the typing.
            meaning.setText(rate_meaning(value))
            if not syncing[0]:
                syncing[0] = True
                slider.setValue(slider_from_rate(value))
                syncing[0] = False

        slider.valueChanged.connect(from_slider)
        box.valueChanged.connect(from_box)
        box.setValue(value)
        from_box(value)
        grid.addWidget(caption(title, box), row * 2, 0)
        grid.addWidget(slider, row * 2, 1)
        grid.addWidget(box, row * 2, 2)
        grid.addWidget(meaning, row * 2 + 1, 1, 1, 2)
        boxes.append(box)
    buttons = W.QDialogButtonBox(W.QDialogButtonBox.StandardButton.Cancel)
    ok = buttons.addButton("Limit", W.QDialogButtonBox.ButtonRole.AcceptRole)
    ok.setDefault(True)
    buttons.accepted.connect(dialog.accept)
    buttons.rejected.connect(dialog.reject)
    layout.addWidget(buttons)
    boxes[0].setFocus()
    if dialog.exec() != W.QDialog.DialogCode.Accepted:
        return None
    return tuple(box.value() for box in boxes)


def confirm(parent, question, detail, action="Delete", warning=True):
    box = W.QMessageBox(parent)
    box.setIcon(W.QMessageBox.Icon.Warning if warning else W.QMessageBox.Icon.Question)
    box.setWindowTitle("Tsunami NG")
    box.setText(question)
    if detail:
        box.setInformativeText(detail)
    go = box.addButton(action, W.QMessageBox.ButtonRole.DestructiveRole)
    cancel = box.addButton(W.QMessageBox.StandardButton.Cancel)
    box.setDefaultButton(cancel)
    box.exec()
    return box.clickedButton() is go


def tree(columns, header=True):
    view = W.QTreeWidget()
    view.setColumnCount(len(columns))
    view.setHeaderLabels(columns)
    view.setHeaderHidden(not header)
    view.setRootIsDecorated(False)
    view.setUniformRowHeights(True)
    view.setAllColumnsShowFocus(True)
    return view


class FindBar(QtCore.QObject):
    """Find as you type in a file list, as in a web browser: / (or Ctrl+F) opens a bar below
    the list, as does typing a name straight away; the first name holding the text is
    selected as it is typed. Up and Down (or F3) go between the names found, Enter goes back
    to the list, Escape closes the bar."""

    def __init__(self, view):
        super().__init__(view)
        self.view = view
        self.bar = W.QFrame(objectName="findBar")
        row = W.QHBoxLayout(self.bar)
        row.setContentsMargins(5, 4, 5, 4)
        self.entry = line_edit(placeholder="Find in this folder")
        self.entry.setClearButtonEnabled(True)
        self.entry.textChanged.connect(lambda _: self.find())
        self.entry.returnPressed.connect(self.close)
        self.status = W.QLabel()
        self.status.setMinimumWidth(80)
        close = W.QToolButton(text="✕", autoRaise=True, toolTip="Close the find bar (Escape)")
        close.clicked.connect(self.close)
        row.addWidget(self.entry, 1)
        row.addWidget(self.status)
        row.addWidget(close)
        self.bar.hide()
        view.installEventFilter(self)
        self.entry.installEventFilter(self)

    def eventFilter(self, watched, event):
        kind = event.type()
        if watched is self.entry:
            if kind == QtCore.QEvent.Type.ShortcutOverride and event.key() == Qt.Key.Key_Escape:
                event.accept()      # Escape closes the bar, not the window's Escape (cancel)
                return True
            if kind == QtCore.QEvent.Type.KeyPress:
                key, shift = event.key(), event.modifiers() & Qt.KeyboardModifier.ShiftModifier
                if key == Qt.Key.Key_Escape:
                    self.close()
                elif key == Qt.Key.Key_Down or (key == Qt.Key.Key_F3 and not shift):
                    self.find_next(1)
                elif key in (Qt.Key.Key_Up, Qt.Key.Key_F3):
                    self.find_next(-1)
                else:
                    return False
                return True
            return False
        if kind == QtCore.QEvent.Type.KeyPress:
            if event.matches(QtGui.QKeySequence.StandardKey.Find):
                self.open("")
                return True
            text = event.text()
            modifiers = event.modifiers() & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier
                                             | Qt.KeyboardModifier.MetaModifier)
            if not modifiers and len(text) == 1 and text.isprintable() and not text.isspace():
                self.open("" if text == "/" else text)
                return True
        return False

    def open(self, text):
        self.bar.show()
        self.entry.setFocus()
        if text or not self.entry.text():
            self.entry.setText(text)
        else:
            self.entry.selectAll()      # / again: what was looked for, ready to replace
        self.find()

    def close(self):
        if self.bar.isVisible():
            self.bar.hide()
            self.view.setFocus()

    def hide(self):
        self.bar.hide()

    def names(self):
        return [self.view.topLevelItem(row).text(0) for row in range(self.view.topLevelItemCount())]

    def find(self):
        found, row = find_rows(self.names(), self.entry.text())
        if row is not None:
            self.go_to(row)
        self.show_found(found, row)

    def find_next(self, step):
        found, _ = find_rows(self.names(), self.entry.text())
        current = self.view.currentItem()
        row = next_found(found, self.view.indexOfTopLevelItem(current) if current is not None else -1, step)
        if row is not None:
            self.go_to(row)
        self.show_found(found, row)

    def show_found(self, found, row):
        text = self.entry.text()
        self.status.setText(find_status(found, row) if text else "")
        self.status.setStyleSheet("color: #d9534f;" if text and not found else "")

    def go_to(self, row):
        item = self.view.topLevelItem(row)
        self.view.setCurrentItem(item)      # selects it alone
        self.view.scrollToItem(item, W.QAbstractItemView.ScrollHint.PositionAtCenter)


class ClearOnEmptyClick(QtCore.QObject):
    """Clears a view's selection when the empty space below its rows is clicked."""
    def __init__(self, view):
        super().__init__(view)
        self.view = view
        view.viewport().installEventFilter(self)

    def eventFilter(self, watched, event):
        if (event.type() == QtCore.QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton
                and self.view.itemAt(event.position().toPoint()) is None):
            self.view.clearSelection()
        return False


def popup(menu, view, position):
    menu.exec(view.viewport().mapToGlobal(position))


class Themes:
    """Light, dark or the desktop's own look. "Follow system" leaves Qt's platform theme alone,
    so Plasma's colour scheme, and its changes, apply as they do to other KDE apps."""

    def __init__(self, app):
        self.app = app
        self.native_style = app.style().name()
        self.native_palette = QtGui.QPalette(app.palette())
        self.choice = None

    def system_dark(self):
        hints = self.app.styleHints()
        if hasattr(hints, "colorScheme"):
            scheme = hints.colorScheme()
            if scheme != Qt.ColorScheme.Unknown:
                return scheme == Qt.ColorScheme.Dark
        return self.native_palette.color(QtGui.QPalette.ColorRole.Window).lightness() < 128

    def apply(self, choice):
        if choice == "system":
            if self.choice not in (None, "system"):
                self.app.setStyle(self.native_style)
                self.app.setPalette(self.native_palette)
            colours = None
        else:
            colours = PALETTES[choice]
            self.app.setStyle(W.QStyleFactory.create("Fusion"))
            self.app.setPalette(self.palette(colours))
        self.choice = choice
        self.app.setStyleSheet(self.style_sheet(colours))
        ICON_CACHE.clear()      # the fallback icons come from the style

    @staticmethod
    def palette(colours):
        role, group = QtGui.QPalette.ColorRole, QtGui.QPalette.ColorGroup
        colour = QtGui.QColor
        palette = QtGui.QPalette()
        for name, key in ((role.Window, "window"), (role.WindowText, "text"), (role.Base, "base"),
                          (role.AlternateBase, "alternate"), (role.Text, "text"), (role.Button, "button"),
                          (role.ButtonText, "text"), (role.ToolTipBase, "header"), (role.ToolTipText, "text"),
                          (role.Highlight, "selected"), (role.PlaceholderText, "status"),
                          (role.Link, "primary_hover")):
            palette.setColor(name, colour(colours[key]))
        palette.setColor(role.HighlightedText, colour("#ffffff"))
        for name in (role.Text, role.ButtonText, role.WindowText):
            palette.setColor(group.Disabled, name, colour(colours["disabled_text"]))
        return palette

    @staticmethod
    def style_sheet(colours):
        brand = PALETTES["dark" if colours is PALETTES["dark"] else "light"]
        sheet = f"""
            #brand {{ background: {brand['brand']}; }}
            #wordmark {{ color: {brand['brand_text']}; font-size: 19px; font-weight: bold; }}
            #connectionStatus {{ color: {brand['brand_dim']}; }}
            #brand QToolButton {{ color: {brand['brand_text']}; }}
            #panelTitle {{ font-weight: bold; }}
        """
        if colours is None:
            return sheet
        return sheet + f"""
            #connectStrip {{ background: {colours['strip']}; }}
            #panelHeader {{ background: {colours['header']}; }}
            #panelTitle {{ color: {colours['title']}; }}
            #pathBar, #findBar {{ background: {colours['path']}; }}
            #statusText {{ color: {colours['status']}; }}
            QPushButton#primary {{ background: {colours['primary']}; color: {colours['primary_text']};
                                   font-weight: bold; border: none; border-radius: 4px; padding: 6px 14px; }}
            QPushButton#primary:hover {{ background: {colours['primary_hover']}; }}
            QPushButton#primary:disabled {{ background: {colours['disabled']}; color: {colours['disabled_text']}; }}
        """


class FileItem(W.QTreeWidgetItem):
    """A row of a file list. The list is put in order before its rows are made (see
    SitePane.show_entries), not by the view."""

    def __init__(self, entry):
        super().__init__([printable(entry.name), "" if entry.directory else file_size(entry.size),
                          "Folder" if entry.directory else "File",
                          "" if entry.name == ".." else modified_time(entry.modified)])
        self.entry = entry
        self.setIcon(0, file_icon(entry))
        self.setToolTip(0, printable(entry.name))
        self.setTextAlignment(1, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)


class PathItem(W.QTreeWidgetItem):
    def __init__(self, parent, name, path):
        super().__init__(parent, [name])
        self.path = path
        self.setIcon(0, icon("folder"))


class SitePane(W.QWidget):
    def __init__(self, manager, remote):
        super().__init__()
        self.manager, self.remote = manager, remote
        self.shared_files = remote and manager.direct
        self.entries = None
        self.current_path = None
        layout = W.QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        header = W.QFrame(objectName="panelHeader")
        row = W.QHBoxLayout(header)
        row.setContentsMargins(9, 6, 9, 6)
        row.addWidget(caption("Remote site" if remote else "Local site", name="panelTitle"), 1)
        self.transfer = button("Download" if remote else "Upload", self.copy, "download" if remote else "upload")
        self.transfer.setEnabled(False)
        row.addWidget(self.transfer)
        layout.addWidget(header)

        self.path = None
        if not self.shared_files:
            bar = W.QFrame(objectName="pathBar")
            row = W.QHBoxLayout(bar)
            row.setContentsMargins(5, 5, 5, 5)
            self.up = button("Up", self.parent_directory, "up")
            self.path = line_edit(placeholder="Connect to browse remote files" if remote else "Local directory")
            self.path.returnPressed.connect(lambda: self.navigate(self.path.text()))
            row.addWidget(self.up)
            row.addWidget(self.path, 1)
            layout.addWidget(bar)

        self.files = tree(["Name", "Size", "Type", "Modified"])
        self.files.setSelectionMode(W.QAbstractItemView.SelectionMode.ExtendedSelection)
        ClearOnEmptyClick(self.files)
        # Sorted here, in Python, before the rows are made: the view's own sorting compares
        # thousands of rows a pair at a time. A click on a heading still flips its arrow.
        header = self.files.header()
        header.setSectionsClickable(True)
        header.setSortIndicatorShown(True)
        header.setSortIndicator(-1, Qt.SortOrder.AscendingOrder)
        header.sortIndicatorChanged.connect(lambda *_: self.reorder())
        self.files.header().setStretchLastSection(False)
        self.files.header().setSectionResizeMode(0, W.QHeaderView.ResizeMode.Stretch)
        self.files.setColumnWidth(1, 92)
        self.files.setColumnWidth(2, 80)
        self.files.setColumnWidth(3, 130)
        self.files.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.files.customContextMenuRequested.connect(self.context_menu)
        self.files.itemActivated.connect(self.open_file)
        self.files.itemSelectionChanged.connect(self.update_controls)
        self.files.setMinimumHeight(115)
        for key, action in ((Qt.Key.Key_F2, self.rename), (Qt.Key.Key_Delete, self.delete)):
            shortcut = QtGui.QShortcut(QtGui.QKeySequence(key), self.files)
            shortcut.setContext(Qt.ShortcutContext.WidgetShortcut)
            shortcut.activated.connect(action)

        self.finder = FindBar(self.files)
        file_area = W.QWidget()
        column = W.QVBoxLayout(file_area)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(0)
        column.addWidget(self.files, 1)
        column.addWidget(self.finder.bar)

        self.folders = None
        if self.shared_files:
            layout.addWidget(file_area, 1)
        else:
            self.folders = tree([""], header=False)
            self.folders.setRootIsDecorated(True)
            self.folders.setMinimumHeight(84)
            self.folders.itemActivated.connect(lambda item, _column: self.navigate(item.path))
            split = W.QSplitter(Qt.Orientation.Vertical)
            split.setChildrenCollapsible(False)
            split.addWidget(self.folders)
            split.addWidget(file_area)
            split.setStretchFactor(1, 1)
            split.setSizes([120, 400])
            layout.addWidget(split, 1)
        self.update_controls()

    def set_folders_visible(self, visible):
        if self.folders is not None:
            self.folders.setVisible(visible)

    def selected(self):
        return [item.entry for item in self.files.selectedItems()]

    def update_controls(self):
        manager = self.manager
        connected = manager.managed is not None and not manager.starting
        nav = not self.remote or (connected and not manager.browse_task)
        if self.path is not None:
            self.path.setEnabled(nav)
            self.up.setEnabled(nav and self.current_path is not None
                               and self.current_path.parent != self.current_path)
        can_copy = connected or (self.remote and manager.direct)
        # Folders on a shared-file server cannot be walked, so only files are offered there.
        self.transfer.setEnabled(can_copy and any(
            item.name != ".." and not (item.directory and manager.direct) for item in self.selected()))

    def reorder(self):
        """Show the same listing again, after the folders-before-files choice changes."""
        if self.entries is not None:
            self.show_entries(self.entries, self.current_path, force=True)

    SORT_KEYS = {0: "name", 1: "size", 2: "type", 3: "modified"}     # by column

    def show_entries(self, entries, path, force=False):
        if force or self.entries is not entries or self.current_path != path:
            same_directory = path == self.current_path
            selected = {entry.name for entry in self.selected()} if same_directory else set()
            # Keep unsent edits in the address field while the same listing refreshes.
            if self.path is not None and (not same_directory or self.entries is None):
                self.path.setText(printable(path) if path is not None else "")
            if not same_directory:
                self.finder.hide()          # what was looked for was in the folder left
            self.entries, self.current_path = entries, path
            scrolled_to = self.files.verticalScrollBar().value() if same_directory else 0
            self.files.setUpdatesEnabled(False)
            self.files.clear()
            header = self.files.header()
            items = [FileItem(entry) for entry in sorted_listing(
                entries, self.manager.folders_first, self.SORT_KEYS.get(header.sortIndicatorSection()),
                header.sortIndicatorOrder() == Qt.SortOrder.DescendingOrder)]
            self.files.addTopLevelItems(items)
            for item in items:
                if item.entry.name in selected:
                    item.setSelected(True)
            self.files.verticalScrollBar().setValue(scrolled_to)
            self.files.setUpdatesEnabled(True)
            if self.folders is not None:
                self.show_folders(path, entries)
        self.update_controls()

    def show_folders(self, path, entries):
        self.folders.clear()
        if path is None:
            return
        node = None
        for directory in [*reversed(path.parents), path]:
            name = printable(directory.name or str(directory))
            node = PathItem(node if node is not None else self.folders, name, directory)
            node.setExpanded(True)
        for entry in entries:
            if entry.directory and entry.name != "..":
                PathItem(node, printable(entry.name), path / entry.name)
        node.setExpanded(True)
        self.folders.setCurrentItem(node)
        self.folders.scrollToItem(node)

    def parent_directory(self):
        if self.current_path is not None:
            self.navigate(self.current_path.parent)

    def navigate(self, target):
        self.manager.navigate(self.remote, target)

    def open_file(self, item, _column=0):
        if item.entry.directory:
            self.manager.open_directory(self.remote, item.entry)
        else:
            self.manager.enqueue(self.remote, item.entry)

    def deletable(self):
        entries = [entry for entry in self.selected() if entry.name != ".."]
        return entries if self.manager.can_change(self.remote) else []

    def renamable(self):
        selected = self.selected()
        return (selected[0] if self.manager.can_change(self.remote) and len(selected) == 1
                and selected[0].name != ".." else None)

    def context_menu(self, position):
        item = self.files.itemAt(position)
        if item is None:
            self.files.clearSelection()
        menu = W.QMenu(self)
        opening = () if self.remote else (("Open", self.open_with_default, bool(self.openable())), None)
        for entry in (*opening,
                      ("Queue download" if self.remote else "Queue upload", self.copy, self.transfer.isEnabled()),
                      ("Download now" if self.remote else "Upload now", self.copy_now, self.transfer.isEnabled()),
                      ("Rename…", self.rename, self.renamable() is not None),
                      ("Delete…", self.delete, bool(self.deletable())),
                      None,
                      ("New folder…", self.make_directory, self.manager.can_change(self.remote))):
            if entry is None:
                menu.addSeparator()
                continue
            text, action, enabled = entry
            menu.addAction(text, action).setEnabled(enabled)
        popup(menu, self.files, position)

    def openable(self):
        """The selected local files, which Open hands to their default applications."""
        if self.remote:
            return []
        return [self.manager.local_dir / entry.name for entry in self.selected()
                if not entry.directory and entry.name != ".."]

    def open_with_default(self):
        for path in self.openable():
            if not QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(str(path))):
                self.manager.log(f"Could not open {path}: no application is set for this kind of file")

    def rename(self):
        entry = self.renamable()
        if entry is None:
            return
        name = ask_name(self.window(), "Rename", "Rename", entry.name, changed_only=True)
        if name is not None:
            self.manager.rename(self.remote, entry, name)

    def delete(self):
        entries = self.deletable()
        if entries and confirm(self.window(), *delete_prompt(
                entries, self.remote, self.manager.waiting_to_delete(self.remote, entries))):
            self.manager.delete(self.remote, entries)

    def make_directory(self):
        if not self.manager.can_change(self.remote):
            return
        name = ask_name(self.window(), "New folder", "Create")
        if name is not None:
            self.manager.make_directory(self.remote, name)

    def copy(self):
        for entry in self.selected():
            if entry.name != "..":
                self.manager.enqueue(self.remote, entry)

    def copy_now(self):
        """Queue the selection ahead of everything else and start the queue if it is stopped."""
        self.manager.transfer_now(self.remote, self.selected())


class SiteEntry(W.QTreeWidgetItem):
    """A row of the Site Manager: the root, a folder, a site (with its fields) or a bookmark."""

    def __init__(self, kind, name, draft=None):
        super().__init__([name])
        self.kind, self.name, self.draft = kind, name, draft
        self.setIcon(0, icon(kind))
        flags = Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsDropEnabled
        if kind != "root":
            flags |= Qt.ItemFlag.ItemIsDragEnabled | Qt.ItemFlag.ItemIsEditable
        self.setFlags(flags)

    def entries(self):
        return [self.child(index) for index in range(self.childCount())]


class SiteTreeView(W.QTreeWidget):
    """Lets the Site Manager decide where a dragged row may go, and move it itself."""

    def __init__(self, dialog):
        super().__init__()
        self.dialog = dialog
        self.setHeaderHidden(True)
        self.setDragDropMode(W.QAbstractItemView.DragDropMode.InternalMove)
        self.setDefaultDropAction(Qt.DropAction.MoveAction)
        self.setEditTriggers(W.QAbstractItemView.EditTrigger.NoEditTriggers)

    def dropEvent(self, event):
        source = self.currentItem()
        target = self.itemAt(event.position().toPoint())
        beside = self.dropIndicatorPosition() in (W.QAbstractItemView.DropIndicatorPosition.AboveItem,
                                                  W.QAbstractItemView.DropIndicatorPosition.BelowItem)
        # Ignoring the action keeps Qt from moving or removing the row as well.
        event.setDropAction(Qt.DropAction.IgnoreAction)
        event.accept()
        if source is not None:
            self.dialog.dropped(source, target, beside)


class SiteManager(W.QDialog):
    """A tree of folders, sites and bookmarks. Changes are kept in the tree until
    OK or Connect saves them all at once; Cancel discards them."""

    def __init__(self, manager, select_site=None):
        super().__init__(manager.window)
        self.manager = manager
        self.loading = False
        self.setWindowTitle("Site Manager")
        self.resize(900, 520)
        layout = W.QVBoxLayout(self)
        columns = W.QSplitter(Qt.Orientation.Horizontal)
        columns.setChildrenCollapsible(False)
        layout.addWidget(columns, 1)

        left = W.QWidget()
        side = W.QVBoxLayout(left)
        side.setContentsMargins(0, 0, 6, 0)
        side.addWidget(caption("Select entry:"))
        self.tree = SiteTreeView(self)
        self.tree.setMinimumSize(280, 260)
        self.tree.currentItemChanged.connect(lambda *_: self.show_selected())
        self.tree.itemActivated.connect(lambda *_: self.finish(connect=True))
        self.tree.itemChanged.connect(self.renamed)
        for key, action in ((Qt.Key.Key_F2, self.rename), (Qt.Key.Key_Delete, self.delete)):
            shortcut = QtGui.QShortcut(QtGui.QKeySequence(key), self.tree)
            shortcut.setContext(Qt.ShortcutContext.WidgetShortcut)
            shortcut.activated.connect(action)
        side.addWidget(self.tree, 1)
        grid = W.QGridLayout()
        self.buttons = {}
        for index, (key, text, action) in enumerate((
                ("site", "New site", self.new_site), ("folder", "New folder", self.new_folder),
                ("bookmark", "New bookmark", self.new_bookmark), ("rename", "Rename", self.rename),
                ("delete", "Delete", self.delete), ("duplicate", "Duplicate", self.duplicate))):
            self.buttons[key] = button(text, action)
            grid.addWidget(self.buttons[key], index // 2, index % 2)
        side.addLayout(grid)
        columns.addWidget(left)

        self.pages = W.QStackedWidget()
        self.page_index = {}
        for name, page in (("info", self.info_page()), ("site", self.site_page()),
                           ("bookmark", self.bookmark_page())):
            self.page_index[name] = self.pages.addWidget(page)
        columns.addWidget(self.pages)
        columns.setStretchFactor(1, 1)

        self.message = W.QLabel("")
        self.message.setWordWrap(True)
        layout.addWidget(self.message)
        box = W.QDialogButtonBox()
        self.connect_button = box.addButton("Connect", W.QDialogButtonBox.ButtonRole.ActionRole)
        self.connect_button.clicked.connect(lambda: self.finish(connect=True))
        ok = box.addButton(W.QDialogButtonBox.StandardButton.Ok)
        ok.setDefault(True)
        ok.clicked.connect(lambda: self.finish(connect=False))
        box.addButton(W.QDialogButtonBox.StandardButton.Cancel).clicked.connect(self.reject)
        layout.addWidget(box)

        self.revision = None
        try:
            saved, self.revision = manager.profiles.read()
        except (OSError, ValueError) as error:
            saved = SiteTree()
            self.message.setText(f"{error}. Saving will replace the saved servers.")
            self.revision = False
        self.loading = True
        self.root = SiteEntry("root", "My Sites")
        self.tree.addTopLevelItem(self.root)
        folders = {"": self.root}
        for path in saved.folders:
            self.folder_row(path, folders)
        selected = self.root
        for site in saved.sites:
            row = self.insert(self.folder_row(site.folder, folders), "site", site.name,
                              site_draft(site.connection))
            for bookmark in site.bookmarks:
                self.insert(row, "bookmark", bookmark.name, {"remote_directory": bookmark.remote_directory,
                                                             "local_directory": bookmark.local_directory})
            if site.name == (select_site or manager.current_site):
                selected = row
        self.loading = False
        self.tree.expandAll()
        self.select(selected)

    # Pages of the editor on the right

    def info_page(self):
        page = W.QWidget()
        layout = W.QVBoxLayout(page)
        self.info_title = caption("", name="panelTitle")
        self.info_text = W.QLabel("")
        self.info_text.setWordWrap(True)
        layout.addWidget(self.info_title)
        layout.addWidget(self.info_text)
        layout.addStretch(1)
        return page

    def fields_page(self, fields, hint, extra=None):
        page = W.QWidget()
        grid = W.QGridLayout(page)
        title = caption("", name="panelTitle")
        grid.addWidget(title, 0, 0, 1, 3)
        entries = {}
        for row, (key, text, placeholder) in enumerate(fields, 1):
            entry = line_edit(placeholder=placeholder)
            entry.textEdited.connect(lambda value, key=key: self.field_changed(key, value))
            entry.returnPressed.connect(lambda: self.finish(connect=True))
            grid.addWidget(caption(text, entry), row, 0)
            grid.addWidget(entry, row, 1)
            entries[key] = entry
        row = len(fields) + 1
        if extra:
            row = extra(grid, row)
        note = W.QLabel(hint)
        note.setWordWrap(True)
        note.setEnabled(False)
        grid.addWidget(note, row, 0, 1, 3)
        grid.setRowStretch(row + 1, 1)
        grid.setColumnStretch(1, 1)
        return page, title, entries

    def site_page(self):
        page, self.site_title, self.site_fields = self.fields_page(SITE_FIELDS, SITE_HINT)
        return page

    def bookmark_page(self):
        def extra(grid, row):
            grid.addWidget(button("Browse…", self.browse_local), 2, 2)
            self.current_button = button("Use current directories", self.use_current)
            grid.addWidget(self.current_button, row, 1, Qt.AlignmentFlag.AlignLeft)
            return row + 1
        page, self.bookmark_title, self.bookmark_fields = self.fields_page(BOOKMARK_FIELDS, BOOKMARK_HINT, extra)
        return page

    # Tree helpers

    def folder_row(self, path, folders):
        if path not in folders:
            parent, _, name = path.rpartition("/")
            folders[path] = self.insert(self.folder_row(parent, folders), "folder", name, None)
        return folders[path]

    @staticmethod
    def sort_key(kind, name):
        return (SITE_RANK[kind], name.casefold(), name)

    def place(self, parent, row):
        """Put row among parent's children: folders, then sites, then bookmarks, each by name."""
        key = self.sort_key(row.kind, row.name)
        position = next((index for index, child in enumerate(parent.entries())
                         if self.sort_key(child.kind, child.name) > key), parent.childCount())
        parent.insertChild(position, row)
        return row

    def insert(self, parent, kind, name, data):
        return self.place(parent, SiteEntry(kind, name, data))

    def move(self, row, parent, name=None):
        """Move a row and everything under it to parent, renaming it if name is given."""
        expanded = {id(item) for item in [row, *self.all_rows(row)] if item.isExpanded()}
        old_parent = row.parent()
        old_parent.takeChild(old_parent.indexOfChild(row))
        if name is not None:
            self.loading = True
            row.name = name
            row.setText(0, name)
            self.loading = False
        self.place(parent, row)
        for item in [row, *self.all_rows(row)]:
            item.setExpanded(id(item) in expanded or item.kind == "site")
        parent.setExpanded(True)
        return row

    def selected(self):
        return self.tree.currentItem()

    def select(self, row):
        self.tree.setCurrentItem(row)
        self.tree.scrollToItem(row)

    @staticmethod
    def folder_of(row):
        """The folder (or root) a new site or folder goes in, given the selected row."""
        while row.kind not in ("root", "folder"):
            row = row.parent()
        return row

    @staticmethod
    def site_of(row):
        if row is not None and row.kind == "bookmark":
            row = row.parent()
        return row if row is not None and row.kind == "site" else None

    @staticmethod
    def folder_path(row):
        names = []
        while row.kind == "folder":
            names.append(row.name)
            row = row.parent()
        return "/".join(reversed(names))

    def all_rows(self, row):
        """Every row under row, at any depth."""
        for child in row.entries():
            yield child
            yield from self.all_rows(child)

    def name_taken(self, kind, name, parent, ignore=None):
        """Sites need names unique everywhere; folders and bookmarks only among their siblings."""
        rows = self.all_rows(self.root) if kind == "site" else parent.entries()
        return any(row.kind == kind and row.name == name and row is not ignore for row in rows)

    def unique_name(self, kind, base, parent):
        name, number = base, 2
        while self.name_taken(kind, name, parent):
            name, number = f"{base} {number}", number + 1
        return name

    # Showing and editing the selected entry

    def show_selected(self):
        row = self.selected()
        kind = row.kind if row is not None else None
        site = self.site_of(row)
        self.buttons["site"].setEnabled(row is not None)
        self.buttons["folder"].setEnabled(row is not None)
        self.buttons["bookmark"].setEnabled(site is not None)
        for key in ("rename", "delete"):
            self.buttons[key].setEnabled(kind in ("folder", "site", "bookmark"))
        self.buttons["duplicate"].setEnabled(kind in ("site", "bookmark"))
        self.connect_button.setEnabled(site is not None)
        if kind == "site":
            self.site_title.setText(row.name)
            for key, entry in self.site_fields.items():
                entry.setText(row.draft[key])
            self.pages.setCurrentIndex(self.page_index["site"])
        elif kind == "bookmark":
            self.bookmark_title.setText(f"{site.name} › {row.name}")
            for key, entry in self.bookmark_fields.items():
                entry.setText(row.draft[key])
            connected = self.connected_to(site)
            self.current_button.setEnabled(connected)
            self.current_button.setToolTip("" if connected else "Connect to this site to use its current directories")
            self.pages.setCurrentIndex(self.page_index["bookmark"])
        else:
            self.info_title.setText(row.name if kind == "folder" else "My Sites")
            self.info_text.setText(FOLDER_INFO if kind == "folder" else ROOT_INFO)
            self.pages.setCurrentIndex(self.page_index["info"])

    def field_changed(self, key, value):
        row = self.selected()
        if row is not None and row.draft is not None:
            row.draft[key] = value
            self.message.setText("")

    def connected_to(self, site):
        manager = self.manager
        return manager.managed is not None and not manager.starting and manager.current_site == site.name

    def use_current(self):
        values = {"remote_directory": self.manager.remote_directory, "local_directory": str(self.manager.local_dir)}
        for key, value in values.items():
            self.bookmark_fields[key].setText(value)
            self.field_changed(key, value)

    def browse_local(self):
        current = self.bookmark_fields["local_directory"].text().strip()
        start = (str(Path(current).expanduser()) if current and Path(current).expanduser().is_dir()
                 else str(self.manager.local_dir))
        chosen = W.QFileDialog.getExistingDirectory(self, "Local directory", start)
        if chosen:
            self.bookmark_fields["local_directory"].setText(chosen)
            self.field_changed("local_directory", chosen)

    # Buttons

    def new_site(self):
        row = self.selected()
        if row is None:
            return
        parent = self.folder_of(row)
        draft = site_draft(Connection("", tsunami_port=self.manager.port))
        draft.update({key: value for key, value in self.manager.connection_fields().items() if key in draft})
        self.start_rename(self.insert(parent, "site", self.unique_name("site", "New site", parent), draft))

    def new_folder(self):
        row = self.selected()
        if row is None:
            return
        parent = self.folder_of(row)
        self.start_rename(self.insert(parent, "folder", self.unique_name("folder", "New folder", parent), None))

    def new_bookmark(self):
        site = self.site_of(self.selected())
        if site is None:
            return
        connected = self.connected_to(site)
        remote = self.manager.remote_directory if connected else ""
        base = PurePosixPath(remote).name if remote not in ("", ".") else "New bookmark"
        draft = {"remote_directory": remote, "local_directory": str(self.manager.local_dir) if connected else ""}
        site.setExpanded(True)
        self.start_rename(self.insert(site, "bookmark", self.unique_name("bookmark", base, site), draft))

    def duplicate(self):
        row = self.selected()
        if row is None or row.kind not in ("site", "bookmark"):
            return
        parent = row.parent()
        copy = self.insert(parent, row.kind, self.unique_name(row.kind, f"{row.name} (copy)", parent),
                           dict(row.draft))
        for child in row.entries():
            self.insert(copy, "bookmark", child.name, dict(child.draft))
        copy.setExpanded(True)
        self.start_rename(copy)

    def start_rename(self, row):
        self.select(row)
        self.tree.editItem(row, 0)

    def rename(self):
        row = self.selected()
        if row is not None and row.kind != "root":
            self.start_rename(row)

    def renamed(self, row, _column):
        if self.loading or row.text(0) == row.name:
            return
        text, old = row.text(0), row.name
        self.loading = True
        row.setText(0, old)     # until the new name is accepted
        self.loading = False
        try:
            name = check_name(text, row.kind)
        except ValueError as error:
            self.message.setText(str(error))
            return
        if name == old:
            return
        if self.name_taken(row.kind, name, row.parent(), ignore=row):
            self.message.setText(f"There is already a {row.kind} named {name!r}"
                                 + ("" if row.kind == "site" else " here"))
            return
        # Moving the row from inside its own edit would upset the editor, so wait a moment.
        QtCore.QTimer.singleShot(0, lambda: self.select(self.move(row, row.parent(), name)))
        self.message.setText("")

    def delete(self):
        row = self.selected()
        if row is None or row.kind == "root":
            return
        detail = DELETE_DETAIL.get(row.kind) if row.childCount() else None
        if confirm(self, f"Delete the {row.kind} “{row.name}”?", detail, warning=False):
            parent = row.parent()
            parent.takeChild(parent.indexOfChild(row))
            self.select(parent)

    # Drag and drop: sites and folders go into folders, bookmarks into sites

    def dropped(self, source, target, beside):
        if source.kind == "root":
            return
        destination = self.drop_target(source, target, beside)
        if destination is not None:
            self.select(self.move(source, destination))

    def drop_target(self, source, target, beside):
        """The row a dragged row would move into, or None if it cannot go there."""
        if target is None:
            target, beside = self.root, False
        if source.kind == "bookmark":
            target = self.site_of(target)
        else:
            if target.kind == "folder" and beside:
                target = target.parent()
            target = self.folder_of(target)
        if target is None or source.parent() is target:
            return None
        if source.kind == "folder":
            ancestor = target
            while ancestor is not None:
                if ancestor is source:
                    return None
                ancestor = ancestor.parent()
        if source.kind != "site" and self.name_taken(source.kind, source.name, target):
            self.message.setText(f"There is already a {source.kind} named {source.name!r} there")
            return None
        return target

    # Saving

    def collect(self):
        """Build the SiteTree from the rows; on error, select the row at fault and raise ValueError."""
        result = SiteTree()
        for row in self.all_rows(self.root):
            if row.kind == "folder":
                result.folders.append(self.folder_path(row))
            elif row.kind == "site":
                try:
                    connection = Connection.from_fields(**row.draft)
                except ValueError as error:
                    self.select(row)
                    raise ValueError(f"Site {row.name!r}: {error}") from error
                bookmarks = []
                for child in row.entries():
                    try:
                        bookmarks.append(Bookmark(child.name, **child.draft).checked())
                    except ValueError:
                        self.select(child)
                        raise
                result.sites.append(Site(row.name, connection, self.folder_path(row.parent()), bookmarks))
        return result

    def save(self):
        try:
            saved = self.manager.profiles.write(self.collect(), self.revision)
        except (OSError, ValueError) as error:
            self.message.setText(str(error))
            return None
        self.revision = self.manager.profiles.read()[1]
        return saved

    def finish(self, connect):
        row = self.selected()
        site_row = self.site_of(row) if connect else None
        if connect and site_row is None:
            return
        if connect and self.manager.busy:
            self.message.setText("Wait for transfers and browsing to finish before connecting")
            return
        saved = self.save()
        if saved is None:
            return
        self.accept()
        if connect:
            site = saved.site(site_row.name)
            if row.kind == "bookmark":
                self.manager.open_bookmark(site, next(item for item in site.bookmarks if item.name == row.name))
            else:
                self.manager.use_server(site.connection, site.name)


class QueueItem(W.QTreeWidgetItem):
    def __init__(self, values, job, verified):
        super().__init__(list(values))
        self.job, self.verified = job, verified
        self.show_verified()

    def show_verified(self):
        if self.verified < 0:
            return
        colour = VERIFIED_COLOURS.get(self.job.verified)
        self.setForeground(self.verified, QtGui.QBrush(QtGui.QColor(colour)) if colour else QtGui.QBrush())
        font = self.font(self.verified)
        font.setBold(self.job.verified == "Mismatch")
        self.setFont(self.verified, font)


class JobView:
    """One tab of transfers."""

    def __init__(self, manager, spec):
        self.manager, self.spec = manager, spec
        self.view = tree([title for title, _ in spec.columns])
        for index, (_title, width) in enumerate(spec.columns):
            self.view.setColumnWidth(index, width)
        # As in a spreadsheet: double-clicking the divider after a heading fits the column
        # to its widest text, heading included.
        self.view.header().sectionHandleDoubleClicked.connect(self.view.resizeColumnToContents)
        self.view.setSelectionMode(W.QAbstractItemView.SelectionMode.ExtendedSelection)
        self.view.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.view.customContextMenuRequested.connect(lambda position: manager.job_menu(self, position))
        # Delete removes the selected rows, as the menu's Remove does; running transfers stay.
        remove = QtGui.QShortcut(QtGui.QKeySequence(Qt.Key.Key_Delete), self.view)
        remove.setContext(Qt.ShortcutContext.WidgetShortcut)
        remove.activated.connect(lambda: self.selected() and (manager.remove_jobs(self.selected()),
                                                              manager.update_views()))
        self.items, self.rows, self.identities = [], None, None

    def selected(self):
        return [item.job for item in self.view.selectedItems()]

    def show_verified_column(self, visible):
        if self.spec.verified >= 0:
            self.view.setColumnHidden(self.spec.verified, not visible)

    def update(self, queue):
        """Show this tab's jobs; returns how many there are."""
        jobs = self.spec.jobs(queue)
        rows = tuple(self.spec.row(job) for job in jobs)
        identities = [id(job) for job in jobs]
        if identities == self.identities:
            # Same jobs in the same order: update only the rows that changed, such as progress.
            for item, new, old in zip(self.items, rows, self.rows):
                if new != old:
                    for column, (value, previous) in enumerate(zip(new, old)):
                        if value != previous:
                            item.setText(column, value)
                    item.show_verified()
            self.rows = rows
        elif rows != self.rows or identities != self.identities:
            # Rebuilding the rows drops the selection, so restore it by job.
            selected = {id(job) for job in self.selected()}
            self.view.clear()
            self.items = [QueueItem(row, job, self.spec.verified) for row, job in zip(rows, jobs)]
            self.view.addTopLevelItems(self.items)
            for item in self.items:
                item.setSelected(id(item.job) in selected)
            self.rows, self.identities = rows, identities
        return len(jobs)


class Window(W.QMainWindow):
    def __init__(self, manager):
        super().__init__()
        self.manager = manager

    def closeEvent(self, event):
        self.manager.quit()
        event.accept()


class Bridge(QtCore.QObject):
    """Carries wake-ups from transfer threads to the main thread."""
    woke = Signal()


class DesktopManager(DesktopFileManager):
    def __init__(self, app, *options):
        super().__init__(*options)
        self.app = app
        self.themes = Themes(app)
        self.themes.apply(self.gui_theme)
        self.messages_shown = 0     # of message_count
        self.log_follow = True
        self.log_scrolling = False
        self.queue_button_state = None
        self.closing = False
        self.bridge = Bridge()
        self.bridge.woke.connect(self.woken)
        self.wake_pending = False

        self.window = Window(self)
        self.window.setWindowTitle("Tsunami NG")
        self.window.resize(1120, 790)
        self.window.setMinimumSize(720, 590)
        body = W.QWidget()
        layout = W.QVBoxLayout(body)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self.window.setCentralWidget(body)
        layout.addWidget(self.brand_bar())
        layout.addWidget(self.connection_strip())

        self.local_view, self.remote_view = SitePane(self, False), SitePane(self, True)
        panes = W.QSplitter(Qt.Orientation.Horizontal)
        panes.setChildrenCollapsible(False)
        panes.addWidget(self.local_view)
        panes.addWidget(self.remote_view)
        self.browser_split = W.QSplitter(Qt.Orientation.Vertical)
        self.browser_split.setChildrenCollapsible(False)
        self.browser_split.addWidget(panes)
        self.browser_split.addWidget(self.transfer_panel())
        self.browser_split.setStretchFactor(0, 1)
        layout.addWidget(self.browser_split, 1)

        self.status = W.QLabel("", objectName="statusText")
        self.status.setSizePolicy(W.QSizePolicy.Policy.Ignored, W.QSizePolicy.Policy.Preferred)
        self.window.statusBar().addWidget(self.status, 1)
        self.shortcuts()
        self.apply_folder_trees()
        self.window.show()
        panes.setSizes([self.window.width() // 2] * 2)
        self.browser_split.setSizes([496, max(150, self.window.height() - 496)])

    # Building the window

    def brand_bar(self):
        brand = W.QFrame(objectName="brand")
        row = W.QHBoxLayout(brand)
        row.setContentsMargins(18, 12, 12, 12)
        row.addWidget(caption("Tsunami NG", name="wordmark"))
        self.connection = caption("", name="connectionStatus")
        self.connection.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.connection.setSizePolicy(W.QSizePolicy.Policy.Ignored, W.QSizePolicy.Policy.Preferred)
        row.addWidget(self.connection, 1)
        settings = W.QToolButton()
        menu_icon = QtGui.QIcon.fromTheme("application-menu", QtGui.QIcon.fromTheme("open-menu"))
        if menu_icon.isNull():
            settings.setText("⋮")      # no icon theme, and the style's own menu icon is the Qt logo
        else:
            settings.setIcon(menu_icon)
        settings.setToolTip("Settings")
        settings.setAutoRaise(True)
        settings.setPopupMode(W.QToolButton.ToolButtonPopupMode.InstantPopup)
        settings.setMenu(self.settings_menu(settings))
        row.addWidget(settings)
        return brand

    def settings_menu(self, parent):
        menu = W.QMenu(parent)
        menu.setToolTipsVisible(True)
        menu.addSection("Theme")
        themes = QtGui.QActionGroup(menu)
        for theme, text in THEME_CHOICES:
            action = menu.addAction(text)
            action.setCheckable(True)
            action.setChecked(theme == self.gui_theme)
            action.triggered.connect(lambda _checked=False, theme=theme: self.choose_theme(theme))
            themes.addAction(action)
        menu.addSection("Interface (from next start)")
        toolkits = QtGui.QActionGroup(menu)
        for toolkit, text in TOOLKIT_CHOICES:
            action = menu.addAction(text)
            action.setCheckable(True)
            action.setChecked(toolkit == self.toolkit)
            action.triggered.connect(lambda _checked=False, toolkit=toolkit: self.choose_toolkit(toolkit))
            toolkits.addAction(action)
        menu.addSeparator()
        verify = menu.addAction("Verify files after transfer")
        verify.setCheckable(True)
        verify.setChecked(self.verify)
        verify.setToolTip("Compare the SHA-256 of both copies once each file arrives")
        verify.toggled.connect(self.choose_verify)
        compress = menu.addAction("Compress large files")
        compress.setCheckable(True)
        compress.setChecked(self.compress)
        compress.setToolTip("Files of 10 MiB or more are sent compressed with zstd or lz4 when both "
                            "computers have it and it makes them smaller")
        compress.toggled.connect(self.choose_compress)
        folders_first = menu.addAction("Sort folders before files")
        folders_first.setCheckable(True)
        folders_first.setChecked(self.folders_first)
        folders_first.setToolTip("Keep folders above files in the file lists, whichever column they are sorted by")
        folders_first.toggled.connect(self.choose_folders_first)
        log_beside = menu.addAction("Show activity log beside queue")
        log_beside.setCheckable(True)
        log_beside.setChecked(self.log_beside_queue)
        log_beside.setToolTip("Split the bottom pane: transfer lists on the left, activity log on the right")
        log_beside.toggled.connect(self.choose_log_beside_queue)
        return menu

    def connection_strip(self):
        strip = W.QFrame(objectName="connectStrip")
        outer = W.QVBoxLayout(strip)
        outer.setContentsMargins(14, 10, 14, 10)
        outer.setSpacing(7)
        connection = W.QGridLayout()
        connection.setHorizontalSpacing(9)
        connection.setVerticalSpacing(4)
        self.target_field = line_edit(self.host, "Hostname or IP address" if self.direct
                                      else "Hostname, IP address or SSH alias")
        self.port_field = line_edit(str(self.port), width=70)
        self.port_field.setMaxLength(5)
        fields = [("Server host" if self.direct else "Host", self.target_field, 3)]
        self.start_field = None
        if not self.direct:
            self.user_field = line_edit(self.username, "SSH default", 120)
            self.ssh_port_field = line_edit(str(self.ssh_port or ""), "Default", 70)
            self.ssh_port_field.setMaxLength(5)
            fields.extend((("SSH username", self.user_field, 2), ("SSH port", self.ssh_port_field, 0)))
            self.start_field = line_edit(self.remote_directory, "Remote home", 120)
        fields.append(("Tsunami port", self.port_field, 0))
        for column, (name, widget, stretch) in enumerate(fields):
            connection.addWidget(caption(name, widget), 0, column)
            connection.addWidget(widget, 1, column)
            connection.setColumnStretch(column, stretch)
            widget.returnPressed.connect(self.connect)
        self.connect_button = button("Connect", self.connect, "connect")
        self.connect_button.setObjectName("primary")
        self.connect_button.setDefault(True)
        connection.addWidget(self.connect_button, 1, len(fields))
        outer.addLayout(connection)

        actions = W.QHBoxLayout()
        actions.setSpacing(9)
        if self.start_field is not None:
            self.start_field.returnPressed.connect(self.connect)
            actions.addWidget(caption("Start directory", self.start_field))
            actions.addWidget(self.start_field, 1)
            actions.addWidget(button("Site Manager", self.edit_servers, "sites"))
            self.bookmarks_button = button("Bookmarks", self.bookmarks_menu, "bookmarks")
            self.bookmarks_button.setToolTip("Jump to saved directories (Ctrl+D adds one)")
            actions.addWidget(self.bookmarks_button)
        else:
            actions.addStretch(1)
        hidden = W.QCheckBox("Hidden files")
        hidden.setChecked(self.show_hidden)
        hidden.toggled.connect(lambda _checked: self.toggle_hidden())
        self.folders_toggle = W.QCheckBox("Folder tree")
        self.folders_toggle.setChecked(self.show_folders)
        self.folders_toggle.setToolTip("Show or hide the folder trees (Ctrl+T)")
        self.folders_toggle.toggled.connect(self.set_folder_trees)
        self.rate_toggle = W.QCheckBox("Rate limit")
        self.rate_toggle.setChecked(self.rate_limited)
        self.rate_toggle.toggled.connect(self.choose_rate_limit)
        self.show_rate_limit()
        self.cancel_button = button("Cancel", self.cancel_operation, "cancel")
        for widget in (button("Refresh", self.refresh, "refresh"), self.rate_toggle, hidden, self.folders_toggle,
                       self.cancel_button):
            actions.addWidget(widget)
        outer.addLayout(actions)
        return strip

    def transfer_panel(self):
        self.job_views = [JobView(self, job_list) for job_list in JOB_LISTS]
        self.failed_view = self.job_views[-1]
        # Shown only while checks are on; the jobs keep their results either way.
        self.show_verified_column(self.verify)
        panel = W.QTabWidget()
        panel.setMinimumHeight(150)
        for view in self.job_views:
            panel.addTab(view.view, view.spec.title)
        # The Failed tab appears only while there are failed transfers.
        panel.setTabVisible(panel.indexOf(self.failed_view.view), False)
        self.queue_button = button("", lambda: self.set_queue_running(not self.queue_running))
        self.queue_button.setFlat(True)
        panel.setCornerWidget(self.queue_button, Qt.Corner.TopRightCorner)
        self.activity = W.QPlainTextEdit()
        self.activity.setReadOnly(True)
        self.activity.setFont(QtGui.QFontDatabase.systemFont(QtGui.QFontDatabase.SystemFont.FixedFont))
        self.activity.setLineWrapMode(W.QPlainTextEdit.LineWrapMode.WidgetWidth)
        self.activity.setMaximumBlockCount(self.messages.maxlen)
        bar = self.activity.verticalScrollBar()
        bar.valueChanged.connect(self.log_scrolled)
        bar.rangeChanged.connect(lambda *_: self.follow_log())
        panel.currentChanged.connect(lambda index: panel.widget(index) is self.activity and self.follow_log())
        self.panel = panel
        # The log is a tab beside the transfer lists, or when chosen has a tab widget of its own
        # to their right, so it keeps the same tab heading either way.
        self.log_side = W.QTabWidget()
        self.log_side.setMinimumWidth(220)
        self.bottom = W.QSplitter(Qt.Orientation.Horizontal)
        self.bottom.setChildrenCollapsible(False)
        self.bottom.addWidget(panel)
        self.bottom.addWidget(self.log_side)
        self.bottom.setStretchFactor(0, 3)
        self.bottom.setStretchFactor(1, 2)
        self.apply_log_layout()
        return self.bottom

    def apply_log_layout(self):
        """Put the activity log where log_beside_queue says: its own pane, or a tab."""
        target = self.log_side if self.log_beside_queue else self.panel
        if target.indexOf(self.activity) < 0:
            source = self.panel if target is self.log_side else self.log_side
            index = source.indexOf(self.activity)
            if index >= 0:
                showing_log = source.currentIndex() == index
                source.removeTab(index)
                if source is self.panel and showing_log:
                    self.panel.setCurrentIndex(0)   # the queue, rather than whichever tab is next
            target.addTab(self.activity, "Activity log")
        self.log_side.setVisible(self.log_beside_queue)
        QtCore.QTimer.singleShot(0, self.follow_log)

    def log_scrolled(self, value):
        # Follow new lines while the log is scrolled to the end; scrolling up to read stops that
        # until it is scrolled back down. A hidden log has no real size, so it decides nothing.
        if not self.log_scrolling and self.activity.isVisible():
            self.log_follow = value >= self.activity.verticalScrollBar().maximum() - 2

    def follow_log(self):
        if self.log_follow:
            bar = self.activity.verticalScrollBar()
            self.log_scrolling = True
            bar.setValue(bar.maximum())
            self.log_scrolling = False

    def shortcuts(self):
        def add(sequence, action):
            shortcut = QtGui.QShortcut(QtGui.QKeySequence(sequence), self.window)
            shortcut.setContext(Qt.ShortcutContext.WindowShortcut)
            shortcut.activated.connect(action)
        add(Qt.Key.Key_F5, self.refresh)
        add(Qt.Key.Key_Escape, self.cancel_operation)
        add("Ctrl+L", self.focus_address)
        add("Ctrl+T", lambda: self.folders_toggle.setChecked(not self.folders_toggle.isChecked()))
        add("Ctrl+Q", self.quit)
        if not self.direct:
            add("Ctrl+S", self.edit_servers)
            add("Ctrl+D", self.add_bookmark)

    def focus_address(self):
        view = self.remote_view if self.remote_view.files.hasFocus() else self.local_view
        if view.path is not None:
            view.path.setFocus()
            view.path.selectAll()

    # What DesktopFileManager asks of a front end

    def connection_fields(self):
        fields = dict(host=self.target_field.text(), tsunami_port=self.port_field.text())
        if not self.direct:
            fields.update(username=self.user_field.text(), ssh_port=self.ssh_port_field.text(),
                          remote_directory=self.start_field.text())
        return fields

    def show_connection(self, settings):
        self.target_field.setText(settings.host)
        self.port_field.setText(str(settings.tsunami_port))
        if not self.direct:
            self.user_field.setText(settings.username)
            self.ssh_port_field.setText(str(settings.ssh_port or ""))
            self.start_field.setText(settings.remote_directory)

    def ask_name(self, title, action, text="", changed_only=False):
        return ask_name(self.window, title, action, text, changed_only)

    def ask_rate_limits(self, download, upload):
        return ask_rate_limits(self.window, download, upload)

    def show_rate_limit(self):
        self.rate_toggle.setChecked(self.rate_limited)
        self.rate_toggle.setToolTip(
            f"Limited to {self.download_limit:,} KB/s down and {self.upload_limit:,} KB/s up. "
            "Clear and tick again to change." if self.rate_limited
            else "Limit how fast transfers may go, in each direction")

    def apply_folder_trees(self):
        for view in (self.local_view, self.remote_view):
            view.set_folders_visible(self.show_folders)

    def show_verified_column(self, visible):
        for view in self.job_views:
            view.show_verified_column(visible)

    def apply_theme(self, theme):
        self.themes.apply(theme)

    # Menus

    def job_menu(self, job_view, position):
        if job_view.view.itemAt(position) is None:
            job_view.view.clearSelection()
        selected = job_view.selected()
        menu = W.QMenu(self.window)
        for text, action, enabled in list_actions(self, job_view.spec, selected):
            menu.addAction(text, action).setEnabled(enabled)
        if job_view.spec.key == "queue":
            jobs = [job for job in selected if job.status == "Queued"]
            current = {job.priority for job in jobs}
            menu.addSection("Priority" if jobs else "Priority (only for queued files)")
            for priority, name in enumerate(PRIORITIES):
                action = menu.addAction(name, lambda priority=priority: self.set_priority(jobs, priority))
                action.setCheckable(True)
                # Mark the priority only when every selected queued file shares it.
                action.setChecked(current == {priority})
                action.setEnabled(bool(jobs))
        popup(menu, job_view.view, position)

    def edit_servers(self, site=None):
        SiteManager(self, site).exec()

    def bookmarks_menu(self):
        found = self.saved_sites()
        if found is None:
            return
        sites, current = found
        connected = current is not None and self.connected_to_site
        menu = W.QMenu(self.window)
        menu.setToolTipsVisible(True)

        def add(parent, text, action=None, tooltip=""):
            item = parent.addAction(text)
            if action is not None:
                item.triggered.connect(lambda _checked=False: action())
            item.setEnabled(action is not None)
            item.setToolTip(tooltip)
            return item

        if current is None:
            add(menu, "Not connected to a saved site")
        else:
            menu.addSection(f"Bookmarks for {current.name}")
            for bookmark in sorted(current.bookmarks, key=lambda item: item.name.casefold()):
                add(menu, bookmark.name, lambda bookmark=bookmark: self.open_bookmark(current, bookmark),
                    describe_bookmark(bookmark))
            if not current.bookmarks:
                add(menu, "No bookmarks yet")
        others = [site for site in sites if site.bookmarks and site is not current]
        if others:
            sites_menu = menu.addMenu("Other sites")
            for site in sorted(others, key=lambda item: item.name.casefold()):
                site_menu = sites_menu.addMenu(site.name)
                site_menu.setToolTipsVisible(True)
                for bookmark in sorted(site.bookmarks, key=lambda item: item.name.casefold()):
                    add(site_menu, bookmark.name,
                        lambda site=site, bookmark=bookmark: self.open_bookmark(site, bookmark),
                        describe_bookmark(bookmark))
        menu.addSeparator()
        add(menu, "Add bookmark for current directories…", self.add_bookmark if connected else None,
            "" if connected else "Connect to a site saved in the Site Manager to bookmark its directories")
        add(menu, "Manage bookmarks…", lambda: self.edit_servers(current.name if current else None))
        menu.exec(self.bookmarks_button.mapToGlobal(self.bookmarks_button.rect().bottomLeft()))

    # Keeping the window up to date

    def update_views(self):
        self.local_view.show_entries(self.local.entries, self.local_dir)
        remote_path = PurePosixPath(self.remote_directory) if self.managed and not self.starting else None
        self.remote_view.show_entries(self.remote.entries, remote_path)
        self.connection.setText(printable(self.remote_status))
        self.connect_button.setEnabled(not self.busy)
        self.cancel_button.setEnabled(self.cancellable)

        for view in self.job_views:
            shown = view.update(self.queue)
            if view is self.failed_view:
                index = self.panel.indexOf(view.view)
                if bool(shown) != self.panel.isTabVisible(index):
                    if not shown and self.panel.currentIndex() == index:
                        self.panel.setCurrentIndex(0)
                    self.panel.setTabVisible(index, bool(shown))

        new = self.new_messages(self.messages_shown)
        if new:
            # Add only the new lines; the block limit drops the oldest past what the session keeps.
            self.log_scrolling = True
            self.activity.appendPlainText("\n".join(printable(line.text) for line in new))
            self.log_scrolling = False
            self.messages_shown = self.message_count
            self.follow_log()
        self.status.setText(status_text(self, self.messages))
        state = self.queue_state
        if self.queue_button_state != state:
            self.queue_button_state = state
            text, icon_name, tip = QUEUE_BUTTON[state]
            self.queue_button.setText(text)
            self.queue_button.setIcon(icon(icon_name))
            self.queue_button.setToolTip(tip)

    def wake(self):
        # Called from transfer threads; the signal is delivered on the main thread. One pending
        # wake is enough, however many events arrive before it runs.
        if not self.wake_pending:
            self.wake_pending = True
            self.bridge.woke.emit()

    def woken(self):
        self.wake_pending = False
        if not self.closing:
            self.poll_tasks()
            self.update_views()

    def tick(self):
        if not self.closing:
            self.poll_tasks()
            self.update_views()

    def quit(self, *_args):
        self.closing = True
        self.app.quit()

    def run(self):
        self.start()
        timer = QtCore.QTimer()
        timer.timeout.connect(self.tick)
        try:
            self.update_views()
            timer.start(120)
            self.app.exec()
        finally:
            timer.stop()
            self.close()
            self.window.deleteLater()


def application():
    app = W.QApplication.instance() or W.QApplication(sys.argv[:1])
    app.setApplicationName("tsunami-ng-gui")
    app.setApplicationDisplayName("Tsunami NG")
    # Plasma and other Wayland desktops match windows to tsunami-ng-gui.desktop by this name.
    app.setDesktopFileName("tsunami-ng-gui")
    if ICON.is_file():
        app.setWindowIcon(QtGui.QIcon(str(ICON)))
    return app


def askpass():
    prompt = sys.argv[1] if len(sys.argv) == 2 else "OpenSSH authentication"
    mode = os.environ.get("SSH_ASKPASS_PROMPT")
    if mode in ("confirm", "none"):
        box = W.QMessageBox()
        box.setWindowTitle("Tsunami NG · OpenSSH")
        box.setText(prompt)
        if mode == "confirm":
            box.setIcon(W.QMessageBox.Icon.Question)
            box.setStandardButtons(W.QMessageBox.StandardButton.Yes | W.QMessageBox.StandardButton.No)
            box.setDefaultButton(W.QMessageBox.StandardButton.No)
        else:
            box.setIcon(W.QMessageBox.Icon.Information)
            box.setStandardButtons(W.QMessageBox.StandardButton.Ok)
        box.exec()
        clicked = box.standardButton(box.clickedButton())
        if mode == "confirm" and clicked == W.QMessageBox.StandardButton.Yes:
            print("yes")
            return 0
        return 0 if mode == "none" and clicked == W.QMessageBox.StandardButton.Ok else 1
    value, accepted = W.QInputDialog.getText(None, "Tsunami NG · OpenSSH", prompt, W.QLineEdit.EchoMode.Password)
    if accepted:
        print(value)
        return 0
    return 1


def run_askpass():
    application()
    return askpass()


def main(parser, options):
    try:
        app = application()
    except RuntimeError as error:
        parser.exit(1, f"{parser.prog}: could not open a graphical display ({error})\n")
    manager = DesktopManager(app, *options)
    # Python handles signals between Qt events, which the 120 ms timer keeps coming.
    signal.signal(signal.SIGTERM, lambda *_: manager.quit())
    signal.signal(signal.SIGINT, lambda *_: manager.quit())
    manager.run()
    return 0
