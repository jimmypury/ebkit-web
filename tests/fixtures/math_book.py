"""从已知表达式生成无公式文字层的独立样页，供模型回读及浏览器回归。"""
from __future__ import annotations

import fitz


EXAMPLES = [
    ('第一章 质量与能量', '静止能量等于质量与真空光速平方的乘积。',
     r'E=mc^2', '指数 2 只作用于光速。', 150),
    ('第二章 二次方程', '二次项系数不为零时，可以用求根公式表示两个根。',
     r'x=\frac{-b\pm\sqrt{b^2-4ac}}{2a}', '根号内的减号与根号前的正负号各有不同含义。', 348),
    ('第三章 定积分', '在零到一之间对平方函数积分，可得到曲线下的面积。',
     r'\int_0^1 x^2\,dx=\frac{1}{3}', '下限为零，上限为一，积分变量为 x。', 215),
    ('第四章 等差数列', '把前 n 个正整数依次相加，也可以首尾配对求和。',
     r'\sum_{i=1}^n i=\frac{n(n+1)}{2}', '下标指定起始项，上标指定结束项。', 245),
]


def math_book(path):
    import ziamath as zm

    old = zm.config.svg2
    zm.config.svg2 = False
    try:
        with fitz.open() as doc:
            for n, (title, line, formula, note, width) in enumerate(EXAMPLES, 1):
                page = doc.new_page(width=500, height=480)
                page.insert_text((44, 45), f'MATH NOTES     /     {n:02d}', color=(.11, .45, .36), fontsize=11)
                page.insert_text((44, 97), title, fontname='china-s', fontsize=24, color=(.07, .23, .20))
                page.insert_text((44, 149), line, fontname='china-s', fontsize=14)
                with fitz.open(stream=zm.Latex(formula, size=40).svg().encode(), filetype='svg') as svg:
                    pix = svg[0].get_pixmap(matrix=fitz.Matrix(4, 4))
                    height = width * pix.height / pix.width
                    box = fitz.Rect(250 - width/2, 244 - height/2, 250 + width/2, 244 + height/2)
                    page.insert_image(box, stream=pix.tobytes('png'))
                page.insert_text((44, 365), note, fontname='china-s', fontsize=14)
                page.draw_line((44, 417), (456, 417), width=.6, color=(.7, .8, .75))
                page.insert_text((44, 442), '数学札记', fontname='china-s', fontsize=11, color=(.12, .38, .32))
            doc.set_toc([[1, e[0], n] for n, e in enumerate(EXAMPLES, 1)])
            doc.set_metadata({'title':'数学札记', 'author':'ebkit'})
            doc.save(path, deflate=True)
    finally:
        zm.config.svg2 = old
