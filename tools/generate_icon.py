from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw, ImageFont


ROOT = Path(__file__).resolve().parent.parent
ASSETS = ROOT / "assets"
PNG_PATH = ASSETS / "ScheduledPy.png"
ICO_PATH = ASSETS / "ScheduledPy.ico"


def font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = [
        "C:/Windows/Fonts/segoeuib.ttf" if bold else "C:/Windows/Fonts/segoeui.ttf",
        "C:/Windows/Fonts/arialbd.ttf" if bold else "C:/Windows/Fonts/arial.ttf",
    ]
    for candidate in candidates:
        path = Path(candidate)
        if path.exists():
            return ImageFont.truetype(str(path), size=size)
    return ImageFont.load_default()


def draw_icon(size: int) -> Image.Image:
    scale = size / 1024
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    def xy(values: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
        return tuple(round(v * scale) for v in values)

    def p(value: int) -> int:
        return round(value * scale)

    # Base tile.
    draw.rounded_rectangle(
        xy((64, 64, 960, 960)),
        radius=p(220),
        fill=(24, 35, 50, 255),
    )
    draw.rounded_rectangle(
        xy((104, 104, 920, 920)),
        radius=p(180),
        outline=(91, 214, 198, 190),
        width=max(1, p(18)),
    )

    # Soft diagonal accent.
    accent = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    accent_draw = ImageDraw.Draw(accent)
    accent_draw.polygon(
        [(p(150), p(900)), (p(900), p(150)), (p(960), p(610)), (p(610), p(960))],
        fill=(61, 153, 246, 54),
    )
    img.alpha_composite(accent)
    draw = ImageDraw.Draw(img)

    # Clock face.
    draw.ellipse(xy((258, 198, 766, 706)), fill=(238, 252, 250, 255))
    draw.ellipse(xy((298, 238, 726, 666)), fill=(31, 47, 67, 255))
    draw.ellipse(xy((332, 272, 692, 632)), outline=(91, 214, 198, 255), width=max(1, p(22)))
    draw.line((p(512), p(452), p(512), p(332)), fill=(238, 252, 250, 255), width=max(1, p(30)))
    draw.line((p(512), p(452), p(632), p(532)), fill=(61, 153, 246, 255), width=max(1, p(30)))
    draw.ellipse(xy((480, 420, 544, 484)), fill=(255, 209, 102, 255))

    # Code brackets, kept thick for small icon sizes.
    draw.line((p(284), p(760), p(198), p(812), p(284), p(864)), fill=(238, 252, 250, 255), width=max(2, p(36)), joint="curve")
    draw.line((p(740), p(760), p(826), p(812), p(740), p(864)), fill=(238, 252, 250, 255), width=max(2, p(36)), joint="curve")

    text = "Py"
    text_font = font(p(148), bold=True)
    bbox = draw.textbbox((0, 0), text, font=text_font)
    text_w = bbox[2] - bbox[0]
    text_h = bbox[3] - bbox[1]
    draw.text(
        ((size - text_w) / 2, p(742) - bbox[1] + (p(150) - text_h) / 2),
        text,
        font=text_font,
        fill=(255, 209, 102, 255),
    )
    return img


def main() -> None:
    ASSETS.mkdir(parents=True, exist_ok=True)
    preview = draw_icon(1024)
    preview.save(PNG_PATH)
    sizes = [draw_icon(size) for size in (16, 24, 32, 48, 64, 128, 256)]
    sizes[-1].save(ICO_PATH, sizes=[(img.width, img.height) for img in sizes], append_images=sizes[:-1])
    print(f"Wrote {PNG_PATH}")
    print(f"Wrote {ICO_PATH}")


if __name__ == "__main__":
    main()
