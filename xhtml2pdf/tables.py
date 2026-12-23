# Copyright 2010 Dirk Holtwick, holtwick.it
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
from __future__ import annotations

import copy
import logging

from reportlab.platypus.tables import TableStyle

from xhtml2pdf.builders.flex import BoxStyle
from xhtml2pdf.tags import pisaTag
from xhtml2pdf.util import (
    NO_RADIUS,
    RADIUS_CORNERS,
    getAlign,
    getBorderStyle,
    getBorderTableLine,
    getKeepInFrameMode,
    getSize,
    roundedBox,
    set_value,
)
from xhtml2pdf.xhtml2pdf_reportlab import (
    PmlFlowingCell,
    PmlKeepInFrame,
    PmlTable,
    RoundedTableBox,
)

log = logging.getLogger(__name__)


def _width(value: str | float | None = None) -> str | float | None:
    if value is None:
        return None
    value = str(value)
    if value.endswith("%"):
        return value
    # max-content, or anything else that is no length, is no width: as 0 it
    # drew every column on top of the first. Nor is a negative one.
    size = getSize(value, default=-1.0)
    return None if size < 0 else size


def _height(value: str | float | None = None) -> str | float | None:
    return _width(value)


def _mirror_columns(tdata, data, maxcols: int) -> None:
    """
    Lay the table's columns out right to left.

    In a right-to-left document the first column is the rightmost one, the
    way the first word of a line is its rightmost word. Everything that
    names a column has to move with it: the cells of each row, the column
    widths, the spans, and the x of every style -- a border or a background
    is given as a rectangle of cell coordinates, so leaving those behind
    would paint the old column's rules on the new column's cells.

    A negative x counts from the right, which after mirroring counts from
    the left: -1, the last column, becomes 0. The pair is then put back in
    ascending order, because a style is a rectangle and not a direction.
    """
    if maxcols < 2:
        return

    def mirror(x: int) -> int:
        return maxcols - 1 - x if x >= 0 else -1 - x

    for row in data:
        row.reverse()
    tdata.colw.reverse()
    tdata.span = [(mirror(x), y) for x, y in tdata.span]
    mirrored = []
    for style in tdata.styles:
        name, start, stop, *rest = style
        first, last = mirror(start[0]), mirror(stop[0])
        if first > last:
            first, last = last, first
        mirrored.append((name, (first, start[1]), (last, stop[1]), *rest))
    tdata.styles = mirrored


