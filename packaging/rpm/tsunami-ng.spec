# One spec for Fedora, CentOS Stream, Rocky Linux and openSUSE.
%global debug_package %{nil}

Name:           tsunami-ng
Version:        %{?pkg_version}%{!?pkg_version:1.7}
Release:        1%{?dist}
Summary:        Fast file transfers over UDP with the Tsunami protocol
License:        LicenseRef-Indiana-University
URL:            https://github.com/krg3/tsunami-ng
Source0:        %{name}-%{version}.tar.gz

BuildRequires:  gcc
BuildRequires:  make
BuildRequires:  python3
%if 0%{?suse_version}
BuildRequires:  glibc-devel-static
%else
BuildRequires:  glibc-static
%endif

Requires:       python3 >= 3.9
Requires:       openssh-clients
Requires:       tar
Recommends:     zstd
Suggests:       lz4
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
between machines. It logs in over SSH, installs the Tsunami sender or
receiver on the server when needed, and sends file data over UDP with
the Tsunami protocol, which keeps long, fast or lossy links busy where
TCP slows down. Small files go many at a time through the SSH session.

It offers a desktop interface (GTK, or Qt on KDE Plasma and similar
desktops) and a terminal interface, a transfer queue with priorities,
resumable transfers, optional compression and SHA-256 verification.

%prep
%autosetup

%build
make -f Makefile.tui tui CFLAGS="%{optflags}" LDFLAGS="%{?build_ldflags}"
# The copies uploaded to servers are static, so they run on older systems too.
make -f Makefile.tui remote CFLAGS="%{optflags}" LDFLAGS=

%install
make -f Makefile.tui install DESTDIR=%{buildroot} PYCOMPILE=1

%files
%license LICENSE.txt
%doc COMPILING.txt USAGE.txt
%{_bindir}/tsunami-ng
%{_bindir}/tsunami-ng-gui
%{_prefix}/lib/tsunami-ng
%{_datadir}/applications/tsunami-ng-gui.desktop
%dir %{_datadir}/icons/hicolor
%dir %{_datadir}/icons/hicolor/512x512
%dir %{_datadir}/icons/hicolor/512x512/apps
%{_datadir}/icons/hicolor/512x512/apps/tsunami-ng.png

%changelog
* Wed Dec 09 2026 krg3 <krg3@users.noreply.github.com> - 1.7-1
- Packaged for Fedora, CentOS Stream, Rocky Linux and openSUSE
