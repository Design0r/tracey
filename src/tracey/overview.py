import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

import pyvips
from PySide6.QtCore import QMarginsF, QRectF, Qt
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetricsF,
    QImage,
    QPageLayout,
    QPageSize,
    QPainter,
    QPdfWriter,
)

from tracey import APP_NAME, img
from tracey.store import ImageFormat

PAGE_SIZE = QPageSize.PageSizeId.A4
PAGE_WIDTH = QPageSize(PAGE_SIZE).size(QPageSize.Unit.Point).width()
POINTS_PER_INCH = 72
COLUMNS = 3
ROWS = 3
MARGIN = 22.0
GAP = 22.0
TILE = (PAGE_WIDTH - 2 * MARGIN - (COLUMNS - 1) * GAP) / COLUMNS
CAPTION_SPACE = 55.0
ROW_PITCH = TILE + CAPTION_SPACE
CAPTION_GAP = 12.0
CAPTION_FONT = "Arial"
CAPTION_SIZE = 11.0
IMAGE_DPI = 300
THUMBNAIL_SIZE = round(TILE * IMAGE_DPI / POINTS_PER_INCH)
WHITE = [255.0, 255.0, 255.0]
PREVIEWABLE = {
    img.EXTENSIONS[fmt] for fmt in (ImageFormat.TIFF, ImageFormat.JPEG, ImageFormat.PNG)
}
EXPORTED = set(img.EXTENSIONS.values())

log = logging.getLogger(__name__)


class OverviewError(Exception):
    pass


@dataclass
class Tile:
    caption: str
    image: Path


def tile_for(source: Path, outputs: Sequence[Path]) -> Tile | None:
    exports = [o for o in outputs if o.suffix in EXPORTED]
    if not outputs:
        return Tile(source.name, source)
    if not exports:
        return None
    image = next((o for o in exports if o.suffix in PREVIEWABLE), source)
    return Tile(exports[0].name, image)


def tiles_for(
    sources: Sequence[Path], outputs: Mapping[Path, Sequence[Path]]
) -> list[Tile]:
    tiles = (tile_for(s, outputs[s]) for s in sources if s in outputs)
    return [t for t in tiles if t is not None]


def thumbnail(path: Path) -> QImage:
    image = pyvips.Image.thumbnail(
        str(path), THUMBNAIL_SIZE, size="down", export_profile="srgb"
    )
    image = image.colourspace("srgb")
    if image.hasalpha():
        image = image.flatten(background=WHITE)
    image = image.cast("uchar")
    return QImage(
        image.write_to_memory(),
        image.width,
        image.height,
        image.width * 3,
        QImage.Format.Format_RGB888,
    ).copy()


def fitted(size: tuple[int, int], box: QRectF) -> QRectF:
    width, height = size
    scale = min(box.width() / width, box.height() / height)
    target = QRectF(0, 0, width * scale, height * scale)
    target.moveCenter(box.center())
    return target


def tile_box(slot: int) -> QRectF:
    column, row = slot % COLUMNS, slot // COLUMNS
    left = MARGIN + column * (TILE + GAP)
    top = MARGIN + row * ROW_PITCH
    return QRectF(left, top, TILE, TILE)


def draw_tile(painter: QPainter, metrics: QFontMetricsF, tile: Tile, slot: int) -> None:
    box = tile_box(slot)
    try:
        image = thumbnail(tile.image)
    except pyvips.Error as e:
        log.warning(
            "cannot draw %s in the overview: %s",
            tile.image,
            img.error_message(e),
        )
        image = None
    if image is not None and not image.isNull():
        painter.drawImage(fitted((image.width(), image.height()), box), image)

    caption = QRectF(box.left(), box.bottom() + CAPTION_GAP, TILE, metrics.height())
    text = metrics.elidedText(tile.caption, Qt.TextElideMode.ElideMiddle, TILE)
    painter.drawText(
        caption, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop, text
    )


def write_overview(path: Path, tiles: Sequence[Tile]) -> None:
    writer = QPdfWriter(str(path))
    writer.setResolution(POINTS_PER_INCH)
    writer.setPageLayout(
        QPageLayout(QPageSize(PAGE_SIZE), QPageLayout.Orientation.Portrait, QMarginsF())
    )
    writer.setTitle(path.stem)
    writer.setCreator(APP_NAME)

    try:
        with path.open("ab"):
            pass
    except OSError as e:
        raise OverviewError(f"cannot write {path}: {e.strerror or e}") from e

    painter = QPainter()
    if not painter.begin(writer):
        raise OverviewError(f"cannot write {path}")
    font = QFont(CAPTION_FONT)
    font.setPointSizeF(CAPTION_SIZE)
    painter.setFont(font)
    painter.setPen(QColor("black"))
    metrics = QFontMetricsF(font, writer)

    per_page = COLUMNS * ROWS
    for index, tile in enumerate(tiles):
        slot = index % per_page
        if index and not slot:
            writer.newPage()
        draw_tile(painter, metrics, tile, slot)

    if not painter.end():
        raise OverviewError(f"cannot write {path}")
