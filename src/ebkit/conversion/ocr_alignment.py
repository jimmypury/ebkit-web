"""Align specialist transcription to real RapidOCR boxes in reading order.

Only text can change. Unmatched anchor lines are preserved, and unlocated model
text is never given a fabricated rectangle. Multi-line matches require exact
normalized text and consecutive, nearby boxes. Single lines allow minor spelling
differences, with separate checks for numbers, units and mathematical operators.

``align_text`` keeps its two-value contract ``(rows, matched)``. The returned
tuple also carries alignment details (exact, partial, rejected and unmatched
lines) for the hybrid policy; callers that unpack or compare the tuple are
unaffected.
"""
from __future__ import annotations

import math
import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass
from functools import lru_cache

from .reflow import join_text

MAX_GROUP = 8
MAX_CORE = 600
MAX_PAIRS = 120_000

# Numbers and symbols whose exact sequence must be preserved. Units are checked
# separately because they need original spacing and Chinese/English vocabulary.
_NUMBER = r'\d+(?:[.,]\d+)*'
_SIGNIFICANT = re.compile(
    _NUMBER + r'|[+\-−±×÷=*/<>%‰‱°$€£¥₹₩₽฿₫₪₺₴₦₱₡₲₵₸₼₾:=∶⁄≤≥≠≈∞√^′″]'
)

# A frequently observed RapidOCR error is "B00k". Never change a standalone 0,
# a decimal or a digit at the end of an identifier on this evidence.
_WORD_ZERO = re.compile(r'(?<=[a-z])0{1,2}(?=[a-z])')
_WORD_ZERO_MIXED = re.compile(r'(?<=[A-Za-z])0{1,2}(?=[A-Za-z])')

# Units are matched only directly after a number (or as standalone currency
# words/codes) so ordinary prose is not mistaken for a measurement. Alternatives
# are sorted longest-first below.
_UNITS_EN = (
    # Full words (matched case-insensitively; canonicalized when long enough).
    'milliseconds', 'milligrammes', 'milligrams', 'millilitres', 'milliliters',
    'centimetres', 'centimeters', 'millimetres', 'millimeters', 'micrometres',
    'micrometers', 'nanometres', 'nanometers', 'decimetres', 'decimeters',
    'centilitres', 'centiliters', 'decilitres', 'deciliters', 'square metres',
    'square meters', 'cubic metres', 'cubic meters', 'metric tons',
    'kilocalories', 'kilogrammes', 'kilograms', 'kilometres', 'kilometers',
    'kilojoules', 'kilowatts', 'kilovolts', 'milliamperes', 'milliamps',
    'micrograms', 'microgrammes', 'terabytes', 'gigabytes', 'megabytes',
    'kilobytes', 'milliwatts', 'megawatts', 'gigawatts', 'kilowatt',
    'kilovolt', 'millivolt', 'milliampere', 'milliamp', 'centigram',
    'kilogram', 'kilometre', 'kilometer', 'milligram', 'milligramme',
    'millilitre', 'milliliter', 'centimetre', 'centimeter', 'millimetre',
    'millimeter', 'decimetre', 'decimeter', 'nanometre', 'nanometer',
    'micrometre', 'micrometer', 'milliwatt', 'megawatt', 'gigawatt',
    'decilitre', 'centilitre', 'square metre', 'square meter',
    'cubic metre', 'cubic meter', 'pounds', 'ounces', 'tonnes', 'calories',
    'seconds', 'minutes', 'meters', 'metres', 'litres', 'liters', 'grams',
    'grammes', 'inches', 'yards', 'miles', 'dollars', 'euros', 'pence',
    'hertz', 'pascals', 'newtons', 'joules', 'watts', 'volts', 'ohms',
    'kelvins', 'celsius', 'fahrenheit', 'degrees', 'gallons', 'quarts',
    'pints', 'acres', 'hectares', 'bytes', 'bits', 'hours', 'weeks',
    'months', 'years', 'pound', 'ounce', 'tonne', 'ton', 'calorie',
    'second', 'minute', 'meter', 'metre', 'litre', 'liter', 'gram',
    'gramme', 'inch', 'foot', 'feet', 'yard', 'mile', 'dollar', 'euro',
    'yuan', 'renminbi', 'yen', 'pascal', 'newton', 'joule', 'watt',
    'volt', 'ohm', 'kelvin', 'degree', 'gallon', 'quart', 'pint', 'acre',
    'hectare', 'byte', 'bit', 'hour', 'week', 'month', 'year',
    # Case-sensitive symbols and abbreviations.
    'kwh', 'mwh', 'gwh', 'kcal', 'kj', 'kpa', 'mpa', 'gpa', 'hpa', 'mmol',
    'kmol', 'ml', 'dl', 'cl', 'kl', 'mm', 'cm', 'dm', 'km', 'nm', 'um',
    'μm', 'kg', 'mg', 'μg', 'ug', 'ng', 'lb', 'lbs', 'oz', 'ft', 'yd',
    'mi', 'ms', 'min', 'hr', 'hrs', 'hz', 'khz', 'mhz', 'ghz', 'mw', 'kw',
    'gw', 'mv', 'kv', 'ma', 'µa', 'ua', 'mol', 'kmh', 'mph', 'mps', 'bps',
    'kbps', 'mbps', 'gbps', 'kb', 'mb', 'gb', 'tb', 'pb', 'usd', 'cny',
    'rmb', 'eur', 'gbp', 'jpy', 'hkd', 'twd', 'krw', 'inr', 'aud', 'cad',
    'chf', 'rub', 'btu', 'psi', 'bar', 'pa', 'kn', '°c', '°f', 'l', 'm',
    'g', 's', 'h', 't', 'a', 'v', 'w', 'j', 'k', 'n', 'f', 'r', 'ω', 'nmol', 'pmol',
    'μmol', 'μl', 'μs', 'μa', 'na', 'nv', 'nw', 'μw', 'μv', 'mω', 'kω', 'ns', 'pg',
)
_UNITS_ZH = (
    '平方千米', '平方米', '立方米', '平方公里', '千瓦时', '千赫兹', '兆赫兹',
    '个百分点', '摄氏度', '华氏度', '千字节', '兆字节', '吉字节', '毫升',
    '毫克', '微克', '纳克', '千克', '公斤', '千米', '公里', '厘米', '分米', '毫米', '微米',
    '纳米', '分钟', '小时', '秒钟', '个月', '星期', '美元', '欧元', '英镑',
    '日元', '港元', '人民币', '万元', '亿元', '兆瓦', '千瓦', '千伏', '毫安',
    '兆帕', '千帕', '千焦', '千卡', '千牛', '赫兹', '字节', '吨', '升',
    '米', '亩', '秒', '天', '日', '周', '月', '年', '元', '角', '分', '度',
    '瓦', '伏', '安', '焦', '卡', '牛', '帕', '倍', '页', '行', '条', '个',
    '只', '张', '本', '次', '项', '份', '台', '套', '组', '位', '名', '克',
)
_CURRENCY_EN = ('usd', 'cny', 'rmb', 'eur', 'gbp', 'jpy', 'hkd', 'twd', 'krw',
                'inr', 'aud', 'cad', 'chf', 'rub')
