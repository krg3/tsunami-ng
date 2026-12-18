"""GTK 3 interface of the Tsunami NG desktop file manager; tsunami-ng-gui starts it."""
import os
from pathlib import Path, PurePosixPath
import signal
import sys

import gi
gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Gdk, GdkPixbuf, Gio, GLib, GObject, Gtk, Pango

from tsunami_desktop import (BOOKMARK_FIELDS, BOOKMARK_HINT, DELETE_DETAIL, FOLDER_INFO, ICON, PALETTES,
                             RATE_SLIDER_STEPS, rate_from_slider, rate_meaning, slider_from_rate,
                             QUEUE_BUTTON, JOB_LISTS, ROOT_INFO, SITE_FIELDS, SITE_HINT, SITE_RANK,
                             THEME_CHOICES, TOOLKIT_CHOICES, VERIFIED_COLOURS, DesktopFileManager,
                             delete_prompt, describe_bookmark, find_rows, find_status, list_actions, next_found, sorted_listing,
                             site_draft, status_text)
from tsunami_manager import MAX_RATE_LIMIT, MIN_RATE_LIMIT, PRIORITIES, file_size, modified_time, printable
from tsunami_profiles import Bookmark, Connection, Site, SiteTree, check_name

# Colours for each theme, which STYLE refers to by name.
def palette_css(name):
    return "".join(f"@define-color ts_{key} {value};\n" for key, value in PALETTES[name].items()).encode()


STYLE = b"""
window.tsunami { background: @ts_window; color: @ts_text; }
.tsunami .brand { background: @ts_brand; padding: 14px 18px; }
.tsunami .brand button { color: @ts_brand_text; }
.tsunami .wordmark { color: @ts_brand_text; font-size: 19px; font-weight: bold; }
.tsunami .connection-status { color: @ts_brand_dim; }
.tsunami .connect-strip { background: @ts_strip; padding: 10px 14px; }
.tsunami .panel-header { background: @ts_header; padding: 6px 9px; }
.tsunami .panel-title { color: @ts_title; font-weight: bold; }
.tsunami .path-bar { background: @ts_path; padding: 5px; }
.tsunami .find-bar { background: @ts_path; }
.tsunami .status-bar { color: @ts_status; padding: 5px 12px; }
.tsunami .profile-list row { padding: 8px 10px; }
.tsunami button.primary { background: @ts_primary; color: @ts_primary_text; font-weight: bold; }
.tsunami button.primary:hover { background: @ts_primary_hover; }
.tsunami button.primary:disabled { background: @ts_disabled; color: @ts_disabled_text; }
.tsunami treeview.view:selected { background: @ts_selected; color: #fff; }
"""


