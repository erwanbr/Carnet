# media_question.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""A question asked above the media: "photos d'Ana à Kalo, hier soir".

What Carnet knows already answers it: who is in the media, where and
when they were taken, their kind, category and stars. Those words are
recognised here, in French and in English, without any model. What is
left ("the camels by the well") is looked for in the captions, tags,
names and transcripts, by the words, then by their meaning (`near`, see
`meaning`: the model is loaded for that question only). The pictures
themselves are never looked at. This module does not import GTK."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import date, timedelta
from gettext import gettext as _
from pathlib import Path

from . import meaning
from .db import AUDIO, PHOTO, REJECTED, VIDEO, Media
from .media import CATEGORIES, category_label
from .textutils import fold

LEAST = 0.25                    # nearer than that (below: chance)

_TOKEN = re.compile(r'\d+(?:[/.-]\d+)+|[^\W_]+')
_KINDS = {
    PHOTO: 'photo photos photographie photographies image images cliche '
           'cliches picture pictures photograph photographs',
    VIDEO: 'video videos film films rush rushes clip clips',
    # ("son" is also "his" in French)
    AUDIO: 'audio audios sons sound sounds enregistrement enregistrements '
           'recording recordings'}
KINDS = {word: kind for kind, words in _KINDS.items()
         for word in words.split()}
_MONTHS = ('janvier january', 'fevrier february', 'mars march',
           'avril april', 'mai may', 'juin june', 'juillet july',
           'aout august', 'septembre september', 'octobre october',
           'novembre november', 'decembre december')
MONTHS = {word: number for number, words in enumerate(_MONTHS, start=1)
          for word in words.split()}
# Only beside a day: "Jan" is also someone.
SHORT_MONTHS = {word: number for number, words in enumerate((
    'jan janv', 'feb fev fevr', 'mar', 'apr avr', '', 'jun', 'jul juil',
    'aug', 'sep sept', 'oct', 'nov', 'dec'), start=1)
    for word in words.split()}
_WEEKDAYS = ('lundi monday', 'mardi tuesday', 'mercredi wednesday',
             'jeudi thursday', 'vendredi friday', 'samedi saturday',
             'dimanche sunday')
WEEKDAYS = {form: number for number, words in enumerate(_WEEKDAYS)
            for word in words.split() for form in (word, word + 's')}
# From an hour to another (the night goes past midnight).
HOURS = {'matin': (5, 12), 'matinee': (5, 12), 'morning': (5, 12),
         'midi': (12, 14), 'noon': (12, 14),
         'apres midi': (12, 18), 'afternoon': (12, 18),
         'soir': (18, 23), 'soiree': (18, 23), 'evening': (18, 23),
         'nuit': (21, 5), 'night': (21, 5), 'tonight': (18, 23)}
# In French, whatever the language of the interface.
CATEGORY_WORDS = {
    'street': 'rue', 'event': 'evenement', 'detail': 'detail',
    'landscape': 'paysage', 'cityscape': 'paysage urbain',
    'behind': 'coulisses', 'interview': 'entretien',
    'standup': 'plateau', 'recording': 'son seul',
    'ambience': 'ambiance', 'voiceover': 'voix off', 'music': 'musique'}
WITHOUT = set('sans without pas not sauf except hors'.split())
BEFORE, AFTER = {'avant', 'before'}, {'apres', 'after', 'depuis', 'since'}
OR = {'ou', 'or'}
ARTICLES = set('le la les un une des du the a an some'.split())
# Words that say nothing of what is looked for.
EMPTY = WITHOUT | BEFORE | AFTER | OR | set('''
a ai as au aux avec c ce ces cet cette d dans de des du elle elles en est et
ete etait etaient eu il ils j je l la le les leur leurs lors m ma me mes moi
mon n ne nos notre nous on ont par pendant pour pres prise prises pris prendre
qu que quel quelle quelles quels qui quoi s sa se ses son sont sur t ta te tes
ton toi tous tout toute toutes tu un une va vers voir vos votre vous y ya
affiche afficher cherche chercher combien donne montre montrer ou quand trouve
trouver veux voudrais entre jusqu fait faites faite media medias fichier
fichiers projet reportage jour jours date heure
about all am an and any are around at be been between by can did do does each
during everything file files find for from get give had has have he her him his
how i in into is it its me my near of off on our please project search see she
show some taken that the their them there these they this those to took us
want was we were what when where which who whose will with you your day days
time
'''.split())


