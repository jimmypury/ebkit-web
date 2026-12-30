"""Durable recognition evidence. Only the proof draft holds editable content.

Geometry in the editor is always in thousandths of the displayed page. A line
identifies the original observation, even after a paragraph is split or edited.
Scores, character indices and estimated character boxes refer to original_text.
"""
from __future__ import annotations

import math
from typing import TypedDict

import fitz

PAGE_SCHEMA = 2
CHARACTER_THRESHOLD = 0.80


class Character(TypedDict):
    index: int
    text: str
    confidence: float
    box: list[float] | None


class Line(TypedDict, total=False):
    id: str
    box: list[float]
    block_id: str | None
    text: str
    original_text: str
    candidate: str
    candidate_engine: str
    engine: str
    confidence: float | None
    characters: list[Character]
    flags: list[str]


def clip_box(box):
    if not isinstance(box, (tuple, list)) or len(box) != 4:
        return None
    if any(type(x) not in (int, float) or not math.isfinite(x) for x in box):
        return None
    coords = [round(min(1000.0, max(0.0, float(v))), 4) for v in box]
    return coords if coords[0] < coords[2] and coords[1] < coords[3] else None


def rapid_row(result, width, height):
    """Decode RapidOCR's optional CTC character evidence without guessing scores."""
    corners, raw, score, *detail = result

    def normalize(polygon):
        xs, ys = zip(*polygon)
        return clip_box([float(min(xs)) * 1000 / width, float(min(ys)) * 1000 / height,
                         float(max(xs)) * 1000 / width, float(max(ys)) * 1000 / height])

    box = normalize(corners)
    text = raw.strip()
    if not text or not box or not math.isfinite(score):
        return None
    row = dict(text=text, confidence=float(score), box=box)
    if len(detail) != 3:
        return row
    polygons, symbols, scores = detail
    if len(scores) != len(raw):
        return row
    aligned = len(polygons) == len(raw) and ''.join(symbols) == raw
    start = len(raw) - len(raw.lstrip())
    chars = []
    for index, char in enumerate(text):
        pos = start + index
        if not 0 <= scores[pos] <= 1:
            continue
        rect = normalize(polygons[pos]) if aligned and polygons[pos] else None
        chars.append(Character(index=index, text=char, confidence=round(float(scores[pos]), 6), box=rect))
    if chars:
        row['characters'] = chars
    return row


def native_rows(page, lines):
    matrix = page.rotation_matrix * fitz.Matrix(1000 / page.rect.width, 1000 / page.rect.height)
    return [dict(text=text, box=list(box * matrix), engine='pdf') for text, _, box in lines]


def _owner(box, text, blocks):
    """A box is evidence for location, never permission to overwrite a block."""
    x, y, right, bottom = box
    area = (right - x) * (bottom - y)
    best = None
    score = 0
    for block in blocks:
        a, b, c, d = block['box']
        width, height = min(right, c) - max(x, a), min(bottom, d) - max(y, b)
        if width <= 0 or height <= 0 or width * height < area * .45:
            continue
        rank = width * height / area + area / max(area, (c - a) * (d - b)) * .1
        if text and text in block['text']:
            rank += 2
        if rank > score:
            best, score = block['id'], rank
    return best


def page_snapshot(page, blocks, inline, warnings, rows):
    from .ocr import LOW_CONFIDENCE, SUSPICIOUS_RE

    number = page.number + 1
    lines: list[Line] = []
    for index, row in enumerate(rows):
        box = clip_box(row.get('box'))
        if not box or not row.get('text'):
            continue
        text = row['text']
        original = row.get('original_text', text)
        confidence = row.get('confidence')
        if type(confidence) not in (int, float) or not 0 <= confidence <= 1:
            confidence = None
        flags = list(row.get('flags', ()))
        if confidence is not None and confidence < LOW_CONFIDENCE:
            flags.append('low_confidence')
        if SUSPICIOUS_RE.search(text):
            flags.append('suspicious')
        characters = row.get('characters', [])
        if any(ch['confidence'] < CHARACTER_THRESHOLD and ch['text'].strip() for ch in characters):
            flags.append('low_character')
        owner = None if 'weak_detection' in flags else _owner(box, text, blocks)
        line = Line(id=f'p{number}-l{index + 1}', box=box, block_id=owner, text=text,
                    original_text=original, engine=row.get('engine', 'rapidocr'),
                    confidence=confidence, flags=list(dict.fromkeys(flags)))
        if characters:
            line['characters'] = characters
        if row.get('candidate'):
            line['candidate'] = row['candidate']
            line['candidate_engine'] = row.get('candidate_engine', '')
        lines.append(line)
    return dict(schema=PAGE_SCHEMA, page=number, blocks=blocks, lines=lines, inline=inline,
                geometry=dict(width=page.rect.width, height=page.rect.height,
                              rotation=page.rotation, units='display-1000'), warnings=list(warnings))