_CURRENCY_ZH = ('美元', '欧元', '英镑', '日元', '港元', '人民币')


def _alternation(values):
    return '|'.join(re.escape(v) for v in sorted(set(values), key=len, reverse=True))


_HAN_NUMBER = re.compile(r'[零〇一二两三四五六七八九十百千万亿壹贰叁肆伍陆柒捌玖拾佰仟萬億]+')
_QUANTITY = re.compile(_NUMBER + '|' + _HAN_NUMBER.pattern)
_UNIT_EN_AT = re.compile('(?:' + _alternation(_UNITS_EN) + r')(?![A-Za-z])', re.IGNORECASE)
_UNIT_ZH_AT = re.compile('(?:' + _alternation(_UNITS_ZH) + ')')
_CURRENCY_RE = re.compile(
    r'(?<![a-z])(?:' + _alternation(_CURRENCY_EN) + r')(?![a-z])|(?:'
    + _alternation(_CURRENCY_ZH) + r')', re.IGNORECASE
)


@dataclass(frozen=True)
class Line:
    text: str
    core: str
    positions: tuple[int, ...]


@dataclass(frozen=True)
class AlignmentDetails:
    """Per-anchor alignment status and candidate (empty means no candidate)."""

    statuses: tuple[str, ...]
    candidates: tuple[str | None, ...]
    extra_lines: int


class Alignment(tuple):
    """``(rows, matched)`` with an optional ``details`` attribute."""

    def __new__(cls, rows, matched, details=None):
        value = super().__new__(cls, (rows, matched))
        value.details = details
        return value


