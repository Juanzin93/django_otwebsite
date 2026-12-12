#!/usr/bin/env python3
"""
Extracts item icons for the website (32x32 GIFs, same as the existing
static/assets/img/items/<id>.gif files) straight from the game client's
Tibia.dat / Tibia.spr, so the Systems pages show the real in-game sprites.

Re-run this whenever sprites are drawn or replaced:

    python3 tools/extract_item_icons.py 6077-6196          # write those ids
    python3 tools/extract_item_icons.py 5976-6196 --check  # only report what would change
    python3 tools/extract_item_icons.py 5890-5975 --verify # compare against the files already on disk

Then `manage.py collectstatic --noinput` to publish them.

Formats (client 7.72, "classic" .dat with u32 sprite ids and alpha sprites):
  Tibia.dat: 12-byte header (signature u32, item/outfit/effect/missile counts
    u16 each); every thing is a flag stream ending 0xFF followed by a sprite
    block: width, height, [real size byte if either > 1], layers, patternX,
    patternY, patternZ, animation phases, then that many u32 sprite ids.
    Outfits carry a frame-group header before their sprite block.
  Tibia.spr: signature u32, sprite count u32, then one u32 file offset per
    sprite id (1-based); each sprite is 3 colour-key bytes, u16 data size, and
    RLE runs of (u16 transparent pixels, u16 coloured pixels, RGBA * coloured).

Multi-tile items are drawn the way the client draws them: tile (wx, wy) of the
sprite sits at pixel ((w-1-wx)*32, (h-1-wy)*32), i.e. the item's anchor tile
is the bottom-right one. The composite is then scaled down to 32x32.
"""
import argparse
import struct
import sys
from pathlib import Path

from PIL import Image

CLIENT_DIR = Path("/home/retrowar_client/data/things/772")
OUT_DIR = Path(__file__).resolve().parent.parent / "otserver" / "static" / "assets" / "img" / "items"

U16_FLAGS = {0, 9, 8, 25, 28, 32, 29, 251}


def parse_flags(d, pos):
    while True:
        flag = d[pos]
        pos += 1
        if flag == 0xFF:
            return pos
        if flag in U16_FLAGS:
            pos += 2
        elif flag in (24, 21):
            pos += 4
        elif flag == 33:  # market data: category, trade-as, show-as, name, profession, level
            pos += 6
            name_len = struct.unpack_from("<H", d, pos)[0]
            pos += 2 + name_len + 4


def parse_group(d, pos):
    w, h = d[pos], d[pos + 1]
    pos += 2
    if w > 1 or h > 1:
        pos += 1
    layers, px, py, pz, anim = d[pos:pos + 5]
    pos += 5
    count = w * h * layers * px * py * pz * anim
    sprites = struct.unpack_from("<%dI" % count, d, pos)
    return pos + 4 * count, dict(w=w, h=h, layers=layers, px=px, py=py, pz=pz, anim=anim, sprites=sprites)


def load_items(dat_path):
    """Returns {item id: sprite info}, walking the whole file so a layout
    surprise raises instead of silently mis-reading later entries."""
    d = dat_path.read_bytes()
    _sig, n_items, n_outfits, n_effects, n_missiles = struct.unpack_from("<IHHHH", d, 0)
    pos = 12
    items = {}
    for item_id in range(100, n_items + 1):
        pos = parse_flags(d, pos)
        pos, info = parse_group(d, pos)
        items[item_id] = info
    for _ in range(n_outfits):
        pos = parse_flags(d, pos)
        groups = d[pos]
        pos += 1
        for _ in range(groups):
            pos += 1
            pos, _info = parse_group(d, pos)
    for _ in range(n_effects + n_missiles):
        pos = parse_flags(d, pos)
        pos, _info = parse_group(d, pos)
    if pos != len(d):
        raise SystemExit(f"Tibia.dat did not parse to its end ({pos} != {len(d)}); aborting")
    return items


