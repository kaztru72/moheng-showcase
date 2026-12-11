# -*- coding: utf-8 -*-
"""素材索引產線 v1.0（2026-11-23）——掃工作區圖檔算 dHash 指紋，供對位標註器辨識來源。

用途：跑一次建索引；素材有增減再跑一次即可。
輸出：本資料夾的「素材索引.js」（對位標註器開頁自動載入）。
原理：每張圖壓成 9×8 灰階做差值指紋（dHash）——縮放無關、裁切敏感；
      工具端載入任何圖都算同款指紋比對，漢明距離 ≤8 判同一張。
"""
import json
import os
import sys

from PIL import Image

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))   # 工作區根
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "素材索引.js")
掃描根 = [os.path.join(ROOT, "遊戲"), os.path.join(ROOT, "素材庫"), os.path.join(ROOT, "文件")]
略過夾 = {"__pycache__", "封存", "build", "dist", "_internal", "node_modules", ".git", "LF2"}
上限MB = 3
副檔名 = (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif")


def dhash(img):
    rgba = img.convert("RGBA")
    base = Image.new("RGBA", rgba.size, (0, 0, 0, 255))   # 透明處壓黑——與瀏覽器端畫布行為一致
    base.alpha_composite(rgba)
    g = base.convert("L").resize((9, 8), Image.LANCZOS)
    px = list(g.getdata())
    bits = 0
    for r in range(8):
        for c in range(8):
            bits = (bits << 1) | (1 if px[r * 9 + c] > px[r * 9 + c + 1] else 0)
    return "%016x" % bits


rows = []
for 根 in 掃描根:
    for dp, dn, fn in os.walk(根):
        dn[:] = [d for d in dn if d not in 略過夾]
        for f in fn:
            if not f.lower().endswith(副檔名):
                continue
            full = os.path.join(dp, f)
            try:
                if os.path.getsize(full) > 上限MB * 1024 * 1024:
                    continue
                with Image.open(full) as im:
                    w, h = im.size
                    if w < 8 or h < 8:
                        continue
                    rows.append({"p": os.path.relpath(full, ROOT), "w": w, "h": h, "h8": dhash(im)})
            except Exception:
                pass
            if len(rows) >= 4000:
                break

js = "const 素材索引 = " + json.dumps(rows, ensure_ascii=False) + ";"
with open(OUT, "w", encoding="utf-8") as f:
    f.write(js)
print("索引完成：", len(rows), "張 →", os.path.basename(OUT))