def _words(text: str) -> list[str]:
    return [fold(word) for word in _TOKEN.findall(text)]


@dataclass
class Question:
    """What was understood of a question. The media that answer it have
    everything said here."""

    text: str
    kinds: set[str] = field(default_factory=set)
    people: list[set[int]] = field(default_factory=list)  # one of each
    places: set[str] = field(default_factory=set)         # folded names
    categories: set[str] = field(default_factory=set)
    # The same, not wanted.
    not_kinds: set[str] = field(default_factory=set)
    not_people: set[int] = field(default_factory=set)
    not_places: set[str] = field(default_factory=set)
    not_categories: set[str] = field(default_factory=set)
    nobody: bool = False
    days: set[str] | None = None        # among those of the media
    hours: tuple[int, int] | None = None
    rating: int = 0                     # at least; or REJECTED
    words: list[str] = field(default_factory=list)      # left, folded
    rest: str = ''                      # the same, as typed
    parts: list[str] = field(default_factory=list)      # to be shown

    def _known(self, media: Media) -> bool:
        """But for the words that are left."""
        place = fold(media.place.strip())
        there = set(media.people)
        if self.kinds and media.kind not in self.kinds or \
                media.kind in self.not_kinds or \
                self.places and place not in self.places or \
                place in self.not_places or \
                self.categories and media.category not in self.categories \
                or media.category in self.not_categories or \
                self.nobody and there or there & self.not_people:
            return False
        if any(there.isdisjoint(some) for some in self.people):
            return False
        if self.rating and (media.rating != REJECTED
                            if self.rating == REJECTED
                            else media.rating < self.rating):
            return False
        if self.days is not None and media.day not in self.days:
            return False
        if self.hours is not None:
            if len(media.captured_at) < 13:
                return False
            hour, (first, last) = int(media.captured_at[11:13]), self.hours
            return first <= hour < last if first < last \
                else hour >= first or hour < last
        return True

    def answer(self, media: Iterable[Media], text_of: Callable[[Media], str],
               close: Iterable[str] = ()) -> set[str]:
        """The uuids of the media that answer. `text_of` gives the folded
        text of a media; `close` are the uuids `near` found."""
        close = set(close)
        return {one.uuid for one in media if self._known(one) and (
            not self.words or one.uuid in close
            or self._has_words(text_of(one)))}

    def _has_words(self, text: str) -> bool:
        return all(word in text or len(word) > 3 and word[-1] in 'sx'
                   and word[:-1] in text for word in self.words)


def understand(text: str, media: Iterable[Media], people: dict[int, str],
               today: date | None = None) -> Question:
    """What a question says of the media: their kind, who, where, when…
    Only the places, categories and days they have are recognised."""
    return _Reader(text, list(media), people, today or date.today()).read()


