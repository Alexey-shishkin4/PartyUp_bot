"""Deterministic layered pixel portraits for profiles without an uploaded photo."""

from functools import lru_cache
from io import BytesIO

from PIL import Image, ImageDraw

# (highlight, jacket, hair, night sky)
PALETTES = (
    ("#e8ad8b", "#ad635f", "#4d3039", "#321d29"),
    ("#edd184", "#8d6d49", "#59402e", "#353029"),
    ("#9fcebc", "#487f78", "#293d47", "#192e36"),
    ("#bfb4e6", "#726898", "#3d3359", "#27243d"),
    ("#dca0b9", "#a35777", "#57334b", "#302032"),
    ("#a7cbe9", "#526f9b", "#2a354e", "#202b3b"),
    ("#c9ce89", "#6f7b48", "#3b4434", "#282f26"),
    ("#eac5ad", "#947669", "#6a473e", "#382a2b"),
    ("#f0b98a", "#a3714e", "#614235", "#382b24"),
    ("#a8ded7", "#507f89", "#2d4350", "#202f3b"),
    ("#d4a1d6", "#986489", "#543753", "#332437"),
    ("#f0dbab", "#947f65", "#695344", "#38332e"),
    ("#b7cee2", "#62798a", "#364351", "#242e38"),
    ("#edb0a7", "#9f696e", "#58383f", "#36272e"),
    ("#b6d3a5", "#657f59", "#3b4a37", "#26352b"),
    ("#c9baa2", "#7f7064", "#55453c", "#322923"),
)

SKIN = (
    ("#f7c7a6", "#cf937b"), ("#efb38e", "#ba7764"), ("#e4aa78", "#b97856"),
    ("#d19973", "#a47059"), ("#ba805b", "#875839"), ("#a37055", "#704a3b"),
    ("#8c5a47", "#603c38"), ("#744a42", "#53343a"),
)

HAIR = (
    ((13, 27), (13, 18), (17, 13), (20, 13), (23, 10), (32, 11), (37, 16), (36, 27),
     (32, 26), (30, 21), (25, 23), (26, 19), (17, 24), (17, 29)),
    ((11, 37), (12, 19), (17, 13), (22, 11), (31, 11), (37, 16), (39, 38), (32, 36),
     (32, 23), (28, 18), (22, 22), (17, 23), (17, 36)),
    ((12, 26), (14, 20), (11, 17), (17, 17), (16, 12), (23, 14), (27, 10), (33, 13),
     (38, 13), (37, 18), (39, 23), (35, 28), (30, 21), (24, 22), (20, 20), (17, 25)),
    ((11, 29), (12, 19), (17, 13), (25, 12), (32, 13), (37, 18), (39, 29), (35, 33),
     (32, 25), (27, 24), (22, 20), (21, 25), (17, 28), (15, 31)),
    ((12, 32), (12, 19), (17, 15), (20, 16), (23, 12), (30, 12), (33, 16), (37, 17),
     (38, 32), (33, 33), (32, 25), (28, 20), (26, 22), (22, 22), (18, 21), (17, 31)),
    ((13, 27), (13, 20), (17, 16), (22, 15), (23, 11), (27, 9), (32, 10), (34, 14),
     (32, 16), (36, 20), (37, 26), (32, 26), (30, 21), (27, 23), (17, 22), (17, 27)),
    ((10, 23), (11, 18), (14, 15), (18, 15), (20, 12), (25, 12), (29, 11), (33, 14),
     (36, 14), (39, 18), (39, 23), (34, 25), (31, 23), (28, 24), (24, 22),
     (21, 24), (18, 22), (16, 25), (12, 25)),
    ((11, 36), (12, 19), (16, 14), (20, 12), (32, 12), (37, 18), (38, 36),
     (34, 36), (33, 23), (16, 23), (15, 36)),
)

INK = "#211a25"


def avatar_parts(profile_id):
    # An odd multiplier permutes the 32-bit IDs. Visit each combination before
    # reusing the main layers, then vary the pixel accents along the frame.
    key = (profile_id * 0x9E3779B1 + 0xD1B54A35) & 0xFFFFFFFF
    return (
        key & 7, (key >> 3) & 7, (key >> 6) & 3, (key >> 8) & 7,
        (key >> 11) & 7, (key >> 14) & 15, (key >> 18) & 3, key >> 20,
    )


def draw_outfit(draw, outfit, accent, jacket, shadow, skin):
    box, poly = draw.rectangle, draw.polygon
    poly(((7, 44), (9, 40), (15, 36), (20, 35), (29, 35), (35, 36), (41, 40), (43, 44)), INK)
    poly(((9, 44), (11, 41), (17, 38), (21, 37), (29, 37), (34, 38), (39, 41), (41, 44)), jacket)
    box((21, 32, 28, 38), shadow)
    box((23, 34, 27, 37), skin)
    if outfit == 0:  # Zip hoodie
        poly(((17, 37), (20, 35), (25, 39), (30, 35), (34, 37), (32, 40), (25, 43), (20, 41)), accent)
        box((24, 41, 25, 44), INK)
    elif outfit == 1:  # Varsity jacket
        box((12, 41, 15, 44), accent)
        box((35, 41, 38, 44), accent)
        box((24, 39, 26, 44), INK)
    elif outfit == 2:  # Scarf
        box((19, 36, 30, 39), accent)
        box((27, 39, 30, 44), accent)
    elif outfit == 3:  # Striped tee
        box((14, 41, 36, 41), accent)
        box((11, 44, 39, 44), accent)
    elif outfit == 4:  # Overalls
        box((16, 38, 18, 44), accent)
        box((31, 38, 33, 44), accent)
        box((19, 43, 30, 44), accent)
    elif outfit == 5:  # Double-breasted coat
        for x in (22, 28):
            box((x, 40, x + 1, 41), accent)
            box((x, 43, x + 1, 44), accent)
    elif outfit == 6:  # Cardigan
        poly(((18, 37), (22, 38), (25, 41), (28, 38), (32, 37), (26, 44), (24, 44)), accent)
    else:  # Bib collar
        box((18, 38, 32, 40), accent)
        box((19, 41, 31, 41), accent)


