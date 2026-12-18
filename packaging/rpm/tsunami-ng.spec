# One spec for Fedora, CentOS Stream, Rocky Linux and openSUSE.
%global debug_package %{nil}

Name:           tsunami-ng
Version:        %{?pkg_version}%{!?pkg_version:3.5.1}
Release:        1%{?dist}
Summary:        Fast file transfers over encrypted UDP
License:        GPL-3.0-or-later
URL:            https://github.com/krg3/tsunami-ng
Source0:        %{name}-%{version}.tar.gz

BuildRequires:  gcc
BuildRequires:  cargo
BuildRequires:  rust >= 1.75
BuildRequires:  make
BuildRequires:  python3
BuildRequires:  /usr/bin/gpgv
%if 0%{?suse_version}
BuildRequires:  glibc-devel-static
%else
BuildRequires:  glibc-static
%endif

Requires:       python3 >= 3.9
Requires:       openssh-clients
Requires:       tar
Requires:       /usr/bin/gpgv
Recommends:     zstd
Suggests:       lz4
Recommends:     python3-watchdog
Suggests:       python3-apprise
%if 0%{?suse_version}
Recommends:     python3-gobject-Gdk
Recommends:     typelib-1_0-Gtk-3_0
Suggests:       python3-PyQt6
%else
Recommends:     python3-gobject
Recommends:     gtk3
Suggests:       python3-pyqt6
%endif

%description
Tsunami NG is a two-pane file manager for moving large files quickly
between machines. It logs in over SSH, installs its sender or receiver
on the server when needed, and sends file data over encrypted UDP at
the speed the path allows, which keeps long, fast or lossy links busy
where TCP slows down. Small files go many at a time through the SSH
session.

It offers a desktop interface (GTK, or Qt on KDE Plasma and similar
desktops) and a terminal interface, a transfer queue with priorities,
resumable transfers, optional compression and SHA-256 verification.

%prep
%autosetup

%build
make -f Makefile.tui tui
# The copies uploaded to servers come built and signed (build-packages.sh); check them.
make -f Makefile.tui check-remote

%check
make -f Makefile.tui test

%install
make -f Makefile.tui install DESTDIR=%{buildroot} PYCOMPILE=1

%files
%license LICENSE
%doc COMPILING.txt
%{_bindir}/tsunami-ng
%{_bindir}/tsunami-ng-gui
%{_bindir}/tsunami-ng-watch
%{_prefix}/lib/tsunami-ng
%{_datadir}/applications/tsunami-ng-gui.desktop
%dir %{_datadir}/icons/hicolor
%dir %{_datadir}/icons/hicolor/512x512
%dir %{_datadir}/icons/hicolor/512x512/apps
%{_datadir}/icons/hicolor/512x512/apps/tsunami-ng.png

%changelog
* Mon Dec 14 2026 krg3 <krg3@users.noreply.github.com> - 2.6-1
- Desktop file lists: Modified column, sortable; icons by file type
- Desktop: option to sort folders before files; option to show the activity log beside the queue
- Desktop: status bar shows the time left for the whole queue
- GTK: double-clicking a column divider in the transfer lists fits the column again
- macOS app packaging; servers get the helper built for their machine type

* Thu Dec 10 2026 krg3 <krg3@users.noreply.github.com> - 2.3-1
- Terminal interface: queue with rates, ETA and actions; confirm quitting with transfers
- Several sessions to one server at once

* Thu Dec 10 2026 krg3 <krg3@users.noreply.github.com> - 2.2-1
- Packets sized to the path (VPNs), rate control for long round trips
- Terminal interface: move (F7), delete (F8), bookmarks, SSH prompts in a window

* Wed Dec 09 2026 krg3 <krg3@users.noreply.github.com> - 2.0-1
- Packaged for Fedora, CentOS Stream, Rocky Linux and openSUSE
