"""Entry point of tsunami-ng-watch inside the macOS app (Contents/MacOS/tsunami-ng-watch).
Like tsunami-ng-mac.py, it adds Homebrew's folders to the PATH for zstd and lz4, and names the
Linux programs to upload, of which the app has one build per machine type."""
import os
from pathlib import Path
import sys

from tsunami_watch import main

root = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
path = os.environ.get("PATH", "/usr/bin:/bin:/usr/sbin:/sbin").split(os.pathsep)
os.environ["PATH"] = os.pathsep.join(path + [d for d in ("/opt/homebrew/bin", "/usr/local/bin") if d not in path])
raise SystemExit(main(["--server-binary", str(root / "remote" / "tsunamid"),
                       "--remote-client-binary", str(root / "remote" / "tsunami"), *sys.argv[1:]]))