class TableData:
    def __init__(self) -> None:
        self.align: str = ""
        self.col: int = 0
        self.colw: list = []
        self.data: list = []
        self.mode: str = ""
        self.padding: int = 0
        #: 1 for a table in the page's flow, 2 for one in its cells, and so on.
        self.depth: int = 0
        #: How many rows from the top repeat on every page.
        self.repeat: int = 0
        self.row: int = 0
        self.rowh: list = []
        self.span: list = []
        #: Rows whose <tr> held no cell and that no rowspan reaches. They are
        #: there, as in a browser, with nothing to give them any height.
        self.empty_rows: set[int] = set()
        #: Columns holding a cell with content, which is what can size them.
        self.col_with_content: set[int] = set()
        #: The width an empty cell offers for its column, by column. Applied
        #: only if the column turns out to be empty from top to bottom; see
        #: pisaTagTABLE.end.
        self.col_empty_width: dict[int, float] = {}
        self.styles: list[
            tuple[str, tuple[int, int], tuple[int, int], str, str, str]
        ] = []
        self.width: str | float = 0
        #: Whether a horizontal margin is auto, which lets a table with no
        #: width of its own shrink to its content (#562).
        self.auto_margins: bool = False
        #: The table's CSS height: its minimum.
        self.height: str | float | None = None

    def add_cell(self, data=None):
        self.col += 1
        self.data[len(self.data) - 1].append(data)

    def add_style(self, data):
        self.styles.append(copy.copy(data))

    def add_empty(self, x, y):
        self.span.append((x, y))

    def get_data(self):
        data = self.data
        for x, y in self.span:
            # Loop through all the spans that are inside the boundaries of our
            # tables. If the y-coordinate is valid, we insert an empty cell.
            # As for the x coordinate, we somehow don't care.
            if y < len(data):
                data[y].insert(x, "")
        return data

    def add_cell_styles(self, c, begin, end, mode="td") -> bool:
        """
        Describe the element's box to ReportLab; True when it is rounded.

        A rounded table or cell paints its own background and border
        through a RoundedTableBox, and its caller keeps what is inside from
        painting a square copy of the colour. A row's radius is ignored, as
        browsers ignore it.
        """
        self.mode = mode.upper()
        rounded = None
        if mode in {"table", "td"}:
            # A table side with no colour is not drawn, so no text colour.
            style = BoxStyle(c.frag, textColor=None, backgroundImage=None)
            if roundedBox(style, 0.0, 0.0, 1.0, 1.0) is not None:
                rounded = RoundedTableBox(style, mode)
        if rounded is not None:
            self.add_style(("BACKGROUND", begin, end, rounded))
        elif c.frag.backColor and mode != "tr":  # XXX Stimmt das so?
            self.add_style(("BACKGROUND", begin, end, c.frag.backColor))

        if 0:
            log.debug(
                "%r",
                (
                    begin,
                    end,
                    c.frag.borderTopWidth,
                    c.frag.borderTopStyle,
                    c.frag.borderTopColor,
                    c.frag.borderBottomWidth,
                    c.frag.borderBottomStyle,
                    c.frag.borderBottomColor,
                    c.frag.borderLeftWidth,
                    c.frag.borderLeftStyle,
                    c.frag.borderLeftColor,
                    c.frag.borderRightWidth,
                    c.frag.borderRightStyle,
                    c.frag.borderRightColor,
                ),
            )

        # ReportLab takes a table border as a LINE* command rather than
        # something xhtml2pdf strokes itself, so the border style has to be
        # expressed in its terms: a dash array, or parallel lines for double.
        # Cells used to be drawn solid whatever the style said.
        sides = (
            ("LINEABOVE", begin, (end[0], begin[1]), "Top"),
            ("LINEBEFORE", begin, (begin[0], end[1]), "Left"),
            ("LINEAFTER", (end[0], begin[1]), end, "Right"),
            ("LINEBELOW", (begin[0], end[1]), end, "Bottom"),
        )
        for op, line_begin, line_end, side in sides:
            style = getattr(c.frag, f"border{side}Style")
            width = getattr(c.frag, f"border{side}Width")
            color = getattr(c.frag, f"border{side}Color")
            if not (getBorderStyle(style) and width and color is not None):
                continue
            weight, cap, dashes, join, count, space = getBorderTableLine(style, width)
            command = [op, line_begin, line_end, weight, color, cap]
            # ReportLab fills the remaining arguments with these very defaults,
            # so a plain solid border still emits exactly the command it always
            # did and only a style that needs more says more.
            if dashes or count > 1:
                command += [dashes, join, count, space]
            self.add_style(tuple(command))
        self.add_style(("LEFTPADDING", begin, end, c.frag.paddingLeft or self.padding))
        self.add_style(
            ("RIGHTPADDING", begin, end, c.frag.paddingRight or self.padding)
        )
        self.add_style(("TOPPADDING", begin, end, c.frag.paddingTop or self.padding))
        self.add_style(
            ("BOTTOMPADDING", begin, end, c.frag.paddingBottom or self.padding)
        )
        return rounded is not None