def _line(text, *, anchor=False):
    chars, positions = [], []
    for i, c in enumerate(text):
        for ch in unicodedata.normalize('NFKC', c).casefold():
            if ch.isdecimal():
                ch = str(unicodedata.decimal(ch))
            if ch in '.,' and i and i+1 < len(text) and text[i-1].isdecimal() and text[i+1].isdecimal():
                pass
            elif unicodedata.category(ch)[0] not in 'LNMS' and ch not in '-*/%‰:∶⁄‱':
                continue
            chars.append(ch)
            positions.append(i)
    core = ''.join(chars)
    if anchor:
        def correct(match):
            start, end = match.span()
            if positions[end] - positions[start-1] != end-start+1:
                return match[0]
            if end-start == 1 and not (re.match('[a-z]', core[end+1:]) or
                                       (start >= 2 and 'a' <= core[start-2] <= 'z')):
                return match[0]
            return 'o' * (end-start)

        core = _WORD_ZERO.sub(correct, core)
    return Line(text, core, tuple(positions))


def _spelled(text, *, anchor=False):
    """Case-preserving NFKC text (spacing intact) used for unit detection."""
    chars, positions = [], []
    for i, c in enumerate(text):
        for ch in unicodedata.normalize('NFKC', c):
            if ch.isdecimal():
                ch = str(unicodedata.decimal(ch))
            chars.append(ch)
            positions.append(i)
    value = ''.join(chars)
    if anchor:
        lower = value.casefold()

        def correct(match):
            start, end = match.span()
            if positions[end] - positions[start-1] != end-start+1:
                return match[0]
            if end-start == 1 and not (re.match('[a-z]', lower[end+1:]) or
                                       (start >= 2 and 'a' <= lower[start-2] <= 'z')):
                return match[0]
            return 'o' * (end-start)

        value = _WORD_ZERO_MIXED.sub(correct, value)
    return value


def _unit_matches(value):
    """Return ``(start, end, token)`` unit spans after numbers and currency tokens."""
    found = []
    for match in _QUANTITY.finditer(value):
        if found and match.start() < found[-1][1]:
            continue  # 千 in 10千克 is part of the unit, not a second quantity.
        pos = match.end()
        while pos < len(value):
            while pos < len(value) and value[pos].isspace():
                pos += 1
            token = _UNIT_EN_AT.match(value, pos) or _UNIT_ZH_AT.match(value, pos)
            if not token:
                break
            text = token.group()
            # Long alphabetic unit words are case-insensitive; short symbols are
            # kept exact so mW/MW, mA/MA and MB/Mb remain distinct.
            if len(text) >= 5 and text.isalpha():
                text = text.casefold()
            found.append((token.start(), token.end(), text))
            pos = token.end()
            while pos < len(value) and value[pos].isspace():
                pos += 1
            if pos >= len(value) or value[pos] not in '/⁄·每':
                break
            pos += 1
    for match in _CURRENCY_RE.finditer(value):
        start, end = match.span()
        if not any(start < other_end and other_start < end for other_start, other_end, _ in found):
            found.append((start, end, match.group()))
    found.sort()
    return found


@lru_cache(maxsize=4096)
def _quantities(value, anchor):
    text = _spelled(value, anchor=anchor)
    units = _unit_matches(text)
    numbers = [match.group() for match in (*_SIGNIFICANT.finditer(text), *_HAN_NUMBER.finditer(text))
               if not any(match.start() < end and start < match.end() for start, end, _ in units)]
    return numbers, [token for _, _, token in units]


@lru_cache(maxsize=4096)
def _skeleton_cached(value, anchor):
    text = _spelled(value, anchor=anchor)
    units = _unit_matches(text)
    spans = [(start, end, '§') for start, end, _ in units]
    for match in (*_SIGNIFICANT.finditer(text), *_HAN_NUMBER.finditer(text)):
        start, end = match.span()
        if any(start < unit_end and unit_start < end for unit_start, unit_end, _ in units):
            continue
        spans.append((start, end, '#'))
    spans.sort()
    out, pos = [], 0
    for start, end, mark in spans:
        if start < pos:
            continue
        out.extend(ch.casefold() for ch in text[pos:start]
                   if unicodedata.category(ch)[0] in 'LM')
        out.append(mark)
        pos = end
    out.extend(ch.casefold() for ch in text[pos:] if unicodedata.category(ch)[0] in 'LM')
    return ''.join(out)


def _skeleton(text, *, anchor=False):
    return _skeleton_cached(text, anchor)


def conflict_flags(old, new) -> list[str]:
    """Reasons a candidate cannot replace a base line (digits/symbols or units)."""
    if not isinstance(old, str) or not isinstance(new, str):
        return []
    flags = []
    if old == new:
        return []
    old_numbers, old_units = _quantities(old, True)
    new_numbers, new_units = _quantities(new, False)
    if old_numbers != new_numbers:
        flags.append('digit_conflict')
    if old_units != new_units:
        flags.append('unit_conflict')
    return flags


