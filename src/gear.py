# gear.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The names of cameras and lenses, as people write them.

A file says “NIKON Z 6_3”, “samsung Galaxy S24” or “SONY ILCE-7M4”. This
is only for showing: what the file says is kept as it is in the database,
where it tells two cameras apart and names the files imported.
"""

from __future__ import annotations

import re

# Every way a maker is written in a file, in lower case. The longest
# first: “Nikon Corporation” before “Nikon”.
_MAKERS = {
    'nikon corporation': 'Nikon', 'nikon': 'Nikon', 'nikkor': 'Nikkor',
    'canon': 'Canon', 'sony': 'Sony',
    'fujifilm corporation': 'Fujifilm', 'fujifilm': 'Fujifilm',
    'fujinon': 'Fujinon', 'panasonic': 'Panasonic', 'lumix': 'Lumix',
    'olympus imaging corp.': 'Olympus', 'olympus corporation': 'Olympus',
    'olympus': 'Olympus', 'om digital solutions': 'OM System',
    'om system': 'OM System', 'leica camera ag': 'Leica', 'leica': 'Leica',
    'ricoh imaging company, ltd.': 'Ricoh', 'ricoh': 'Ricoh',
    'pentax corporation': 'Pentax', 'pentax': 'Pentax',
    'hasselblad': 'Hasselblad', 'phase one': 'Phase One',
    'eastman kodak company': 'Kodak', 'kodak': 'Kodak', 'sigma': 'Sigma',
    'tamron': 'Tamron', 'tokina': 'Tokina', 'samyang': 'Samyang',
    'viltrox': 'Viltrox', 'voigtlander': 'Voigtländer', 'zeiss': 'Zeiss',
    'gopro': 'GoPro', 'dji': 'DJI', 'insta360': 'Insta360',
    'zoom corporation': 'Zoom', 'zoom': 'Zoom', 'tascam': 'Tascam',
    'samsung electronics': 'Samsung', 'samsung': 'Samsung',
    'apple': 'Apple', 'google': 'Google', 'huawei': 'Huawei',
    'honor': 'Honor', 'xiaomi': 'Xiaomi', 'redmi': 'Redmi', 'poco': 'Poco',
    'oneplus': 'OnePlus', 'oppo': 'Oppo', 'vivo': 'Vivo',
    'realme': 'Realme', 'motorola': 'Motorola', 'nokia': 'Nokia',
    'hmd global': 'HMD', 'fairphone': 'Fairphone', 'nothing': 'Nothing',
    'asus': 'Asus', 'lge': 'LG',
}
_MAKER = re.compile(r'(?:%s)(?=\s|$)' % '|'.join(
    re.escape(name) for name in sorted(_MAKERS, key=len, reverse=True)),
    re.IGNORECASE)
_ROMAN = {'2': 'II', '3': 'III', '4': 'IV', '5': 'V', '6': 'VI'}


def gear_name(name: str) -> str:
    """'Nikon Z6III' of 'NIKON Z 6_3'. A maker not known only gets the
    capital it lacks; a model not known stays as it is."""
    name = ' '.join(name.split())
    found = _MAKER.match(name)
    if found is None:
        first = name.split(' ', 1)[0]
        return name[:1].upper() + name[1:] \
            if first.isalpha() and first == first.lower() else name
    maker = _MAKERS[found[0].lower()]
    model = name[found.end():].strip()
    again = _MAKER.match(model)         # 'NIKON CORPORATION NIKON D750'
    if again and _MAKERS[again[0].lower()] == maker:
        model = model[again.end():].strip()
    return f'{maker} {_model(maker, model)}'.strip()


# What a camera is, from its name: the first that fits, else a camera.
_KINDS = tuple((re.compile(words, re.IGNORECASE), icon) for words, icon in (
    (r'gopro|hero ?\d|insta360|osmo action|dji ac\d|hdr-as|fdr-x\d',
     'carnet-action-camera-symbolic'),
    (r'osmo|pocket|ronin|ilme|\bfx\d|pxw|hxr|[fh]dr-|legria|vixia|'
     r'canon x[af]|eos c\d|\bhc-|\bag-|\bgy-|zoom q|blackmagic|^red\b|'
     r'^arri', 'camera-video-symbolic'),
    (r'^dji|^fc\d|mavic|phantom|hasselblad l\dd|parrot|autel',
     'carnet-drone-symbolic'),
    (r'^zoom|tascam|pcm-|\bls-', 'audio-input-microphone-symbolic'),
    (r'samsung (nx|ex|wb|st|pl)\d', 'camera-photo-symbolic'),
    (r'iphone|ipad|pixel|galaxy|^sm-|^(samsung|apple|google|huawei|honor|'
     r'xiaomi|redmi|poco|oneplus|oppo|vivo|realme|motorola|nokia|hmd|'
     r'fairphone|nothing|asus|lge?|tecno|infinix|itel)\b',
     'phone-symbolic'),
))


def gear_icon(name: str) -> str:
    """The icon of a phone, a drone, an action camera…"""
    return next((icon for words, icon in _KINDS if words.search(name)),
                'camera-photo-symbolic')


def _model(maker: str, model: str) -> str:
    """The models whose makers write one name on the camera and another
    in its files."""
    if maker == 'Nikon':                # Z 6_3: Z6III
        found = re.fullmatch(r'Z ?(\d+)(?:_([2-6]))?', model)
        if found:
            return f'Z{found[1]}{_ROMAN.get(found[2], "")}'
    elif maker == 'Canon':              # EOS R6m2: EOS R6 Mark II
        found = re.fullmatch(r'(EOS R\d+) ?m([2-6])', model)
        if found:
            return f'{found[1]} Mark {_ROMAN[found[2]]}'
    elif maker == 'Sony':               # ILCE-7RM5: α7R V
        found = re.fullmatch(r'ILCE-(\d+(?:C?R|S|C)?)(?:M([2-6]))?', model)
        if found:
            return f'α{found[1]} {_ROMAN.get(found[2], "")}'.strip()
    return model