class Themes:
    """Applies the light or dark theme, following the desktop's preference for "system"."""

    PORTAL = ("org.freedesktop.portal.Desktop", "/org/freedesktop/portal/desktop",
              "org.freedesktop.portal.Settings")

    def __init__(self, screen):
        self.settings = Gtk.Settings.get_for_screen(screen)
        self.css = Gtk.CssProvider()
        Gtk.StyleContext.add_provider_for_screen(screen, self.css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        # A theme like Adwaita-dark is dark whatever the app prefers, so Light needs its base theme.
        self.desktop_theme = self.settings.get_property("gtk-theme-name") or "Adwaita"
        self.choice = "system"
        self.system_dark = False
        self.portal = self.gnome = None
        self.watch_desktop()

    def watch_desktop(self):
        try:
            self.portal = Gio.DBusProxy.new_for_bus_sync(Gio.BusType.SESSION, Gio.DBusProxyFlags.NONE, None,
                                                         *self.PORTAL, None)
            self.system_dark = self.read_portal() == 1
            self.portal.connect("g-signal", self.portal_signal)
            return
        except GLib.Error:
            self.portal = None
        schemas = Gio.SettingsSchemaSource.get_default()
        schema = schemas.lookup("org.gnome.desktop.interface", True) if schemas else None
        if schema is not None and schema.has_key("color-scheme"):
            self.gnome = Gio.Settings.new("org.gnome.desktop.interface")
            self.system_dark = self.gnome.get_string("color-scheme") == "prefer-dark"
            self.gnome.connect("changed::color-scheme", lambda settings, key: self.system_changed(
                settings.get_string(key) == "prefer-dark"))
        else:
            self.system_dark = self.desktop_theme.lower().endswith("-dark")

    def read_portal(self):
        arguments = GLib.Variant("(ss)", ("org.freedesktop.appearance", "color-scheme"))
        try:
            result = self.portal.call_sync("ReadOne", arguments, Gio.DBusCallFlags.NONE, 1000, None)
        except GLib.Error:
            # Portals before version 2 only have Read, which wraps the value once more.
            result = self.portal.call_sync("Read", arguments, Gio.DBusCallFlags.NONE, 1000, None)
        value = result.unpack()[0]
        return value[0] if isinstance(value, tuple) else value

    def portal_signal(self, _proxy, _sender, signal, parameters):
        if signal == "SettingChanged":
            namespace, key, value = parameters.unpack()
            if (namespace, key) == ("org.freedesktop.appearance", "color-scheme"):
                self.system_changed(value == 1)

    def system_changed(self, dark):
        self.system_dark = dark
        if self.choice == "system":
            self.apply(self.choice)

    @property
    def dark(self):
        return self.choice == "dark" or (self.choice == "system" and self.system_dark)

    def apply(self, choice):
        self.choice = choice
        dark = self.dark
        base = self.desktop_theme[:-5] if self.desktop_theme.lower().endswith("-dark") else self.desktop_theme
        theme = self.desktop_theme if dark or base == self.desktop_theme else base
        if self.settings.get_property("gtk-theme-name") != theme:
            self.settings.set_property("gtk-theme-name", theme)
        self.settings.set_property("gtk-application-prefer-dark-theme", dark)
        self.css.load_from_data(palette_css("dark" if dark else "light") + STYLE)



def use_icon():
    """Give every window the Tsunami NG icon, scaled for each size the desktop asks for."""
    try:
        image = GdkPixbuf.Pixbuf.new_from_file(str(ICON))
    except GLib.Error:
        Gtk.Window.set_default_icon_name("folder-remote")
        return
    Gtk.Window.set_default_icon_list([image.scale_simple(size, size, GdkPixbuf.InterpType.HYPER)
                                      for size in (16, 24, 32, 48, 64, 128, 256)] + [image])


def label(text, style=None):
    widget = Gtk.Label(label=text, xalign=0)
    if style:
        widget.get_style_context().add_class(style)
    return widget


def button(text, action, icon=None):
    widget = Gtk.Button(label=text)
    if icon:
        widget.set_image(Gtk.Image.new_from_icon_name(icon, Gtk.IconSize.BUTTON))
        widget.set_always_show_image(True)
    widget.connect("clicked", lambda _: action())
    return widget


def scrolled(child):
    window = Gtk.ScrolledWindow()
    window.set_shadow_type(Gtk.ShadowType.IN)
    window.add(child)
    return window


FOLDER_ICON = Gio.ThemedIcon.new_from_names(["folder", "folder-symbolic"])
FILE_ICONS = {}     # icons by content type, so a long listing looks each type up once


def file_icon(entry):
    """An icon for a file list row: a folder, or the theme's icon for the type the name suggests.
    Only the name is used: remote files cannot be read to tell."""
    if entry.directory:
        return FOLDER_ICON
    content_type, _ = Gio.content_type_guess(entry.name, None)
    found = FILE_ICONS.get(content_type)
    if found is None:
        names = [name for name in Gio.content_type_get_icon(content_type).get_names()
                 if not name.endswith("-symbolic")]
        found = FILE_ICONS[content_type] = Gio.ThemedIcon.new_from_names(
            [*names, "text-x-generic", "text-x-generic-symbolic"])
    return found


def text_column(view, title, index, width=None):
    renderer = Gtk.CellRendererText(ellipsize=Pango.EllipsizeMode.END)
    column = Gtk.TreeViewColumn(title, renderer, text=index)
    column.set_resizable(True)
    if width:
        column.set_min_width(width)
    view.append_column(column)
    return column


def fixed_rows(view, widths, columns):
    """Rows all one height, so that GTK need not measure each of thousands of them (which
    takes it half a second) before showing a list. That needs every column to be of a fixed
    width: widths gives each its starting width, keyed as columns gives the columns, either in
    pixels or as the widest text it is to hold; they can still be dragged wider or narrower,
    and one set to expand still takes the space left."""
    for key, column in columns.items():
        width = widths[key]
        if isinstance(width, str):
            text = view.create_pango_layout(width).get_pixel_size()[0]
            heading = column.get_button().get_preferred_width()[1] if column.get_button() else 0
            width = max(text + 2 * column.get_cells()[-1].get_padding()[0] + 16, heading, column.get_min_width())
        column.set_sizing(Gtk.TreeViewColumnSizing.FIXED)
        column.set_fixed_width(width)
    view.set_fixed_height_mode(True)


def autosize_columns(area, view, columns):
    """As in a spreadsheet: double-clicking the divider after a column's heading makes the
    column as wide as the widest text it holds, heading included. area is the scrolled
    window holding view.

    The tree view has its own reaction to that double click, which puts the column back to
    its automatic width; with ellipsized cells that is the narrow default. So the click is
    caught on area, which sees it before any of the view's own handlers, and claimed there;
    the width is set again once the click has been handled, in case the view still acted."""
    grip = 6     # pixels either side of a divider that count as on it

    def width_needed(column):
        index = columns.index(column)
        layout = view.create_pango_layout("")
        widest = 0
        for row in view.get_model() or ():
            text = row[index]
            if text:
                layout.set_text(text, -1)
                widest = max(widest, layout.get_pixel_size()[0])
        xpad, _ = column.get_cells()[0].get_padding()
        separator = view.style_get_property("horizontal-separator")
        button = column.get_button()
        heading = button.get_preferred_width()[1] if button is not None else 0
        return max(heading, widest + 2 * xpad + separator + 8, column.get_min_width())

    def fit(column):
        column.set_fixed_width(width_needed(column))
        return False    # as an idle callback, run once

    def pressed(gesture, presses, x, y):
        if presses != 2:
            return
        inside = area.translate_coordinates(view, int(x), int(y))
        if inside is None or view.convert_widget_to_bin_window_coords(*inside)[1] >= 0:
            return      # not on the headings
        position, _ = view.convert_widget_to_tree_coords(*inside)
        for column in columns:
            if column.get_visible() and abs(position - column.get_x_offset() - column.get_width()) <= grip:
                gesture.set_state(Gtk.EventSequenceState.CLAIMED)
                fit(column)
                GLib.idle_add(fit, column)
                return

    # On the scrolled window, in the capture phase: seen before the headings, which swallow
    # every press on a heading that does not sort, and before the view resets the column
    # or starts a drag of the divider.
    gesture = Gtk.GestureMultiPress(widget=area)
    gesture.set_button(Gdk.BUTTON_PRIMARY)
    gesture.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
    gesture.connect("pressed", pressed)
    area.autosize_gesture = gesture     # the window keeps it alive


def ask_name(parent, title, action, text="", changed_only=False):
    """Ask for a file or folder name; returns None when cancelled."""
    dialog = Gtk.Dialog(title=title, transient_for=parent, modal=True)
    dialog.add_button("Cancel", Gtk.ResponseType.CANCEL)
    dialog.add_button(action, Gtk.ResponseType.OK).get_style_context().add_class("primary")
    dialog.set_default_response(Gtk.ResponseType.OK)
    body = dialog.get_content_area()
    body.set_border_width(14)
    body.set_spacing(8)
    entry = Gtk.Entry(text=text, activates_default=True, width_chars=40)
    caption = label("Name")
    caption.set_mnemonic_widget(entry)
    body.pack_start(caption, False, False, 0)
    body.pack_start(entry, False, False, 0)
    ok = dialog.get_widget_for_response(Gtk.ResponseType.OK)
    def update(_entry=None):
        ok.set_sensitive(bool(entry.get_text().strip()) and not (changed_only and entry.get_text() == text))
    entry.connect("changed", update)
    update()
    body.show_all()
    entry.grab_focus()
    # Select the name without its extension, as file managers do.
    stem = text.rfind(".")
    entry.select_region(0, stem if stem > 0 else -1)
    response = dialog.run()
    value = entry.get_text()
    dialog.destroy()
    return value if response == Gtk.ResponseType.OK else None


def ask_rate_limits(parent, download, upload):
    """Ask for the most a download and an upload may use, in KB/s; returns (download, upload),
    or None when cancelled. Each has a slider and a box kept in step as either changes."""
    dialog = Gtk.Dialog(title="Limit transfer rate", transient_for=parent, modal=True)
    dialog.add_button("Cancel", Gtk.ResponseType.CANCEL)
    dialog.add_button("Limit", Gtk.ResponseType.OK).get_style_context().add_class("primary")
    dialog.set_default_response(Gtk.ResponseType.OK)
    body = dialog.get_content_area()
    body.set_border_width(14)
    body.set_spacing(10)
    intro = label("The most each Tsunami transfer may use. Changes apply from the next file.")
    intro.set_xalign(0)
    body.pack_start(intro, False, False, 0)
    grid = Gtk.Grid(column_spacing=10, row_spacing=4)
    body.pack_start(grid, True, True, 0)
    boxes, values = [], [download, upload]     # values: the latest number in each box, typed or not
    for row, (title, value) in enumerate((("Download", download), ("Upload", upload))):
        caption = label(title)
        caption.set_xalign(0)
        slider = Gtk.Scale(orientation=Gtk.Orientation.HORIZONTAL, draw_value=False, hexpand=True,
                           adjustment=Gtk.Adjustment(lower=0, upper=RATE_SLIDER_STEPS, step_increment=1,
                                                     page_increment=RATE_SLIDER_STEPS // 20))
        slider.set_size_request(300, -1)
        box = Gtk.SpinButton(adjustment=Gtk.Adjustment(lower=MIN_RATE_LIMIT, upper=MAX_RATE_LIMIT,
                                                       step_increment=100, page_increment=1000),
                             numeric=True, activates_default=True, width_chars=9)
        meaning = label("")
        meaning.set_xalign(0)
        meaning.get_style_context().add_class("dim-label")
        caption.set_mnemonic_widget(box)
        syncing = [False]

        def from_slider(slider, box=box, syncing=syncing):
            if not syncing[0]:
                syncing[0] = True
                box.set_value(rate_from_slider(slider.get_value()))
                syncing[0] = False

        def from_box(box, slider=slider, meaning=meaning, syncing=syncing, row=row):
            # Typing updates the slider as each digit goes in, not only on Enter.
            text = box.get_text().replace(",", "").strip()
            value = int(text) if text.isdigit() else box.get_value_as_int()
            value = max(MIN_RATE_LIMIT, min(MAX_RATE_LIMIT, value))
            values[row] = value
            meaning.set_text(rate_meaning(value))
            if not syncing[0]:
                syncing[0] = True
                slider.set_value(slider_from_rate(value))
                syncing[0] = False

        slider.connect("value-changed", from_slider)
        box.connect("value-changed", from_box)
        box.connect("changed", from_box)
        box.set_value(value)
        slider.set_value(slider_from_rate(value))
        from_box(box)
        grid.attach(caption, 0, row * 2, 1, 1)
        grid.attach(slider, 1, row * 2, 1, 1)
        grid.attach(box, 2, row * 2, 1, 1)
        grid.attach(label("KB/s"), 3, row * 2, 1, 1)
        grid.attach(meaning, 1, row * 2 + 1, 3, 1)
        boxes.append(box)
    body.show_all()
    boxes[0].grab_focus()
    response = dialog.run()
    dialog.destroy()
    return tuple(values) if response == Gtk.ResponseType.OK else None


def select_for_menu(view, event):
    """Right-click selection: keep a selection that includes the clicked row, else select just it."""
    view.grab_focus()
    selection = view.get_selection()
    hit = view.get_path_at_pos(int(event.x), int(event.y))
    if hit is None:
        selection.unselect_all()
    elif not selection.path_is_selected(hit[0]):
        selection.unselect_all()
        selection.select_path(hit[0])
        view.set_cursor(hit[0], None, False)


def popup(menu, widget, event):
    menu.attach_to_widget(widget)
    menu.show_all()
    if event is None:
        menu.popup_at_widget(widget, Gdk.Gravity.CENTER, Gdk.Gravity.NORTH_WEST, None)
    else:
        menu.popup_at_pointer(event)


def confirm_delete(parent, entries, remote, queued=0):
    """Ask before deleting; returns True to go ahead."""
    question, detail = delete_prompt(entries, remote, queued)
    dialog = Gtk.MessageDialog(transient_for=parent, modal=True, message_type=Gtk.MessageType.WARNING,
                               buttons=Gtk.ButtonsType.NONE, text=question)
    dialog.format_secondary_text(detail)
    dialog.add_button("Cancel", Gtk.ResponseType.CANCEL)
    dialog.add_button("Delete", Gtk.ResponseType.OK).get_style_context().add_class("destructive-action")
    dialog.set_default_response(Gtk.ResponseType.CANCEL)
    response = dialog.run()
    dialog.destroy()
    return response == Gtk.ResponseType.OK


class SitePane:
    def __init__(self, manager, remote):
        self.manager, self.remote = manager, remote
        self.shared_files = remote and manager.direct
        self.entries = None
        self.current_path = None
        self.paths = {}
        self.widget = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)

        title = Gtk.Box(spacing=8)
        title.get_style_context().add_class("panel-header")
        title.pack_start(label("Remote site" if remote else "Local site", "panel-title"), True, True, 0)
        self.transfer = button("Download" if remote else "Upload", self.copy,
                               "go-down-symbolic" if remote else "go-up-symbolic")
        self.transfer.set_sensitive(False)
        title.pack_end(self.transfer, False, False, 0)
        self.widget.pack_start(title, False, False, 0)

        self.path = None
        if not self.shared_files:
            path_bar = Gtk.Box(spacing=5)
            path_bar.get_style_context().add_class("path-bar")
            self.up = button("Up", self.parent, "go-up-symbolic")
            self.path = Gtk.Entry()
            self.path.set_placeholder_text("Connect to browse remote files" if remote else "Local directory")
            self.path.connect("activate", lambda entry: self.navigate(entry.get_text()))
            path_bar.pack_start(self.up, False, False, 0)
            path_bar.pack_start(self.path, True, True, 0)
            self.widget.pack_start(path_bar, False, False, 0)

        # Typing in the list opens the find bar below it (see find_key) in place of GTK's own search.
        self.files = Gtk.TreeView(model=Gtk.ListStore(*self.FILE_COLUMNS), enable_search=False)
        # The list is sorted here, in Python, before it is shown, and not by the tree view: with
        # thousands of rows, a sort function GTK calls row against row takes a second.
        self.sort_columns = {1: self.icon_column(self.files, "Name", 0, 1, "gicon"),
                             5: text_column(self.files, "Size", 2, 88),
                             3: text_column(self.files, "Type", 3, 80),
                             7: text_column(self.files, "Modified", 6, 130)}
        for sort_column, column in self.sort_columns.items():
            column.set_clickable(True)
            column.connect("clicked", self.sort_by, sort_column)
        self.sort_column, self.sort_descending = None, False    # None: folders, then files, by name
        fixed_rows(self.files, {1: 200, 5: "1023.9 MiB", 3: "Folder", 7: "2000-00-00 00:00"}, self.sort_columns)
        self.files.set_tooltip_column(1)
        selection = self.files.get_selection()
        selection.set_mode(Gtk.SelectionMode.MULTIPLE)
        selection.connect("changed", lambda _: self.update_controls())
        self.files.connect("row-activated", self.open_file)
        self.files.connect("button-press-event", self.button_press)
        self.files.connect("popup-menu", lambda _: self.context_menu(None))
        self.files.connect("key-press-event", self.key_press)
        self.menu = None
        file_area = scrolled(self.files)
        file_area.set_min_content_height(115)
        file_area = self.find_bar(file_area)

        if self.shared_files:
            self.widget.pack_start(file_area, True, True, 0)
        else:
            self.folders = Gtk.TreeView(model=Gtk.TreeStore(str, str), headers_visible=False)
            fixed_rows(self.folders, {None: 50}, {None: self.icon_column(self.folders, "", 0, 1)})
            self.folders.connect("row-activated", self.open_folder)
            folder_area = scrolled(self.folders)
            folder_area.set_min_content_height(84)
            split = Gtk.Paned(orientation=Gtk.Orientation.VERTICAL, wide_handle=True)
            split.pack1(folder_area, resize=False, shrink=False)
            split.pack2(file_area, resize=True, shrink=False)
            split.set_position(120)
            self.widget.pack_start(split, True, True, 0)
        self.folder_area = None if self.shared_files else folder_area
        self.update_controls()

    def set_folders_visible(self, visible):
        if self.folder_area is not None:
            self.folder_area.set_visible(visible)

    # What each sortable column of the file list sorts by, by the model column it shows.
    SORT_KEYS = {1: "name", 3: "type", 5: "size", 7: "modified"}

    # icon, name, size, type, entry, size in bytes, modified, modified as a number
    FILE_COLUMNS = (Gio.Icon, str, str, str, object, GObject.TYPE_UINT64, str, GObject.TYPE_DOUBLE)

    def sort_by(self, column, sort_column):
        """A click on a heading: sort by that column, or the other way if it already is."""
        if self.sort_column == sort_column:
            self.sort_descending = not self.sort_descending
        else:
            self.sort_column, self.sort_descending = sort_column, False
        self.reorder()

    def show_sort_order(self):
        """The arrow on the heading sorted by, which a new list (set_model) takes away."""
        for sort_column, column in self.sort_columns.items():
            column.set_sort_indicator(sort_column == self.sort_column)
            column.set_sort_order(Gtk.SortType.DESCENDING if self.sort_descending else Gtk.SortType.ASCENDING)

    def sorted_entries(self, entries):
        return sorted_listing(entries, self.manager.folders_first, self.SORT_KEYS.get(self.sort_column),
                              self.sort_descending)

    @staticmethod
    def icon_column(view, title, icon_index, name_index, icon_attribute="icon-name"):
        column = Gtk.TreeViewColumn(title)
        icon = Gtk.CellRendererPixbuf(xpad=5)
        name = Gtk.CellRendererText(ellipsize=Pango.EllipsizeMode.END)
        column.pack_start(icon, False)
        column.add_attribute(icon, icon_attribute, icon_index)
        column.pack_start(name, True)
        column.add_attribute(name, "text", name_index)
        column.set_expand(True)
        view.append_column(column)
        return column

    def selected(self):
        model, paths = self.files.get_selection().get_selected_rows()
        return [model[path][4] for path in paths]

    def update_controls(self):
        manager = self.manager
        connected = manager.managed is not None and not manager.starting
        nav = not self.remote or (connected and not manager.browse_task)
        if self.path is not None:
            self.path.set_sensitive(nav)
            self.up.set_sensitive(nav and self.current_path is not None
                                  and self.current_path.parent != self.current_path)
        can_copy = connected or (self.remote and manager.direct)
        # Folders on a shared-file server cannot be walked, so only files are offered there.
        self.transfer.set_sensitive(can_copy and any(
            item.name != ".." and not (item.directory and manager.direct) for item in self.selected()))

    def reorder(self):
        """Show the same listing again, after the folders-before-files choice changes."""
        if self.entries is not None:
            self.show(self.entries, self.current_path, force=True)

    def show(self, entries, path, force=False):
        if force or self.entries is not entries or self.current_path != path:
            same_directory = path == self.current_path
            selected = {entry.name for entry in self.selected()} if same_directory else set()
            # Keep unsent edits in the address field while the same listing refreshes.
            if self.path is not None and (not same_directory or self.entries is None):
                self.path.set_text(printable(path) if path is not None else "")
            if not same_directory and self.finder.get_visible():
                self.finder.hide()          # what was looked for was in the folder left
            self.entries, self.current_path = entries, path
            # A new list, filled before the view sees it: filling the one on show would have
            # the view take note of every row as it came.
            files, columns, chosen = Gtk.ListStore(*self.FILE_COLUMNS), list(range(len(self.FILE_COLUMNS))), []
            for entry in self.sorted_entries(entries):
                modified = "" if entry.name == ".." else modified_time(entry.modified)
                moment = float("-inf") if entry.modified is None else float(entry.modified)
                # The size and time go as values of their columns' types: a plain Python number
                # is passed as a 32-bit integer, and sizes of 2 GiB and more do not fit.
                row = files.insert_with_valuesv(-1, columns, [
                    file_icon(entry), printable(entry.name), "" if entry.directory else file_size(entry.size),
                    "Folder" if entry.directory else "File", entry,
                    GObject.Value(GObject.TYPE_UINT64, max(0, entry.size)), modified,
                    GObject.Value(GObject.TYPE_DOUBLE, moment)])
                if entry.name in selected:
                    chosen.append(row)
            scrolled_to = self.files.get_vadjustment().get_value() if same_directory else 0
            self.files.set_model(files)
            self.show_sort_order()
            selection = self.files.get_selection()
            for row in chosen:
                selection.select_iter(row)
            if scrolled_to:
                # Where the list was, once the view has measured the new one.
                GLib.idle_add(lambda: self.files.get_vadjustment().set_value(scrolled_to) and False)
            if not self.shared_files:
                self.show_folders(path, entries)
        self.update_controls()

    def show_folders(self, path, entries):
        model = Gtk.TreeStore(str, str)        # filled, as the file list is, before it is shown
        self.paths.clear()
        if path is None:
            self.folders.set_model(model)
            return
        node = None
        for directory in [*reversed(path.parents), path]:
            node = model.append(node, ("folder", printable(directory.name or directory)))
            self.paths[model.get_path(node).to_string()] = directory
        current = model.get_path(node)
        for entry in entries:
            if entry.directory and entry.name != "..":
                child = model.insert_with_values(node, -1, [0, 1], ["folder", printable(entry.name)])
                self.paths[model.get_path(child).to_string()] = path / entry.name
        self.folders.set_model(model)
        self.folders.expand_to_path(current)
        self.folders.get_selection().select_path(current)
        self.folders.scroll_to_cell(current, None, False, 0, 0)

    def parent(self):
        if self.current_path is not None:
            self.navigate(self.current_path.parent)

    def navigate(self, target):
        self.manager.navigate(self.remote, target)

    def open_folder(self, _view, path, _column):
        self.navigate(self.paths[path.to_string()])

    def open_file(self, view, path, _column):
        entry = view.get_model()[path][4]
        if entry.directory:
            self.manager.open_directory(self.remote, entry)
        else:
            self.manager.enqueue(self.remote, entry)

    def button_press(self, view, event):
        if event.type != Gdk.EventType.BUTTON_PRESS:
            return False
        if event.button == Gdk.BUTTON_PRIMARY:
            # A click on the empty space below the rows clears the selection.
            if view.get_path_at_pos(int(event.x), int(event.y)) is None:
                view.get_selection().unselect_all()
            return False
        if event.button != Gdk.BUTTON_SECONDARY:
            return False
        select_for_menu(view, event)
        self.context_menu(event)
        return True

    def key_press(self, _view, event):
        if event.keyval == Gdk.KEY_F2:
            self.rename()
            return True
        if event.keyval in (Gdk.KEY_Delete, Gdk.KEY_KP_Delete):
            self.delete()
            return True
        return self.find_key(event)

    # Find as you type, as in a web browser: / (or Ctrl+F) opens a bar below the list, as does
    # typing a name straight away; the first name holding the text is selected as it is typed.

    def find_bar(self, file_area):
        """The list's area with the find bar, hidden until wanted, below the list."""
        self.finder = Gtk.Box(spacing=6)
        self.finder.get_style_context().add_class("find-bar")
        self.finder.set_border_width(4)
        self.find_entry = Gtk.SearchEntry(placeholder_text="Find in this folder")
        self.find_entry.connect("changed", lambda _: self.find())
        self.find_entry.connect("activate", lambda _: self.close_find())
        self.find_entry.connect("stop-search", lambda _: self.close_find())
        self.find_entry.connect("next-match", lambda _: self.find_next(1))
        self.find_entry.connect("previous-match", lambda _: self.find_next(-1))
        self.find_entry.connect("key-press-event", self.find_entry_key)
        self.find_label = Gtk.Label(xalign=0)
        self.find_label.set_width_chars(12)
        close = Gtk.Button.new_from_icon_name("window-close-symbolic", Gtk.IconSize.MENU)
        close.set_relief(Gtk.ReliefStyle.NONE)
        close.set_tooltip_text("Close the find bar (Escape)")
        close.connect("clicked", lambda _: self.close_find())
        self.finder.pack_start(self.find_entry, True, True, 0)
        self.finder.pack_start(self.find_label, False, False, 0)
        self.finder.pack_start(close, False, False, 0)
        for child in self.finder.get_children():
            child.show()
        self.finder.set_no_show_all(True)   # shown when wanted, not by the window's show_all
        area = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        area.pack_start(file_area, True, True, 0)
        area.pack_start(self.finder, False, False, 0)
        return area

    def find_key(self, event):
        """A key pressed in the list: / or Ctrl+F opens the find bar, and so does a character,
        which starts what is looked for."""
        modifiers = event.state & (Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.MOD1_MASK
                                   | Gdk.ModifierType.SUPER_MASK)
        if modifiers == Gdk.ModifierType.CONTROL_MASK and event.keyval in (Gdk.KEY_f, Gdk.KEY_F):
            self.open_find("")
            return True
        character = chr(Gdk.keyval_to_unicode(event.keyval) or 0)
        if modifiers or not character.isprintable() or character.isspace() or character == "\0":
            return False
        self.open_find("" if character == "/" else character)
        return True

    def open_find(self, text):
        self.finder.show()
        self.find_entry.grab_focus_without_selecting()
        if text or not self.find_entry.get_text():
            self.find_entry.set_text(text)
        else:
            self.find_entry.select_region(0, -1)    # / again: what was looked for, ready to replace
        self.find_entry.set_position(-1)
        self.find()

    def close_find(self):
        if self.finder.get_visible():
            self.finder.hide()
            self.files.grab_focus()

    def find_entry_key(self, _entry, event):
        if event.keyval in (Gdk.KEY_Down, Gdk.KEY_KP_Down) or (
                event.keyval == Gdk.KEY_F3 and not event.state & Gdk.ModifierType.SHIFT_MASK):
            self.find_next(1)
            return True
        if event.keyval in (Gdk.KEY_Up, Gdk.KEY_KP_Up, Gdk.KEY_F3):
            self.find_next(-1)
            return True
        return False

    def shown_names(self):
        return [row[1] for row in self.files.get_model()]

    def find(self):
        text = self.find_entry.get_text()
        found, row = find_rows(self.shown_names(), text)
        if row is not None:
            self.go_to_row(row)
        self.show_found(text, found, row)

    def find_next(self, step):
        text = self.find_entry.get_text()
        found, _ = find_rows(self.shown_names(), text)
        cursor, _ = self.files.get_cursor()
        row = next_found(found, cursor.get_indices()[0] if cursor else -1, step)
        if row is not None:
            self.go_to_row(row)
        self.show_found(text, found, row)

    def show_found(self, text, found, row):
        self.find_label.set_text(find_status(found, row) if text else "")
        style = self.find_entry.get_style_context()
        (style.add_class if text and not found else style.remove_class)("error")

    def go_to_row(self, row):
        path = Gtk.TreePath.new_from_indices([row])
        self.files.get_selection().unselect_all()
        self.files.set_cursor(path, None, False)
        self.files.scroll_to_cell(path, None, True, 0.5, 0)

    def deletable(self):
        entries = [entry for entry in self.selected() if entry.name != ".."]
        return entries if self.manager.can_change(self.remote) else []

    def renamable(self):
        selected = self.selected()
        return (selected[0] if self.manager.can_change(self.remote) and len(selected) == 1
                and selected[0].name != ".." else None)

    def openable(self):
        """The selected local files, which Open hands to their default applications."""
        if self.remote:
            return []
        return [self.manager.local_dir / entry.name for entry in self.selected()
                if not entry.directory and entry.name != ".."]

    def open_with_default(self):
        for path in self.openable():
            try:
                Gio.AppInfo.launch_default_for_uri(Gio.File.new_for_path(str(path)).get_uri(), None)
            except GLib.Error as error:
                self.manager.log(f"Could not open {path}: {error.message}")

    def context_menu(self, event):
        menu = Gtk.Menu()
        opening = () if self.remote else (("Open", self.open_with_default, bool(self.openable())), None)
        items = (*opening,
                 ("Queue download" if self.remote else "Queue upload", self.copy, self.transfer.get_sensitive()),
                 ("Download now" if self.remote else "Upload now", self.copy_now, self.transfer.get_sensitive()),
                 ("Rename…", self.rename, self.renamable() is not None),
                 ("Delete…", self.delete, bool(self.deletable())),
                 None,
                 ("New folder…", self.make_directory, self.manager.can_change(self.remote)))
        for item in items:
            if item is None:
                menu.append(Gtk.SeparatorMenuItem())
                continue
            text, action, enabled = item
            widget = Gtk.MenuItem(label=text)
            widget.set_sensitive(enabled)
            widget.connect("activate", lambda _, action=action: action())
            menu.append(widget)
        self.menu = menu  # Keep a reference while the menu is open.
        popup(menu, self.files, event)
        return True

    def rename(self):
        entry = self.renamable()
        if entry is None:
            return
        name = ask_name(self.manager.window, "Rename", "Rename", entry.name, changed_only=True)
        if name is not None:
            self.manager.rename(self.remote, entry, name)

    def delete(self):
        entries = self.deletable()
        if entries and confirm_delete(self.manager.window, entries, self.remote,
                                      self.manager.waiting_to_delete(self.remote, entries)):
            self.manager.delete(self.remote, entries)

    def make_directory(self):
        if not self.manager.can_change(self.remote):
            return
        name = ask_name(self.manager.window, "New folder", "Create")
        if name is not None:
            self.manager.make_directory(self.remote, name)

    def copy(self):
        for entry in self.selected():
            if entry.name != "..":
                self.manager.enqueue(self.remote, entry)

    def copy_now(self):
        """Queue the selection ahead of everything else and start the queue if it is stopped."""
        self.manager.transfer_now(self.remote, self.selected())


class SiteManager:
    """A tree of folders, sites and bookmarks. Changes are kept in the tree until
    OK or Connect saves them all at once; Cancel discards them."""

    CONNECT = 1
    ICON, NAME, KIND, DATA = range(4)
    ICONS = {"root": "user-bookmarks-symbolic", "folder": "folder-symbolic",
             "site": "network-server-symbolic", "bookmark": "bookmark-new-symbolic"}
    RANK = SITE_RANK
    SITE_FIELDS = SITE_FIELDS
    DRAG = [Gtk.TargetEntry.new("tsunami-ng-site-row", Gtk.TargetFlags.SAME_WIDGET, 0)]

    def __init__(self, manager, select_site=None):
        self.manager = manager
        self.loading = False
        self.dialog = Gtk.Dialog(title="Site Manager", transient_for=manager.window, modal=True)
        self.dialog.get_style_context().add_class("tsunami")
        self.dialog.set_default_size(900, 520)
        self.connect_button = self.dialog.add_button("Connect", self.CONNECT)
        self.dialog.add_button("OK", Gtk.ResponseType.OK)
        self.dialog.add_button("Cancel", Gtk.ResponseType.CANCEL)
        self.dialog.set_default_response(Gtk.ResponseType.OK)

        body = self.dialog.get_content_area()
        body.set_border_width(12)
        body.set_spacing(10)
        columns = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL, wide_handle=True)
        body.pack_start(columns, True, True, 0)

        left = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, margin_end=6)
        left.pack_start(label("Select entry:"), False, False, 0)
        self.store = Gtk.TreeStore(str, str, str, object)
        self.tree = Gtk.TreeView(model=self.store, headers_visible=False, enable_search=True,
                                 search_column=self.NAME)
        column = Gtk.TreeViewColumn()
        icon = Gtk.CellRendererPixbuf(xpad=4)
        self.name_cell = Gtk.CellRendererText(ellipsize=Pango.EllipsizeMode.END)
        self.name_cell.connect("edited", self.renamed)
        column.pack_start(icon, False)
        column.add_attribute(icon, "icon-name", self.ICON)
        column.pack_start(self.name_cell, True)
        column.add_attribute(self.name_cell, "text", self.NAME)
        self.tree.append_column(column)
        self.name_column = column
        self.tree.get_selection().connect("changed", lambda _: self.show_selected())
        self.tree.connect("row-activated", lambda *_: self.dialog.response(self.CONNECT))
        self.tree.connect("key-press-event", self.key_press)
        self.tree.enable_model_drag_source(Gdk.ModifierType.BUTTON1_MASK, self.DRAG, Gdk.DragAction.MOVE)
        self.tree.enable_model_drag_dest(self.DRAG, Gdk.DragAction.MOVE)
        self.tree.connect("drag-data-get", self.drag_get)
        self.tree.connect("drag-data-received", self.drag_received)
        tree_area = scrolled(self.tree)
        tree_area.set_size_request(280, 260)
        left.pack_start(tree_area, True, True, 0)
        actions = Gtk.Grid(column_spacing=6, row_spacing=6, column_homogeneous=True,
                           halign=Gtk.Align.CENTER)
        self.buttons = {}
        for index, (key, text, action) in enumerate((
                ("site", "New site", self.new_site), ("folder", "New folder", self.new_folder),
                ("bookmark", "New bookmark", self.new_bookmark), ("rename", "Rename", self.rename),
                ("delete", "Delete", self.delete), ("duplicate", "Duplicate", self.duplicate))):
            self.buttons[key] = button(text, action)
            actions.attach(self.buttons[key], index % 2, index // 2, 1, 1)
        left.pack_start(actions, False, False, 0)
        columns.pack1(left, resize=False, shrink=False)

        self.pages = Gtk.Stack(margin_start=6)
        self.pages.add_named(self.info_page(), "info")
        self.pages.add_named(self.site_page(), "site")
        self.pages.add_named(self.bookmark_page(), "bookmark")
        # A Stack only switches to pages that are shown, and the first selection comes before run().
        self.pages.show_all()
        columns.pack2(self.pages, resize=True, shrink=False)

        self.message = label("")
        self.message.set_line_wrap(True)
        body.pack_end(self.message, False, False, 0)

        self.revision = None
        try:
            tree, self.revision = manager.profiles.read()
        except (OSError, ValueError) as error:
            tree = SiteTree()
            self.message.set_text(f"{error}. Saving will replace the saved servers.")
            self.revision = False
        self.root = self.store.append(None, (self.ICONS["root"], "My Sites", "root", None))
        folders = {"": self.root}
        for path in tree.folders:
            self.folder_row(path, folders)
        selected = self.root
        for site in tree.sites:
            row = self.insert(self.folder_row(site.folder, folders), "site", site.name,
                              self.site_draft(site.connection))
            for bookmark in site.bookmarks:
                self.insert(row, "bookmark", bookmark.name, {"remote_directory": bookmark.remote_directory,
                                                             "local_directory": bookmark.local_directory})
            if site.name == (select_site or manager.current_site):
                selected = row
        self.tree.expand_all()
        self.select(selected)

    # Pages of the editor on the right

    def info_page(self):
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, valign=Gtk.Align.START)
        self.info_title = label("", "panel-title")
        self.info_text = label("")
        self.info_text.set_line_wrap(True)
        page.pack_start(self.info_title, False, False, 0)
        page.pack_start(self.info_text, False, False, 0)
        return page

    def site_page(self):
        grid = Gtk.Grid(column_spacing=12, row_spacing=8, valign=Gtk.Align.START)
        self.site_title = label("", "panel-title")
        grid.attach(self.site_title, 0, 0, 2, 1)
        self.site_fields = {}
        for row, (key, title, placeholder) in enumerate(self.SITE_FIELDS, 1):
            caption, entry = label(title), Gtk.Entry(hexpand=True, placeholder_text=placeholder)
            caption.set_mnemonic_widget(entry)
            entry.connect("changed", self.field_changed, key)
            entry.connect("activate", lambda _: self.dialog.response(self.CONNECT))
            grid.attach(caption, 0, row, 1, 1)
            grid.attach(entry, 1, row, 1, 1)
            self.site_fields[key] = entry
        hint = label(SITE_HINT)
        hint.set_line_wrap(True)
        hint.get_style_context().add_class("dim-label")
        grid.attach(hint, 0, len(self.SITE_FIELDS) + 1, 2, 1)
        return grid

    def bookmark_page(self):
        grid = Gtk.Grid(column_spacing=12, row_spacing=8, valign=Gtk.Align.START)
        self.bookmark_title = label("", "panel-title")
        grid.attach(self.bookmark_title, 0, 0, 3, 1)
        self.bookmark_fields = {}
        for row, (key, title, placeholder) in enumerate(BOOKMARK_FIELDS, 1):
            caption, entry = label(title), Gtk.Entry(hexpand=True, placeholder_text=placeholder)
            caption.set_mnemonic_widget(entry)
            entry.connect("changed", self.field_changed, key)
            entry.connect("activate", lambda _: self.dialog.response(self.CONNECT))
            grid.attach(caption, 0, row, 1, 1)
            grid.attach(entry, 1, row, 1, 1)
            self.bookmark_fields[key] = entry
        grid.attach(button("Browse…", self.browse_local), 2, 2, 1, 1)
        self.current_button = button("Use current directories", self.use_current)
        self.current_button.set_halign(Gtk.Align.START)
        grid.attach(self.current_button, 1, 3, 1, 1)
        hint = label(BOOKMARK_HINT)
        hint.set_line_wrap(True)
        hint.get_style_context().add_class("dim-label")
        grid.attach(hint, 0, 4, 3, 1)
        return grid

    # Tree helpers

    site_draft = staticmethod(site_draft)

    def kind(self, row):
        return self.store[row][self.KIND]

    def children(self, row):
        child = self.store.iter_children(row)
        while child is not None:
            yield child
            child = self.store.iter_next(child)

    def folder_row(self, path, folders):
        if path not in folders:
            parent, _, name = path.rpartition("/")
            folders[path] = self.insert(self.folder_row(parent, folders), "folder", name, None)
        return folders[path]

    def insert(self, parent, kind, name, data):
        """Insert a row among its siblings: folders, then sites, then bookmarks, each by name."""
        key = (self.RANK[kind], name.casefold(), name)
        position = 0
        for position, child in enumerate(self.children(parent)):
            values = self.store[child]
            if (self.RANK[values[self.KIND]], values[self.NAME].casefold(), values[self.NAME]) > key:
                break
        else:
            position = self.store.iter_n_children(parent)
        return self.store.insert(parent, position, (self.ICONS[kind], name, kind, data))

    def move(self, row, parent, name=None):
        """Move a row and everything under it to parent (renaming it if name is given)."""
        values = list(self.store[row])
        expanded = self.tree.row_expanded(self.store.get_path(row))
        new = self.insert(parent, values[self.KIND], values[self.NAME] if name is None else name,
                          values[self.DATA])
        for child in list(self.children(row)):
            self.move(child, new)
        self.store.remove(row)
        if expanded or values[self.KIND] == "site":
            self.tree.expand_row(self.store.get_path(new), False)
        return new

    def selected(self):
        model, row = self.tree.get_selection().get_selected()
        return row

    def select(self, row):
        path = self.store.get_path(row)
        self.tree.expand_to_path(path)
        self.tree.get_selection().select_path(path)
        self.tree.scroll_to_cell(path, None, False, 0, 0)

    def folder_of(self, row):
        """The folder (or root) a new site or folder goes in, given the selected row."""
        while self.kind(row) not in ("root", "folder"):
            row = self.store.iter_parent(row)
        return row

    def site_of(self, row):
        if row is not None and self.kind(row) == "bookmark":
            row = self.store.iter_parent(row)
        return row if row is not None and self.kind(row) == "site" else None

    def folder_path(self, row):
        names = []
        while self.kind(row) == "folder":
            names.append(self.store[row][self.NAME])
            row = self.store.iter_parent(row)
        return "/".join(reversed(names))

    def all_rows(self, row=None):
        for child in self.children(row):
            yield child
            yield from self.all_rows(child)

    def name_taken(self, kind, name, parent, ignore=None):
        """Sites need names unique everywhere; folders and bookmarks only among their siblings."""
        rows = self.all_rows() if kind == "site" else self.children(parent)
        return any(self.kind(row) == kind and self.store[row][self.NAME] == name
                   and (ignore is None or self.store.get_path(row) != self.store.get_path(ignore))
                   for row in rows)

    def unique_name(self, kind, base, parent):
        name, number = base, 2
        while self.name_taken(kind, name, parent):
            name, number = f"{base} {number}", number + 1
        return name

    # Showing and editing the selected entry

    def show_selected(self):
        row = self.selected()
        kind = self.kind(row) if row is not None else None
        site = self.site_of(row)
        self.buttons["site"].set_sensitive(row is not None)
        self.buttons["folder"].set_sensitive(row is not None)
        self.buttons["bookmark"].set_sensitive(site is not None)
        for key in ("rename", "delete"):
            self.buttons[key].set_sensitive(kind in ("folder", "site", "bookmark"))
        self.buttons["duplicate"].set_sensitive(kind in ("site", "bookmark"))
        self.connect_button.set_sensitive(site is not None)
        self.loading = True
        try:
            if kind == "site":
                self.site_title.set_text(self.store[row][self.NAME])
                for key, entry in self.site_fields.items():
                    entry.set_text(self.store[row][self.DATA][key])
                self.pages.set_visible_child_name("site")
            elif kind == "bookmark":
                self.bookmark_title.set_text(f"{self.store[site][self.NAME]} › {self.store[row][self.NAME]}")
                for key, entry in self.bookmark_fields.items():
                    entry.set_text(self.store[row][self.DATA][key])
                self.current_button.set_sensitive(self.connected_to(site))
                self.current_button.set_tooltip_text(
                    None if self.connected_to(site) else "Connect to this site to use its current directories")
                self.pages.set_visible_child_name("bookmark")
            else:
                if kind == "folder":
                    self.info_title.set_text(self.store[row][self.NAME])
                    self.info_text.set_text(FOLDER_INFO)
                else:
                    self.info_title.set_text("My Sites")
                    self.info_text.set_text(ROOT_INFO)
                self.pages.set_visible_child_name("info")
        finally:
            self.loading = False

    def field_changed(self, entry, key):
        row = self.selected()
        if not self.loading and row is not None and self.store[row][self.DATA] is not None:
            self.store[row][self.DATA][key] = entry.get_text()
            self.message.set_text("")

    def connected_to(self, site):
        manager = self.manager
        return (manager.managed is not None and not manager.starting
                and manager.current_site == self.store[site][self.NAME])

    def use_current(self):
        self.bookmark_fields["remote_directory"].set_text(self.manager.remote_directory)
        self.bookmark_fields["local_directory"].set_text(str(self.manager.local_dir))

    def browse_local(self):
        chooser = Gtk.FileChooserDialog(title="Local directory", transient_for=self.dialog,
                                        action=Gtk.FileChooserAction.SELECT_FOLDER)
        chooser.add_buttons("Cancel", Gtk.ResponseType.CANCEL, "Select", Gtk.ResponseType.OK)
        current = self.bookmark_fields["local_directory"].get_text().strip()
        chooser.set_current_folder(str(Path(current).expanduser()) if current and Path(current).expanduser().is_dir()
                                   else str(self.manager.local_dir))
        if chooser.run() == Gtk.ResponseType.OK:
            self.bookmark_fields["local_directory"].set_text(chooser.get_filename())
        chooser.destroy()

    # Buttons

    def new_site(self):
        row = self.selected()
        if row is None:
            return
        parent = self.folder_of(row)
        draft = self.site_draft(Connection("", tsunami_port=self.manager.port))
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
        self.tree.expand_row(self.store.get_path(site), False)
        self.start_rename(self.insert(site, "bookmark", self.unique_name("bookmark", base, site), draft))

    def duplicate(self):
        row = self.selected()
        if row is None or self.kind(row) not in ("site", "bookmark"):
            return
        values = self.store[row]
        parent = self.store.iter_parent(row)
        name = self.unique_name(values[self.KIND], f"{values[self.NAME]} (copy)", parent)
        copy = self.insert(parent, values[self.KIND], name, dict(values[self.DATA]))
        for child in self.children(row):
            self.insert(copy, "bookmark", self.store[child][self.NAME], dict(self.store[child][self.DATA]))
        self.tree.expand_row(self.store.get_path(copy), False)
        self.start_rename(copy)

    def start_rename(self, row):
        self.select(row)
        self.name_cell.set_property("editable", True)
        self.tree.set_cursor_on_cell(self.store.get_path(row), self.name_column, self.name_cell, True)
        self.name_cell.set_property("editable", False)

    def rename(self):
        row = self.selected()
        if row is not None and self.kind(row) != "root":
            self.start_rename(row)

    def renamed(self, _cell, path, text):
        row = self.store.get_iter(path)
        kind, old = self.kind(row), self.store[row][self.NAME]
        try:
            name = check_name(text, kind)
        except ValueError as error:
            self.message.set_text(str(error))
            return
        if name == old:
            return
        if self.name_taken(kind, name, self.store.iter_parent(row), ignore=row):
            self.message.set_text(f"There is already a {kind} named {name!r}"
                                  + ("" if kind == "site" else " here"))
            return
        self.select(self.move(row, self.store.iter_parent(row), name))
        self.message.set_text("")

    def delete(self):
        row = self.selected()
        if row is None or self.kind(row) == "root":
            return
        kind, name = self.kind(row), self.store[row][self.NAME]
        contents = self.store.iter_n_children(row)
        detail = DELETE_DETAIL.get(kind) if contents else None
        confirm = Gtk.MessageDialog(transient_for=self.dialog, modal=True, message_type=Gtk.MessageType.QUESTION,
                                    buttons=Gtk.ButtonsType.NONE, text=f"Delete the {kind} “{name}”?")
        if detail:
            confirm.format_secondary_text(detail)
        confirm.add_button("Cancel", Gtk.ResponseType.CANCEL)
        confirm.add_button("Delete", Gtk.ResponseType.OK).get_style_context().add_class("destructive-action")
        confirm.set_default_response(Gtk.ResponseType.CANCEL)
        response = confirm.run()
        confirm.destroy()
        if response == Gtk.ResponseType.OK:
            parent = self.store.iter_parent(row)
            self.store.remove(row)
            self.select(parent)

    def key_press(self, _view, event):
        if event.keyval == Gdk.KEY_F2:
            self.rename()
        elif event.keyval in (Gdk.KEY_Delete, Gdk.KEY_KP_Delete):
            self.delete()
        else:
            return False
        return True

    # Drag and drop: sites and folders go into folders, bookmarks into sites

    def drag_get(self, _view, _context, data, _info, _time):
        row = self.selected()
        if row is not None and self.kind(row) != "root":
            data.set(data.get_target(), 8, self.store.get_path(row).to_string().encode())

    def drag_received(self, view, context, x, y, data, _info, time):
        view.stop_emission_by_name("drag-data-received")
        moved = False
        try:
            source = self.store.get_iter_from_string(data.get_data().decode())
            target = self.drop_target(source, view.get_dest_row_at_pos(x, y))
            if target is not None:
                self.select(self.move(source, target))
                moved = True
        except (ValueError, UnicodeDecodeError):
            pass
        Gtk.drag_finish(context, moved, False, time)

    def drop_target(self, source, destination):
        """The row a dragged row would move into, or None if it cannot go there."""
        kind = self.kind(source)
        if destination is None:
            target, position = self.root, Gtk.TreeViewDropPosition.INTO_OR_AFTER
        else:
            target, position = self.store.get_iter(destination[0]), destination[1]
        if kind == "bookmark":
            target = self.site_of(target)
        else:
            beside = position in (Gtk.TreeViewDropPosition.BEFORE, Gtk.TreeViewDropPosition.AFTER)
            if self.kind(target) == "folder" and beside:
                target = self.store.iter_parent(target)
            target = self.folder_of(target)
        if target is None:
            return None
        source_path, target_path = self.store.get_path(source), self.store.get_path(target)
        parent = self.store.iter_parent(source)
        if self.store.get_path(parent) == target_path:
            return None
        if kind == "folder" and (target_path == source_path or target_path.is_descendant(source_path)):
            return None
        name = self.store[source][self.NAME]
        if kind != "site" and self.name_taken(kind, name, target):
            self.message.set_text(f"There is already a {kind} named {name!r} there")
            return None
        return target

    # Saving

    def collect(self):
        """Build the SiteTree from the rows; on error, select the row at fault and raise ValueError."""
        tree = SiteTree()
        for row in self.all_rows(self.root):
            kind = self.kind(row)
            if kind == "folder":
                tree.folders.append(self.folder_path(row))
            elif kind == "site":
                name = self.store[row][self.NAME]
                try:
                    connection = Connection.from_fields(**self.store[row][self.DATA])
                except ValueError as error:
                    self.select(row)
                    raise ValueError(f"Site {name!r}: {error}") from error
                bookmarks = []
                for child in self.children(row):
                    bookmark = Bookmark(self.store[child][self.NAME], **self.store[child][self.DATA])
                    try:
                        bookmarks.append(bookmark.checked())
                    except ValueError:
                        self.select(child)
                        raise
                tree.sites.append(Site(name, connection, self.folder_path(self.store.iter_parent(row)),
                                       bookmarks))
        return tree

    def save(self):
        try:
            tree = self.manager.profiles.write(self.collect(), self.revision)
        except (OSError, ValueError) as error:
            self.message.set_text(str(error))
            return None
        self.revision = self.manager.profiles.read()[1]
        return tree

    def run(self):
        try:
            self.dialog.show_all()
            while True:
                response = self.dialog.run()
                if response not in (self.CONNECT, Gtk.ResponseType.OK):
                    return
                row = self.selected()
                site_row = self.site_of(row) if response == self.CONNECT else None
                if response == self.CONNECT and site_row is None:
                    continue
                if response == self.CONNECT and self.manager.busy:
                    self.message.set_text("Wait for transfers and browsing to finish before connecting")
                    continue
                tree = self.save()
                if tree is None:
                    continue
                if response == self.CONNECT:
                    site = tree.site(self.store[site_row][self.NAME])
                    if self.kind(row) == "bookmark":
                        bookmark = next(item for item in site.bookmarks if item.name == self.store[row][self.NAME])
                        self.manager.open_bookmark(site, bookmark)
                    else:
                        self.manager.use_server(site.connection, site.name)
                return
        finally:
            self.dialog.destroy()


