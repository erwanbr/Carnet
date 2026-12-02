# main.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Entry point: runs the command line interface or the graphical app."""

import sys

from . import cli


def main(version):
    """The application's entry point."""
    args = sys.argv[1:]
    if args and args[0] in cli.COMMANDS:
        return cli.main(args)
    # Imported late so that the command line never loads GTK.
    from .application import CarnetApplication
    return CarnetApplication().run(sys.argv)
