"""Render the AI Dev Team app icon (master + a small-size variant).

One-shot generator: `uv run --with pillow python make_icon.py <outdir>`.

Design notes (v10.50 icon review):
- Node colours are the app's own role tokens (ui.css dark theme):
  manager #F5C86E, developer #7AA2FF, reviewer #CBB6FF. The Dock icon and the
  window content are the same palette.
- Links are tinted from the role they leave into the role they arrive at, mixed
  toward a cool light so the stroke never turns muddy grey on the dark plate.
- The mark is optically centred (its bounding box, not the triangle centroid),
  fills ~81% of the plate, and the strokes are thick enough to survive 32px.
"""
from PIL import Image, ImageChops, ImageDraw

SS = 4                      # supersample factor for clean edges
NEUTRAL = (194, 203, 217)   # #C2CBD9 - the cool light links mix toward


def lerp(a, b, t):
    return tuple(round(a[i] + (b[i] - a[i]) * t) for i in range(3))


def hexc(h):
    h = h.lstrip("#")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


def tint(rgb, amount=0.42):
    """Role colour pulled toward the cool light: bright enough for a dark plate."""
    return lerp(rgb, NEUTRAL, amount)


def gradient(size, top, bottom):
    img = Image.new("RGB", (size, size))
    for y in range(size):
        img.paste(lerp(top, bottom, y / max(size - 1, 1)), (0, y, size, y + 1))
    return img


def alpha_ramp(size, top_a, bottom_a):
    img = Image.new("L", (size, size))
    for y in range(size):
        img.paste(round(top_a + (bottom_a - top_a) * (y / max(size - 1, 1))),
                  (0, y, size, y + 1))
    return img


def plate(size, box, radius, top_rgb, bot_rgb, edge_top, edge_bot):
    """Rounded-rect plate inset from the canvas (macOS keeps ~10% padding so the
    system can scale it): vertical gradient + inner hairline, bright at the top."""
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    rect = [box, box, size - 1 - box, size - 1 - box]
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).rounded_rectangle(rect, radius=radius, fill=255)
    img.paste(gradient(size, top_rgb, bot_rgb).convert("RGBA"), (0, 0), mask)
    if edge_top or edge_bot:
        w = max(size // 500, 2)
        hi = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        ImageDraw.Draw(hi).rounded_rectangle([box + w, box + w, size - 1 - box - w, size - 1 - box - w],
                                             radius=max(radius - w, 1),
                                             outline=(255, 255, 255, 255), width=w)
        hi.putalpha(ImageChops.multiply(hi.split()[3], alpha_ramp(size, edge_top, edge_bot)))
        img.alpha_composite(hi)
    return img


def flow(draw, p0, p1, c0, c1, width):
    dx, dy = p1[0] - p0[0], p1[1] - p0[1]
    steps = max(int(((dx * dx + dy * dy) ** 0.5) / (width * 0.05)), 32)
    r = width / 2
    for i in range(steps + 1):
        t = i / steps
        c = lerp(c0, c1, t)
        x, y = p0[0] + dx * t, p0[1] + dy * t
        draw.ellipse([x - r, y - r, x + r, y + r], fill=c + (255,))


def render(spec, path, out_size):
    size = spec["size"] * SS
    r = lambda v: v * SS
    img = plate(size, r(spec["plate_inset"]), r(spec["plate_r"]),
                hexc(spec["plate_top"]), hexc(spec["plate_bot"]),
                spec["edge_top"], spec["edge_bot"])
    layer = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    cx, cy, R = r(spec["cx"]), r(spec["cy"]), r(spec["R"])
    node_r, link_w = r(spec["node_r"]), r(spec["link"])
    cols = {k: hexc(v) for k, v in spec["colors"].items()}
    pts = {"manager": (cx, cy - R),
           "developer": (cx - R * 0.866, cy + R * 0.5),
           "reviewer": (cx + R * 0.866, cy + R * 0.5)}
    mix = spec.get("link_mix", 0.42)
    for a, b in (("manager", "developer"), ("developer", "reviewer"), ("reviewer", "manager")):
        flow(d, pts[a], pts[b], tint(cols[a], mix), tint(cols[b], mix), link_w)
    for name, (x, y) in pts.items():
        d.ellipse([x - node_r, y - node_r, x + node_r, y + node_r], fill=cols[name] + (255,))
    img.alpha_composite(layer)
    img.resize((out_size, out_size), Image.LANCZOS).save(path)
    print("wrote", path)


MASTER = dict(size=1024, plate_inset=100, plate_r=185, plate_top="#313339", plate_bot="#1A1B1F",
              edge_top=58, edge_bot=8, cx=512, cy=576, R=246, node_r=120, link=46,
              colors={"manager": "#F5C86E", "developer": "#7AA2FF", "reviewer": "#CBB6FF"})
# 16/32px: bigger nodes, much thicker links, no sub-pixel highlight.
SMALL = dict(MASTER, plate_inset=88, plate_r=190, edge_top=0, edge_bot=0, cx=512, cy=568,
             R=230, node_r=150, link=100, link_mix=0.30)

if __name__ == "__main__":
    import sys
    out = (sys.argv[1] if len(sys.argv) > 1 else ".").rstrip("/")
    render(MASTER, f"{out}/icon.png", 1024)
    render(SMALL, f"{out}/icon-small.png", 512)