class SpriteFile:
    def __init__(self, path):
        self.data = path.read_bytes()
        _sig, self.count = struct.unpack_from("<II", self.data, 0)
        self.cache = {}

    def tile(self, sprite_id):
        """One 32x32 RGBA tile (fully transparent for id 0)."""
        if sprite_id in self.cache:
            return self.cache[sprite_id]
        img = Image.new("RGBA", (32, 32), (0, 0, 0, 0))
        if 0 < sprite_id <= self.count:
            (addr,) = struct.unpack_from("<I", self.data, 8 + 4 * (sprite_id - 1))
            if addr:
                pos = addr + 3
                (size,) = struct.unpack_from("<H", self.data, pos)
                pos += 2
                end = pos + size
                px = 0
                pixels = img.load()
                while pos < end:
                    transparent, coloured = struct.unpack_from("<HH", self.data, pos)
                    pos += 4
                    px += transparent
                    for _ in range(coloured):
                        r, g, b, a = self.data[pos:pos + 4]
                        pos += 4
                        pixels[px % 32, px // 32] = (r, g, b, a)
                        px += 1
        self.cache[sprite_id] = img
        return img


def compose(info, spr):
    """First animation frame, first pattern, all layers, as one RGBA image
    scaled to 32x32."""
    w, h, layers = info["w"], info["h"], info["layers"]
    canvas = Image.new("RGBA", (w * 32, h * 32), (0, 0, 0, 0))
    for layer in range(layers):
        for hy in range(h):
            for wx in range(w):
                index = (layer * h + hy) * w + wx  # pattern x/y/z and animation phase all 0
                tile = spr.tile(info["sprites"][index])
                canvas.alpha_composite(tile, ((w - 1 - wx) * 32, (h - 1 - hy) * 32))
    if canvas.size != (32, 32):
        canvas = canvas.resize((32, 32), Image.LANCZOS)
    return canvas


def to_gif(rgba, path):
    """Saves an RGBA image as a paletted GIF with one transparent colour, the
    same shape as the icons already on disk."""
    alpha = rgba.getchannel("A")
    transparent = alpha.point(lambda v: 255 if v < 128 else 0)
    rgb = Image.new("RGB", rgba.size, (0, 0, 0))
    rgb.paste(rgba.convert("RGB"), mask=alpha.point(lambda v: 255 if v >= 128 else 0))
    pal = rgb.quantize(colors=255, method=Image.Quantize.MEDIANCUT, dither=Image.Dither.NONE)
    pal.paste(255, mask=transparent)
    pal.save(path, transparency=255, optimize=False)


def decoded(path):
    return Image.open(path).convert("RGBA")


def same_pixels(a, b, max_shape_diff=0.02, max_colour_diff=12.0):
    """True when two icons show the same picture. Exact equality is too strict:
    scaled-down multi-tile items and different GIF palettes shift a few colours
    by a few levels without looking any different, and those shouldn't be
    rewritten. Different art fails either test: more than `max_shape_diff` of
    the pixels change between transparent and opaque, or the opaque pixels'
    average colour distance is above `max_colour_diff` (0-255 per channel)."""
    if a.size != b.size:
        return False
    pa, pb = a.load(), b.load()
    total = a.size[0] * a.size[1]
    shape_diff = 0
    colour_sum = 0
    both_opaque = 0
    for y in range(a.size[1]):
        for x in range(a.size[0]):
            p, q = pa[x, y], pb[x, y]
            opaque_p, opaque_q = p[3] >= 128, q[3] >= 128
            if opaque_p != opaque_q:
                shape_diff += 1
            elif opaque_p:
                both_opaque += 1
                colour_sum += sum(abs(p[i] - q[i]) for i in range(3)) / 3
    if shape_diff / total > max_shape_diff:
        return False
    return both_opaque == 0 or colour_sum / both_opaque <= max_colour_diff


def parse_ids(spec):
    ids = []
    for part in spec.split(","):
        if "-" in part:
            a, b = part.split("-")
            ids.extend(range(int(a), int(b) + 1))
        else:
            ids.append(int(part))
    return ids


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("ids", help="ids to extract: 6077-6196 or 5976,6000-6010")
    ap.add_argument("--check", action="store_true", help="report what would change, write nothing")
    ap.add_argument("--verify", action="store_true", help="compare against existing files, write nothing")
    ap.add_argument("--out", type=Path, default=OUT_DIR)
    ap.add_argument("--client", type=Path, default=CLIENT_DIR)
    args = ap.parse_args()

    items = load_items(args.client / "Tibia.dat")
    spr = SpriteFile(args.client / "Tibia.spr")
    written = unchanged = missing = differs = 0
    for item_id in parse_ids(args.ids):
        info = items.get(item_id)
        if info is None:
            missing += 1
            print(f"{item_id}: not in Tibia.dat")
            continue
        rgba = compose(info, spr)
        target = args.out / f"{item_id}.gif"
        exists = target.exists()
        if args.verify or args.check:
            if not exists:
                print(f"{item_id}: no file yet")
                differs += 1
            elif not same_pixels(rgba, decoded(target)):
                print(f"{item_id}: differs from the file on disk")
                differs += 1
            else:
                unchanged += 1
            continue
        if exists and same_pixels(rgba, decoded(target)):
            unchanged += 1
            continue
        to_gif(rgba, target)
        written += 1
    print(f"written {written}, unchanged {unchanged}, differing {differs}, not in dat {missing}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
