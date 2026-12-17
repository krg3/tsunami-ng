# Tsunami NG

A two-pane file manager, desktop (GTK or Qt) or terminal, for moving large files quickly
between machines. It logs in over SSH, installs its transfer programs on the server when
needed, and sends file data over encrypted UDP at the speed the path allows, which keeps
long, fast or lossy links busy where TCP slows down.

- Transfer queue with priorities, resumable transfers, optional zstd/lz4 compression and
  SHA-256 verification
- Small files go many at a time through the SSH session
- `tsunami-ng-watch` sends new files in folders you choose, in the background, with optional
  reports by email or Apprise
- Every transfer is encrypted and authenticated (X25519 key exchange, AES-256-GCM)

## Build and run

Needs Python 3.8+, cargo and rustc 1.75+, and a C compiler.

```sh
make -f Makefile.tui            # transfer programs into bin/
make -f Makefile.tui remote     # static copies uploaded to servers
./tsunami-ng-gui                # desktop
./tsunami-ng                    # terminal
```

See [COMPILING.txt](COMPILING.txt) for the protocol, options and packaging.

## License

GPL-3.0-or-later; see [LICENSE](LICENSE).
