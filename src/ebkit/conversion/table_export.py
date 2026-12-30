"""Export validated grid text as literal data, including OCR strings resembling formulas."""
from __future__ import annotations

import csv
import io
from html import escape

MIME = {
    'csv': 'text/csv',
    'html': 'text/html',
    'xlsx': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
}


def placed_cells(rows, columns):
    """Yield the leading grid position of each cell in a validated compact table."""
    bottom = [0] * columns
    for r, row in enumerate(rows):
        col = 0
        for cell in row:
            while bottom[col] > r:
                col += 1
            for c in range(col, col + cell['colspan']):
                bottom[c] = r + cell['rowspan']
            yield r, col, cell
            col += cell['colspan']


def _csv(rows, grid):
    columns = len(grid['x']) - 1
    matrix = [[''] * columns for _ in rows]
    for r, c, cell in placed_cells(rows, columns):
        text = cell['text']
        if text.lstrip().startswith(('=', '+', '-', '@', '＝', '＋', '－', '＠')) or text.startswith(('\t', '\n', '\r')):
            text = "'" + text
        matrix[r][c] = text
    stream = io.StringIO(newline='')
    csv.writer(stream).writerows(matrix)
    return stream.getvalue().encode('utf-8-sig')


def _html(rows, grid):
    parts = ['<!doctype html><html lang="zh-CN"><meta charset="utf-8"><title>校订表格</title>',
             '<style>table{border-collapse:collapse}td,th{border:1px solid #80958d;padding:6px 12px;',
             'white-space:pre-wrap}th{background:#e5f4ec}</style><body><table>']
    for r, row in enumerate(rows):
        tag = 'th' if r < grid['header_rows'] else 'td'
        parts.append('<tr>')
        for cell in row:
            parts.append(f'<{tag} rowspan="{cell["rowspan"]}" colspan="{cell["colspan"]}">'
                         f'{escape(cell["text"])}</{tag}>')
        parts.append('</tr>')
    return ''.join([*parts, '</table></body></html>']).encode()


def _excel(rows, grid):
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = '校订表格'
    x = grid['x']
    for i, (left, right) in enumerate(zip(x, x[1:]), 1):
        sheet.column_dimensions[get_column_letter(i)].width = min(60, max(10, (right - left) / 7))
    if 0 < grid['header_rows'] < len(rows):
        sheet.freeze_panes = f"A{grid['header_rows'] + 1}"
    edge = Side(style='thin', color='BBCFC7')
    border = Border(left=edge, top=edge, bottom=edge, right=edge)
    for r, c, cell in placed_cells(rows, len(x) - 1):
        value = sheet.cell(r + 1, c + 1)
        value.value = cell['text']
        value.data_type = 's'
        value.number_format = '@'
        value.alignment = Alignment(wrap_text=True, vertical='center')
        value.border = border
        if r < grid['header_rows']:
            value.font = Font(bold=True, color='125A48')
            value.fill = PatternFill('solid', fgColor='E5F4EC')
        if cell['colspan'] > 1 or cell['rowspan'] > 1:
            sheet.merge_cells(start_row=r + 1, start_column=c + 1,
                              end_row=r + cell['rowspan'], end_column=c + cell['colspan'])
    output = io.BytesIO()
    workbook.save(output)
    return output.getvalue()


def export_table(rows, grid, fmt):
    from .table_grid import validate_table

    data = validate_table(rows, grid)
    if not isinstance(fmt, str) or fmt not in MIME:
        raise ValueError('请选择 XLSX、CSV 或 HTML 格式')
    writer = {'xlsx': _excel, 'csv': _csv, 'html': _html}[fmt]
    return writer(data['rows'], data['grid'])