class JobView:
    """One tab of transfers. The store's last column holds each row's Transfer, so actions
    apply to the right job."""

    def __init__(self, manager, spec):
        self.manager, self.spec = manager, spec
        self.store = Gtk.ListStore(*[str] * len(spec.columns), object)
        self.view = Gtk.TreeView(model=self.store)
        columns = [text_column(self.view, title, index, width)
                   for index, (title, width) in enumerate(spec.columns)]
        self.verified_column = columns[spec.verified] if spec.verified >= 0 else None
        if self.verified_column is not None:
            self.verified_column.set_cell_data_func(self.verified_column.get_cells()[0], self.verified_cell)
        self.view.get_selection().set_mode(Gtk.SelectionMode.MULTIPLE)
        self.view.connect("button-press-event", self.button_press)
        self.view.connect("popup-menu", lambda _: manager.job_menu(self, None))
        self.view.connect("key-press-event", self.key_press)
        self.widget = scrolled(self.view)
        autosize_columns(self.widget, self.view, columns)
        self.rows = self.identities = None

    def selected(self):
        model, paths = self.view.get_selection().get_selected_rows()
        return [model[path][len(self.spec.columns)] for path in paths]

    def button_press(self, view, event):
        if event.type != Gdk.EventType.BUTTON_PRESS or event.button != Gdk.BUTTON_SECONDARY:
            return False
        select_for_menu(view, event)
        self.manager.job_menu(self, event)
        return True

    def key_press(self, _view, event):
        # Delete removes the selected rows, as the menu's Remove does; running transfers stay.
        if event.keyval in (Gdk.KEY_Delete, Gdk.KEY_KP_Delete) and self.selected():
            self.manager.remove_jobs(self.selected())
            self.manager.update_views()
            return True
        return False

    def verified_cell(self, _column, renderer, model, position, _data):
        job = model[position][len(self.spec.columns)]
        colour = VERIFIED_COLOURS.get(job.verified)
        renderer.set_property("foreground-set", colour is not None)
        if colour:
            renderer.set_property("foreground", colour)
        renderer.set_property("weight", Pango.Weight.BOLD if job.verified == "Mismatch" else Pango.Weight.NORMAL)

    def update(self, queue):
        """Show this tab's jobs; returns how many there are."""
        jobs = self.spec.jobs(queue)
        rows = tuple(self.spec.row(job) for job in jobs)
        identities = [id(job) for job in jobs]
        if identities == self.identities:
            # Same jobs in the same order: update only the rows that changed, such as progress.
            for row, new, old in zip(self.store, rows, self.rows):
                if new != old:
                    for column, (value, previous) in enumerate(zip(new, old)):
                        if value != previous:
                            row[column] = value
            self.rows = rows
        elif rows != self.rows or identities != self.identities:
            # Rebuilding the rows drops the selection, so restore it by job.
            selected = {id(job) for job in self.selected()}
            self.store.clear()
            selection = self.view.get_selection()
            for row, job in zip(rows, jobs):
                position = self.store.append((*row, job))
                if id(job) in selected:
                    selection.select_iter(position)
            self.rows, self.identities = rows, identities
        return len(jobs)


