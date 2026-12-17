# SPDX-FileCopyrightText: 2026 Rafael Rueda
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import math
from dataclasses import dataclass, field
from functools import cached_property

import cairo

from . import native
from .document import crop_surface, keep_inside
from .regions import flood_spans, spans_mask

Point = tuple[float, float]


def _has_pixels(mask: cairo.ImageSurface) -> bool:
    mask.flush()
    return any(mask.get_data())


def _extent(mask: cairo.ImageSurface) -> tuple[int, int, int, int] | None:
    """The smallest rectangle holding every covered pixel of a mask, or None if it is empty."""
    mask.flush()
    data, stride, width = mask.get_data(), mask.get_stride(), mask.get_width()
    rows = [row for row in range(mask.get_height()) if any(data[row * stride : row * stride + width])]
    if not rows:
        return None
    # The rows laid over each other, as one number, show every column in use.
    columns = 0
    for row in rows:
        columns |= int.from_bytes(data[row * stride : row * stride + width], "big")
    used = columns.to_bytes(width, "big")
    left = next(index for index, value in enumerate(used) if value)
    right = width - next(index for index, value in enumerate(reversed(used)) if value)
    return left, rows[0], right - left, rows[-1] + 1 - rows[0]


def outline_mask(outline: list[Point], x: int, y: int, width: int, height: int) -> cairo.ImageSurface:
    """The inside of an outline, as a mask covering the rectangle at (x, y).

    Hard-edged, like the pixels a pencil sets, so that a cut-out moved or
    deleted leaves no half-covered fringe behind. Where the outline crosses
    itself, the loops it makes are all inside.
    """
    mask = cairo.ImageSurface(cairo.FORMAT_A8, width, height)
    cr = cairo.Context(mask)
    cr.set_antialias(cairo.ANTIALIAS_NONE)
    cr.set_fill_rule(cairo.FILL_RULE_WINDING)
    cr.translate(-x, -y)
    cr.move_to(*outline[0])
    for point in outline[1:]:
        cr.line_to(*point)
    cr.close_path()
    cr.fill()
    return mask


def _crop_mask(mask: cairo.ImageSurface, x: int, y: int, width: int, height: int) -> cairo.ImageSurface:
    cropped = cairo.ImageSurface(cairo.FORMAT_A8, width, height)
    cr = cairo.Context(cropped)
    cr.set_operator(cairo.OPERATOR_SOURCE)
    cr.set_source_surface(mask, -x, -y)
    cr.paint()
    return cropped


# How many rows of the image share a bucket of a selection's edges.
EDGE_BAND = 128
# A border of more edges than this is drawn only as finely as the screen shows
# it once the picture is zoomed out: see Selection.edges_within().
COARSE_ABOVE = 20_000
# With the C helper, such a border is traced in tiles this many pixels a side,
# its lines cut at their sides, as they come into view; and past this many
# tiles, those out of view are let go.
EDGE_TILE = 128
EDGE_TILES_KEPT = 256


def _trace(row_at, width: int, height: int) -> list[tuple[int, int, int, int]]:
    """The border of the pixels a mask covers, as horizontal and vertical lines
    (x1, y1, x2, y2) along their edges. `row_at` gives a row as a byte for each
    pixel: 1 inside, 0 outside."""
    edges = []
    # Upright lines running down from the row they started on, by column.
    running: dict[int, int] = {}
    previous = bytes(width)
    for row in range(height + 1):
        current = row_at(row) if row < height else bytes(width)
        # Across: wherever this row and the one above differ.
        changed = (int.from_bytes(previous, "little") ^ int.from_bytes(current, "little")).to_bytes(
            width, "little"
        )
        start = changed.find(1)
        while start >= 0:
            end = changed.find(0, start)
            end = width if end < 0 else end
            edges.append((start, row, end, row))
            start = changed.find(1, end)
        # Up and down: wherever a pixel differs from the one to its left.
        padded = b"\x00" + current + b"\x00"
        steps = (int.from_bytes(padded[:-1], "little") ^ int.from_bytes(padded[1:], "little")).to_bytes(
            width + 1, "little"
        )
        columns = set()
        column = steps.find(1)
        while column >= 0:
            columns.add(column)
            column = steps.find(1, column + 1)
        for column in [column for column in running if column not in columns]:
            edges.append((column, running.pop(column), column, row))
        for column in columns:
            running.setdefault(column, row)
        previous = current
    return edges


