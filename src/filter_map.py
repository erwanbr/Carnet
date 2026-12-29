# filter_map.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The places of the Filter menu of Media, on a map: a bubble for each,
as big as its media are many. A click chooses it, or no longer."""

from __future__ import annotations

import math
from collections.abc import Callable, Iterable

from gi.repository import Gdk, GLib, Gtk, Shumate

from . import geo
from .geonames import distance_km
from .map_page import osm_source

KM_A_DEGREE = 111.2         # of latitude
HEIGHT = 220


def ring(lat: float, lon: float, km: float,
         points: int = 48) -> list[tuple[float, float]]:
    """A circle of `km` around a position."""
    high = km / KM_A_DEGREE
    wide = high / max(0.05, math.cos(math.radians(lat)))
    return [(lat + high * math.cos(2 * math.pi * at / points),
             lon + wide * math.sin(2 * math.pi * at / points))
            for at in range(points)]


def bubble_size(count: int, most: int) -> int:
    """How wide a bubble is, in pixels: its area follows the count."""
    return round(22 + 16 * math.sqrt(count / max(1, most)))


def most_of(places: list[tuple[tuple[float, float], int]],
            share: float = 0.7) -> list[tuple[float, float]]:
    """The positions, close together, that have most of the media: those
    far away are left out of the first view."""
    wanted = share * sum(count for _where, count in places)
    best: tuple[float, list] = (math.inf, [])
    # From one of the places that count: long, from each of hundreds.
    for centre, _n in sorted(places, key=lambda p: -p[1])[:30]:
        near, had = [], 0
        for far, where, count in sorted(
                (distance_km(*centre, *where), where, count)
                for where, count in places):
            near.append(where)
            had += count
            if had >= wanted:
                break
        if near and far < best[0]:
            best = far, near
    return best[1]


def zoom_level(box: tuple[float, float, float, float], width: int,
               height: int) -> float:
    """The closest zoom that shows a box in so many pixels."""
    south, west, north, east = box
    high = (north - south) / math.cos(math.radians((south + north) / 2))
    return min(9.0, max(1.0, math.log2(360 / 256 * min(
        width / max(east - west, 0.01), height / max(high, 0.01)))))


class FilterMap(Gtk.Overlay):
    """`clicked(place)` when a bubble is. Nothing is asked of the network
    before the map is seen."""

    __gtype_name__ = 'CarnetFilterMap'

    def __init__(self, clicked: Callable[[str], None]):
        super().__init__(overflow=Gtk.Overflow.HIDDEN,
                         height_request=HEIGHT, margin_top=8,
                         margin_start=8, margin_end=8,
                         css_classes=['small-map'])
        self._clicked = clicked
        self.places: dict[str, tuple[float, float]] = {}
        self.bubbles: dict[str, Gtk.Button] = {}
        self._counts: list[tuple[tuple[float, float], int]] = []
        self._rings: list[Shumate.PathLayer] = []
        self._around: tuple = ()
        self.map = Shumate.SimpleMap()
        self.map.get_scale().set_visible(False)
        self.map.get_compass().set_visible(False)
        self.map.get_license().set_visible(False)   # said below, shorter
        self.viewport = self.map.get_viewport()
        self.layer = Shumate.MarkerLayer.new(self.viewport)
        self.map.add_overlay_layer(self.layer)
        self.set_child(self.map)
        self.add_overlay(Gtk.Label(
            label='© OpenStreetMap', can_target=False, halign=Gtk.Align.END,
            valign=Gtk.Align.END, css_classes=['small-map-source']))
        self.connect('map', lambda _w: self._look())

    def _look(self) -> None:
        if self.map.get_map_source() is None:
            self.map.set_map_source(osm_source())
        GLib.idle_add(self._fit)

    def fill(self, places: Iterable[
            tuple[str, str, tuple[float, float], int]]) -> None:
        """(place, name, position, media) of each."""
        places = sorted(places, key=lambda p: -p[3])
        moved = {key: where for key, _name, where, _n in places} \
            != self.places
        self.places = {key: where for key, _name, where, _n in places}
        self._counts = [(where, n) for _key, _name, where, n in places]
        self.layer.remove_all()
        self.bubbles = {}
        most = max((n for *_place, n in places), default=1)
        for key, name, where, count in places:      # the small ones above
            size = bubble_size(count, most)
            button = Gtk.Button(label=str(count), width_request=size,
                                height_request=size, tooltip_text=name,
                                css_classes=['map-bubble', 'numeric'])
            button.connect('clicked', lambda _b, k=key: self._clicked(k))
            marker = Shumate.Marker(child=button)
            marker.set_location(*where)
            self.layer.add_marker(marker)
            self.bubbles[key] = button
        if moved and self.get_mapped():
            GLib.idle_add(self._fit)

    def show_chosen(self, chosen: set[str], radius: int) -> None:
        for key, button in self.bubbles.items():
            (button.add_css_class if key in chosen
             else button.remove_css_class)('chosen')
        around = (radius, frozenset(chosen & set(self.places))) \
            if radius else ()
        if around == self._around:
            return
        self._around = around
        for layer in self._rings:
            self.map.remove_overlay_layer(layer)
        self._rings = []
        colour = Gdk.RGBA()
        for place in around[1] if around else ():
            layer = Shumate.PathLayer.new(self.viewport)
            layer.set_can_target(False)
            layer.set_closed(True)
            layer.set_fill(True)
            colour.parse('rgba(53, 132, 228, 0.18)')
            layer.set_fill_color(colour)
            colour.parse('rgb(53, 132, 228)')
            layer.set_stroke_color(colour)
            layer.set_stroke_width(2)
            for lat, lon in ring(*self.places[place], radius):
                layer.add_node(Shumate.Coordinate.new_full(lat, lon))
            self.map.insert_overlay_layer_behind(layer, self.layer)
            self._rings.append(layer)
        GLib.idle_add(self._fit)

    def _fit(self) -> bool:
        """What is around the places chosen in view, else where most
        of the media are."""
        if not self.get_mapped():
            return GLib.SOURCE_REMOVE
        if not self.map.get_width():        # not laid out yet
            GLib.timeout_add(40, self._fit)
            return GLib.SOURCE_REMOVE
        seen = [where for place in (self._around[1] if self._around else ())
                for where in ring(*self.places[place], self._around[0], 8)] \
            or most_of(self._counts)
        box = geo.bounds(seen)
        if box is not None:
            # Room for the bubbles at the edges.
            self.viewport.set_zoom_level(
                zoom_level(box, self.get_width() - 60,
                           self.get_height() - 50))
            self.map.get_map().center_on((box[0] + box[2]) / 2,
                                         (box[1] + box[3]) / 2)
        return GLib.SOURCE_REMOVE