class DesktopManager(DesktopFileManager):
    def __init__(self, *options):
        super().__init__(*options)
        self.window = Gtk.Window(title="Tsunami NG")
        self.window.set_default_size(1120, 790)
        self.window.set_size_request(720, 590)
        self.window.get_style_context().add_class("tsunami")
        self.window.connect("delete-event", self.quit)
        self.window.connect("key-press-event", self.keypress)
        self.themes = Themes(self.window.get_screen())
        self.themes.apply(self.gui_theme)
        self.wake_pending = False
        self.messages_shown = 0     # of message_count
        self.closing = False

        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.window.add(body)
        brand = Gtk.Box(spacing=12)
        brand.get_style_context().add_class("brand")
        brand.pack_start(label("Tsunami NG", "wordmark"), False, False, 0)
        self.connection = label("", "connection-status")
        self.connection.set_ellipsize(Pango.EllipsizeMode.END)
        brand.pack_end(self.settings_menu(), False, False, 0)
        brand.pack_end(self.connection, True, True, 0)
        self.connection.set_xalign(1)
        body.pack_start(brand, False, False, 0)
        body.pack_start(self.connection_strip(), False, False, 0)

        self.local_view, self.remote_view = SitePane(self, False), SitePane(self, True)
        panes = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL, wide_handle=True)
        panes.pack1(self.local_view.widget, resize=True, shrink=False)
        panes.pack2(self.remote_view.widget, resize=True, shrink=False)
        self.browser_split = Gtk.Paned(orientation=Gtk.Orientation.VERTICAL, wide_handle=True)
        self.browser_split.pack1(panes, resize=True, shrink=False)
        self.browser_split.pack2(self.transfer_panel(), resize=False, shrink=False)
        body.pack_start(self.browser_split, True, True, 0)

        self.status = label("", "status-bar")
        self.status.set_ellipsize(Pango.EllipsizeMode.END)
        body.pack_start(self.status, False, False, 0)
        self.window.show_all()
        self.apply_folder_trees()
        panes.set_position(self.window.get_allocated_width() // 2)
        self.browser_split.set_position(496)

    def settings_menu(self):
        menu = Gtk.Menu()
        heading = Gtk.MenuItem(label="Theme")
        heading.set_sensitive(False)
        menu.append(heading)
        group = None
        for theme, text in THEME_CHOICES:
            item = Gtk.RadioMenuItem.new_with_label_from_widget(group, text)
            group = group or item
            item.set_active(theme == self.gui_theme)
            item.connect("toggled", lambda item, theme=theme: item.get_active() and self.choose_theme(theme))
            menu.append(item)
        menu.append(Gtk.SeparatorMenuItem())
        heading = Gtk.MenuItem(label="Interface (from next start)")
        heading.set_sensitive(False)
        menu.append(heading)
        group = None
        for toolkit, text in TOOLKIT_CHOICES:
            item = Gtk.RadioMenuItem.new_with_label_from_widget(group, text)
            group = group or item
            item.set_active(toolkit == self.toolkit)
            item.connect("toggled", lambda item, toolkit=toolkit: item.get_active() and self.choose_toolkit(toolkit))
            menu.append(item)
        menu.append(Gtk.SeparatorMenuItem())
        verify = Gtk.CheckMenuItem(label="Verify files after transfer", active=self.verify)
        verify.set_tooltip_text("Compare the SHA-256 of both copies once each file arrives")
        verify.connect("toggled", lambda item: self.choose_verify(item.get_active()))
        menu.append(verify)
        compress = Gtk.CheckMenuItem(label="Compress large files", active=self.compress)
        compress.set_tooltip_text("Files of 10 MiB or more are sent compressed with zstd or lz4 when both "
                                  "computers have it and it makes them smaller")
        compress.connect("toggled", lambda item: self.choose_compress(item.get_active()))
        menu.append(compress)
        folders_first = Gtk.CheckMenuItem(label="Sort folders before files", active=self.folders_first)
        folders_first.set_tooltip_text("Keep folders above files in the file lists, whichever column they are sorted by")
        folders_first.connect("toggled", lambda item: self.choose_folders_first(item.get_active()))
        menu.append(folders_first)
        log_beside = Gtk.CheckMenuItem(label="Show activity log beside queue", active=self.log_beside_queue)
        log_beside.set_tooltip_text("Split the bottom pane: transfer lists on the left, activity log on the right")
        log_beside.connect("toggled", lambda item: self.choose_log_beside_queue(item.get_active()))
        menu.append(log_beside)
        menu.show_all()
        settings = Gtk.MenuButton(popup=menu, relief=Gtk.ReliefStyle.NONE, valign=Gtk.Align.CENTER)
        settings.set_image(Gtk.Image.new_from_icon_name("open-menu-symbolic", Gtk.IconSize.BUTTON))
        settings.set_tooltip_text("Settings")
        return settings

    def show_verified_column(self, visible):
        for view in self.job_views:
            if view.verified_column is not None:
                view.verified_column.set_visible(visible)

    def apply_theme(self, theme):
        self.themes.apply(theme)

    def ask_name(self, title, action, text="", changed_only=False):
        return ask_name(self.window, title, action, text, changed_only)

    def ask_rate_limits(self, download, upload):
        return ask_rate_limits(self.window, download, upload)

    def show_rate_limit(self):
        self.rate_toggle.set_active(self.rate_limited)
        self.rate_toggle.set_tooltip_text(
            f"Limited to {self.download_limit:,} KB/s down and {self.upload_limit:,} KB/s up. "
            "Clear and tick again to change." if self.rate_limited
            else "Limit how fast transfers may go, in each direction")

    def connection_strip(self):
        strip = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=7)
        strip.get_style_context().add_class("connect-strip")
        connection = Gtk.Box(spacing=9)
        actions = Gtk.Box(spacing=9)
        strip.pack_start(connection, False, False, 0)
        self.target_field = Gtk.Entry(text=self.host)
        self.target_field.set_placeholder_text("Hostname or IP address" if self.direct else "Hostname, IP address or SSH alias")
        self.port_field = Gtk.Entry(text=str(self.port), width_chars=6, max_length=5)
        fields = [("Server host" if self.direct else "Host", self.target_field, True)]
        self.start_field = None
        if not self.direct:
            self.user_field = Gtk.Entry(text=self.username, width_chars=12, placeholder_text="SSH default")
            self.ssh_port_field = Gtk.Entry(text=str(self.ssh_port or ""), width_chars=6, max_length=5,
                                            placeholder_text="Default")
            fields.extend((("SSH username", self.user_field, True),
                           ("SSH port", self.ssh_port_field, False)))
            self.start_field = Gtk.Entry(text=self.remote_directory, width_chars=12)
            self.start_field.set_placeholder_text("Remote home")
        fields.append(("Tsunami port", self.port_field, False))
        for name, widget, expand in fields:
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            caption = label(name)
            caption.set_mnemonic_widget(widget)
            box.pack_start(caption, False, False, 0)
            box.pack_start(widget, False, False, 0)
            widget.connect("activate", lambda _: self.connect())
            connection.pack_start(box, expand, expand, 0)
        self.connect_button = button("Connect", self.connect, "network-transmit-receive-symbolic")
        self.connect_button.get_style_context().add_class("primary")
        self.connect_button.set_valign(Gtk.Align.END)
        connection.pack_start(self.connect_button, False, False, 0)
        if self.start_field is not None:
            self.start_field.connect("activate", lambda _: self.connect())
            caption = label("Start directory")
            caption.set_mnemonic_widget(self.start_field)
            actions.pack_start(caption, False, False, 0)
            actions.pack_start(self.start_field, True, True, 0)
            actions.pack_start(button("Site Manager", self.edit_servers, "folder-remote-symbolic"),
                               False, False, 0)
            self.bookmarks_button = button("Bookmarks", self.bookmarks_menu, "user-bookmarks-symbolic")
            self.bookmarks_button.set_tooltip_text("Jump to saved directories (Ctrl+D adds one)")
            self.bookmarks_popup = None
            actions.pack_start(self.bookmarks_button, False, False, 0)
        hidden = Gtk.CheckButton(label="Hidden files", active=self.show_hidden)
        hidden.connect("toggled", lambda _: self.toggle_hidden())
        self.folders_toggle = Gtk.CheckButton(label="Folder tree", active=self.show_folders)
        self.folders_toggle.set_tooltip_text("Show or hide the folder trees (Ctrl+T)")
        self.folders_toggle.connect("toggled", lambda button: self.set_folder_trees(button.get_active()))
        self.rate_toggle = Gtk.CheckButton(label="Rate limit", active=self.rate_limited)
        self.rate_toggle.connect("toggled", lambda button: self.choose_rate_limit(button.get_active()))
        self.show_rate_limit()
        self.cancel_button = button("Cancel", self.cancel_operation, "process-stop-symbolic")
        for widget in (button("Refresh", self.refresh, "view-refresh-symbolic"), self.rate_toggle, hidden,
                       self.folders_toggle, self.cancel_button):
            actions.pack_start(widget, False, False, 0)
        strip.pack_start(actions, False, False, 0)
        return strip

    def transfer_panel(self):
        self.job_views = [JobView(self, job_list) for job_list in JOB_LISTS]
        self.failed_view = self.job_views[-1]
        # Shown only while there are failed transfers; show_all() leaves it to update_views.
        self.failed_view.widget.set_no_show_all(True)
        self.show_verified_column(self.verify)
        self.job_popup = None
        panel = Gtk.Notebook()
        panel.set_size_request(-1, 150)
        for view in self.job_views:
            panel.append_page(view.widget, label(view.spec.title))
        self.queue_button = button("", lambda: self.set_queue_running(not self.queue_running))
        self.queue_button.set_always_show_image(True)
        self.queue_button.set_relief(Gtk.ReliefStyle.NONE)
        self.queue_button.set_margin_end(4)
        self.queue_button.show()
        panel.set_action_widget(self.queue_button, Gtk.PackType.END)
        self.queue_button_state = None
        self.activity = Gtk.TextView(editable=False, cursor_visible=False, monospace=True,
                                    left_margin=10, right_margin=8, top_margin=6,
                                    wrap_mode=Gtk.WrapMode.WORD_CHAR)
        buffer = self.activity.get_buffer()
        # Right gravity keeps the mark after text added at the end, so scrolling to it shows the latest.
        self.log_end = buffer.create_mark("end", buffer.get_end_iter(), False)
        self.log_follow = True
        self.log_position = 0.0
        self.log_editing = 0        # edits whose layout is still settling
        log_area = scrolled(self.activity)
        adjustment = log_area.get_vadjustment()
        adjustment.connect("value-changed", self.log_scrolled)
        adjustment.connect("changed", lambda _adjustment: self.follow_log())
        self.log_area = log_area
        panel.connect("switch-page", lambda _panel, page, _number: page is log_area and self.follow_log())
        self.panel = panel
        # The log is a tab beside the transfer lists, or when chosen has a notebook of its own
        # to their right, so it keeps the same tab heading either way.
        self.log_side = Gtk.Notebook()
        self.log_side.set_size_request(220, -1)
        self.bottom = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL, wide_handle=True)
        self.bottom.pack1(panel, resize=True, shrink=False)
        self.bottom.pack2(self.log_side, resize=True, shrink=False)
        self.log_side.set_no_show_all(True)     # shown by apply_log_layout when the log is there
        self.log_split_placed = False
        self.apply_log_layout()
        return self.bottom

    def apply_log_layout(self):
        """Put the activity log where log_beside_queue says: its own pane, or a tab."""
        area = self.log_area
        target = self.log_side if self.log_beside_queue else self.panel
        if area.get_parent() is target:
            return
        if area.get_parent() is not None:
            source = area.get_parent()
            showing_log = source.get_current_page() == source.page_num(area)
            source.remove_page(source.page_num(area))
            if source is self.panel and showing_log:
                self.panel.set_current_page(0)      # the queue, rather than whichever tab is next
        target.append_page(area, label("Activity log"))
        area.show_all()
        self.log_side.set_visible(self.log_beside_queue)
        if self.log_beside_queue:
            self.log_side.show_all()
            if not self.log_split_placed:
                # First time beside the queue: give the transfer lists most of the width,
                # once the pane has one (at start-up the window is not laid out yet).
                self.log_split_placed = True
                GLib.timeout_add(50, self.place_log_split)
        elif self.panel.get_current_page() < 0:
            self.panel.set_current_page(0)
        GLib.idle_add(lambda: self.follow_log() and False)

    def place_log_split(self):
        width = self.bottom.get_allocated_width()
        if width <= 1:
            return True     # not laid out yet: look again shortly
        self.bottom.set_position(int(width * 0.62))
        return False

    def log_scrolled(self, adjustment):
        # Follow new lines while the log is scrolled to the end; scrolling up to read stops that
        # until it is scrolled back down. A hidden log has no real size, so it decides nothing.
        # Adding lines, dropping old ones and GTK's piecemeal layout of them move the view too,
        # so while that settles only reaching the end counts; after it, a move up that leaves
        # the end is the user scrolling back.
        value = adjustment.get_value()
        if self.activity.get_mapped():
            if value >= adjustment.get_upper() - adjustment.get_page_size() - 4:
                self.log_follow = True
            elif value < self.log_position and not self.log_editing:
                self.log_follow = False
        self.log_position = value

    def log_settled(self):
        self.log_editing -= 1
        self.follow_log()
        return GLib.SOURCE_REMOVE

    def follow_log(self):
        if self.log_follow:
            # scroll_to_mark waits for the new lines' layout, which scroll_to_iter does not.
            self.activity.scroll_to_mark(self.log_end, 0, False, 0, 1)

    def job_menu(self, job_view, event):
        selected = job_view.selected()
        menu = Gtk.Menu()
        for text, action, enabled in list_actions(self, job_view.spec, selected):
            item = Gtk.MenuItem(label=text)
            item.set_sensitive(enabled)
            item.connect("activate", lambda _, action=action: action())
            menu.append(item)
        if job_view.spec.key == "queue":
            jobs = [job for job in selected if job.status == "Queued"]
            current = {job.priority for job in jobs}
            menu.append(Gtk.SeparatorMenuItem())
            heading = Gtk.MenuItem(label="Priority" if jobs else "Priority (only for queued files)")
            heading.set_sensitive(False)
            menu.append(heading)
            for priority, name in enumerate(PRIORITIES):
                item = Gtk.CheckMenuItem(label=name, draw_as_radio=True)
                # Mark the priority only when every selected queued file shares it.
                item.set_active(current == {priority})
                item.set_sensitive(bool(jobs))
                item.connect("activate", lambda _, priority=priority: self.set_priority(jobs, priority))
                menu.append(item)
        self.job_popup = menu  # Keep a reference while the menu is open.
        popup(menu, job_view.view, event)
        return True

    def connection_fields(self):
        fields = dict(host=self.target_field.get_text(), tsunami_port=self.port_field.get_text())
        if not self.direct:
            fields.update(username=self.user_field.get_text(), ssh_port=self.ssh_port_field.get_text(),
                          remote_directory=self.start_field.get_text())
        return fields

    def show_connection(self, settings):
        self.target_field.set_text(settings.host)
        self.port_field.set_text(str(settings.tsunami_port))
        if not self.direct:
            self.user_field.set_text(settings.username)
            self.ssh_port_field.set_text(str(settings.ssh_port or ""))
            self.start_field.set_text(settings.remote_directory)

    def apply_folder_trees(self):
        for view in (self.local_view, self.remote_view):
            view.set_folders_visible(self.show_folders)

    def edit_servers(self, site=None):
        SiteManager(self, site).run()

    def bookmarks_menu(self):
        found = self.saved_sites()
        if found is None:
            return
        sites, current = found
        connected = current is not None and self.connected_to_site
        menu = Gtk.Menu()

        def add(text, action=None, tooltip=None, parent=menu, submenu=None):
            item = Gtk.MenuItem(label=text, use_underline=False)
            item.set_sensitive(action is not None or submenu is not None)
            if submenu is not None:
                item.set_submenu(submenu)
            if action is not None:
                item.connect("activate", lambda _: action())
            if tooltip:
                item.set_tooltip_text(tooltip)
            parent.append(item)
            return item

        describe = describe_bookmark

        if current is None:
            add("Not connected to a saved site")
        else:
            add(f"Bookmarks for {current.name}")
            for bookmark in sorted(current.bookmarks, key=lambda item: item.name.casefold()):
                add(f"    {bookmark.name}", lambda bookmark=bookmark: self.open_bookmark(current, bookmark),
                    describe(bookmark))
            if not current.bookmarks:
                add("    No bookmarks yet")
        others = [site for site in sites if site.bookmarks and site is not current]
        if others:
            sites_menu = Gtk.Menu()
            for site in sorted(others, key=lambda item: item.name.casefold()):
                site_menu = Gtk.Menu()
                for bookmark in sorted(site.bookmarks, key=lambda item: item.name.casefold()):
                    add(bookmark.name, lambda site=site, bookmark=bookmark: self.open_bookmark(site, bookmark),
                        describe(bookmark), site_menu)
                add(site.name, parent=sites_menu, submenu=site_menu)
            add("Other sites", submenu=sites_menu)
        menu.append(Gtk.SeparatorMenuItem())
        add("Add bookmark for current directories…", self.add_bookmark if connected else None,
            None if connected else "Connect to a site saved in the Site Manager to bookmark its directories")
        add("Manage bookmarks…", lambda: self.edit_servers(current.name if current else None))
        self.bookmarks_popup = menu  # Keep a reference while the menu is open.
        menu.attach_to_widget(self.bookmarks_button)
        menu.show_all()
        menu.popup_at_widget(self.bookmarks_button, Gdk.Gravity.SOUTH_WEST, Gdk.Gravity.NORTH_WEST, None)

    def keypress(self, _window, event):
        ctrl = event.state & Gdk.ModifierType.CONTROL_MASK
        if event.keyval == Gdk.KEY_F5:
            self.refresh()
        elif event.keyval == Gdk.KEY_Escape:
            if self.window.get_focus() in (self.local_view.find_entry, self.remote_view.find_entry):
                return False        # closes the find bar
            self.cancel_operation()
        elif ctrl and event.keyval == Gdk.KEY_l:
            view = self.remote_view if self.remote_view.files.is_focus() else self.local_view
            if view.path is not None:
                view.path.grab_focus()
        elif ctrl and event.keyval == Gdk.KEY_s and not self.direct:
            self.edit_servers()
        elif ctrl and event.keyval == Gdk.KEY_d and not self.direct:
            self.add_bookmark()
        elif ctrl and event.keyval == Gdk.KEY_t:
            self.folders_toggle.set_active(not self.folders_toggle.get_active())
        elif ctrl and event.keyval == Gdk.KEY_q:
            self.quit()
        else:
            return False
        return True

    def update_views(self):
        self.local_view.show(self.local.entries, self.local_dir)
        remote_path = PurePosixPath(self.remote_directory) if self.managed and not self.starting else None
        self.remote_view.show(self.remote.entries, remote_path)
        self.connection.set_text(printable(self.remote_status))
        self.connect_button.set_sensitive(not self.busy)
        self.cancel_button.set_sensitive(self.cancellable)

        for view in self.job_views:
            shown = view.update(self.queue)
            if view is self.failed_view and bool(shown) != view.widget.get_visible():
                if shown:
                    view.view.show_all()
                    view.widget.show()  # show_all() skips a widget marked no_show_all
                else:
                    if self.panel.get_current_page() == self.panel.page_num(view.widget):
                        self.panel.set_current_page(0)   # back to the queue, where retried files go
                    view.widget.hide()

        new = self.new_messages(self.messages_shown)
        if new:
            # Add only the new lines, and drop the oldest past what the session keeps.
            buffer = self.activity.get_buffer()
            self.log_editing += 1
            # Layout runs in higher-priority idle steps, so this runs once it is done.
            GLib.idle_add(self.log_settled, priority=GLib.PRIORITY_LOW)
            text = "\n".join(printable(line.text) for line in new)
            buffer.insert(buffer.get_end_iter(), ("\n" if buffer.get_char_count() else "") + text)
            excess = buffer.get_line_count() - self.messages.maxlen
            if excess > 0:
                buffer.delete(buffer.get_start_iter(), buffer.get_iter_at_line(excess))
            self.messages_shown = self.message_count
            self.follow_log()
        state = self.queue_state
        self.status.set_text(status_text(self, self.messages))
        if self.queue_button_state != state:
            self.queue_button_state = state
            text, icon, tip = QUEUE_BUTTON[state]
            self.queue_button.set_label(text)
            self.queue_button.set_image(Gtk.Image.new_from_icon_name(icon + "-symbolic", Gtk.IconSize.BUTTON))
            self.queue_button.set_tooltip_text(tip)

    def wake(self):
        # Called from transfer threads; GLib.idle_add is safe from any thread. One pending
        # wake is enough, however many events arrive before it runs.
        if not self.wake_pending:
            self.wake_pending = True
            GLib.idle_add(self.woken)

    def woken(self):
        self.wake_pending = False
        if not self.closing:
            self.poll_tasks()
            self.update_views()
        return GLib.SOURCE_REMOVE

    def tick(self):
        if self.closing:
            return GLib.SOURCE_REMOVE
        self.poll_tasks()
        self.update_views()
        return GLib.SOURCE_CONTINUE

    def quit(self, *_args):
        self.closing = True
        Gtk.main_quit()
        return True

    def run(self):
        self.start()
        try:
            self.update_views()
            GLib.timeout_add(120, self.tick)
            Gtk.main()
        finally:
            self.close()
            self.window.destroy()