def _banded(edges) -> dict[int, list[tuple[int, int, int, int]]]:
    """Edges by the band of rows they lie in, an upright one cut where it
    crosses from one band to the next, so those in view are quick to find."""
    bands: dict[int, list[tuple[int, int, int, int]]] = {}
    for x1, y1, x2, y2 in edges:
        if y1 == y2:
            bands.setdefault(y1 // EDGE_BAND, []).append((x1, y1, x2, y2))
            continue
        top = y1
        while top < y2:
            bottom = min(y2, (top // EDGE_BAND + 1) * EDGE_BAND)
            bands.setdefault(top // EDGE_BAND, []).append((x1, top, x2, bottom))
            top = bottom
    return bands


@dataclass
class Selection:
    """Part of the image, picked out to be moved, copied or deleted.

    A rectangle, and for a hand-drawn selection also a mask the size of that
    rectangle saying which of its pixels are inside the outline. Without a
    mask the whole rectangle is selected.
    """

    x: int
    y: int
    width: int
    height: int
    # Compared by identity, so that a new outline always counts as a change.
    mask: cairo.ImageSurface | None = field(default=None, compare=False)
    # The outline as drawn, in image pixels, for the marching ants.
    outline: tuple[Point, ...] | None = field(default=None, compare=False)
    # The border as it is drawn zoomed out, for each size of square it has
    # been worked out in: see _coarse_bands().
    _coarse: dict = field(default_factory=dict, compare=False, repr=False)
    # The edges traced a tile at a time, and those of the view last asked
    # for with which tiles it was: see _edges_in_view().
    _tiles: dict = field(default_factory=dict, compare=False, repr=False)
    _in_view: tuple | None = field(default=None, compare=False, repr=False)

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Selection):
            return NotImplemented
        return (
            self.rect == other.rect
            and self.mask is other.mask
            and self.outline == other.outline
        )

    @classmethod
    def from_rect(
        cls, x: float, y: float, width: float, height: float, image_width: int, image_height: int
    ) -> Selection | None:
        """A selection clipped to the image, or None when nothing is left of it."""
        left = max(0, round(x))
        top = max(0, round(y))
        right = min(image_width, round(x + width))
        bottom = min(image_height, round(y + height))
        if right <= left or bottom <= top:
            return None
        return cls(left, top, right - left, bottom - top)

    @classmethod
    def from_outline(
        cls, outline: list[Point], image_width: int, image_height: int
    ) -> Selection | None:
        """The pixels inside a hand-drawn outline, or None when it encloses none of the image."""
        if len(outline) < 3:
            return None
        xs = [x for x, _y in outline]
        ys = [y for _x, y in outline]
        left = max(0, math.floor(min(xs)))
        top = max(0, math.floor(min(ys)))
        right = min(image_width, math.ceil(max(xs)))
        bottom = min(image_height, math.ceil(max(ys)))
        if right <= left or bottom <= top:
            return None
        mask = outline_mask(outline, left, top, right - left, bottom - top)
        extent = _extent(mask)
        if extent is None:
            return None
        # Down to what the outline actually encloses on the image, which is
        # less than its box when it runs off the edge.
        x, y, width, height = extent
        if (width, height) != (mask.get_width(), mask.get_height()):
            mask = _crop_mask(mask, x, y, width, height)
        return cls(left + x, top + y, width, height, mask, tuple(outline))

    @classmethod
    def from_color(
        cls, surface: cairo.ImageSurface, x: float, y: float, tolerance: int
    ) -> Selection | None:
        """The pixels joined to the one at a point through colours near enough its own,
        as the magic wand picks them, or None for a point off the image."""
        px, py = int(x), int(y)
        if not (0 <= px < surface.get_width() and 0 <= py < surface.get_height()):
            return None
        surface.flush()
        if native.available():
            mask, rect, count = native.flood(surface, px, py, tolerance)
            if count == rect[2] * rect[3]:
                return cls(*rect)
            if rect[2:] != (surface.get_width(), surface.get_height()):
                mask = _crop_mask(mask, *rect)
            return cls(*rect, mask)
        spans = list(flood_spans(surface, px, py, tolerance))
        rect, mask = spans_mask(spans)
        if sum(end - start for _row, start, end in spans) == rect[2] * rect[3]:
            # Every pixel of the rectangle: it needs no mask.
            return cls(*rect)
        return cls(*rect, mask)

    @property
    def rect(self) -> tuple[int, int, int, int]:
        return self.x, self.y, self.width, self.height

    @cached_property
    def edges(self) -> list[tuple[int, int, int, int]]:
        """The border of a masked selection, as horizontal and vertical lines
        (x1, y1, x2, y2) along the edges of its pixels, in image pixels."""
        if self.mask is None:
            x, y, width, height = self.rect
            return [(x, y, x + width, y), (x + width, y, x + width, y + height),
                    (x, y + height, x + width, y + height), (x, y, x, y + height)]
        if native.available():
            whole = (0, 0, self.width, self.height)
            return native.edges(self.mask, self.width, self.height, whole, EDGE_BAND, (self.x, self.y))
        self.mask.flush()
        data, stride, width = self.mask.get_data(), self.mask.get_stride(), self.width
        inside = bytes(0 if value == 0 else 1 for value in range(256))
        return [
            (self.x + x1, self.y + y1, self.x + x2, self.y + y2)
            for x1, y1, x2, y2 in _trace(
                lambda row: data[row * stride:row * stride + width].tobytes().translate(inside),
                width,
                self.height,
            )
        ]

    @cached_property
    def _edge_bands(self) -> dict[int, list[tuple[int, int, int, int]]]:
        return _banded(self.edges)

    @cached_property
    def _edge_count(self) -> int:
        """How many edges the border has, near enough; counted without keeping them
        when the C helper is there to do it."""
        if self.mask is not None and native.available():
            return native.count_edges(self.mask, self.width, self.height)
        return len(self.edges)

    @property
    def _speckled(self) -> bool:
        """Whether the border has too many edges to draw, or even to keep, all of."""
        return self.mask is not None and self._edge_count > COARSE_ABOVE

    @property
    def _tiled(self) -> bool:
        """Whether the border is traced a view at a time, never all of it at once."""
        return self._speckled and native.available()

    def _edges_in_view(
        self, left: float, top: float, right: float, bottom: float
    ) -> list[tuple[int, int, int, int]]:
        """The edges in one rectangle of the image, traced there and then by the C
        helper, a tile at a time: a million of them as Python objects take
        hundreds of megabytes, and a moment to list that a view's worth does not.
        A view scrolled on traces only the tiles that came into it."""
        # Up to the tile that starts at the view's right or bottom side, too:
        # the lines along that side are the next tile's to give.
        columns = range(
            max(0, int(left - self.x) // EDGE_TILE),
            min(-(-self.width // EDGE_TILE), math.floor(right - self.x) // EDGE_TILE + 1),
        )
        rows = range(
            max(0, int(top - self.y) // EDGE_TILE),
            min(-(-self.height // EDGE_TILE), math.floor(bottom - self.y) // EDGE_TILE + 1),
        )
        view = (columns, rows)
        if self._in_view is not None and self._in_view[0] == view:
            return self._in_view[1]
        if len(self._tiles) > EDGE_TILES_KEPT:
            # Those out of view go, and those in it stay, however many it takes.
            for key in [key for key in self._tiles if key[0] not in columns or key[1] not in rows]:
                del self._tiles[key]
        found = []
        for row in rows:
            for column in columns:
                tile = self._tiles.get((column, row))
                if tile is None:
                    x, y = column * EDGE_TILE, row * EDGE_TILE
                    tile = self._tiles[(column, row)] = native.edges(
                        self.mask,
                        self.width,
                        self.height,
                        (x, y, x + EDGE_TILE, y + EDGE_TILE),
                        EDGE_TILE,
                        (self.x, self.y),
                    )
                found += tile
        self._in_view = (view, found)
        return found

    def _coarse_bands(self, step: int) -> dict[int, list[tuple[int, int, int, int]]]:
        """The border of the selection as it is in squares of `step` pixels a side,
        each inside if any pixel of it is: what there is to see of a speckled
        one with the picture shrunk that far."""
        bands = self._coarse.get(step)
        if bands is not None:
            return bands
        self.mask.flush()
        data, stride = self.mask.get_data(), self.mask.get_stride()
        width, height = self.width, self.height
        across = -(-width // step)
        inside = bytes(0 if value == 0 else 1 for value in range(256))

        def squares(row: int) -> bytes:
            # The rows of the square laid over each other, then its columns:
            # as numbers, so that no pixel is looked at from Python.
            rows = 0
            for y in range(row * step, min(height, (row + 1) * step)):
                rows |= int.from_bytes(data[y * stride:y * stride + width], "little")
            covered = rows.to_bytes(width, "little")
            columns = 0
            for offset in range(step):
                columns |= int.from_bytes(covered[offset::step], "little")
            return columns.to_bytes(across, "little").translate(inside)

        edges = [
            (
                self.x + min(x1 * step, width),
                self.y + min(y1 * step, height),
                self.x + min(x2 * step, width),
                self.y + min(y2 * step, height),
            )
            for x1, y1, x2, y2 in _trace(squares, across, -(-height // step))
        ]
        bands = self._coarse[step] = _banded(edges)
        return bands

    def edges_within(
        self, left: float, top: float, right: float, bottom: float, zoom: float = 1.0
    ) -> list[tuple[int, int, int, int]]:
        """The edges that reach into one rectangle of the image: all that needs drawing
        when only that much is in view. A wand's pick on a photo can have a million.

        With the picture shrunk by `zoom`, more of them come into view than
        there are pixels on screen to draw them on; past COARSE_ABOVE, the
        border is then followed only as closely as the screen can show it.
        """
        if self._speckled and zoom < 1:
            # A power of two, so that zooming smoothly works out only a few.
            step = 1 << math.ceil(math.log2(1 / zoom))
            bands = self._coarse_bands(step)
        elif self._tiled:
            return self._edges_in_view(left, top, right, bottom)
        else:
            bands = self._edge_bands
        found = []
        for band in range(max(0, int(top) // EDGE_BAND), int(bottom) // EDGE_BAND + 1):
            for edge in bands.get(band, ()):
                if edge[2] >= left and edge[0] <= right and edge[3] >= top and edge[1] <= bottom:
                    found.append(edge)
        return found

    def prepare(self) -> None:
        """Work out the edges now, so the first frame that draws them need not: worth
        doing off the UI thread for a selection picked out pixel by pixel.

        With the C helper, a border of very many edges is only counted: it is
        then traced a view at a time, as it is drawn."""
        if self._tiled:
            return
        self._edge_bands  # noqa: B018 - read for what working it out leaves cached

    def contains(self, x: float, y: float) -> bool:
        if not (self.x <= x <= self.x + self.width and self.y <= y <= self.y + self.height):
            return False
        if self.mask is None:
            return True
        # Inside the outline, not merely inside the rectangle around it.
        column = min(int(x - self.x), self.width - 1)
        row = min(int(y - self.y), self.height - 1)
        self.mask.flush()
        return self.mask.get_data()[row * self.mask.get_stride() + column] != 0

    def clamped(self, image_width: int, image_height: int) -> Selection | None:
        """What is left of the selection on an image that may have shrunk."""
        clipped = self.from_rect(self.x, self.y, self.width, self.height, image_width, image_height)
        if clipped is None or self.mask is None:
            return clipped
        if clipped.rect == self.rect:
            return self
        mask = _crop_mask(self.mask, clipped.x - self.x, clipped.y - self.y, clipped.width, clipped.height)
        if not _has_pixels(mask):
            return None
        return Selection(*clipped.rect, mask, self.outline)

    def pixels(self, surface: cairo.ImageSurface) -> cairo.ImageSurface:
        """A copy of the selected pixels, transparent outside the outline."""
        copy = crop_surface(surface, *self.rect)
        if self.mask is not None:
            keep_inside(copy, self.mask)
        return copy
