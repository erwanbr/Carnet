# Carnet

A fieldwork management app for photojournalists and videographers on the go!

## Running it

From the source tree, with the system's Python (the Debian packages it
needs are listed at the top of `run`):

    ./run              # the application
    ./run list         # or any command below

Installing it, for instance to make a Debian package:

    meson setup build --prefix=/usr && meson install -C build

## Command line

Besides the GTK interface, `carnet` has a few commands meant for
automation (backups, synchronisation between machines). They never open a
window and work without a display.

    carnet list [--status in-progress|upcoming|finished|undated] [--json]
    carnet show PROJECT
    carnet export [-o FILE] [-p PROJECT]...
    carnet import FILE [--overwrite]

`PROJECT` is a numeric id or a (prefix of a) uuid. All commands accept
`--db PATH`; by default the database is `carnet/carnet.db` in
`$XDG_DATA_HOME` (`~/.local/share`).

`export` writes a zip archive (`carnet.json` and the cover images).
`import` merges an archive: projects are matched by uuid and an existing
project is only replaced when the archive holds a newer version (or with
`--overwrite`), so the same archive can be imported again safely.

Exit status: 0 on success, 1 on an error (reported on stderr), 2 on a usage
error.

Example, nightly backup and sync to another machine:

    carnet export -o /backup/carnet-$(date +%F).zip
    carnet import /mnt/shared/carnet-laptop.zip

The graphical application also accepts `--project ID` to open a project
directly.
