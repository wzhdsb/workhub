#!/usr/bin/env python3
"""Generate WorkHub app icon (workhub.ico + favicon.png) using 1024x1024 supersampling."""
from pathlib import Path
from PIL import Image, ImageChops, ImageDraw, ImageFilter

HERE = Path(__file__).resolve().parent
SIZE = 1024


def lerp_color(c1, c2, t: float):
    return tuple(int(c1[i] + (c2[i] - c1[i]) * t) for i in range(len(c1)))


def draw_squircle_mask(size: int, radius: int, pad: int = 36) -> Image.Image:
    mask = Image.new("L", (size, size), 0)
    d = ImageDraw.Draw(mask)
    d.rounded_rectangle([pad, pad, size - pad, size - pad], radius=radius, fill=255)
    return mask


def build_base_icon() -> Image.Image:
    # 1. Diagonal gradient background: deep indigo -> indigo -> cobalt -> cyan hint
    base = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    grad = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 255))
    px = grad.load()

    c_tl = (30, 27, 75)     # #1e1b4b
    c_mid1 = (55, 48, 163)  # #3730a3
    c_mid2 = (37, 99, 235)  # #2563eb
    c_br = (6, 182, 212)    # #06b6d4

    for y in range(SIZE):
        ny = y / (SIZE - 1)
        for x in range(SIZE):
            nx = x / (SIZE - 1)
            t = 0.56 * nx + 0.44 * ny
            if t < 0.36:
                col = lerp_color(c_tl, c_mid1, t / 0.36)
            elif t < 0.74:
                col = lerp_color(c_mid1, c_mid2, (t - 0.36) / 0.38)
            else:
                col = lerp_color(c_mid2, c_br, (t - 0.74) / 0.26)
            px[x, y] = (*col, 255)

    # Soft cyan & violet radial glow accents inside the squircle
    glow = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow)
    gd.ellipse([480, 480, 1140, 1140], fill=(34, 211, 238, 110))
    gd.ellipse([-120, -120, 480, 480], fill=(129, 140, 248, 70))
    glow = glow.filter(ImageFilter.GaussianBlur(130))
    grad = Image.alpha_composite(grad, glow)

    # Top subtle specular highlight
    shine = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    sd = ImageDraw.Draw(shine)
    sd.ellipse([120, -140, 904, 380], fill=(255, 255, 255, 34))
    shine = shine.filter(ImageFilter.GaussianBlur(55))
    grad = Image.alpha_composite(grad, shine)

    # Clip to squircle with subtle outer drop-edge and crisp glass inner stroke
    pad = 44
    radius = 228
    mask = draw_squircle_mask(SIZE, radius=radius, pad=pad)
    grad.putalpha(mask)
    base = Image.alpha_composite(base, grad)

    # Glass inner rim
    rim = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    rd = ImageDraw.Draw(rim)
    rd.rounded_rectangle(
        [pad + 6, pad + 6, SIZE - pad - 6, SIZE - pad - 6],
        radius=radius - 6,
        outline=(255, 255, 255, 90),
        width=10,
    )
    rim_mask = draw_squircle_mask(SIZE, radius=radius, pad=pad)
    rim.putalpha(ImageChops.multiply(rim.split()[3], rim_mask))
    base = Image.alpha_composite(base, rim)

    # 2. Center geometric W / Workflow Nexus mark
    # Nodes of the W nexus (carefully tuned for both 256px and 16px legibility)
    p_tl = (232, 336)
    p_bl = (376, 688)
    p_mid = (512, 434)
    p_br = (648, 688)
    p_tr = (792, 336)

    # Soft glow behind W
    mark_glow = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    mgd = ImageDraw.Draw(mark_glow)
    mgd.line([p_tl, p_bl, p_mid, p_br, p_tr], fill=(103, 232, 249, 135), width=116, joint="curve")
    mark_glow = mark_glow.filter(ImageFilter.GaussianBlur(36))
    base = Image.alpha_composite(base, mark_glow)

    # Crisp white W strokes with rounded caps
    mark = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    md = ImageDraw.Draw(mark)
    stroke_w = 88

    def draw_capsule_line(a, b, color, width):
        md.line([a, b], fill=color, width=width)
        r = width // 2
        md.ellipse([a[0] - r, a[1] - r, a[0] + r, a[1] + r], fill=color)
        md.ellipse([b[0] - r, b[1] - r, b[0] + r, b[1] + r], fill=color)

    draw_capsule_line(p_tl, p_bl, (255, 255, 255, 250), stroke_w)
    draw_capsule_line(p_bl, p_mid, (224, 242, 254, 248), stroke_w)
    draw_capsule_line(p_mid, p_br, (224, 242, 254, 248), stroke_w)
    draw_capsule_line(p_br, p_tr, (255, 255, 255, 250), stroke_w)

    # Nexus node accents (top-center hub & outer cyan energy dots)
    r_outer = 66
    r_inner = 34
    for pt, outer_col, inner_col in [
        (p_mid, (34, 211, 238, 255), (255, 255, 255, 255)),
        (p_tl, (255, 255, 255, 255), (56, 189, 248, 255)),
        (p_tr, (255, 255, 255, 255), (34, 211, 238, 255)),
    ]:
        md.ellipse([pt[0] - r_outer, pt[1] - r_outer, pt[0] + r_outer, pt[1] + r_outer], fill=outer_col)
        md.ellipse([pt[0] - r_inner, pt[1] - r_inner, pt[0] + r_inner, pt[1] + r_inner], fill=inner_col)

    base = Image.alpha_composite(base, mark)
    return base


def main():
    img = build_base_icon()
    ico_path = HERE / "workhub.ico"
    png_path = HERE / "favicon.png"

    sizes = [(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)]
    img.save(ico_path, format="ICO", sizes=sizes)
    fav = img.resize((128, 128), Image.Resampling.LANCZOS)
    fav.save(png_path, format="PNG")
    print(f"Generated {ico_path} and {png_path}")


if __name__ == "__main__":
    main()
