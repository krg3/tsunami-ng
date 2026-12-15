"""Draw the macOS app icon from the square icon the other platforms use:

    make-icon.py SOURCE.png ICONSET_FOLDER

macOS does not shape icons itself, so this puts the picture on Apple's icon grid: a rounded
square of 824 in a canvas of 1024, with a soft shadow."""
from pathlib import Path
import sys

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QImage, QPainter, QPainterPath

CANVAS, SIDE, RADIUS = 1024, 824, 185.4
ZOOM = 1.12         # the picture has wide margins of its own

source, iconset = QImage(sys.argv[1]), Path(sys.argv[2])
if source.isNull():
    sys.exit(f"Could not read {sys.argv[1]}")

icon = QImage(CANVAS, CANVAS, QImage.Format.Format_ARGB32_Premultiplied)
icon.fill(Qt.GlobalColor.transparent)
edge = (CANVAS - SIDE) / 2
painter = QPainter(icon)
painter.setRenderHints(QPainter.RenderHint.Antialiasing | QPainter.RenderHint.SmoothPixmapTransform)
painter.setPen(Qt.PenStyle.NoPen)
for spread in range(14, 0, -1):
    painter.setBrush(QColor(0, 0, 0, 4))
    painter.drawRoundedRect(QRectF(edge - spread, edge - spread + 10, SIDE + 2 * spread, SIDE + 2 * spread),
                            RADIUS + spread, RADIUS + spread)
shape = QPainterPath()
shape.addRoundedRect(QRectF(edge, edge, SIDE, SIDE), RADIUS, RADIUS)
# A brush rather than a clip, whose edge would be jagged.
size = round(SIDE * ZOOM)
picture = source.scaled(size, size, Qt.AspectRatioMode.IgnoreAspectRatio, Qt.TransformationMode.SmoothTransformation)
painter.setBrush(picture)
painter.setBrushOrigin(round((CANVAS - size) / 2), round((CANVAS - size) / 2))
painter.drawPath(shape)
painter.end()


def save(pixels, path):
    scaled = icon.scaled(pixels, pixels, Qt.AspectRatioMode.IgnoreAspectRatio, Qt.TransformationMode.SmoothTransformation)
    if not scaled.save(str(path)):
        sys.exit(f"Could not write {path}")


for points in (16, 32, 128, 256, 512):
    save(points, iconset / f"icon_{points}x{points}.png")
    save(points * 2, iconset / f"icon_{points}x{points}@2x.png")