class pisaTagTABLE(pisaTag):
    @staticmethod
    def set_borders(frag, attrs):
        set_value(
            frag,
            (
                "borderLeftColor",
                "borderRightColor",
                "borderTopColor",
                "borderBottomColor",
            ),
            attrs.bordercolor,
        )

        set_value(
            frag,
            (
                "borderLeftWidth",
                "borderRightWidth",
                "borderTopWidth",
                "borderBottomWidth",
            ),
            attrs.border,
        )
        set_value(
            frag,
            (
                "borderBottomStyle",
                "borderLeftStyle",
                "borderTopStyle",
                "borderRightStyle",
            ),
            "solid",
        )

    def start(self, c):
        c.addPara()

        attrs = self.attr

        c.tableData, self.tableData = TableData(), c.tableData
        tdata = c.tableData
        tdata.depth = self.tableData.depth + 1

        if attrs.border and attrs.bordercolor:
            self.set_borders(c.frag, attrs)

        tdata.padding = attrs.cellpadding
        if tdata.add_cell_styles(c, (0, 0), (-1, -1), "table"):
            # The rounded box paints the colour; a row or cell inheriting it
            # would paint it again, square, over the corners.
            c.frag.backColor = None
        tdata.align = attrs.align.upper()
        tdata.col = 0
        tdata.row = 0
        tdata.colw = []
        tdata.rowh = []
        tdata.repeat = attrs.repeat
        # A CSS width wins over the width attribute, as author CSS does over
        # a presentational hint. It used to be ignored on a <table>.
        tdata.width = _width(c.frag.width or attrs.width)
        tdata.margins = self._horizontal_margins(c, tdata)
        tdata.height = _height(c.frag.height)
        tdata.opacity = getattr(c.frag, "opacity", 1.0)

    @staticmethod
    def _horizontal_margins(c, tdata) -> tuple[float, float]:
        """
        The table's own margin-left and margin-right (#386), which used to be
        read into the running indent and then never applied to the table.

        Only the table's own: the indent of a block around it is still not
        applied, as it never was, so a table in an indented <div> does not
        move. An `auto` margin aligns the table instead -- both centre it,
        as `margin: 0 auto` does in a browser -- and a table with no width
        of its own shrinks to its content, which is what leaves the margin
        anything to take (#562). Without one, a table fills its frame as it
        always has.
        """
        margins = []
        for side in ("margin-left", "margin-right"):
            value = c.cssAttr.get(side)
            if value is None or str(value).strip().lower() == "auto":
                margins.append(0.0)
            else:
                margins.append(getSize(value, c.frag.fontSize))
        auto = [
            str(c.cssAttr.get(side, "")).strip().lower() == "auto"
            for side in ("margin-left", "margin-right")
        ]
        tdata.auto_margins = any(auto)
        if auto == [True, True]:
            tdata.align = "CENTER"
        elif auto == [True, False]:
            tdata.align = "RIGHT"
        elif auto == [False, True]:
            tdata.align = "LEFT"
        if tdata.depth == 1:
            # The padding of <html> and <body> is the edge of the content.
            margins = [m + inset for m, inset in zip(margins, c.pageInset, strict=True)]
        return margins[0], margins[1]

    def end(self, c):
        tdata = c.tableData
        data = tdata.get_data()

        # Add missing columns so that each row has the same count of columns
        # This prevents errors in Reportlab table

        try:
            maxcols = max([len(row) for row in data] or [0])
        except ValueError:
            log.warning(c.warning("<table> rows seem to be inconsistent"))
            maxcols = [0]

        for i, row in enumerate(data):
            data[i] += [""] * (maxcols - len(row))

        # A row's height is recorded by its cells, so a <tr> with none -- a
        # template loop that left an empty last row -- had no height at all,
        # and reportlab refused the table: "N rows in data but N-1 row
        # heights". An empty row in the middle got one from the row after,
        # and came out as a gap. A browser gives such a row no height.
        tdata.rowh += [_height()] * (len(data) - len(tdata.rowh))
        for row in tdata.empty_rows:
            tdata.rowh[row] = 0

        # A column whose every cell is empty has nothing that can size it, so
        # it gets the padding those cells offered. A declared width still wins.
        for col, padding in tdata.col_empty_width.items():
            if (
                padding
                and col not in tdata.col_with_content
                and tdata.colw[col] is None
            ):
                tdata.colw[col] = _width(padding)

        if c.is_rtl:
            _mirror_columns(tdata, data, maxcols)

        log.debug("Col widths: %r", tdata.colw)
        if tdata.data and maxcols:
            # log.debug("Table styles %r", tdata.styles)
            t = PmlTable(
                data,
                colWidths=tdata.colw,
                rowHeights=tdata.rowh,
                # totalWidth = tdata.width,
                splitByRow=1,
                # repeatCols = 1,
                repeatRows=tdata.repeat,
                hAlign=tdata.align,
                vAlign="TOP",
                style=TableStyle(tdata.styles),
            )
            t.totalWidth = _width(tdata.width)
            t.marginLeft, t.marginRight = tdata.margins
            t.shrinkToFit = tdata.auto_margins and t.totalWidth is None
            # A percentage height has nothing definite to be a share of.
            if isinstance(tdata.height, float):
                t.minHeight = tdata.height
            t.spaceBefore = c.frag.spaceBefore
            t.spaceAfter = c.frag.spaceAfter

            # XXX Maybe we need to copy some more properties?
            t.keepWithNext = c.frag.keepWithNext
            t.opacity = getattr(tdata, "opacity", 1.0)
            # t.hAlign = tdata.align
            c.addStory(t)
        else:
            log.warning(c.warning("<table> is empty"))

        # Cleanup and re-swap table data
        c.clearFrag()
        c.tableData, self.tableData = self.tableData, None


