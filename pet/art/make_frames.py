"""把 art/src 里的单张像素小人做成 4 帧横排精灵表，输出到 Resources/<名字>.png。

帧顺序：0 正常、1 呼吸（上半身下沉 1 格）、2 眨眼、3 呼吸+眨眼。
需要 Pillow（只在换图时跑一次，桌宠运行时不需要）：
  python3 -m venv /tmp/petvenv && /tmp/petvenv/bin/pip install pillow
  /tmp/petvenv/bin/python make_frames.py
"""
from pathlib import Path

from PIL import Image

HERE = Path(__file__).resolve().parent
SRC, OUT = HERE / "src", HERE.parent / "Resources"

# 每个角色：眼睛 [(x0, y0, x1, y1, 闭眼线所在行)]、肤色取样点、呼吸时下沉的分界行（胸口）
CHARS = {
    "gemini": {"eyes": [(50, 65, 68, 79, 76), (87, 64, 104, 79, 75)], "skin": (78, 79), "waist": 120},
    "claude": {"eyes": [(60, 53, 78, 68, 64), (98, 52, 114, 66, 62)], "skin": (88, 62), "waist": 120},
    "codex": {"eyes": [(53, 55, 74, 69, 64), (93, 55, 113, 69, 64)], "skin": (80, 64), "waist": 112},
}


def darkest(img, box):
    x0, y0, x1, y1 = box
    px = [img.getpixel((x, y)) for x in range(x0, x1 + 1) for y in range(y0, y1 + 1)]
    return min(px, key=lambda p: p[0] + p[1] + p[2])


def blink(img, spec):
    """把眼睛涂成肤色，再画一条两格粗、两头上翘的闭眼弧线。"""
    out = img.copy()
    if not spec["eyes"]:
        return out
    skin = img.getpixel(spec["skin"])
    for x0, y0, x1, y1, lid in spec["eyes"]:
        lash = darkest(img, (x0, y0, x1, y1))
        for y in range(y0, y1 + 1):
            for x in range(x0, x1 + 1):
                out.putpixel((x, y), skin)
        span = x1 - x0
        for x in range(x0 + 1, x1):
            t = (x - x0) / span
            lift = 2 if t < 0.12 or t > 0.88 else 1 if t < 0.25 or t > 0.75 else 0
            for dy in (0, 1):
                out.putpixel((x, lid - lift + dy), lash)
    return out


def breathe(img, spec):
    """胸口以上整体下移 1 格，下面不动。"""
    w, h = img.size
    waist = min(spec["waist"], h - 1)
    out = img.copy()
    top = img.crop((0, 0, w, waist))
    out.paste(Image.new("RGBA", (w, 1), (0, 0, 0, 0)), (0, 0))
    out.paste(top, (0, 1))
    return out


def trim(img):
    box = img.getbbox()
    return img.crop(box) if box else img


def main():
    OUT.mkdir(exist_ok=True)
    for name, spec in CHARS.items():
        img = Image.open(SRC / f"{name}.png").convert("RGBA")
        frames = [img, breathe(img, spec), blink(img, spec), breathe(blink(img, spec), spec)]
        w, h = img.size
        sheet = Image.new("RGBA", (w * 4, h), (0, 0, 0, 0))
        for i, f in enumerate(frames):
            sheet.paste(f, (i * w, 0))
        sheet.save(OUT / f"{name}.png")
        print(name, "帧尺寸", w, "x", h)


if __name__ == "__main__":
    main()