def draw_accessory(draw, accessory, accent, jacket):
    box, poly = draw.rectangle, draw.polygon
    if accessory == 1:  # Headphones
        draw.line(((11, 27), (11, 19), (15, 13), (21, 10), (30, 10), (36, 13), (39, 19), (39, 27)),
                  fill=INK, width=4)
        draw.line(((11, 24), (12, 18), (16, 13), (21, 11), (30, 11), (35, 13), (38, 18), (39, 24)),
                  fill=accent, width=2)
        for x in (9, 36):
            box((x, 24, x + 5, 31), INK)
            box((x + 1, 25, x + 4, 30), jacket)
            box((x + 2, 27, x + 3, 28), accent)
    elif accessory == 2:  # Cat-ear clips
        for points in (((13, 19), (12, 8), (22, 14)), ((30, 14), (39, 8), (38, 19))):
            poly(points, accent, outline=INK)
        poly(((14, 11), (19, 15), (14, 16)), jacket)
        poly(((37, 11), (36, 16), (32, 15)), jacket)
    elif accessory == 3:  # Square glasses
        for x in (16, 27):
            box((x, 24, x + 6, 30), outline=INK)
            draw.line((x + 1, 25, x + 3, 25), fill=accent)
        box((23, 26, 26, 26), INK)
    elif accessory == 4:  # Beanie
        poly(((12, 17), (14, 11), (19, 8), (32, 8), (36, 11), (38, 17)), jacket, outline=INK)
        box((12, 16, 38, 19), accent, outline=INK)
        box((22, 9, 23, 14), accent)
    elif accessory == 5:  # Hair pin
        draw.line((31, 22, 37, 16), fill=accent, width=2)
        draw.line((33, 22, 38, 18), fill=jacket, width=2)
    elif accessory == 6:  # Earring
        box((15, 30, 17, 34), accent, outline=INK)
        box((16, 33, 18, 35), accent)
    elif accessory == 7:  # Goggles on top
        box((15, 15, 34, 16), jacket)
        for x in (17, 26):
            box((x, 13, x + 6, 18), accent, outline=INK)
            box((x + 2, 15, x + 4, 16), jacket)


@lru_cache(maxsize=512)
def pixel_avatar(profile_id: int, *, small: bool = False) -> bytes:
    hair, skin, eyes, accessory, outfit, palette, skyline, trim = avatar_parts(profile_id)
    accent, jacket, hair_color, sky = PALETTES[palette]
    skin, shadow = SKIN[skin]
    image = Image.new("RGB", (48, 48), sky)
    draw = ImageDraw.Draw(image)
    box, poly = draw.rectangle, draw.polygon
    edge = ((1, 6), (6, 1), (41, 1), (46, 6), (46, 41), (41, 46), (6, 46), (1, 41))
    draw.line((*edge, edge[0]), fill=jacket)
    for i, x in enumerate((6, 9, 12, 35, 38, 41)):
        draw.point((x, 4), fill=accent if trim & (1 << i) else jacket)
        draw.point((x, 45), fill=accent if trim & (1 << (i + 6)) else jacket)
    for x, y in ((7, 12), (41, 21), (8, 28), (40, 8)):
        draw.line((x - 1, y, x + 1, y), fill=accent)
        draw.line((x, y - 1, x, y + 1), fill=accent)
    for x in range(3, 45, 4):
        height = 2 + (x * (skyline + 1) % 11)
        box((x, 42 - height, x + 2, 42), INK)
        draw.point((x + 1, 43 - height), fill=jacket)
    draw_outfit(draw, outfit, accent, jacket, shadow, skin)
    # Ears and jaw are painted underneath the hair and accessories.
    poly(((15, 20), (20, 16), (30, 16), (35, 20), (36, 29), (33, 33),
          (29, 36), (21, 36), (17, 33), (14, 29)), shadow, outline=INK)
    poly(((17, 21), (21, 18), (29, 18), (33, 21), (33, 29), (29, 34),
          (22, 34), (18, 30)), skin)
    poly(HAIR[hair], hair_color, outline=INK)
    draw.line(((17, 17), (21, 14), (25, 14)), fill=jacket)
    for x in (19, 28):
        if eyes == 1:
            draw.line(((x, 27), (x + 1, 26), (x + 2, 27)), fill=INK)
        else:
            box((x, 26, x + (1 if eyes == 2 else 2), 27 + (eyes != 3)), INK)
    box((24, 29, 25, 29), shadow)
    draw.line(((23, 31), (24, 32), (26, 32), (27, 31)), fill=INK)
    draw_accessory(draw, accessory, accent, jacket)
    size = 96 if small else 288
    output = BytesIO()
    image.resize((size, size), Image.Resampling.NEAREST).save(output, "PNG", optimize=True)
    return output.getvalue()
