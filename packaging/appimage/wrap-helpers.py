#!/usr/bin/env python3
"""Give host-side helpers absolute entry points after runtime patching."""

from pathlib import Path
import shutil
import sys


LOADER = 'runtime/compat/lib64/ld-linux-x86-64.so.2'
HELPERS = (
    'usr/bin/ffmpeg',
    'usr/bin/ffprobe',
    'usr/bin/tesseract',
    'usr/lib/x86_64-linux-gnu/gstreamer1.0/gstreamer-1.0/gst-plugin-scanner',
)
# What a helper looks for in /usr, found in the bundle instead.
EXPORTS = {
    'usr/bin/tesseract':
        'TESSDATA_PREFIX="$APPDIR/usr/share/tesseract-ocr/5/tessdata"',
    'usr/bin/bwrap': 'PYTHONHOME="$APPDIR/usr"',
}


def launcher(appdir: Path, library_path: str, relative: str,
             *arguments: str) -> None:
    command = ' '.join(f'"$APPDIR/{argument}"' for argument in arguments)
    target = appdir / relative
    target.write_text(
        '#!/bin/sh\n'
        ': "${APPDIR:?APPDIR must point to the Carnet AppDir}"\n'
        + (f'export {EXPORTS[relative]}\n' if relative in EXPORTS else '')
        + f'exec "$APPDIR/{LOADER}" --library-path "{library_path}" '
        + f'{command} "$@"\n')
    target.chmod(0o755)


def wrap_helpers(appdir: Path) -> None:
    environment = dict(line.split('=', 1)
                       for line in (appdir / 'AppRun.env').read_text().splitlines()
                       if '=' in line)
    # AppRun clears LD_LIBRARY_PATH when executing the host's /bin/sh, so
    # launchers must supply the generated bundle paths themselves.
    library_path = ':'.join(environment[key] for key in (
        'APPDIR_LIBRARY_PATH', 'APPDIR_LIBC_LIBRARY_PATH'))

    # Keep binaries beside their launchers so $ORIGIN-based lookups still work.
    # Glycin loaders are deliberately not wrapped: they run inside a sandbox
    # where the AppDir path and the host's shell are not available.
    tessdata = appdir / 'usr/share/tesseract-ocr/5/tessdata'
    if not (tessdata / 'fra.traineddata').is_file():
        raise SystemExit(f'no Tesseract language in {tessdata}')
    for relative in HELPERS:
        target = appdir / relative
        target.rename(str(target) + '.bin')
        launcher(appdir, library_path, relative, relative + '.bin')

    script = appdir / 'usr/libexec/carnet/bwrap.py'
    script.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(Path(__file__).with_name('bwrap'), script)
    launcher(appdir, library_path, 'usr/bin/bwrap', 'usr/bin/python3',
             'usr/libexec/carnet/bwrap.py')


if __name__ == '__main__':
    wrap_helpers(Path(sys.argv[1]))