def askpass():
    prompt = sys.argv[1] if len(sys.argv) == 2 else "OpenSSH authentication"
    mode = os.environ.get("SSH_ASKPASS_PROMPT")
    if mode in ("confirm", "none"):
        dialog = Gtk.MessageDialog(message_type=Gtk.MessageType.QUESTION if mode == "confirm"
                                   else Gtk.MessageType.INFO,
                                   buttons=Gtk.ButtonsType.YES_NO if mode == "confirm"
                                   else Gtk.ButtonsType.OK, text=prompt)
        dialog.set_title("Tsunami NG · OpenSSH")
        dialog.set_default_response(Gtk.ResponseType.NO if mode == "confirm" else Gtk.ResponseType.OK)
        response = dialog.run()
        dialog.destroy()
        if response == Gtk.ResponseType.YES:
            print("yes")
            return 0
        return 0 if mode == "none" and response == Gtk.ResponseType.OK else 1

    dialog = Gtk.Dialog(title="Tsunami NG · OpenSSH")
    dialog.add_button("Cancel", Gtk.ResponseType.CANCEL)
    dialog.add_button("Continue", Gtk.ResponseType.OK)
    dialog.set_default_response(Gtk.ResponseType.OK)
    body = dialog.get_content_area()
    body.set_border_width(14)
    body.set_spacing(10)
    message = label(prompt)
    message.set_line_wrap(True)
    entry = Gtk.Entry(visibility=False, activates_default=True, width_chars=38)
    body.pack_start(message, False, False, 0)
    body.pack_start(entry, False, False, 0)
    body.show_all()
    entry.grab_focus()
    response = dialog.run()
    value = entry.get_text()
    dialog.destroy()
    if response == Gtk.ResponseType.OK:
        print(value)
        return 0
    return 1


def run_askpass():
    if not Gtk.init_check()[0]:
        return 1
    use_icon()
    return askpass()


def main(parser, options):
    if not Gtk.init_check()[0]:
        parser.exit(1, f"{parser.prog}: could not open a graphical display\n")
    use_icon()
    app = DesktopManager(*options)
    signal.signal(signal.SIGTERM, lambda *_: GLib.idle_add(app.quit))
    signal.signal(signal.SIGINT, lambda *_: GLib.idle_add(app.quit))
    app.run()
    return 0
