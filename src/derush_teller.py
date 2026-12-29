# derush_teller.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Plays a story of Derush: its pieces one after the other, each from its
own file, the shots laid over a voice seen without their sound. The next
file is opened a little before it is needed. Nothing is made: the files
are only read."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from gi.repository import GLib, Gtk

from .checks_window import Player
from .story import Piece, Shot, covers

SOON = 3.0                  # seconds before the next one is opened
LAST = 0.15                 # seconds: told no more often than this
FOLLOWS = 0.05              # seconds: the same file simply goes on


class Teller:
    """`path_of`: the file of a media, or None; `tick`: called with (which
    piece, seconds since its start); `seen`: with (what is seen, its
    stream once it has a picture, else None); `changed`: plays or not."""

    def __init__(self, path_of: Callable[[str], Path | None],
                 tick: Callable[[int, float], None],
                 seen: Callable[[Shot, Gtk.MediaStream | None], None],
                 changed: Callable[[], None]):
        self._path_of, self._tick = path_of, tick
        self._seen, self._changed = seen, changed
        self.pieces: list[Piece] = []
        self.index = 0
        self.playing = False
        self.offset = 0.0           # in the piece
        self.over = False           # it went to the end
        self.speed = 1.0
        self._main: Player | None = None
        self._cover: tuple[int, Player | None, Shot] | None = None
        self._ready: dict[tuple[int, int], Player | None] = {}
        self._ending = 0

    # -- asked ------------------------------------------------------------

    def cue(self, pieces: list[Piece], index: int, offset: float = 0.0
            ) -> None:
        """Ready to play from there: its picture is seen."""
        self.stop()
        self.pieces, self.index, self.over = list(pieces), index, False
        if not 0 <= index < len(self.pieces):
            return
        self.offset = max(0.0, min(offset, self.pieces[index].length))
        self._main = self._open(index, -1, self.offset)
        self._look()
        self._tick(self.index, self.offset)

    def play(self) -> None:
        if not self.pieces:
            return
        if self.over:
            self.cue(self.pieces, 0)
        self.playing = True
        if self._main is None:      # its file is not here
            self._go_on()
        else:
            self._main.stream.play()
            if self._cover is not None and self._cover[1] is not None:
                self._cover[1].stream.play()
        self._changed()

    def pause(self) -> None:
        self.playing = False
        self._forget_end()
        if self._main is not None:
            self._main.pause()
        if self._cover is not None and self._cover[1] is not None:
            self._cover[1].pause()
        self._changed()

    def stop(self) -> None:
        """Every file is let go."""
        was, self.playing = self.playing, False
        self._forget_end()
        gone = [self._main, *self._ready.values(),
                self._cover[1] if self._cover else None]
        self._main, self._cover, self._ready = None, None, {}
        self.pieces = []
        for player in gone:
            if player is not None:
                player.close()
        if was:
            self._changed()

    def set_speed(self, speed: float) -> None:
        """The files are opened again, where it is."""
        self.speed = speed
        pieces, playing = self.pieces, self.playing
        if pieces and not self.over:
            self.cue(pieces, self.index, self.offset)
            if playing:
                self.play()

    # -- the files --------------------------------------------------------

    def _shot(self, index: int, cover: int) -> Shot:
        piece = self.pieces[index]
        return piece if cover < 0 else covers(piece)[cover][1]

    def _open(self, index: int, cover: int, offset: float = 0.0
              ) -> Player | None:
        """The file of a piece (`cover`: -1) or of a shot over it, opened
        already or now."""
        key = index, cover
        shot = self._shot(index, cover)
        if key in self._ready:
            player = self._ready.pop(key)
            if player is not None and offset > LAST:
                player.ready(shot.start + offset)
            return player
        path = self._path_of(shot.media)
        if path is None:
            return None
        player = Player(path, lambda at: self._told(player, at),
                        lambda: None, self.speed)
        player.stream.connect('invalidate-size', lambda _s: self._look())
        player.stream.connect('notify::ended', lambda s, _p: GLib.idle_add(
            self._ended, player) if s.get_ended() else None)
        if cover >= 0:
            player.stream.set_muted(True)
        player.ready(shot.start + offset)
        return player

    def _prepare(self, index: int, cover: int) -> None:
        if (index, cover) not in self._ready:
            self._ready[index, cover] = self._open(index, cover)

    # -- as it plays ------------------------------------------------------

    def _told(self, player: Player, at: float) -> None:
        if player is not self._main:
            return
        piece = self.pieces[self.index]
        self.offset = max(0.0, at - piece.start)
        self._look()
        self._tick(self.index, min(self.offset, piece.length))
        left = piece.end - at
        if not self.playing:
            return
        if left < SOON * self.speed and self.index + 1 < len(self.pieces):
            self._prepare(self.index + 1, -1)
            if covers(self.pieces[self.index + 1]):
                self._prepare(self.index + 1, 0)
        if left <= LAST * self.speed and not self._ending:
            self._ending = GLib.timeout_add(
                max(1, int(left / self.speed * 1000)), self._at_end)

    def _ended(self, player: Player) -> bool:
        """The file is a little shorter than the piece."""
        if player is self._main and self.playing and not self._ending:
            self._go_on()
        return GLib.SOURCE_REMOVE

    def _forget_end(self) -> None:
        if self._ending:
            GLib.source_remove(self._ending)
            self._ending = 0

    def _at_end(self) -> bool:
        self._ending = 0
        if self.playing:
            self._go_on()
        return GLib.SOURCE_REMOVE

    def _go_on(self) -> None:
        """To the next piece whose file is here."""
        self._forget_end()
        before = self.pieces[self.index]
        after = next((i for i in range(self.index + 1, len(self.pieces))
                      if self._path_of(self.pieces[i].media) is not None),
                     None)
        if after is None:
            self.over = True
            self.pause()
            return
        piece = self.pieces[after]
        self._drop_cover()
        goes_on = self._main is not None and piece.media == before.media \
            and abs(piece.start - before.end) < FOLLOWS
        self.index, self.offset = after, 0.0
        if goes_on:
            unused = self._ready.pop((after, -1), None)
        else:
            unused, self._main = self._main, self._open(after, -1)
        if unused is not None:
            unused.close()
        self._main.stream.play()
        self._look()
        self._tick(self.index, 0.0)

    def _drop_cover(self) -> None:
        cover, self._cover = self._cover, None
        if cover is not None and cover[1] is not None:
            cover[1].close()

    def _look(self) -> None:
        """What is seen now: a shot over the voice, else the piece."""
        if not self.pieces:
            return
        piece, now = self.pieces[self.index], None
        laid = covers(piece)
        for number, (at, shot) in enumerate(laid):
            if at <= self.offset < at + shot.length:
                now = number
                if self._cover is None or self._cover[0] != number:
                    self._drop_cover()
                    player = self._open(self.index, number,
                                        self.offset - at)
                    self._cover = number, player, shot
                    if self.playing and player is not None:
                        player.stream.play()
                elif at + shot.length - self.offset < SOON and \
                        self.playing and number + 1 < len(laid):
                    self._prepare(self.index, number + 1)
        if now is None:
            self._drop_cover()
        player, shot = (self._main, piece) if self._cover is None \
            else self._cover[1:]
        stream = player.stream if player is not None else None
        if stream is not None and stream.get_intrinsic_width() <= 0:
            stream = None
        self._seen(shot, stream)
