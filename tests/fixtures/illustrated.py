"""可复现的原创图文样本，分别提供可选文字与纯图输入。"""
import math
import zipfile

import fitz


def illustrated_book(folder):
    pdf = folder / '河流笔记.pdf'
    scans = folder / '河流笔记-扫描.zip'
    ink, teal, gold = (.08, .19, .22), (.06, .39, .39), (.88, .49, .18)

    def line(x, y, value, size=15, color=ink, font='china-s'):
        page.insert_text((x, y), value, fontname=font, fontsize=size, color=color)

    def paragraph(y, *lines):
        for index, text in enumerate(lines):
            line(48, y + index*23, text)

    with fitz.open() as book:
        page = book.new_page(width=560, height=760)
        line(48, 70, '第一章 河道的形状', 26, teal)
        paragraph(122, '从桥上看，一条河像是平铺在地面上的带子。如果能沿着桥面',
                  '把河道切开，就会发现水下的形状并不对称。石滩一侧的水比较',
                  '浅，靠近外岸的地方则深得多。')
        with fitz.open() as art:
            canvas = art.new_page(width=460, height=190)
            canvas.draw_rect(canvas.rect, color=None, fill=(.90, .95, .93))
            canvas.draw_circle((380, 45), 24, color=None, fill=(.96, .68, .34))
            bed = [(x, 42 + 105*math.sin(x/460*math.pi)**1.25 + 24*math.sin(x/460*math.pi*2))
                   for x in range(0, 461, 2)]
            canvas.draw_rect((0, 77, 460, 190), color=None, fill=(.18, .56, .64))
            canvas.draw_polyline([*bed, (460, 190), (0, 190)], color=None, fill=(.17, .34, .30), closePath=True)
            for x in (70, 150, 230, 310, 390):
                y = bed[x//2][1]
                canvas.draw_line((x, 77), (x, y), color=(1, 1, 1), width=1.1)
                canvas.draw_circle((x, 77), 3, color=None, fill=gold)
            page.insert_image((48, 198, 508, 388), stream=canvas.get_pixmap(matrix=fitz.Matrix(3, 3)).tobytes())
        line(91, 418, '图 1  河床横断面与五个测深位置', 13, teal)
        paragraph(472, '橙色圆点表示测量位置。每条白线从水面延伸到河床，线段的',
                  '长度代表这一处的水深。若只在河道中央测量，就可能漏掉最深',
                  '的位置。为了看清水下的起伏，我们需要沿着横断面多测几次。')
        line(48, 590, 'A single measurement cannot describe the shape of a river.', 15, ink, 'tiro')
        line(48, 612, 'Observations taken across the channel reveal how the depth', 15, ink, 'tiro')
        line(48, 634, 'changes from one bank to the other.', 15, ink, 'tiro')

        page = book.new_page(width=560, height=760)
        line(48, 70, '第二章 平均流速', 26, teal)
        paragraph(120, '在水流平稳的直河段，用两根标杆标出相隔十二米的距离。',
                  '记录浮标从上游经过两个标杆所需的时间，再计算平均流速。')
        line(48, 192, '表 1  浮标观测记录', 13, teal)
        rows = [('测量次数', '距离（米）', '时间（秒）'), ('第一次', '12', '15'),
                ('第二次', '12', '16'), ('第三次', '12', '14')]
        for x in (48, 202, 356, 510):
            page.draw_line((x, 212), (x, 372), color=teal, width=1)
        for y in range(212, 373, 40):
            page.draw_line((48, y), (510, y), color=teal, width=1)
        for i, row in enumerate(rows):
            for j, cell in enumerate(row):
                line(68+j*154, 237+i*40, cell, 14, ink, 'helv' if cell.isdigit() else 'china-s')
        paragraph(425, '把浮标经过的距离除以所用时间，就得到这段水面的平均流速。')
        line(154, 498, 'v  =', 24, ink, 'tiit')
        line(215, 476, '12 m', 19, ink, 'tiro')
        page.draw_line((204, 486), (268, 486), color=ink, width=1.6)
        line(217, 509, '15 s', 19, ink, 'tiro')
        line(283, 498, '=  0.8 m/s', 24, ink, 'tiro')
        paragraph(570, '第一次观测得到的结果是每秒零点八米。三次观测花费的时间',
                  '并不相同，这可能和浮标经过的位置、风向或读数时刻有关。')
        line(48, 654, 'The cross-sectional area is measured in m', 15, ink, 'tiro')
        end = 48 + fitz.get_text_length('The cross-sectional area is measured in m', fontname='tiro', fontsize=15)
        line(end, 648, '2', 10, ink, 'tiro')
        line(end + 6, 654, '.', 15, ink, 'tiro')
        book.set_toc([[1, '第一章 河道的形状', 1], [1, '第二章 平均流速', 2]])
        book.save(pdf, deflate=True)
        with zipfile.ZipFile(scans, 'w') as z:
            for i, page in enumerate(book, 1):
                z.writestr(f'{i}.png', page.get_pixmap(matrix=fitz.Matrix(3, 3)).tobytes())
    return pdf, scans