class pisaTagTBODY(pisaTag):
    """
    <tbody>, and the base of the other two row groups.

    A group is a boundary for rowspan: HTML clips a cell's rowspan at the
    end of its group, so the next group starts on rows of its own. Here the
    placeholders of a span reaching past the group used to stay behind and
    push the next group's cells one column to the right, beside the span.

    A group's background-color is painted behind its rows, under whatever
    the rows and cells paint themselves; it was ignored.
    """

    def start(self, c) -> None:
        tdata = c.tableData
        self.first_row = tdata.row
        # Its own colour only: the frag also carries the table's, which the
        # table paints itself.
        self.backColor = c.frag.backColor if "background-color" in c.cssAttr else None
        # Where the group's background goes in the style list: before the
        # rows', which reportlab paints after it and so over it.
        self.style_index = len(tdata.styles)

    def end(self, c) -> None:
        tdata = c.tableData
        last_row = tdata.row - 1
        if self.backColor and last_row >= self.first_row:
            tdata.styles.insert(
                self.style_index,
                ("BACKGROUND", (0, self.first_row), (-1, last_row), self.backColor),
            )
        self.clip_row_spans(tdata, last_row)

    @staticmethod
    def clip_row_spans(tdata, last_row) -> None:
        tdata.span = [(x, y) for x, y in tdata.span if y <= last_row]
        clipped = []
        for style in tdata.styles:
            if style[0] == "SPAN" and style[1][1] <= last_row < style[2][1]:
                begin, end = style[1], (style[2][0], last_row)
                if begin == end:
                    continue
                style = ("SPAN", begin, end)
            clipped.append(style)
        tdata.styles[:] = clipped


class pisaTagTFOOT(pisaTagTBODY):
    pass


class pisaTagTHEAD(pisaTagTBODY):
    """
    <thead>: the rows that repeat at the top of every page.

    Table headers used to be declared with the non-standard
    <table repeat="N">, and <thead> was not a tag this library knew at all:
    a long table written the standard way printed its header on the first
    page only, and said nothing about it.
    """

    def end(self, c) -> None:
        super().end(c)
        tdata = c.tableData
        # Every </tr> has bumped the row counter, so this is the number of rows
        # the header holds. An explicit repeat="N" still wins if it asks for
        # more.
        tdata.repeat = max(tdata.repeat, tdata.row)


class pisaTagTR(pisaTag):
    def start(self, c):
        tdata = c.tableData
        row = tdata.row
        begin = (0, row)
        end = (-1, row)

        tdata.add_cell_styles(c, begin, end, "tr")
        c.frag.vAlign = self.attr.valign or c.frag.vAlign
        if c.frag.backColor:
            tdata.add_style(("BACKGROUND", begin, end, c.frag.backColor))

        tdata.col = 0
        tdata.data.append([])

    @staticmethod
    def end(c):
        tdata = c.tableData
        row = tdata.row
        if not tdata.data[row] and all(y != row for _x, y in tdata.span):
            tdata.empty_rows.add(row)
        tdata.row += 1


