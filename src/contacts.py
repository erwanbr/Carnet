# contacts.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""How to reach a person: phone (with its country calling code), e-mail,
social networks.

Without GTK. The calling code of a phone number is never typed: it is
chosen in the list of countries (flag, name, code), like currencies; the
number itself keeps only digits and the usual separators. A number is
stored as '+227 90 12 34 56' (calling code, a space, the number); one
without a known calling code is kept as it was typed.

`split_contact` sorts the free 'Contact' text of older versions into the
three fields (what fits none of them is returned apart, for the notes).
"""

from __future__ import annotations

import re
from functools import lru_cache
from gettext import gettext as _

# ISO 3166-1 country -> its international calling code (ITU-T E.164).
# Where countries share a code, the digits that tell them apart follow a
# space (Jamaica: '1 876', Guernsey: '44 1481'); see `PRIMARY` for whose a
# shared code is when nothing tells them apart.
CALLING_CODES = {
    'AF': '93', 'AX': '358 18', 'AL': '355', 'DZ': '213', 'AS': '1 684',
    'AD': '376', 'AO': '244', 'AI': '1 264', 'AQ': '672', 'AG': '1 268',
    'AR': '54', 'AM': '374', 'AW': '297', 'AU': '61', 'AT': '43',
    'AZ': '994', 'BS': '1 242', 'BH': '973', 'BD': '880', 'BB': '1 246',
    'BY': '375', 'BE': '32', 'BZ': '501', 'BJ': '229', 'BM': '1 441',
    'BT': '975', 'BO': '591', 'BQ': '599 7', 'BA': '387', 'BW': '267',
    'BV': '47', 'BR': '55', 'IO': '246', 'BN': '673', 'BG': '359',
    'BF': '226', 'BI': '257', 'CV': '238', 'KH': '855', 'CM': '237',
    'CA': '1', 'KY': '1 345', 'CF': '236', 'TD': '235', 'CL': '56',
    'CN': '86', 'CX': '61', 'CC': '61', 'CO': '57', 'KM': '269',
    'CG': '242', 'CD': '243', 'CK': '682', 'CR': '506', 'CI': '225',
    'HR': '385', 'CU': '53', 'CW': '599 9', 'CY': '357', 'CZ': '420',
    'DK': '45', 'DJ': '253', 'DM': '1 767', 'DO': '1 809', 'EC': '593',
    'EG': '20', 'SV': '503', 'GQ': '240', 'ER': '291', 'EE': '372',
    'SZ': '268', 'ET': '251', 'FK': '500', 'FO': '298', 'FJ': '679',
    'FI': '358', 'FR': '33', 'GF': '594', 'PF': '689', 'TF': '262',
    'GA': '241', 'GM': '220', 'GE': '995', 'DE': '49', 'GH': '233',
    'GI': '350', 'GR': '30', 'GL': '299', 'GD': '1 473', 'GP': '590',
    'GU': '1 671', 'GT': '502', 'GG': '44 1481', 'GN': '224',
    'GW': '245', 'GY': '592', 'HT': '509', 'HM': '672', 'VA': '39',
    'HN': '504', 'HK': '852', 'HU': '36', 'IS': '354', 'IN': '91',
    'ID': '62', 'IR': '98', 'IQ': '964', 'IE': '353', 'IM': '44 1624',
    'IL': '972', 'IT': '39', 'JM': '1 876', 'JP': '81', 'JE': '44 1534',
    'JO': '962', 'KZ': '7', 'KE': '254', 'KI': '686', 'KP': '850',
    'KR': '82', 'KW': '965', 'KG': '996', 'LA': '856', 'LV': '371',
    'LB': '961', 'LS': '266', 'LR': '231', 'LY': '218', 'LI': '423',
    'LT': '370', 'LU': '352', 'MO': '853', 'MG': '261', 'MW': '265',
    'MY': '60', 'MV': '960', 'ML': '223', 'MT': '356', 'MH': '692',
    'MQ': '596', 'MR': '222', 'MU': '230', 'YT': '262', 'MX': '52',
    'FM': '691', 'MD': '373', 'MC': '377', 'MN': '976', 'ME': '382',
    'MS': '1 664', 'MA': '212', 'MZ': '258', 'MM': '95', 'NA': '264',
    'NR': '674', 'NP': '977', 'NL': '31', 'NC': '687', 'NZ': '64',
    'NI': '505', 'NE': '227', 'NG': '234', 'NU': '683', 'NF': '672',
    'MK': '389', 'MP': '1 670', 'NO': '47', 'OM': '968', 'PK': '92',
    'PW': '680', 'PS': '970', 'PA': '507', 'PG': '675', 'PY': '595',
    'PE': '51', 'PH': '63', 'PN': '64', 'PL': '48', 'PT': '351',
    'PR': '1 787', 'QA': '974', 'RE': '262', 'RO': '40', 'RU': '7',
    'RW': '250', 'BL': '590', 'SH': '290', 'KN': '1 869', 'LC': '1 758',
    'MF': '590', 'PM': '508', 'VC': '1 784', 'WS': '685', 'SM': '378',
    'ST': '239', 'SA': '966', 'SN': '221', 'RS': '381', 'SC': '248',
    'SL': '232', 'SG': '65', 'SX': '1 721', 'SK': '421', 'SI': '386',
    'SB': '677', 'SO': '252', 'ZA': '27', 'GS': '500', 'SS': '211',
    'ES': '34', 'LK': '94', 'SD': '249', 'SR': '597', 'SJ': '47 79',
    'SE': '46', 'CH': '41', 'SY': '963', 'TW': '886', 'TJ': '992',
    'TZ': '255', 'TH': '66', 'TL': '670', 'TG': '228', 'TK': '690',
    'TO': '676', 'TT': '1 868', 'TN': '216', 'TR': '90', 'TM': '993',
    'TC': '1 649', 'TV': '688', 'UG': '256', 'UA': '380', 'AE': '971',
    'GB': '44', 'US': '1', 'UM': '1', 'UY': '598', 'UZ': '998',
    'VU': '678', 'VE': '58', 'VN': '84', 'VG': '1 284', 'VI': '1 340',
    'WF': '681', 'EH': '212', 'YE': '967', 'ZM': '260', 'ZW': '263',
}

# Whose a shared calling code is, when the number does not tell.
PRIMARY = {'1': 'US', '7': 'RU', '39': 'IT', '44': 'GB', '47': 'NO',
           '61': 'AU', '64': 'NZ', '212': 'MA', '262': 'RE', '290': 'SH',
           '358': 'FI', '500': 'FK', '590': 'GP', '672': 'NF'}

# What a phone number may hold besides digits.
_SEPARATORS = ' .-()/'
_EMAIL = re.compile(r'[\w.+-]+@[\w-]+(?:\.[\w-]+)+', re.UNICODE)
_PHONE = re.compile(r'(?:\+|00)?\d[\d .()/-]{4,}\d')
_SOCIAL = re.compile(
    r'(?:https?://\S+|www\.\S+|(?<![\w.])@[\w.]{2,}|'
    r'\b[\w-]+\.(?:com|net|org|me|io|ly|gg|tv)/\S+)', re.IGNORECASE)


def digits(code: str) -> str:
    """'1 876' -> '1876'."""
    return ''.join(c for c in code if c.isdigit())


def flag(country: str) -> str:
    """'NE' -> '🇳🇪' (the regional indicator letters of its code)."""
    country = (country or '').upper()
    if len(country) != 2 or not country.isascii() or not country.isalpha():
        return ''
    return ''.join(chr(0x1F1E6 + ord(c) - ord('A')) for c in country)


@lru_cache(maxsize=1)
def _country_names() -> dict[str, str]:
    from .places import country_names
    return country_names()


def country_label(country: str) -> str:
    """'🇳🇪 Niger (+227)', as the list of calling codes shows it."""
    name = _country_names().get(country, country)
    return f'{flag(country)} {name} (+{CALLING_CODES[country]})'


def phone_countries() -> list[str]:
    """Every country with a calling code, by name (in the language of the
    interface)."""
    names = _country_names()
    return sorted(CALLING_CODES,
                  key=lambda c: (names.get(c, c).casefold(), c))


def clean_number(text: str) -> str:
    """Only the digits and separators of a number, spaces tidied."""
    kept = ''.join(c for c in text or '' if c.isdigit() or c in _SEPARATORS)
    return ' '.join(kept.split()).strip(' .-/')


def country_of(international: str, hint: str = '') -> str | None:
    """The country whose calling code starts the digits of a number written
    internationally (without '+'); `hint` wins among those that fit."""
    best: list[str] = []
    length = 0
    for country, code in CALLING_CODES.items():
        code = digits(code)
        if international.startswith(code):
            if len(code) > length:
                best, length = [country], len(code)
            elif len(code) == length:
                best.append(country)
    if not best:
        return None
    if hint in best:
        return hint
    primary = PRIMARY.get(digits(CALLING_CODES[best[0]]))
    return primary if primary in best else sorted(best)[0]


def split_phone(text: str, hint: str = '') -> tuple[str | None, str]:
    """'+227 90 12 34 56' -> ('NE', '90 12 34 56'); a number without '+'
    (or '00') -> (None, the number). `hint`: the country chosen before,
    among those that share the code."""
    text = (text or '').strip()
    if text.startswith('00'):
        text = '+' + text[2:]
    if not text.startswith('+'):
        return None, clean_number(text)
    rest = text[1:]
    all_digits = digits(rest)
    country = country_of(all_digits, hint)
    if country is None:
        return None, clean_number(text)
    # The number: what follows the digits of the calling code, except
    # those of a shared code (Jamaica's 876) that belong to the number.
    code = digits(CALLING_CODES[country].split(' ')[0])
    seen = 0
    for index, char in enumerate(rest):
        if seen == len(code):
            return country, clean_number(rest[index:])
        if char.isdigit():
            seen += 1
    return country, ''


def join_phone(country: str | None, number: str) -> str:
    """The phone as stored: '+227 90 12 34 56' ('' without a number)."""
    number = clean_number(number)
    if not number:
        return ''
    if not country or country not in CALLING_CODES:
        return number
    code = CALLING_CODES[country].split(' ')[0]
    extra = digits(CALLING_CODES[country])[len(code):]
    if extra and not digits(number).startswith(extra):
        # A shared code: Jamaica's numbers start with 876.
        number = f'{extra} {number}'
    return f'+{code} {number}'


def is_email(text: str) -> bool:
    return bool(_EMAIL.fullmatch((text or '').strip()))


def contact_line(phone: str, email: str, social: str) -> str:
    """The three as one line (for older versions, the list of people)."""
    return ' · '.join(part for part in (phone, email, social) if part)


def split_contact(text: str) -> dict[str, str]:
    """Sort a free contact text into phone, email, social; whatever fits
    none of them (a second number, 'via the hotel'…) is in 'rest'."""
    found = {'phone': '', 'email': '', 'social': '', 'rest': ''}
    text = (text or '').strip()
    if not text:
        return found
    rest: list[str] = []
    socials: list[str] = []
    remaining = text

    def take(pattern: re.Pattern, sink) -> None:
        nonlocal remaining
        for match in pattern.finditer(remaining):
            sink(match.group(0).strip().rstrip('.,;'))
        remaining = pattern.sub(' ', remaining)

    def email(value: str) -> None:
        if not found['email']:
            found['email'] = value
        else:
            rest.append(value)

    def phone(value: str) -> None:
        if len(digits(value)) < 6:
            rest.append(value)
        elif not found['phone']:
            country, number = split_phone(value)
            found['phone'] = join_phone(country, number) if country \
                else clean_number(value)
        else:
            rest.append(value)

    take(_SOCIAL, socials.append)
    take(_EMAIL, email)
    take(_PHONE, phone)
    found['social'] = ', '.join(socials)
    # What is left, without the commas and words that only joined them.
    leftover = ' '.join(re.sub(r'[,;|·]+', ' ', remaining).split())
    leftover = re.sub(r'^(?:(?:et|and|or|ou|/|-|:)\s*)+|'
                      r'(?:\s*(?:et|and|or|ou|/|-|:))+$', '', leftover,
                      flags=re.IGNORECASE).strip()
    if leftover:
        rest.insert(0, leftover)
    found['rest'] = ', '.join(rest)
    return found


def with_rest(notes: str, rest: str) -> str:
    """The notes, with what an old contact held that fits no field."""
    if not rest:
        return notes
    line = _('Contact: %s') % rest
    if line in (notes or ''):
        return notes
    return f'{notes}\n{line}' if notes else line


def contact_entry(row) -> dict[str, str]:
    """A person's ways to be reached, as backups and synchronization write
    them; 'contact' (all three in one line) is for older versions."""
    return {'phone': row['phone'], 'email': row['email'],
            'social': row['social'],
            'contact': contact_line(row['phone'], row['email'],
                                    row['social'])}


def read_contact(data: dict, notes: str,
                 mine=None) -> tuple[dict[str, str], str]:
    """The phone, email and social of a person from a backup or another
    machine, and their notes; from an older version, its free 'contact'
    is sorted (what fits no field goes to the notes). `mine`: the person
    here, whose fields are kept when that 'contact' is the very line
    written of them for older versions (sorting it again would lose
    what it cannot tell apart: 'WhatsApp: +227…' is no second phone)."""
    def text(key: str) -> str:
        value = data.get(key)
        return value.strip()[:500] if isinstance(value, str) else ''

    if any(key in data for key in ('phone', 'email', 'social')):
        return {'phone': text('phone'), 'email': text('email'),
                'social': text('social')}, notes
    if mine is not None and text('contact') == contact_line(
            mine['phone'], mine['email'], mine['social'])[:500].strip():
        return {'phone': mine['phone'], 'email': mine['email'],
                'social': mine['social']}, notes
    found = split_contact(text('contact'))
    rest = found.pop('rest')
    return found, with_rest(notes, rest)


def contact_keys(phone: str, email: str) -> set[str]:
    """What tells that two people of the same name are one: the end of
    their number (with or without its calling code), their address."""
    keys = set()
    number = digits(phone or '')
    if len(number) >= 6:
        keys.add('tel:' + number[-8:])
    if is_email(email or ''):
        keys.add('mail:' + email.strip().casefold())
    return keys


# -- social networks ----------------------------------------------------

# (key, name, the addresses of its links); the logo is the icon
# 'carnet-social-<key>-symbolic' (Simple Icons, CC0), when there is one.
SOCIAL_NETWORKS = (
    ('whatsapp', 'WhatsApp', ('wa.me', 'whatsapp.com')),
    ('signal', 'Signal', ('signal.me', 'signal.group')),
    ('telegram', 'Telegram', ('t.me', 'telegram.me', 'telegram.org')),
    ('instagram', 'Instagram', ('instagram.com', 'instagr.am')),
    ('facebook', 'Facebook', ('facebook.com', 'fb.com', 'fb.me', 'm.me')),
    ('x', 'X', ('x.com', 'twitter.com')),
    ('tiktok', 'TikTok', ('tiktok.com',)),
    ('snapchat', 'Snapchat', ('snapchat.com',)),
    ('youtube', 'YouTube', ('youtube.com', 'youtu.be')),
    ('bluesky', 'Bluesky', ('bsky.app',)),
    ('mastodon', 'Mastodon', ()),
    ('threads', 'Threads', ('threads.net', 'threads.com')),
    ('viber', 'Viber', ('viber.com', 'vb.me')),
    ('wechat', 'WeChat', ('wechat.com', 'weixin.qq.com')),
    ('linkedin', 'LinkedIn', ('linkedin.com',)),
)
SOCIAL_NAMES = {key: name for key, name, _hosts in SOCIAL_NETWORKS}
# Those without a logo of their own (the trademark's owner forbids it).
NO_LOGO = frozenset({'linkedin'})
_MASTODON = re.compile(r'@[\w.]+@[\w-]+(?:\.[\w-]+)+')


def social_icon(key: str) -> str:
    """The icon of a network (a generic one for the others)."""
    if key in SOCIAL_NAMES and key not in NO_LOGO:
        return f'carnet-social-{key}-symbolic'
    return 'user-available-symbolic' if key else 'web-browser-symbolic'


def network_of(handle: str) -> str:
    """The network a link or an address belongs to ('' if none)."""
    text = handle.strip().lower()
    if _MASTODON.fullmatch(text):
        return 'mastodon'
    host = re.sub(r'^(?:https?://)?(?:www\.|mobile\.|m\.(?=facebook))?',
                  '', text).split('/')[0]
    for key, _name, hosts in SOCIAL_NETWORKS:
        if host in hosts:
            return key
    return ''


def split_social(text: str) -> list[tuple[str, str]]:
    """'WhatsApp: +227…, instagram.com/moussa' -> [('whatsapp', '+227…'),
    ('instagram', 'instagram.com/moussa')]; '' for another network."""
    found = []
    by_name = {name.casefold(): key for key, name in SOCIAL_NAMES.items()}
    by_name['twitter'] = 'x'
    for part in re.split(r'[,;\n]+', text or ''):
        part = part.strip()
        if not part:
            continue
        name, colon, rest = part.partition(':')
        if colon and name.strip().casefold() in by_name and \
                not rest.startswith('//'):
            found.append((by_name[name.strip().casefold()], rest.strip()))
        else:
            found.append((network_of(part), part))
    return [(key, handle) for key, handle in found if handle]


def join_social(accounts) -> str:
    """The accounts as stored: 'WhatsApp: +227…, @someone'."""
    parts = []
    for key, handle in accounts:
        handle = ' '.join((handle or '').replace(',', ' ').replace(
            ';', ' ').split())
        if not handle:
            continue
        if key in SOCIAL_NAMES and network_of(handle) != key:
            handle = f'{SOCIAL_NAMES[key]}: {handle}'
        parts.append(handle)
    return ', '.join(parts)


# -- a contact card -----------------------------------------------------

def _escape(text: str) -> str:
    return (text.replace('\\', '\\\\').replace('\n', '\\n')
            .replace(',', '\\,').replace(';', '\\;'))


def _fold_line(line: str) -> str:
    """Lines of at most 75 octets, as RFC 6350 wants them."""
    out, current = [], ''
    for char in line:
        if len((current + char).encode()) > (75 if not out else 74):
            out.append(current)
            current = ''
        current += char
    out.append(current)
    return '\r\n '.join(out)


def vcard(name: str, role: str = '', phone: str = '', email: str = '',
          social: str = '', language: str = '') -> str:
    """The person as a contact card (vCard 3.0), for a phone or an address
    book. Their notes stay in Carnet."""
    lines = ['BEGIN:VCARD', 'VERSION:3.0', f'FN:{_escape(name)}']
    parts = name.split()
    family = parts[-1] if len(parts) > 1 else ''
    given = ' '.join(parts[:-1]) if len(parts) > 1 else name
    lines.append(f'N:{_escape(family)};{_escape(given)};;;')
    if role:
        lines.append(f'TITLE:{_escape(role)}')
    if phone:
        lines.append(f'TEL;TYPE=CELL:{_escape(phone)}')
    if email:
        lines.append(f'EMAIL;TYPE=INTERNET:{_escape(email)}')
    for key, handle in split_social(social):
        kind = SOCIAL_NAMES.get(key, 'other').lower()
        lines.append(f'X-SOCIALPROFILE;TYPE={kind}:{_escape(handle)}')
        if handle.startswith(('http://', 'https://')):
            lines.append(f'URL:{_escape(handle)}')
    if language:
        lines.append(f'X-LANGUAGE:{_escape(language)}')
    lines.append('END:VCARD')
    return '\r\n'.join(_fold_line(line) for line in lines) + '\r\n'