class _Reader:
    def __init__(self, text: str, media: list[Media],
                 people: dict[int, str], today: date):
        self.typed = _TOKEN.findall(text)
        self.words = [fold(word) for word in self.typed]
        self.left = [True] * len(self.words)
        self.media, self.people, self.today = media, people, today
        self.days = {one.day for one in media if len(one.day) == 10}
        self.found = Question(text)

    def read(self) -> Question:
        found = self.found
        self._read_people(whole=True)   # before "April" is a month
        self._read_places()
        self._read_dates()
        self._read_hours()
        self._read_rating()
        self._read_people(whole=False)
        self._read_kinds()
        self._read_categories()
        for at, word in enumerate(self.words):
            if self.left[at] and word not in EMPTY and len(word) > 1:
                found.words.append(word)
        if found.words:
            # From the first of them to the last, as they were said.
            kept = [at for at, word in enumerate(self.words)
                    if self.left[at] and word in found.words]
            # "la mer" is nearer the sea than "mer".
            first = kept[0]
            if first and self.words[first - 1] in ARTICLES:
                first -= 1
            found.rest = ' '.join(
                self.typed[at] for at in range(first, kept[-1] + 1)
                if self.left[at])
            found.parts.append(f'“{found.rest}”')
        return found

    # -- helpers ----------------------------------------------------------

    def _at(self, words: list[str]) -> list[int]:
        """Where these words follow each other, not taken yet."""
        size = len(words)
        return [at for at in range(len(self.words) - size + 1)
                if size and self.words[at:at + size] == words
                and all(self.left[at:at + size])]

    def _take(self, at: int, size: int = 1) -> None:
        self.left[at:at + size] = [False] * size

    def _unwanted(self, at: int) -> bool:
        """'sans Ana', 'not in Kalo'."""
        for before in range(at - 1, max(-1, at - 4), -1):
            if self.words[before] in WITHOUT:
                return True
            if self.words[before] not in EMPTY:
                return False
        return False

    def _side(self, at: int) -> str:
        """The 'avant' of 'avant le 3 décembre'."""
        while at > 0 and self.words[at - 1] in ('le', 'the', 'l'):
            at -= 1
        return self.words[at - 1] if at > 0 else ''

    def _say(self, text: str, unwanted: bool = False) -> None:
        text = _('not %s') % text if unwanted else text
        if text not in self.found.parts:
            self.found.parts.append(text)

    # -- who --------------------------------------------------------------

    def _read_people(self, whole: bool) -> None:
        """Whole names first, then a first name or a surname alone."""
        named: dict[tuple[str, ...], set[int]] = {}
        for uid, name in self.people.items():
            words = _words(name)
            if whole:
                if len(words) > 1:
                    named.setdefault(tuple(words), set()).add(uid)
                continue
            for word in words:
                if len(word) > 1 and word not in EMPTY and \
                        word not in KINDS:
                    named.setdefault((word,), set()).add(uid)
        said = sorted((at, words) for words in named
                      for at in self._at(list(words)))
        last = None
        for at, words in said:
            if not all(self.left[at:at + len(words)]):
                continue
            self._take(at, len(words))
            who, unwanted = named[words], self._unwanted(at)
            for uid in sorted(who):
                self._say(self.people[uid], unwanted)
            if unwanted:
                self.found.not_people |= who
            elif last is not None and OR & set(self.words[last:at]):
                self.found.people[-1] = self.found.people[-1] | who
            else:
                self.found.people.append(set(who))
            last = at
        if whole:
            return
        for at, word in enumerate(self.words):
            if self.left[at] and (
                    word == 'nobody' or word in ('personne', 'anyone',
                                                 'anybody', 'people')
                    and self._unwanted(at)):
                self._take(at)
                self.found.nobody = True
                self._say(_('Nobody'))

    # -- where ------------------------------------------------------------

    def _read_places(self) -> None:
        """'Kalo, Niger' by its town or by its country."""
        named: dict[tuple[str, ...], set[str]] = {}
        shown: dict[tuple[str, ...], str] = {}
        for name in {one.place.strip() for one in self.media}:
            for part in name.split(','):
                words = tuple(_words(part))
                if words and not set(words) <= EMPTY:
                    named.setdefault(words, set()).add(fold(name))
                    shown.setdefault(words, part.strip())
        for words in sorted(named, key=len, reverse=True):
            for at in self._at(list(words)):
                if not all(self.left[at:at + len(words)]):
                    continue
                self._take(at, len(words))
                unwanted = self._unwanted(at)
                (self.found.not_places if unwanted
                 else self.found.places).update(named[words])
                self._say(shown[words], unwanted)
        # "Kalo in Niger": Kalo, not the whole country.
        towns = {place for place in self.found.places
                 if not self._at_all(place.rpartition(',')[0])}
        if towns:
            self.found.places = towns

    def _at_all(self, town: str) -> bool:
        """Is this town left unsaid?"""
        words = _words(town)
        return not words or not any(
            self.words[at:at + len(words)] == words
            for at in range(len(self.words)))

    # -- when -------------------------------------------------------------

    def _keep(self, test: Callable[[date], bool], said: str) -> None:
        days = {day for day in self.days if test(date.fromisoformat(day))}
        self.found.days = days if self.found.days is None \
            else self.found.days & days
        self._say(said)

    def _between(self, first: date, last: date, said: str) -> None:
        self._keep(lambda day: first <= day <= last, said)

    def _read_dates(self) -> None:
        self._read_relative()
        spots = []                      # (at, size, (year, month, day))
        at = 0
        while at < len(self.words):
            size, when = self._date_at(at)
            if size:
                spots.append((at, size, when))
            at += max(1, size)
        # "du 3 au 5 décembre", "between 3 and 5 December"
        for index, (at, size, when) in enumerate(spots):
            start = self._day_before(at) if when[2] else None
            if start is not None:
                self._take(start)
                self._take(at, size)
                self._range((when[0], when[1], int(re.sub(
                    r'\D', '', self.words[start]))), when, start, at + size)
                spots[index] = None
        spots = [spot for spot in spots if spot]
        if len(spots) == 2 and self._joined(spots[0], spots[1]):
            (at, size, first), (other, other_size, last) = spots
            self._take(at, size)
            self._take(other, other_size)
            self._range((first[0] or last[0], *first[1:]), last, at,
                        other + other_size)
            return
        either: list[tuple] = []        # "le 3 ou le 5 décembre"
        for at, size, when in spots:
            self._take(at, size)
            said = ' '.join(self.typed[at:at + size])
            side = self._side(at)
            if side in BEFORE:
                self._keep(lambda day, w=when: _place(day, w) < 0,
                           f'< {said}')
            elif side in AFTER:
                since = side in ('depuis', 'since')
                self._keep(lambda day, w=when, s=since: _place(day, w)
                           >= (0 if s else 1), f'{"≥" if since else ">"} '
                           f'{said}')
            else:
                either.append((when, said))
        if either:
            self._keep(lambda day: any(_place(day, when) == 0
                                       for when, _said in either),
                       ', '.join(said for _when, said in either))
        self._read_weekdays()

    def _read_relative(self) -> None:
        today, day = self.today, timedelta(days=1)
        monday = today - today.weekday() * day
        month = today.replace(day=1)
        before = (month - day).replace(day=1)
        year = today.year
        for phrases, first, last in (
                (('avant hier', 'day before yesterday'), today - 2 * day,
                 today - 2 * day),
                (('hier', 'yesterday', 'last night'), today - day,
                 today - day),
                (('aujourd hui', 'today', 'tonight', 'ce matin', 'ce soir',
                  'cet apres midi', 'this morning', 'this afternoon',
                  'this evening'), today, today),
                (('cette semaine', 'this week'), monday, today),
                (('semaine derniere', 'last week'), monday - 7 * day,
                 monday - day),
                (('ce mois ci', 'ce mois', 'this month'), month, today),
                (('mois dernier', 'last month'), before, month - day),
                (('cette annee', 'this year'), date(year, 1, 1), today),
                (('annee derniere', 'an dernier', 'last year'),
                 date(year - 1, 1, 1), date(year - 1, 12, 31))):
            for phrase in phrases:
                words = phrase.split()
                for at in self._at(words):
                    said = ' '.join(self.typed[at:at + len(words)])
                    # "ce soir": the evening is still to be read.
                    self._take(at, 1 if words[-1] in HOURS and
                               len(words) > 1 else 0 if words[-1] in HOURS
                               else len(words))
                    self._between(first, last, said)

    def _date_at(self, at: int) -> tuple[int, tuple]:
        """(how many words, (year or 0, month or 0, day or 0)) of a date
        that begins there."""
        words = self.words
        if not self.left[at]:
            return 0, ()
        numbers = [int(n) for n in re.split(r'[/.-]', words[at])
                   if n.isdigit()]
        if len(numbers) > 1:
            found = ()
            if len(numbers) == 3 and numbers[0] > 999:
                found = tuple(numbers)
            elif len(numbers) == 3 and numbers[2] > 999:
                found = (numbers[2], numbers[1], numbers[0])
            elif len(numbers) == 2 and '/' in words[at]:
                found = (0, numbers[1], numbers[0])
            if found and found[1] > 12 >= found[2]:     # 12/24
                found = (found[0], found[2], found[1])
            if found and 1 <= found[1] <= 12 and 1 <= found[2] <= 31:
                return 1, found
            return 0, ()

        def word(place: int) -> str:
            return words[place] if place < len(words) and \
                self.left[place] else ''

        def year(place: int) -> int:
            return int(word(place)) if re.fullmatch(
                r'(19|20)\d\d', word(place)) else 0

        day = _day_number(word(at))
        after = at + 1 + (word(at + 1) == 'of')
        month = {**SHORT_MONTHS, **MONTHS}.get(word(after), 0)
        if day and month:               # 24 décembre 2026
            return after - at + 1 + bool(year(after + 1)), (
                year(after + 1), month, day)
        month, day = MONTHS.get(word(at), 0), _day_number(word(at + 1))
        if month and not day and not year(at + 1) and any(
                words[at] in _words(name) for name in
                self.people.values()) and not any(
                    int(said[5:7]) == month for said in self.days):
            return 0, ()                # someone named April
        if not month and day:
            month = SHORT_MONTHS.get(word(at), 0)
        if month and day:               # December 24, 2026
            return 2 + bool(year(at + 2)), (year(at + 2), month, day)
        if month:                       # décembre 2026
            return 1 + bool(year(at + 1)), (year(at + 1), month, 0)
        return (1, (year(at), 0, 0)) if year(at) else (0, ())

    def _day_before(self, at: int) -> int | None:
        """The 3 of '3 au 5 décembre' (the date is at the 5)."""
        joining = {'au', 'to', 'et', 'and', 'a', 'le', 'the'}
        place = at - 1
        while place >= 0 and self.words[place] in joining:
            place -= 1
        if place < 0 or place == at - 1 or not self.left[place] or \
                not _day_number(self.words[place]):
            return None
        between = set(self.words[place + 1:at])
        opening = set(self.words[max(0, place - 2):place])
        return place if between & {'au', 'to'} or \
            opening & {'entre', 'between'} else None

    def _joined(self, one: tuple, other: tuple) -> bool:
        """'du 28 novembre au 3 décembre'"""
        between = set(self.words[one[0] + one[1]:other[0]])
        opening = set(self.words[max(0, one[0] - 2):one[0]])
        return bool(between & {'au', 'to', 'a'} or
                    opening & {'entre', 'between'})

    def _range(self, first: tuple, last: tuple, start: int,
               end: int) -> None:
        said = ' '.join(self.typed[start:end])
        if first[1:] > last[1:] and not last[0]:    # over the New Year
            self._keep(lambda day: _place(day, first) >= 0
                       or _place(day, last) <= 0, said)
            return
        if first[0] == last[0] and first[1:] > last[1:]:
            first = (last[0] - 1, *first[1:])
        self._keep(lambda day: _place(day, first) >= 0
                   and _place(day, last) <= 0, said)

    def _read_weekdays(self) -> None:
        chosen, said = set(), []
        for at, word in enumerate(self.words):
            if not self.left[at] or word not in WEEKDAYS:
                continue
            self._take(at)
            said.append(self.typed[at])
            around = {*self.words[max(0, at - 1):at],
                      *self.words[at + 1:at + 2]}
            number = WEEKDAYS[word]
            if around & {'dernier', 'last'}:
                for place in (at - 1, at + 1):
                    if 0 <= place < len(self.words) and \
                            self.words[place] in ('dernier', 'last'):
                        self._take(place)
                back = (self.today.weekday() - number - 1) % 7 + 1
                chosen.add((self.today - timedelta(days=back)).isoformat())
            else:
                chosen |= {day for day in self.days if
                           date.fromisoformat(day).weekday() == number}
        if said:
            self._keep(lambda day: day.isoformat() in chosen,
                       ', '.join(said))

    def _read_hours(self) -> None:
        for phrase, hours in HOURS.items():
            words = phrase.split()
            if words == ['midi'] and self._at(['apres', 'midi']):
                continue
            for at in self._at(words):
                self._take(at, len(words))
                self._between_hours(*hours)
        for at, word in enumerate(self.words):
            match = re.fullmatch(r'(\d{1,2})(h\d{0,2}|am|pm)', word)
            size = 1
            if not match and word.isdigit() and at + 1 < len(self.words) \
                    and self.words[at + 1] in ('h', 'am', 'pm', 'heures'):
                match = re.match(r'(\d+)(\w+)', word + self.words[at + 1])
                size = 2
            if not match or not self.left[at] or int(match[1]) > 23:
                continue
            hour = int(match[1])
            if match[2] in ('am', 'pm'):
                hour = hour % 12 + 12 * (match[2] == 'pm')
            self._take(at, size)
            side = self._side(at)
            if side in BEFORE:
                self._between_hours(0, hour)
            elif side in AFTER:
                self._between_hours(hour, 24)
            else:
                self._between_hours(hour, hour + 1)

    def _between_hours(self, first: int, last: int) -> None:
        self.found.hours = (first, last)
        self._say(f'{first:02d}:00 – {last % 24:02d}:00')

    # -- the rest ---------------------------------------------------------

    def _read_rating(self) -> None:
        for at, word in enumerate(self.words):
            if not self.left[at]:
                continue
            if word in ('etoile', 'etoiles', 'star', 'stars') and at and \
                    self.words[at - 1] in ('1', '2', '3', '4', '5'):
                self._take(at - 1, 2)
                self.found.rating = int(self.words[at - 1])
            elif word in ('best', 'meilleur', 'meilleurs', 'meilleure',
                          'meilleures'):
                self._take(at)
                # As many stars as the best ones have here.
                self.found.rating = max(
                    [1, *(one.rating for one in self.media)])
            elif word in ('rejected', 'rejete', 'rejetes', 'rejetee',
                          'rejetees'):
                self._take(at)
                self.found.rating = REJECTED
                self._say(_('Rejected'))
        if self.found.rating > 0:
            self._say(f'★ {self.found.rating}' + (
                '+' if self.found.rating < 5 else ''))

    def _read_kinds(self) -> None:
        names = {PHOTO: _('Photos'), VIDEO: _('Videos'), AUDIO: _('Sounds')}
        for at, word in enumerate(self.words):
            if self.left[at] and word in KINDS:
                self._take(at)
                unwanted = self._unwanted(at)
                (self.found.not_kinds if unwanted
                 else self.found.kinds).add(KINDS[word])
                self._say(names[KINDS[word]], unwanted)

    def _read_categories(self) -> None:
        """By their name in the interface, or in English."""
        keys = {one.category for one in self.media} - {'', 'other'}
        for key in sorted(keys, key=lambda k: -len(
                CATEGORY_WORDS.get(k, '').split())):
            for name in {category_label(key), CATEGORIES.get(key, key),
                         CATEGORY_WORDS.get(key, '')}:
                words = _words(name)
                for form in (words, [*words[:-1], words[-1] + 's']
                             if words else []):
                    for at in self._at(form):
                        self._take(at, len(form))
                        unwanted = self._unwanted(at)
                        (self.found.not_categories if unwanted
                         else self.found.categories).add(key)
                        self._say(category_label(key), unwanted)


