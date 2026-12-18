"""Entry point of the Windows app, Tsunami NG.exe: tsunami-ng-gui with the Qt interface, the
app's own programs and the Linux programs it uploads to servers. PyInstaller builds it
(packaging/windows/tsunami-ng.spec); the installer is packaging/windows/tsunami-ng.iss.

The same executable is also, when asked:
  - tsunami_sshmux, the app's ssh and sftp (Windows' OpenSSH cannot share a login), when
    started as  Tsunami NG.exe --tsunami-ng-ssh ssh|sftp ...;
  - the password prompt that tsunami_sshmux runs, with TSUNAMI_NG_ASKPASS=1.

--debug (or --debug=FILE) writes a debug log, as TSUNAMI_NG_DEBUG=1 does (see tsunami_debug);
the "Tsunami NG (debug log)" shortcut starts the app with it."""
import os
from pathlib import Path
import runpy
import subprocess
import sys

root = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))

# A windowed app has no sys.stdout and the like, even when started with pipes for them, as
# tsunami_sshmux and the password prompt are: use the pipes it was given.
for fd, name, mode in ((0, "stdin", "r"), (1, "stdout", "w"), (2, "stderr", "w")):
    if getattr(sys, name) is None:
        try:
            os.fstat(fd)
            setattr(sys, name, open(fd, mode, encoding="utf-8", errors="replace", closefd=False))
        except OSError:
            pass

# Console programs started from here (tsunami.exe, tsunamid.exe, zstd, this app as ssh) would
# each open a console window; they need none.
_popen_init = subprocess.Popen.__init__


def _popen_without_console(self, *args, **kwargs):
    flags = kwargs.get("creationflags", 0)
    if not flags & subprocess.DETACHED_PROCESS:
        kwargs["creationflags"] = flags | subprocess.CREATE_NO_WINDOW
    _popen_init(self, *args, **kwargs)


subprocess.Popen.__init__ = _popen_without_console

# gpgv checks the signature of the programs uploaded to servers; the app carries its own.
os.environ["PATH"] = os.pathsep.join([str(root / "gpg"), os.environ.get("PATH", "")])

# Started early, so that an error while the app loads is in the debug log too. tsunami_sshmux
# starts its own.
if not (len(sys.argv) > 1 and sys.argv[1] == "--tsunami-ng-ssh"):
    import tsunami_debug
    role = "askpass" if os.environ.get("TSUNAMI_NG_ASKPASS") == "1" else "gui"
    requested = [argument for argument in sys.argv[1:] if argument == "--debug" or argument.startswith("--debug=")]
    if requested:
        tsunami_debug.enable(requested[-1].partition("=")[2] or None, role)
    else:
        tsunami_debug.setup(role)

if len(sys.argv) > 1 and sys.argv[1] == "--tsunami-ng-ssh":
    from tsunami_sshmux import main
    sys.stdout.flush()
    raise SystemExit(main(sys.argv[2:]))

os.environ.setdefault("TSUNAMI_NG_TOOLKIT", "qt")

if os.environ.get("TSUNAMI_NG_ASKPASS") != "1":
    # The local pane opens in the home folder, not where Windows started the app.
    os.chdir(Path.home())
    # The programs uploaded to servers are the signed Linux ones in remote\; the local
    # ones, tsunami.exe and tsunamid.exe, are in bin\.
    given = {argument.split("=", 1)[0] for argument in sys.argv[1:]}
    if "--client" not in given:
        sys.argv[1:1] = ["--client", str(root / "bin" / "tsunami.exe")]
    if "--server-binary" not in given:
        sys.argv[1:1] = ["--server-binary", str(root / "remote" / "tsunamid")]
    if "--remote-client-binary" not in given:
        sys.argv[1:1] = ["--remote-client-binary", str(root / "remote" / "tsunami")]

runpy.run_path(str(root / "tsunami-ng-gui"), run_name="__main__")
