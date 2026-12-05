"""NixOS integration test: python3 packaging/appimage/test-glycin.py IMAGE.

Extracts a temporary AppDir with a long path, then decodes PNG streams with
its bundled Python, GdkPixbuf and sandboxed Glycin, as Shumate does.
"""

import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile


def decode():
    from concurrent.futures import ThreadPoolExecutor
    import gi

    gi.require_version('Gdk', '4.0')
    gi.require_version('GdkPixbuf', '2.0')
    from gi.repository import Gdk, GdkPixbuf, Gio, GLib

    path_size = len(os.fsencode(os.environ['PATH'])) + 1
    assert path_size <= 4096, f'PATH exceeds AppRun execvp buffer: {path_size}'
    data = Gdk.MemoryTexture.new(
        256, 256, Gdk.MemoryFormat.R8G8B8,
        GLib.Bytes.new(b'\xff\x00\x00' * 256 * 256), 256 * 3
    ).save_to_png_bytes()

    def tile(_index):
        stream = Gio.MemoryInputStream.new_from_bytes(data)
        pixbuf = GdkPixbuf.Pixbuf.new_from_stream(stream, None)
        assert (pixbuf.get_width(), pixbuf.get_height()) == (256, 256)

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(tile, range(16)))
    print(f'OK: 16 PNG streams decoded through Glycin; PATH is {path_size} bytes')


def test_image(image):
    script = Path(__file__).resolve()
    with tempfile.TemporaryDirectory(prefix='carnet-glycin-test-') as folder:
        appdir = Path(folder) / (
            'AppDir extracted into a deliberately long directory '
            'to exercise AppRun executable lookup')
        subprocess.run(['appimage-run', '-x', str(appdir),
                        str(Path(image).resolve())], check=True, timeout=90)
        config = appdir / 'AppRun.env'
        config.write_text('\n'.join(
            f'APPDIR_EXEC_ARGS={shlex.quote(str(script))} --decode'
            if line.startswith('APPDIR_EXEC_ARGS=') else line
            for line in config.read_text().splitlines()) + '\n')
        environment = dict(os.environ, XDG_DATA_HOME=str(Path(folder) / 'data'))
        subprocess.run(['appimage-run', '-w', str(appdir)],
                       env=environment, check=True, timeout=30)


if __name__ == '__main__':
    if sys.argv[1:] == ['--decode']:
        decode()
    elif len(sys.argv) == 2:
        test_image(sys.argv[1])
    else:
        sys.exit('Usage: python3 packaging/appimage/test-glycin.py IMAGE')
