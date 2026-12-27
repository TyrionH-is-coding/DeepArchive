from bisect import bisect_right
from collections import defaultdict
from itertools import groupby

from PIL import Image, ImageFilter


def grid(im):
    im = im.point(lambda p: 0 if p < 145 else 255)

    def bars(a, thr):
        return [
            round(sum(g) / len(g))
            for grp, gg in groupby(range(len(a)), key=lambda i: a[i] < thr)
            if (g := list(gg)) and grp
        ]

    y = bars(list(im.resize((1, im.height), Image.Resampling.BOX).tobytes()), 200)
    if len(y) < 3:
        return [], []
    area = im.crop((0, y[0], im.width, y[-1])).filter(ImageFilter.MinFilter(5))
    x = bars(list(area.resize((im.width, 1), Image.Resampling.BOX).tobytes()), 24)
    return x, y


def scan_table(im, boxes):
    x, y = grid(im)
    if not (3 <= len(x) <= 60 and 3 <= len(y) <= 200):
        return None
    cells = defaultdict(list)
    label = []
    for word in boxes.splitlines():
        if len(word.split(" ", 2)) < 3:
            continue
        a, b, value = word.split(" ", 2)
        a, b = int(a), int(b)
        col, row = bisect_right(x, a) - 1, bisect_right(y, b) - 1
        if row < 0:
            label.append(value)
        if 0 <= row < len(y) - 1 and 0 <= col < len(x) - 1:
            cells[row, col].append((b, a, value))
    # 基线会有少量倾斜，以字符中心的横坐标还原单行。
    rows = [
        ["".join(v for _, _, v in sorted(cells[i, j], key=lambda w: w[1])) for j in range(len(x) - 1)]
        for i in range(len(y) - 1)
    ]
    merged = defaultdict(dict)
    for j in range(len(x) - 1):
        start = 1
        for i in range(2, len(y)):
            border = (
                im.crop((x[j] + 4, y[i] - 5, x[j + 1] - 4, y[i] + 6)) if x[j + 1] - x[j] > 10 else None
            )
            if (
                i == len(y) - 1
                or not border
                or min(border.resize((1, border.height), Image.Resampling.BOX).tobytes()) < 192
            ):
                if i - start >= 2:
                    vals = [r[j] for r in rows[start:i] if r[j]]
                    if len(vals) == 1:
                        for n in range(start, i):
                            merged[str(n)][str(j)] = vals[0]
                start = i
    return {"label": "".join(label), "rows": rows, "merged": dict(merged), "x": x, "y": y}
