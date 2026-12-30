"""Align specialist transcription to real RapidOCR boxes in reading order.

Only text can change. Unmatched anchor lines are preserved, and unlocated model
text is never given a fabricated rectangle. Multi-line matches require exact
normalized text and consecutive, nearby boxes. Single lines allow minor spelling
differences, with separate checks for numbers, units and mathematical operators.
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
_SIGNIFICANT = re.compile(r'\d+(?:[.,]\d+)*|[+\-−±×÷=*/<>%‰°$€£¥]')
# A frequently observed RapidOCR error is “B00k”. Never change a standalone 0,
# a decimal or a digit at the end of an identifier on this evidence.
_WORD_ZERO = re.compile(r'(?<=[a-z])0{1,2}(?=[a-z])')


@dataclass(frozen=True)
class Line:
    text: str
    core: str
    positions: tuple[int, ...]


def _line(text, *, anchor=False):
    chars, positions = [], []
    for i, c in enumerate(text):
        for ch in unicodedata.normalize('NFKC', c).casefold():
            if ch.isdecimal():
                ch = str(unicodedata.decimal(ch))
            if ch in '.,' and i and i+1 < len(text) and text[i-1].isdecimal() and text[i+1].isdecimal():
                pass
            elif unicodedata.category(ch)[0] not in 'LNMS' and ch not in '-*/%‰':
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


def numeric_conflict(old, new) -> bool:
    """True when numbers, units or operators differ between base text and a candidate.

    The base side allows the limited 0/o correction used while aligning anchors
    (``B00k782`` -> ``Book 782``), never a changed digit or operator.
    """
    if not isinstance(old, str) or not isinstance(new, str):
        return False
    return _SIGNIFICANT.findall(_line(old, anchor=True).core) != _SIGNIFICANT.findall(_line(new).core)


def align_text(text: str, anchors: list[dict]) -> tuple[list[dict], int]:
    """Return one line per anchor and a match count, including unchanged matches."""
    result = [dict(row) for row in anchors]
    if not isinstance(text, str) or len(text) > 60_000 or not 0 < len(anchors) <= 600:
        return result, 0
    source = list(_source(text))
    if not 0 < len(source) <= 900:
        return result, 0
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
                        return result, 0
                    if similar(line.core, targets[j].core):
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
                result[j+offset]['text'] = value
            matched += count
    return result, matched
