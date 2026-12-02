# VM14 复核（QA 独立复算）——裁决锚点：docs/面板设计-20261129.md §8 第 434 行
#   「VM14『彩色像素占比 ≤3%』读法定案（2026-11-30，设计师一票）」，§2 第 76 行摘要指引。
#   机械判据如下（与落盘文本一致）：
#   着色像素 = HSV(S>0.30 且 V>0.18)；色相分桶：
#   红 340–25° / 琥珀 30–62° / 绿 118–168° / 蓝 195–238° = 语义；其余 = 装饰
#   判定：装饰 ≤3%（预算）；语义（含 tint 底）全图 ≤6%（反向护栏）
#   注：ClearType 亚像素描边（同字形暖/冷窄带）未做逐像素剔除——方向性影响见报告
# 用法: python3 vm14_recheck.py <img> [<img> ...]
import sys
import numpy as np
from PIL import Image

SEMANTIC_RANGES = [(340, 360), (0, 25), (30, 62), (118, 168), (195, 238)]


def rgb_to_hsv_arrays(arr):
    r = arr[:, :, 0] / 255.0
    g = arr[:, :, 1] / 255.0
    b = arr[:, :, 2] / 255.0
    maxc = np.max(arr, axis=2) / 255.0
    minc = np.min(arr, axis=2) / 255.0
    v = maxc
    delta = maxc - minc
    s = np.where(maxc > 0, delta / np.maximum(maxc, 1e-9), 0.0)
    h = np.zeros_like(maxc)
    mask = delta > 0
    rc = np.where(mask, (maxc - r) / np.maximum(delta, 1e-9), 0)
    gc = np.where(mask, (maxc - g) / np.maximum(delta, 1e-9), 0)
    bc = np.where(mask, (maxc - b) / np.maximum(delta, 1e-9), 0)
    h = np.where((maxc == r) & mask, bc - gc, h)
    h = np.where((maxc == g) & mask, 2.0 + rc - bc, h)
    h = np.where((maxc == b) & mask, 4.0 + gc - rc, h)
    h = (h / 6.0) % 1.0
    return h * 360.0, s, v


def is_semantic(h_deg):
    m = np.zeros_like(h_deg, dtype=bool)
    for lo, hi in SEMANTIC_RANGES:
        if lo <= hi:
            m |= (h_deg >= lo) & (h_deg <= hi)
        else:
            m |= (h_deg >= lo) | (h_deg <= hi)
    return m


def main(paths):
    print("img | total px | 装饰% | 语义% | 判定(装饰<=3,语义<=6)")
    for p in paths:
        im = Image.open(p).convert("RGB")
        arr = np.asarray(im)
        h, s, v = rgb_to_hsv_arrays(arr)
        colored = (s > 0.30) & (v > 0.18)
        sem = colored & is_semantic(h)
        dec = colored & ~is_semantic(h)
        total = arr.shape[0] * arr.shape[1]
        d_pct = dec.sum() / total * 100
        s_pct = sem.sum() / total * 100
        ok = "PASS" if (d_pct <= 3.0 and s_pct <= 6.0) else "FAIL"
        print(f"{p} | {total} | {d_pct:.2f} | {s_pct:.2f} | {ok}")


if __name__ == "__main__":
    main(sys.argv[1:])