class pisaTagTD(pisaTag):
    def start(self, c):
        if self.attr.align is not None:
            c.frag.alignment = getAlign(self.attr.align)

        c.clearFrag()
        self.story = c.swapStory()
        # Read now: by end() c.cssAttr is that of the cell's last child, and
        # a cell holding a <p> took that paragraph's mode, "shrink".
        self.keep_in_frame_mode = c.cssAttr.get("-pdf-keep-in-frame-mode")

        attrs = self.attr

        tdata = c.tableData

        cspan = attrs.colspan
        rspan = attrs.rowspan

        row = tdata.row
        col = tdata.col
        while True:
            for x, y in tdata.span:
                if x == col and y == row:
                    col += 1
                    tdata.col += 1
            break

        begin = (col, row)
        end = (col, row)
        if cspan:
            end = (end[0] + cspan - 1, end[1])
        if rspan:
            end = (end[0], end[1] + rspan - 1)
        if begin != end:
            tdata.add_style(("SPAN", begin, end))
            for x in range(begin[0], end[0] + 1):
                for y in range(begin[1], end[1] + 1):
                    if x != begin[0] or y != begin[1]:
                        tdata.add_empty(x, y)

        # Set Border and padding styles
        rounded = tdata.add_cell_styles(c, begin, end, "td")

        # Calculate widths
        # Add empty placeholders for new columns
        if (col + 1) > len(tdata.colw):
            tdata.colw += (col + 1 - len(tdata.colw)) * [_width()]

        # Get value of with, if no spanning
        if not cspan:
            width = c.frag.width or self.attr.width
            # If is value, the set it in the right place in the array
            if width is not None:
                tdata.colw[col] = _width(width)
                log.debug("Col %d has width %s", col, width)
            elif self.node.childNodes:
                # Something in this column can size it; nothing to decide here.
                tdata.col_with_content.add(col)
            else:
                # An empty cell cannot be sized by its content, so it offers
                # its own padding as the column width instead -- but only if
                # the whole column turns out to be empty, which is not known
                # until the table ends. Deciding it here, as this used to, let
                # a single empty <td> collapse a column that has content in
                # another row: in a statement with an empty debit or credit
                # cell on half its rows, those columns came out ten points
                # wide and their neighbours overlapped them.
                tdata.col_empty_width[col] = c.frag.paddingLeft + c.frag.paddingRight

        # Calculate heights
        if row + 1 > len(tdata.rowh):
            tdata.rowh += (row + 1 - len(tdata.rowh)) * [_width()]
        if not rspan:
            height = c.frag.height or self.attr.get("height", None)
            if height is not None:
                tdata.rowh[row] = _height(height)
                tdata.add_style(("FONTSIZE", begin, end, 1.0))
                tdata.add_style(("LEADING", begin, end, 1.0))

        # Vertical align
        valign = self.attr.valign or c.frag.vAlign
        if valign is not None:
            tdata.add_style(("VALIGN", begin, end, valign.upper()))

        # Reset border and padding, otherwise the paragraph block will have
        # them too: the table already draws the one and leaves the other.
        frag = c.frag

        set_value(
            frag,
            (
                "borderLeftWidth",
                "borderRightWidth",
                "borderTopWidth",
                "borderBottomWidth",
                "paddingLeft",
                "paddingRight",
                "paddingTop",
                "paddingBottom",
            ),
            0,
        )

        set_value(
            frag,
            (
                "borderLeftColor",
                "borderLeftStyle",
                "borderRightColor",
                "borderRightStyle",
                "borderTopColor",
                "borderTopStyle",
                "borderBottomColor",
                "borderBottomStyle",
            ),
            None,
        )
        # The table paints the cell's colour; the paragraphs in it would paint
        # it again -- square over a rounded box, twice as dark with an alpha.
        frag.backColor = None
        if rounded:
            for corner in RADIUS_CORNERS:
                setattr(frag, f"border{corner}Radius", NO_RADIUS)

    def end(self, c):
        tdata = c.tableData

        c.addPara()
        cell = c.story

        # Keep in frame: what a cell does with content taller or wider than
        # it has room for. A row too tall for any page is cut instead, in
        # PmlTable.split, and only there.
        if c.frag.insideStaticFrame:
            pass
        elif self.keep_in_frame_mode is None and any(
            isinstance(flowable, PmlTable) for flowable in cell
        ):
            # A nested table goes on across pages, as in a browser.
            cell = PmlFlowingCell(cell)
        else:
            mode = getKeepInFrameMode(self.keep_in_frame_mode or "shrink")
            cell = PmlKeepInFrame(maxWidth=0, maxHeight=0, mode=mode, content=cell)

        c.swapStory(self.story)

        tdata.add_cell(cell)


class pisaTagTH(pisaTagTD):
    pass
