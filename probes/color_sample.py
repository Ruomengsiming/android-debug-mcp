"""对 color_test.py 产出的两设备 PNG 做定量颜色采样。

对每张 PNG 同时用两种解释：
  rgbx（工具当前默认，内存序 R,G,B,X）——直接读图；
  bgrx（旧错误假设，内存序 B,G,R,X）——把 R/B 互换（bgrx→RGB == rgbx→RGB 的 R↔B）。
做法：全图找高饱和像素（max-min>60），按行聚成图标簇，输出每簇的中心、平均色、以及
该簇按“蓝/红/绿/紫/灰”的归类，用来判定哪一解释与真机（蓝 WLAN、红 清除数据）一致。
"""
import sys
from pathlib import Path

from PIL import Image

OUT = Path(__file__).resolve().parent
FILES = {
    "MIX4": OUT / "color_mix4.png",
    "15Ultra": OUT / "color_15ultra.png",
}
SAT = 60  # 饱和度阈值


def clusters(pix, w, h, swap):
    """返回 [(y0,y1,avg_rgb), ...] 按 y 排序；swap=True 表示按 bgrx 解释（R↔B）。"""
    rows = {}
    for y in range(h):
        for x in range(0, w, 2):  # 隔列采样省时
            r, g, b = pix[x, y][:3]
            if swap:
                r, b = b, r
            if max(r, g, b) - min(r, g, b) > SAT:
                rows.setdefault(y, []).append((r, g, b))
    # 把连续的行聚成簇（行间隙 > 40 视为不同图标）
    ys = sorted(rows)
    groups = []
    cur = []
    for y in ys:
        if cur and y - cur[-1] > 40:
            groups.append(cur)
            cur = []
        cur.append(y)
    if cur:
        groups.append(cur)
    out = []
    for g in groups:
        y0, y1 = g[0], g[-1]
        px = [p for y in g for p in rows[y]]
        n = len(px)
        avg = tuple(round(sum(c[i] for c in px) / n) for i in range(3))
        out.append((y0, y1, avg, n))
    return out


def classify(avg):
    r, g, b = avg
    if b > r + 40 and b > g + 40:
        return "BLUE"
    if r > b + 40 and r > g + 40:
        return "RED"
    if g > r + 30 and g > b + 30:
        return "GREEN"
    if r > 90 and b > 140 and abs(r - b) < 60 and g < min(r, b) - 40:
        return "PURPLE"
    return "GRAY"


for name, path in FILES.items():
    im = Image.open(path).convert("RGB")
    w, h = im.size
    print(f"\n===== {name}  {w}x{h} =====")
    pix = im.load()
    for label, swap in (("rgbx(新默认)", False), ("bgrx(旧假设)", True)):
        print(f"  --- 解释 {label} ---")
        for y0, y1, avg, n in clusters(pix, w, h, swap):
            yc = (y0 + y1) // 2
            print(f"    y~{yc:5d} h={y1-y0:3d} n={n:5d} avg={avg}  -> {classify(avg)}")