def _day_number(word: str) -> int:
    """24, 1er, 3rd -> the day; 0 if it is not one."""
    match = re.fullmatch(r'(\d{1,2})(er|st|nd|rd|th)?', word)
    return int(match[1]) if match and 1 <= int(match[1]) <= 31 else 0


def _place(day: date, when: tuple) -> int:
    """-1, 0 or 1: a day before, in or after a (year, month, day), each
    of which may be 0 (not said)."""
    pairs = [(mine, said) for mine, said in zip(
        (day.year, day.month, day.day), when) if said]
    mine = tuple(pair[0] for pair in pairs)
    said = tuple(pair[1] for pair in pairs)
    return (mine > said) - (mine < said)


# -- by the meaning -------------------------------------------------------


def passages(db, project) -> list[meaning.Passage]:
    """What was written or said of the media themselves."""
    return [p for p in meaning.passages(db, project) if p.source != 'note']


def near(model: Path, store_path: Path, found: list[meaning.Passage],
         text: str) -> set[str]:
    """The uuids of the media whose caption or words are near a text. In
    a thread: the model is loaded, asked once, and leaves the memory.
    Raises `meaning.MeaningError`."""
    server = store = None
    try:
        server = meaning.Server(model)
        store = meaning.Store(store_path)
        vectors = meaning.index(server, store, found)
        query = server.embed([text], meaning.QUERY)[0]
        return {passage.ref for _score, passage in meaning.nearest(
            query, found, vectors, limit=len(found), least=LEAST)}
    finally:
        if store is not None:
            store.close()
        if server is not None:
            server.stop()