def numeric_conflict(old, new) -> bool:
    """True when numbers, units, currency/date/ratio symbols or operators differ.

    The base side allows the limited 0/o correction used while aligning anchors
    (``B00k782`` -> ``Book 782``), never a changed digit, unit or operator.
    """
    return bool(conflict_flags(old, new))


def _source(text):
    fence = ''
    for raw in text.splitlines():
        value = raw.strip()
        if value.startswith(('```', '~~~')):
            if not fence or fence == value[:3]:
                fence = '' if fence else value[:3]
            continue
        if fence or not value or len(value) > 2400 or re.fullmatch(r'[\s|:*=\-_]+', value):
            continue
        # Remove presentation markup, never interpret links or HTML as page content.
        value = re.sub(r'^(?:#{1,6}|>|[-*])\s+', '', value)
        value = re.sub(r'!\[[^\]]*\]\([^)]*\)', '', value)
        value = re.sub(r'\[([^\]]+)\]\([^)]*\)', r'\1', value)
        value = re.sub(r'</?[A-Za-z][^<>]*>', ' ', value)
        value = re.sub(r'\*\*([^*]+)\*\*|__([^_]+)__|`([^`]+)`', lambda m: next(s for s in m.groups() if s), value)
        if value.startswith('|') and value.endswith('|'):
            value = value[1:-1].replace('|', ' ')
        line = _line(' '.join(value.split()))
        if 0 < len(line.core) <= MAX_CORE:
            yield line


def _valid(box):
    return (isinstance(box, (list, tuple)) and len(box) == 4
            and all(type(n) in (int, float) and 0 <= n <= 1000 and math.isfinite(n) for n in box)
            and box[0] < box[2] and box[1] < box[3])


def _adjacent(a, b):
    h1, h2 = a[3]-a[1], b[3]-b[1]
    h = max(h1, h2)
    if h > 2.5 * min(h1, h2):
        return False
    if min(a[3], b[3]) - max(a[1], b[1]) >= .5 * min(h1, h2):
        return a[0] <= b[0] and -.5*h <= b[0]-a[2] <= 3*h
    return (b[1] >= a[1] and b[1]-a[3] <= 1.2*h and
            min(a[2], b[2]) >= max(a[0], b[0]) - h)


def _groups(lines, start, boxes=None):
    core = ''
    for end in range(start, min(start+MAX_GROUP, len(lines))):
        if not lines[end].core or len(core) + len(lines[end].core) > MAX_CORE:
            break
        if boxes is not None and end > start and not _adjacent(boxes[end-1], boxes[end]):
            break
        core += lines[end].core
        yield end - start + 1, core


def _similar(a, b):
    """Bounded edit distance. A changed numeric token or operator vetoes a match."""
    if a == b:
        return True
    limit = max(len(a), len(b)) // 10
    if not limit or abs(len(a)-len(b)) > limit or _SIGNIFICANT.findall(a) != _SIGNIFICANT.findall(b):
        return False
    # Only cells within the edit budget can occur on an admissible path.
    previous = list(range(len(b)+1))
    for i, char in enumerate(a, 1):
        current = [limit+1] * (len(b)+1)
        current[0] = i
        lo, hi = max(1, i-limit), min(i+limit, len(b))
        for j in range(lo, hi+1):
            current[j] = min(previous[j]+1, current[j-1]+1, previous[j-1]+(char != b[j-1]))
        if min(current[lo:hi+1]) > limit:
            return False
        previous = current
    return previous[-1] <= limit


def _split(line, targets):
    result = []
    pos = start = 0
    for target in targets:
        pos += len(target.core)
        end = line.positions[pos] if pos < len(line.core) else len(line.text)
        part = line.text[start:end].strip()
        if _line(part).core != target.core:
            return None
        result.append(part)
        start = end
    return result


def core(text, *, anchor=False) -> str:
    """Normalized comparison core (letters, digits and operators) for policy checks."""
    return _line(text, anchor=anchor).core if isinstance(text, str) else ''


