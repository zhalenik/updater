"""Regenerate the embedded label subset from Inter (OFL), with fontTools and Brotli."""

from pathlib import Path

from fontTools import subset
from fontTools.ttLib import TTFont
from fontTools.varLib.instancer import instantiateVariableFont

ROOT = Path(__file__).resolve().parents[1]
FONT_DIR = ROOT / "static" / "fonts"


def make():
    f = TTFont(FONT_DIR / "inter-latin.woff2", recalcTimestamp=False)
    instantiateVariableFont(f, {"wght": 700}, inplace=True)
    # Inter's Cyrillic lowercase er and Latin p share the same design.
    glyph = f.getBestCmap()[ord("p")]
    for cmap in f["cmap"].tables:
        if cmap.isUnicode():
            cmap.cmap[ord("р")] = glyph
    for name in f["name"].names:
        value = {
            1: "Updater Labels",
            2: "Regular",
            3: "UpdaterLabels-Regular-1.0",
            4: "Updater Labels Regular",
            6: "UpdaterLabels-Regular",
            16: "Updater Labels",
            17: "Regular",
        }.get(name.nameID)
        if value:
            name.string = value.encode(name.getEncoding())
    options = subset.Options()
    options.name_IDs = [0, 1, 2, 3, 4, 5, 6, 13, 14]
    sub = subset.Subsetter(options)
    sub.populate(text="0123456789,. р")
    sub.subset(f)
    f.flavor = None
    f.save(ROOT / "core" / "labels.ttf")
    print(f["head"].unitsPerEm)
    for code, g in sorted(f.getBestCmap().items()):
        if code != 32:
            glyph = f["glyf"][g]
            print(chr(code), glyph.yMin, glyph.yMax)


if __name__ == "__main__":
    make()
