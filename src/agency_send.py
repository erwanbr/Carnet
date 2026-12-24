# agency_send.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Send the chosen photos to an agency (Dashboard › Export).

The photos are those of the delivery (stars, colour label, developed
JPEGs), captioned the same way; they are named after the project and
their JPEG (sahel_DSC_0042.jpg), so that a photo keeps its name from one
sending to the next, and the agency receives each only once. Those that
are not developed yet can go as their RAW files, straight from the
camera, with their caption in a sidecar.
"""

from __future__ import annotations

import shutil
import sys
import tempfile
import threading
from gettext import gettext as _
from gettext import ngettext
from pathlib import Path

from gi.repository import Adw, GLib, Gtk

from . import agency as agencies
from . import delivery
from .agency_prefs import size_label
from .media import is_raw
from .xmp import ADOBE, strip_sorting
from .xmp import write as write_xmp


class SendDialog(Adw.Dialog):
    """Which agency, at which size, and what is left to send."""

    def __init__(self, card):
        super().__init__(title=_('Send to an agency'), content_width=440)
        self.card = card
        self.db = card.db
        self.list = agencies.load_agencies(self.db)
        page = Adw.PreferencesPage()
        group = Adw.PreferencesGroup()
        self.agency_row = Adw.ComboRow(
            title=_('Agency'), model=Gtk.StringList.new(
                [a.name for a in self.list] or [_('None yet')]),
            sensitive=bool(self.list))
        self.size_row = Adw.ComboRow(
            title=_('Size of the photos'), model=Gtk.StringList.new(
                [size_label(s) for s in agencies.SIZES]))
        self.new_row = Adw.SwitchRow(
            title=_('Only what was not sent yet'),
            subtitle=_('New photos, and those changed since'), active=True)
        # News do not wait: what was just taken, not developed. Asked for
        # when other photos are ready, or while they are looked for.
        raws = card.undeveloped_raws()
        self.raw_row = Adw.SwitchRow(
            title=_('RAW files of the photos not developed'),
            subtitle=ngettext(
                '%(count)d photo as the camera made it, %(size)s',
                '%(count)d photos as the camera made them, %(size)s',
                len(raws)) % {
                    'count': len(raws), 'size': GLib.format_size(
                        sum(path.stat().st_size for _m, path in raws))},
            visible=bool(raws),
            active=bool(raws) and not card.looking and
            not card.deliverable())
        self.count_row = Adw.ActionRow(title=_('Photos'),
                                       css_classes=['property'])
        for row in (self.agency_row, self.size_row, self.raw_row,
                    self.new_row, self.count_row):
            group.add(row)
        if not self.list:
            group.set_description(_('Add the FTP server of your agency in '
                                    'Preferences › Cloud › Agencies.'))
        page.add(group)
        self.button = Gtk.Button(label=_('Send'), halign=Gtk.Align.CENTER,
                                 css_classes=['suggested-action', 'pill'],
                                 margin_bottom=6)
        self.button.connect('clicked', lambda _b: self._send())
        end = Adw.PreferencesGroup()
        end.add(self.button)
        page.add(end)
        view = Adw.ToolbarView(content=page)
        view.add_top_bar(Adw.HeaderBar())
        self.set_child(view)
        self.agency_row.connect('notify::selected',
                                lambda *_a: self._on_agency())
        self.size_row.connect('notify::selected', lambda *_a: self._show())
        self.raw_row.connect('notify::active', lambda *_a: self._show())
        self.new_row.connect('notify::active', lambda *_a: self._show())
        self._on_agency()

    def _agency(self) -> agencies.Agency | None:
        index = self.agency_row.get_selected()
        return self.list[index] if 0 <= index < len(self.list) else None

    def _on_agency(self) -> None:
        agency = self._agency()
        if agency is not None:
            self.size_row.set_selected(agencies.SIZES.index(agency.longest))
        self._show()

    def _longest(self) -> int:
        return agencies.SIZES[self.size_row.get_selected()]

    def todo(self) -> tuple[list[delivery.Delivered], int]:
        """The photos to send, and how many were sent already."""
        agency = self._agency()
        photos = self.card.deliverable()
        if self.raw_row.get_active():
            photos += self.card.undeveloped_raws()
        items = agencies.agency_names(photos, self.card.project.title)
        if agency is None or not self.new_row.get_active():
            return items, 0
        done = agencies.sent(self.db, agency, self.card.project.uuid)
        longest = self._longest()
        left = [item for item in items if done.get(item.name) !=
                agencies.signature(item.media.updated_at, item.source,
                                   longest)]
        return left, len(items) - len(left)

    def _show(self) -> None:
        left, already = self.todo()
        text = ngettext('%d photo to send', '%d photos to send',
                        len(left)) % len(left)
        if already:
            text += ' · ' + ngettext('%d already sent',
                                     '%d already sent', already) % already
        if not left and not already:
            if not self.card.chosen():
                text = _('No photo rated enough yet (light table)')
            elif not self.raw_row.get_visible():
                text = _('The files of the chosen photos are not on this '
                         'computer')
        self.count_row.set_subtitle(text)
        self.size_row.set_subtitle(
            _('RAW files are always sent whole')
            if self.raw_row.get_active() else '')
        self.button.set_sensitive(bool(left) and self._agency() is not None)

    def _send(self) -> None:
        agency = self._agency()
        left, _already = self.todo()
        if agency is None or not left:
            return
        self.close()
        send(self.card, agency, left, self._longest())


def send(card, agency: agencies.Agency, items: list[delivery.Delivered],
         longest: int) -> None:
    """Prepare the copies aside, send them, remember what arrived."""
    db, project = card.db, card.project
    captioned, _text, fields = card.prepare(items)
    signatures = {item.name: agencies.signature(
        item.media.updated_at, item.source, longest) for item in items}
    cloud = getattr(card.app, 'cloud', None)
    limit = cloud.limit if cloud is not None else 0  # Preferences › Cloud
    stop = threading.Event()
    task = card.app.activity.add(
        _('Sending %(project)s to %(agency)s')
        % {'project': project.title, 'agency': agency.name}, stop.set)
    near = db.path.parent if db.path else None
    raws = [item for item in captioned if is_raw(item.source.name)]
    copied = [item for item in captioned if not is_raw(item.source.name)]
    work_dir = Path(tempfile.mkdtemp(prefix='.carnet-send-', dir=near))

    def write(item, copy: Path) -> None:
        if stop.is_set():
            raise InterruptedError
        try:
            write_xmp(copy, fields[item.name])
            strip_sorting(copy)
        except (OSError, GLib.Error, ValueError) as error:
            print(f'carnet: cannot write into {copy}: {error}',
                  file=sys.stderr)

    def work() -> None:
        report, error = agencies.Report(), ''
        try:
            folder = delivery.deliver(
                copied, work_dir / 'photos', '', write, False,
                lambda n: GLib.idle_add(task.update,
                                        0.2 * n / len(captioned)),
                longest)
            for item in raws:       # never copied: they are large
                try:
                    write_xmp(folder / item.name, fields[item.name],
                              style=ADOBE)
                except (OSError, ValueError) as failure:
                    print(f'carnet: no sidecar for {item.source}: '
                          f'{failure}', file=sys.stderr)
            files = agencies.files_to_send(captioned, folder)
            total = sum(path.stat().st_size for _n, path in files) or 1
            moved = [0]

            def progress(count: int) -> None:
                moved[0] += count
                GLib.idle_add(task.update, 0.2 + 0.8 * moved[0] / total)

            report = agencies.send(agency, files, stop, progress,
                                   limit=limit)
            error = report.failed
        except InterruptedError:
            error = 'stopped'
        except OSError as failure:
            error = str(failure)
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)
        GLib.idle_add(finished, report, error)

    def finished(report: agencies.Report, error: str) -> bool:
        task.finish()
        done = agencies.sent(db, agency, project.uuid)
        photos = [name for name in report.sent if name in signatures]
        done.update({name: signatures[name] for name in photos})
        agencies.remember(db, agency, project.uuid, done)
        count = len(photos)
        if not error:
            card.window.toast(ngettext(
                '%(count)d photo sent to %(agency)s',
                '%(count)d photos sent to %(agency)s', count)
                % {'count': count, 'agency': agency.name})
        elif error == 'stopped':
            card.window.toast(_('Sending stopped: %d sent; the rest '
                                'goes next time') % count)
        else:
            card.window.toast(_('Sending interrupted after %(count)d '
                                'photos: %(error)s. Send again to go on.')
                              % {'count': count, 'error': error})
        return GLib.SOURCE_REMOVE

    threading.Thread(target=work, daemon=True).start()