def align_text(text: str, anchors: list[dict]) -> tuple[list[dict], int]:
    """Return one line per anchor and a match count, including unchanged matches."""
    result = [dict(row) for row in anchors]
    if not isinstance(text, str) or len(text) > 60_000 or not 0 < len(anchors) <= 600:
        return Alignment(result, 0)
    source = list(_source(text))
    if not 0 < len(source) <= 900:
        return Alignment(result, 0)
    boxes = [row.get('box') for row in anchors]
    targets = [_line(row['text'], anchor=True) if _valid(box) and isinstance(row.get('text'), str)
               and len(row['text']) <= 2000 else _line('') for row, box in zip(anchors, boxes)]
    exact = defaultdict(list)
    by_length = defaultdict(list)
    for j, target in enumerate(targets):
        for count, core in _groups(targets, j, boxes):
            exact[core].append((j, count))
        if 10 <= len(target.core) <= MAX_CORE:
            by_length[len(target.core)].append(j)

    # A path may skip a source or anchor, or match 1:1, 1:n or n:1. Prefer exact,
    # ungrouped matches. Never reuse an anchor or change the order of reading.
    n, m = len(source), len(targets)
    scores = [[0] * (m+1) for _ in range(n+1)]
    steps = [bytearray(m+1) for _ in range(n+1)]
    similar = lru_cache(maxsize=1024)(_similar)
    remaining = MAX_PAIRS
    work = 12_000_000
    for i, line in enumerate(source):
        edges = defaultdict(list)
        for size, core in _groups(source, i):
            for j, count in exact.get(core, ()):
                if size == 1 or count == 1:
                    edges[j].append((size, count, 100*count-(count+size-2)))
        if len(line.core) >= 9 and line.core not in exact:
            for length in range(max(10, len(line.core)*9//10), len(line.core)*10//9+1):
                for j in by_length.get(length, ()):
                    remaining -= 1
                    work -= length * (1 + 2 * (length // 10))
                    if remaining < 0 or work < 0:
                        return Alignment(result, 0)
                    if (similar(line.core, targets[j].core)
                            and not conflict_flags(targets[j].text, line.text)):
                        edges[j].append((1, 1, 90))
        for j in range(m+1):
            here = scores[i][j]
            if j < m and here > scores[i][j+1]:
                scores[i][j+1], steps[i][j+1] = here, 1
            if here > scores[i+1][j]:
                scores[i+1][j], steps[i+1][j] = here, 2
            for size, count, weight in edges.get(j, ()):
                if here + weight > scores[i+size][j+count]:
                    scores[i+size][j+count] = here + weight
                    steps[i+size][j+count] = size*16 + count
    i, j = n, max(range(m+1), key=scores[n].__getitem__)
    matched = 0
    statuses = ['unmatched'] * m
    candidates: list[str | None] = [None] * m
    consumed_source = set()
    while i and j:
        step = steps[i][j]
        if not step:
            break
        if step == 1:
            j -= 1
        elif step == 2:
            i -= 1
        else:
            size, count = divmod(step, 16)
            i, j = i-size, j-count
            if count > 1:
                parts = _split(source[i], targets[j:j+count])
                if not parts:
                    continue
            else:
                joined = ''
                for row in source[i:i+size]:
                    joined = join_text(joined, row.text)
                parts = [joined]
            for offset, value in enumerate(parts):
                k = j + offset
                candidates[k] = value
                if conflict_flags(targets[k].text, value):
                    statuses[k] = 'rejected'
                    continue
                result[k]['text'] = value
                statuses[k] = 'exact' if targets[k].text == value else 'partial'
                matched += 1
            for k in range(i, i+size):
                consumed_source.add(k)

    # Rejected differences: unmatched lines that would have matched except for a
    # number/unit/symbol conflict. Only pair unambiguous groups of equal size in
    # reading order; uncertain candidates are never forced by position.
    available = [k for k in range(n) if k not in consumed_source]
    target_groups = defaultdict(list)
    for j, target in enumerate(targets):
        if statuses[j] != 'unmatched' or not _valid(boxes[j]) or not target.core:
            continue
        skeleton = _skeleton(target.text, anchor=True)
        if len(skeleton) >= 2:
            target_groups[skeleton].append(j)
    source_groups = defaultdict(list)
    for k in available:
        skeleton = _skeleton(source[k].text)
        if len(skeleton) >= 2:
            source_groups[skeleton].append(k)
    proposed = []
    for skeleton, group in target_groups.items():
        sources = source_groups.get(skeleton, ())
        if not sources or len(sources) != len(group):
            continue
        for j, k in zip(group, sources):
            if conflict_flags(targets[j].text, source[k].text):
                proposed.append((j, k))
    consumed_rejected = set()
    proposed.sort()
    if all(proposed[t][1] < proposed[t+1][1] for t in range(len(proposed)-1)):
        for j, k in proposed:
            statuses[j] = 'rejected'
            candidates[j] = source[k].text
            consumed_rejected.add(k)
    extra = n - len(consumed_source) - len(consumed_rejected)
    details = AlignmentDetails(tuple(statuses), tuple(candidates), extra)
    return Alignment(result, matched, details)
