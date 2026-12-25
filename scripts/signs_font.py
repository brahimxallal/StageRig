"""Draws the flat and the sharp for chord names: fonts/signs_500.woff2 and fonts/signs_700.woff2.

Space Grotesk and IBM Plex Mono have neither sign. The outlines below are Third Hand's own, as heavy as those letters.
Only needed after a change of the shapes: pip install fonttools brotli, then python scripts/signs_font.py
"""
from pathlib import Path

from fontTools.fontBuilder import FontBuilder
from fontTools.pens.cu2quPen import Cu2QuPen
from fontTools.pens.ttGlyphPen import TTGlyphPen

FONTS = Path(__file__).resolve().parent.parent / "fonts"
# Per weight: upright strokes, slanted strokes, how far the bowl of the flat reaches.
WEIGHTS = {500: (58, 82, 360), 700: (82, 112, 396)}


def outline(*contours):
    glyph = TTGlyphPen(None)
    pen = Cu2QuPen(glyph, 0.5, reverse_direction=True)
    for start, *steps in contours:
        pen.moveTo(start)
        for step in steps:
            if isinstance(step[0], tuple):
                pen.curveTo(*step)
            else:
                pen.lineTo(step)
        pen.closePath()
    return glyph.glyph()


def flat(stem, bowl, right):
    x, inner = 46 + stem, right - bowl
    return outline(
        [(46, -22), (46, 772), (x, 772), (x, 408), ((x + 34, 440), (x + 74, 458), (x + 116, 458)),
         ((right - 56, 458), (right, 396), (right, 312)), ((right, 178), (250, 96), (46, -22))],
        [(x, 92), ((x + 92, 152), (inner, 222), (inner, 304)), ((inner, 350), (inner - 22, 376), (inner - 60, 376)),
         ((x + 58, 376), (x + 24, 356), (x, 322))],
    )


def sharp(stem, beam, _):
    upright = [[(x - stem / 2, low), (x - stem / 2, low + 826), (x + stem / 2, low + 826), (x + stem / 2, low)]
               for x, low in ((164, -84), (352, -42))]
    slanted = [[(36, y - beam / 2 - 38), (36, y + beam / 2 - 38), (480, y + beam / 2 + 38), (480, y - beam / 2 + 38)]
               for y in (222, 478)]
    return outline(*upright, *slanted)


def build(weight):
    shapes = {".notdef": outline(), "flat": flat(*WEIGHTS[weight]), "sharp": sharp(*WEIGHTS[weight])}
    wide = {".notdef": 400, "flat": WEIGHTS[weight][2] + 30, "sharp": 532}
    font = FontBuilder(1000, isTTF=True)
    font.setupGlyphOrder(list(shapes))
    font.setupCharacterMap({0x266D: "flat", 0x266F: "sharp"})
    font.setupGlyf(shapes)
    font.setupHorizontalMetrics({name: (wide[name], getattr(shape, "xMin", 0)) for name, shape in shapes.items()})
    font.setupHorizontalHeader(ascent=984, descent=-292)  # Like Space Grotesk, so no line gets higher.
    font.setupNameTable({"familyName": "Third Hand Signs", "styleName": "Bold" if weight == 700 else "Medium"})
    font.setupOS2(sTypoAscender=984, sTypoDescender=-292, usWinAscent=984, usWinDescent=292, usWeightClass=weight)
    font.setupPost()
    font.font.flavor = "woff2"
    font.save(FONTS / f"signs_{weight}.woff2")


if __name__ == "__main__":
    for weight in WEIGHTS:
        build(weight)
