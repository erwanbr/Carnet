"""Run with: python3 packaging/appimage/test-helpers.py."""

import importlib.util
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


spec = importlib.util.spec_from_file_location(
    'wrap_helpers', Path(__file__).with_name('wrap-helpers.py'))
helpers = importlib.util.module_from_spec(spec)
spec.loader.exec_module(helpers)


class HelperLaunchersTest(unittest.TestCase):

    def test_launchers_preserve_paths_arguments_and_working_directory(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            appdir = root / 'App Dir'
            for relative in helpers.HELPERS:
                target = appdir / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(b'original binary')
            tessdata = appdir / 'usr/share/tesseract-ocr/5/tessdata'
            tessdata.mkdir(parents=True)
            (tessdata / 'fra.traineddata').write_bytes(b'')
            loader = appdir / helpers.LOADER
            loader.parent.mkdir(parents=True)
            loader.write_text('#!/bin/sh\nprintf \'%s\\n\' "$PWD" "$@"\n')
            loader.chmod(0o755)
            (appdir / 'AppRun.env').write_text(
                'APPDIR_LIBRARY_PATH=$APPDIR/usr/lib\n'
                'APPDIR_LIBC_LIBRARY_PATH=$APPDIR/runtime/compat/usr/lib\n')
            helpers.wrap_helpers(appdir)
            environment = dict(os.environ, APPDIR=str(appdir))
            environment.pop('LD_LIBRARY_PATH', None)
            library_path = (f'{appdir}/usr/lib:'
                            f'{appdir}/runtime/compat/usr/lib')
            for relative in (*helpers.HELPERS, 'usr/bin/bwrap'):
                with self.subTest(helper=relative):
                    target = appdir / relative
                    result = subprocess.run(
                        [str(target), 'file with spaces.wav', 'a"b', ''],
                        cwd=root, env=environment, check=True,
                        capture_output=True, text=True)
                    arguments = result.stdout.splitlines()
                    self.assertEqual(arguments[:3], [str(root),
                                     '--library-path', library_path])
                    self.assertEqual(arguments[-3:],
                                     ['file with spaces.wav', 'a"b', ''])
                    if relative == 'usr/bin/bwrap':
                        self.assertEqual(arguments[3:5], [
                            str(appdir / 'usr/bin/python3'),
                            str(appdir / 'usr/libexec/carnet/bwrap.py')])
                    else:
                        self.assertEqual(arguments[3], str(target) + '.bin')
                        self.assertEqual(Path(str(target) + '.bin').read_bytes(),
                                         b'original binary')
            loader.write_text('#!/bin/sh\nprintf %s "$TESSDATA_PREFIX"\n')
            self.assertEqual(subprocess.run(
                [str(appdir / 'usr/bin/tesseract')], env=environment,
                check=True, capture_output=True, text=True).stdout,
                str(tessdata))
            self.assertEqual((appdir / 'usr/libexec/carnet/bwrap.py').read_bytes(),
                             Path(__file__).with_name('bwrap').read_bytes())


if __name__ == '__main__':
    unittest.main()
