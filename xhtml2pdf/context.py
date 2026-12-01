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
import hashlib
import io
import logging
import ntpath
import re
import urllib.parse as urlparse
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar

from reportlab.lib.enums import TA_LEFT, TA_RIGHT
from reportlab.lib.fonts import addMapping
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont

try:
    from reportlab.pdfgen.canvas import ShowBoundaryValue
except ImportError:  # pragma: no cover
    # reportlab < 4.0.9.1; the class was removed from platypus.frames in
    # reportlab 5, so this branch only ever runs on the oldest supported 4.x
    from reportlab.platypus.frames import ShowBoundaryValue
from itertools import starmap

from reportlab.platypus.paraparser import ABag, ParaFrag, ps2tt, tt2ps

from xhtml2pdf import default, parser
from xhtml2pdf.builders.flex import FlexData
from xhtml2pdf.builders.printmarks import parse_bleed, parse_marks
from xhtml2pdf.files import B64InlineURI, getFile, pisaFileObject
from xhtml2pdf.opentype import FontConversionError, needs_conversion, to_truetype
from xhtml2pdf.properties import CSSAttrs, reset_non_inherited
from xhtml2pdf.tables import TableData
from xhtml2pdf.util import (
    apply_text_transform,
    copy_attrs,
    font_has_glyph,
    get_default_asian_font,
    getColor,
    getCoords,
    getFloat,
    getFrameDimensions,
    getKeepInFrameMode,
    getSize,
    getTocLeader,
    getTocName,
    getTocNameClass,
    leadingFrom,
    set_asian_fonts,
    set_value,
    shape_frag_text,
    split_by_coverage,
    toList,
)
from xhtml2pdf.w3c import css
from xhtml2pdf.w3c.generated_content import Counters
from xhtml2pdf.xhtml2pdf_reportlab import (
    DeepCopiedDirectly,
    PmlFrame,
    PmlPageCount,
    PmlPageTemplate,
    PmlParagraph,
    PmlParagraphAndImage,
    PmlParagraphStyle,
    PmlTableOfContents,
    tocNotifyKind,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from xml.dom.minidom import Element

    from reportlab.platypus.flowables import Flowable

    from xhtml2pdf.config.resources import ResourceAccessPolicy
    from xhtml2pdf.xhtml2pdf_reportlab import PmlImage


log = logging.getLogger(__name__)

sizeDelta = 2  # amount to reduce font size by for super and sub script
subFraction = 0.4  # fraction of font size that a sub script should be lowered
superFraction = 0.4

NBSP = "\u00a0"

_SPACES = re.compile(r"(\ )")
_NEWLINES = re.compile(r"(\r\n|\n|\r)")
_NBSP = re.compile("(" + NBSP + ")")


class PmlParaFrag(DeepCopiedDirectly, ParaFrag):
    """
    A fragment of xhtml2pdf's, cloned the way the story builder expects.

    A clone never carries the bullet, and one made with changes drops the
    callback -- an inline image or an anchor belongs to the fragment it was
    made for, not to the text that follows it. This used to be a patch on
    reportlab's ParaFrag itself, which changed how every Paragraph in the
    process cloned its fragments, not only xhtml2pdf's.
    """

    def clone(self, **kwargs) -> PmlParaFrag:
        n = self.__class__(**self.__dict__)
        if kwargs:
            d = n.__dict__
            d.update(kwargs)
            # This else could cause trouble in Paragraphs with images etc.
            if "cbDefn" in d:
                del d["cbDefn"]
        n.bulletText = None
        return n


#: The md5 of the file each embedded face was built from, by its ReportLab
#: name. Process wide, like ReportLab's font registry, which it describes.
_embedded_font_source: dict[str, str] = {}

#: The MIME types of a data: URI that may hold an OpenType, WOFF or WOFF2 font.
SFNT_MIMETYPES: frozenset[str] = frozenset(
    {
        "font/otf",
        "font/sfnt",
        "font/woff",
        "font/woff2",
        "application/font-sfnt",
        "application/font-woff",
        "application/vnd.ms-opentype",
        "application/x-font-otf",
        "application/x-font-opentype",
    }
)


def _file_digest(name: str | None) -> str | None:
    if name is None:
        return None
    try:
        with open(name, "rb") as handle:
            return hashlib.md5(handle.read(), usedforsecurity=False).hexdigest()
    except OSError:
        return None


def registerTTFont(fullFontName: str, file, data: bytes | None = None) -> str:
    """
    Make an embedded TrueType font available to ReportLab; return its name.

    The font is read from `file`, or from `data` when given: the TrueType
    font an OpenType or WOFF file was converted to.

    The name is fullFontName unless that name already holds another file in
    this process -- two documents declaring the same font-family from
    different files -- when the file's digest is added to it, so that each
    document draws with the file it named. A file registered once is not
    built again: building one reads and parses the whole font file, 7 ms for
    a Latin face and 70 ms for a CJK one, per weight.
    """
    if data is None:
        name = file.getNamedFile()
        digest = _file_digest(name)
    else:
        digest = hashlib.md5(data, usedforsecurity=False).hexdigest()
    registered = pdfmetrics.getRegisteredFontNames()
    if fullFontName in registered:
        previous = _embedded_font_source.get(fullFontName)
        if previous is None or digest is None or previous == digest:
            # The same file, or a font registered outside xhtml2pdf, which
            # keeps its name.
            return fullFontName
        fullFontName = f"{fullFontName}_{digest[:8]}"
        if fullFontName in registered:
            return fullFontName
    if digest is not None:
        _embedded_font_source[fullFontName] = digest
    source = name if data is None else io.BytesIO(data)
    pdfmetrics.registerFont(TTFont(fullFontName, source))
    return fullFontName


def getParaFrag(style) -> ParaFrag:
    frag: ParaFrag = PmlParaFrag()

    set_value(
        frag,
        (
            "sub",
            "super",
            "rise",
            "underline",
            "strike",
            "overline",
            "greek",
            "leading",
            "leadingSpace",
            "spaceBefore",
            "spaceAfter",
            "leftIndent",
            "rightIndent",
            "firstLineIndent",
            "borderPadding",
            "paddingLeft",
            "paddingRight",
            "paddingTop",
            "paddingBottom",
            "bulletIndent",
            "bulletRightIndent",
            "insideStaticFrame",
            "outlineLevel",
        ),
        0,
    )

    set_value(
        frag,
        (
            "backColor",
            "vAlign",
            "link",
            "borderStyle",
            "borderColor",
            "listStyleType",
            "listStyleImage",
            "backgroundImage",
            "wordWrap",
            "height",
            "width",
            "bulletText",
        ),
        None,
    )
    #: What a table of contents repeats between an entry and its page number.
    #: Empty means no fill; the number is still flush right.
    frag.tocLeader = ""
    #: Which table of contents an outline entry belongs to. Empty is the
    #: unnamed one, which is every entry in a document that never says.
    frag.tocName = ""
    set_value(
        frag,
        (
            "pageNumber",
            "pageCount",
            "outline",
            "outlineOpen",
            "keepWithNext",
            "rtl",
            "splitLongWords",
        ),
        False,  # noqa: FBT003
    )

    frag.text = ""
    frag.fontName = "Times-Roman"
    frag.fontName, frag.bold, frag.italic = ps2tt(style.fontName)
    #: Every family the element's font-family named, in order, for the ones
    #: after the first to be reached per character. Inherited with the rest
    #: of the frag, the way font-family is.
    frag.fontFamilies = []
    frag.fontSize = style.fontSize
    frag.textColor = style.textColor

    # Extras
    frag.letterSpacing = "normal"
    frag.wordSpacing = "normal"
    frag.textTransform = "none"
    frag.backgroundRepeat = "repeat"
    frag.backgroundPosition = "0% 0%"
    frag.leadingSource = "1.5"
    #: The opacity of the inline elements an element is inside, multiplied.
    frag.inlineAlpha = 1.0
    frag.alignment = TA_LEFT
    frag.borderWidth = 1
    reset_non_inherited(frag)

    frag.borderLeftWidth = frag.borderWidth
    frag.borderLeftColor = frag.borderColor
    frag.borderLeftStyle = frag.borderStyle
    frag.borderRightWidth = frag.borderWidth
    frag.borderRightColor = frag.borderColor
    frag.borderRightStyle = frag.borderStyle
    frag.borderTopWidth = frag.borderWidth
    frag.borderTopColor = frag.borderColor
    frag.borderTopStyle = frag.borderStyle
    frag.borderBottomWidth = frag.borderWidth
    frag.borderBottomColor = frag.borderColor
    frag.borderBottomStyle = frag.borderStyle

    frag.whiteSpace = "normal"
    frag.bulletFontName = "Helvetica"
    frag.zoom = 1.0

    return _with_defaults(frag)


def _with_defaults(frag: PmlParaFrag) -> PmlParaFrag:
    """
    An empty frag that reads every attribute of `frag` as its default.

    A frag carries some ninety attributes and every element clones one, so a
    long document used to hold ninety-odd copies of the same values per run
    of text -- 3 KB a fragment, most of a render's memory. The values move
    onto a class made for this render, and a clone copies only what an
    element changed. Reading an attribute is unchanged: Python finds it on
    the instance or, failing that, on the class.
    """
    defaults = type(PmlParaFrag.__name__, (PmlParaFrag,), dict(frag.__dict__))
    defaults.__qualname__ = PmlParaFrag.__qualname__
    return defaults()


def _is_windows_drive_path(path: str) -> bool:
    r"""`C:\dir\file.html` or `C:/dir/file.html`, a local Windows path."""
    return len(path) >= 3 and path[0].isalpha() and path[1] == ":" and path[2] in "\\/"


def hasURLScheme(path) -> bool:
    r"""
    Whether `path` is a URL rather than a local path.

    urlparse reads the drive letter of a Windows path as a scheme --
    `C:\docs\a.html` has the scheme "c" -- so a document on a Windows disk
    was taken for a URL: its directory was the file itself, and every
    relative image, stylesheet and font was looked for under it.
    """
    path = str(path)
    return bool(urlparse.urlparse(path).scheme) and not _is_windows_drive_path(path)


def getDirName(path) -> str:
    # A resolved local file arrives as a Path, and urlparse only speaks str.
    path = str(path)
    if hasURLScheme(path):
        return path
    if _is_windows_drive_path(path):
        # Already absolute. ntpath rather than Path, which only splits on
        # backslashes on Windows itself.
        return ntpath.dirname(path)
    return str(Path(path).parent.resolve())


class pisaCSSBuilder(css.CSSBuilder):
    c: pisaContext

    def atFontFace(self, declarations) -> tuple[dict, dict]:
        """Embed fonts."""
        result = self.ruleset([self.selector("*")], declarations)
        data = next(iter(result[0].values()))
        if "src" not in data:
            # invalid - source is required, ignore this specification
            return {}, {}
        names = data["font-family"]

        # Font weight
        fweight = str(data.get("font-weight", "normal")).lower()
        bold = fweight in {"bold", "bolder", "500", "600", "700", "800", "900"}
        if not bold and fweight != "normal":
            log.warning(
                self.c.warning("@fontface, unknown value font-weight '%s'", fweight)
            )

        # Font style
        italic = str(data.get("font-style", "")).lower() in {"italic", "oblique"}

        # The "src" attribute can be a CSS group but in that case
        # ignore everything except the font URI
        if isinstance(data["src"], list):
            fonts = [part for part in data["src"] if isinstance(part, str)]
        else:
            fonts = [data["src"]]

        for font in fonts:
            src = self.c.getFile(font, relative=self.c.cssParser.rootPath)
            if src and not src.notFound():
                # The first source that loads is the font (CSS Fonts 3,
                # 4.3); the rest are fallbacks for a reader that cannot.
                if self.c.loadFont(names, src, bold=bold, italic=italic):
                    break
            else:
                # Dropped without a word until now. The document then drew
                # with whatever the family name happened to mean -- a base-14
                # face, if the name was one of the aliases -- and the author
                # saw missing glyphs with nothing to connect them to.
                log.warning(
                    self.c.warning(
                        "@font-face for %r could not read %r, so the family is "
                        "not embedded and the text will use another font.",
                        names,
                        font,
                    )
                )
        return {}, {}

    def _pisaAddFrame(
        self,
        name: str,
        data: dict,
        *,
        first: bool = False,
        border=None,
        size: tuple[float, float] = (0, 0),
    ) -> tuple[str, str | None, str | None, float, float, float, float, dict]:
        c = self.c
        if not name:
            name = "-pdf-frame-%d" % c.UID()
        if data.get("is_landscape"):
            size = (size[1], size[0])
        x, y, w, h = getFrameDimensions(data, size[0], size[1])
        # print name, x, y, w, h
        # if not (w and h):
        #    return None
        if first:
            return name, None, data.get("-pdf-frame-border", border), x, y, w, h, data

        return (
            name,
            data.get("-pdf-frame-content"),
            data.get("-pdf-frame-border", border),
            x,
            y,
            w,
            h,
            data,
        )

    #: The values of -pdf-frame-pages: which pages a static frame is on.
    FRAME_PAGES: ClassVar[frozenset[str]] = frozenset({"all", "last", "not-last"})

    def _framePages(self, data: dict) -> str:
        """
        Which pages a static frame is painted on, from -pdf-frame-pages.

        Knowing the last page takes a second pass over the document, which
        asking for it turns on, as <pdf:pagecount> does.
        """
        value = "".join(str(part) for part in toList(data.get("-pdf-frame-pages", "")))
        value = value.strip().lower() or "all"
        if value not in self.FRAME_PAGES:
            log.warning(
                self.c.warning(
                    "Ignoring -pdf-frame-pages: %s; use one of %s",
                    value,
                    ", ".join(sorted(self.FRAME_PAGES)),
                )
            )
            return "all"
        if value != "all":
            self.c.addPageCount()
        return value

    @staticmethod
    def _getFromData(data, attr, default=None, func: Callable | None = None):
        if not func:

            def func(x):
                return x

        if isinstance(attr, list | tuple):
            # The first name that was actually declared wins. The `return` used
            # to sit inside the loop unconditionally, so only attr[0] was ever
            # consulted: a @frame that set border-left-width and nothing else
            # got the default and drew no border at all, while the same frame
            # written with border-top-width drew all four sides.
            for a in attr:
                if a in data:
                    return func(data[a])
            return default
        return func(data[attr]) if attr in data else default

    @staticmethod
    def _frame_boundary(border, page_border, color, width) -> ShowBoundaryValue:
        """
        How a frame's boundary should be drawn, if at all.

        -pdf-frame-border is the switch, set on the frame or -- for all of its
        frames -- on the @page; the border-* declarations say what the line
        should look like. The two used to be exclusive: whenever the switch was
        on, the declared colour and width were dropped and reportlab's black
        hairline drawn instead, so a frame asking for a two-point blue rule got
        something else entirely.

        The switch was also read with int(), which meant `-pdf-frame-border:
        1.5` raised ValueError, and setting it on the @page rather than on the
        frame raised TypeError on the None the frame left behind. Either
        abandoned the document, for markup the documentation describes.
        """
        switch = border or page_border
        if not switch:
            # Nothing switched it on, so the border-* declarations are all
            # there is. With neither a colour nor a width this is falsy and
            # reportlab skips the boundary altogether.
            return ShowBoundaryValue(color=color, width=width)

        # Switched on: black hairline unless the declarations say otherwise.
        # (0, 0, 0) is ShowBoundaryValue's own default colour.
        return ShowBoundaryValue(
            color=(0, 0, 0) if color is None else color,
            width=width or getSize(switch, default=1),
        )

    @staticmethod
    def get_background_context(data: dict) -> dict:
        object_position = data.get("background-object-position")
        height = data.get("background-height")
        width = data.get("background-width")
        opacity = data.get("background-opacity")
        dev: dict = {"step": getFloat(data.get("background-page-step", 1))}
        if object_position:
            dev["object_position"] = [
                getSize(object_position[0]),
                getSize(object_position[1]),
            ]
        if height:
            dev["height"] = getSize(height)
        if width:
            dev["width"] = getSize(width)
        if opacity:
            dev["opacity"] = getFloat(opacity)
        return dev

    def atPage(
        self,
        name: str,
        pseudopage: str | None,
        data: dict,
        *,
        isLandscape: bool,
        pageBorder,
    ) -> tuple[dict, dict]:
        c = self.c
        if name == "body" and pseudopage is None:
            c.bodyPageNamed = True
        name = name or "body"
        base = name[: -len(pseudopage) - 1] if pseudopage else name
        if pseudopage == "first":
            rule = c.pageRules.get(base)
            if rule is None:
                # Kept for the @page it belongs to, which may come later.
                c.pendingFirstPages[base] = (
                    data,
                    c.marginBoxes,
                    c.frameList,
                    isLandscape,
                    pageBorder,
                )
                c.marginBoxes, c.frameList, c.frameStaticList = {}, [], []
                return {}, {}
            # CSS Paged Media: what :first does not say, the @page it is a
            # page of does.
            base_data, base_boxes, base_frames, base_landscape = rule
            data = {**base_data, **data}
            # The base's @frames, not the frame its margins made: :first may
            # have margins of its own, and they make its frame.
            c.frameList = c.frameList or [f for f in base_frames if f[0] != base]
            c.marginBoxes = _merge_boxes(base_boxes, c.marginBoxes)
            isLandscape = isLandscape or base_landscape
        elif pseudopage in {"left", "right"} and base in c.pageRules:
            c.marginBoxes = _merge_boxes(c.pageRules[base][1], c.marginBoxes)

        if name in c.templateList:
            log.warning(self.c.warning("template '%s' has already been defined", name))

        padding_top = self._getFromData(data, "padding-top", 0, getSize)
        padding_left = self._getFromData(data, "padding-left", 0, getSize)
        padding_right = self._getFromData(data, "padding-right", 0, getSize)
        padding_bottom = self._getFromData(data, "padding-bottom", 0, getSize)
        border_color = self._getFromData(
            data,
            (
                "border-top-color",
                "border-bottom-color",
                "border-left-color",
                "border-right-color",
            ),
            None,
            getColor,
        )
        border_width = self._getFromData(
            data,
            (
                "border-top-width",
                "border-bottom-width",
                "border-left-width",
                "border-right-width",
            ),
            0,
            getSize,
        )

        # The page's own margins make a content frame: the page less its
        # margins. Only when no @frame is a content frame, though. With one,
        # the margin frame came first and the story filled it, then went on
        # into the declared frame on the same page, on top of what it had
        # just written, and never reached the next page.
        page_box = next(
            (
                prop
                for prop in (
                    "margin-top",
                    "margin-left",
                    "margin-right",
                    "margin-bottom",
                    "top",
                    "left",
                    "right",
                    "bottom",
                    "width",
                    "height",
                )
                if prop in data
            ),
            None,
        )
        has_content_frame = any(static is None for _n, static, *_rest in c.frameList)
        if page_box and has_content_frame:
            log.debug(
                "@page %r declares %s and a content @frame; the frame is where the"
                " content goes, and the margins are ignored",
                name,
                page_box,
            )
        elif page_box:
            c.frameList.append(
                self._pisaAddFrame(
                    name, data, first=True, border=pageBorder, size=c.pageSize
                )
            )

        # Frames have to be calculated after we know the pagesize
        frameList = []
        staticList = []
        for fname, static, border, x, y, w, h, fdata in c.frameList:
            fpadding_top = self._getFromData(fdata, "padding-top", padding_top, getSize)
            fpadding_left = self._getFromData(
                fdata, "padding-left", padding_left, getSize
            )
            fpadding_right = self._getFromData(
                fdata, "padding-right", padding_right, getSize
            )
            fpadding_bottom = self._getFromData(
                fdata, "padding-bottom", padding_bottom, getSize
            )
            fborder_color = self._getFromData(
                fdata,
                (
                    "border-top-color",
                    "border-bottom-color",
                    "border-left-color",
                    "border-right-color",
                ),
                border_color,
                getColor,
            )
            fborder_width = self._getFromData(
                fdata,
                (
                    "border-top-width",
                    "border-bottom-width",
                    "border-left-width",
                    "border-right-width",
                ),
                border_width,
                getSize,
            )

            frame_border = self._frame_boundary(
                border, pageBorder, fborder_color, fborder_width
            )

            # fix frame sizing problem.
            if static:
                x, y, w, h = getFrameDimensions(fdata, c.pageSize[0], c.pageSize[1])
            x, y, w, h = getCoords(x, y, w, h, c.pageSize)
            if w <= 0 or h <= 0:
                log.warning(
                    self.c.warning(
                        "Negative width or height of frame. Check @frame definitions."
                    )
                )

            frame = PmlFrame(
                x,
                y,
                w,
                h,
                id=fname,
                leftPadding=fpadding_left,
                rightPadding=fpadding_right,
                bottomPadding=fpadding_bottom,
                topPadding=fpadding_top,
                showBoundary=frame_border,
            )

            if static:
                frame.pisaStaticStory = []
                # What to do with content that outgrows the frame. A static
                # frame has no continuation, so the default keeps it by
                # shrinking rather than dropping it; see
                # PmlPageTemplate._paintStaticFrame.
                frame.pisaStaticOverflowMode = getKeepInFrameMode(
                    fdata.get("-pdf-keep-in-frame-mode", "shrink")
                )
                frame.pisaPages = self._framePages(fdata)
                c.frameStatic[static] = [frame, *c.frameStatic.get(static, [])]
                staticList.append(frame)
            else:
                frameList.append(frame)

        background = data.get("background-image")
        background_context = self.get_background_context(data)
        if background:
            # should be relative to the css file
            background = self.c.getFile(background, relative=self.c.cssParser.rootPath)

        if not frameList:
            if staticList:
                # Static frames but nowhere for the story to go. The frame
                # built below is a guess, and it may well sit on top of them.
                log.warning(
                    c.warning(
                        "missing explicit frame definition for content or just static"
                        " frames"
                    )
                )
            else:
                # No @frame at all, which is what most documents look like.
                # The default frame below is the whole point, not a fallback,
                # so this is not worth a warning.
                log.debug("No frame declared for @page %r, using the default", name)
            fname, static, border, x, y, w, h, data = self._pisaAddFrame(
                name, data, first=True, border=pageBorder, size=c.pageSize
            )
            x, y, w, h = getCoords(x, y, w, h, c.pageSize)
            if w <= 0 or h <= 0:
                log.warning(
                    c.warning(
                        "Negative width or height of frame. Check @page definitions."
                    )
                )

            frame_border = self._frame_boundary(
                border, pageBorder, border_color, border_width
            )

            frameList.append(
                PmlFrame(
                    x,
                    y,
                    w,
                    h,
                    id=fname,
                    leftPadding=padding_left,
                    rightPadding=padding_right,
                    bottomPadding=padding_bottom,
                    topPadding=padding_top,
                    showBoundary=frame_border,
                )
            )

        pt = PmlPageTemplate(id=name, frames=frameList, pagesize=c.pageSize)
        pt.pisaStaticList = staticList
        pt.pisaMarginBoxes = c.marginBoxes
        left, top, width, height = getFrameDimensions(data, *c.pageSize)
        pt.pisaPageMargins = (
            top,
            c.pageSize[0] - left - width,
            c.pageSize[1] - top - height,
            left,
        )
        pt.marks = parse_marks(data.get("marks", "none"))
        pt.bleed = parse_bleed(data.get("bleed"), pt.marks)
        pt.pisaBackground = background
        pt.backgroundContext = background_context

        if isLandscape:
            pt.pageorientation = pt.LANDSCAPE

        c.templateList[name] = pt
        c.template = None
        if pseudopage is None:
            c.pageRules[name] = (
                dict(data),
                c.marginBoxes,
                list(c.frameList),
                isLandscape,
            )
        c.frameList = []
        c.frameStaticList = []
        c.marginBoxes = {}

        pending = c.pendingFirstPages.pop(name, None) if pseudopage is None else None
        if pending is not None:
            first_data, c.marginBoxes, c.frameList, landscape, border = pending
            self.atPage(
                f"{name}_first",
                "first",
                first_data,
                isLandscape=landscape,
                pageBorder=border,
            )

        return {}, {}

    def atFrame(self, name: str, declarations) -> tuple[dict, dict]:
        if declarations:
            result = self.ruleset([self.selector("*")], declarations)
            # print "@BOX", name, declarations, result

            data = result[0]
            if data:
                try:
                    data = data.values()[0]
                except Exception:
                    data = data.popitem()[1]
                self.c.frameList.append(
                    self._pisaAddFrame(name, data, size=self.c.pageSize)
                )

        return {}, {}  # TODO: It always returns empty dicts?

    def atMarginBox(self, name: str, declarations) -> tuple[dict, dict]:
        """Keep a page-margin box's declarations for the @page around it."""
        data: dict = {}
        if declarations:
            result = self.ruleset([self.selector("*")], declarations)[0]
            if result:
                data = dict(next(iter(result.values())))
        self.c.marginBoxes.setdefault(name, {}).update(data)
        return {}, {}


def _merge_boxes(base: dict[str, dict], own: dict[str, dict]) -> dict[str, dict]:
    """Margin boxes of a page rule over those of the @page it builds on."""
    return {name: {**base.get(name, {}), **own.get(name, {})} for name in {*base, *own}}


class pisaCSSParser(css.CSSParser):
    def parseExternal(self, cssResourceName):
        oldRootPath = self.rootPath
        oldSourceName = self.sourceName
        cssFile = self.c.getFile(cssResourceName, relative=self.rootPath)
        if not cssFile:
            return None

        try:
            data = cssFile.getData()
            if data is None:
                # An unreadable import used to reach the parser as None and
                # leave a traceback in the log of any document with an @import
                # that does not resolve, instead of one readable line.
                log.warning(
                    "Could not read the imported stylesheet %r", cssResourceName
                )
                return None

            # Only now, because reading is what resolves the file: getData()
            # fills in the absolute uri. This used to be derived from the uri
            # as written, and Path("fonts.css").parent.resolve() is the
            # process working directory, so every url() in an imported sheet
            # -- a @font-face src, above all -- was looked for there.
            if self.rootPath and hasURLScheme(self.rootPath):
                self.rootPath = urlparse.urljoin(self.rootPath, cssResourceName)
            else:
                self.rootPath = getDirName(cssFile.getAbsPath() or cssFile.uri)

            self.sourceName = str(cssFile.getAbsPath() or cssResourceName)
            return self.parse(data)
        except Exception:
            log.exception("Error while parsing CSS file %r", cssResourceName)
            return None
        finally:
            # In a finally, because this used to sit inside the try: a sheet
            # that failed to parse left rootPath pointing at itself, and every
            # url() that came after was resolved against it.
            self.rootPath = oldRootPath
            self.sourceName = oldSourceName


class PageNumberText:
    def __init__(self, placeholder: str = "") -> None:
        # What the line is measured with until the page is known. A number
        # four digits wide needs its room reserved, or the line is laid out as
        # if it were empty and everything around it moves once the number
        # arrives. It comes from the example attribute of <pdf:pagenumber>.
        self.data: str = placeholder
        #: Whether the paragraph holding it set the number as it was laid out.
        self._resolved = False

    def resolve(self, doc) -> None:
        """Take the number of the page `doc` is laying out."""
        pageLabel = getattr(doc, "pageLabel", None)
        page = getattr(doc, "page", None)
        if page is not None:
            self.data = str(pageLabel(page) if pageLabel else page)
            self._resolved = True

    def _refresh(self) -> str:
        # Read on every use: each layout pass draws the flowable again, and
        # a later pass knows more (the page count, a renumbering). Only for
        # a paragraph laid out where no document says which page it is on.
        if not self._resolved and self.flowable.page is not None:
            self.data = str(self.flowable.page)
        return self.data

    def __contains__(self, key) -> bool:
        self._refresh()
        return False

    def split(self, text: str) -> list[str]:
        return [self._refresh()]

    def __getitem__(self, index: int) -> str:
        data = self._refresh()
        return data[index] if data else data

    def setFlowable(self, flowable: Flowable) -> None:
        self.flowable = flowable

    def __str__(self) -> str:
        return self._refresh()


class PageCountText:
    def __init__(self, *args, **kwargs) -> None:
        self.data: str = ""
        self._resolved = False

    def resolve(self, doc) -> None:
        """Take the page count `doc` has: the whole document's, from a second pass."""
        count = getattr(doc, "_page_count", None)
        if count:
            self.data = str(count)
            self._resolved = True

    def _refresh(self) -> str:
        if not self._resolved and self.flowable.pagecount is not None:
            self.data = str(self.flowable.pagecount)
        return self.data

    def __str__(self) -> str:
        return self._refresh()

    def __contains__(self, key) -> bool:
        self._refresh()
        return False

    def split(self, text: str) -> list[str]:
        return [self._refresh()]

    def __getitem__(self, index: int) -> str:
        data = self._refresh()
        return data if not data else data[index]

    def setFlowable(self, flowable: Flowable) -> None:
        self.flowable = flowable


class pisaContext:
    """
    Helper class for creation of reportlab story and container for
    various data.
    """

    def __init__(self, path: str = "", debug: int = 0, capacity: int = -1) -> None:
        #: font-family lists already reported as unknown, so a stylesheet
        #: that names a missing font on every element says it once.
        self._font_warned: set[tuple[str, ...]] = set()
        #: Characters already reported as having no glyph anywhere, so a
        #: paragraph of them says it once per character rather than per word.
        self._glyph_warned: set[str] = set()
        #: The characters _warn_missing_glyphs has looked at, per list of
        #: candidate faces.
        self._glyph_checked: dict[tuple, set[str]] = {}
        #: Messages warnOnce has already logged.
        self._said_once: set[str] = set()
        #: The absolute and fixed boxes, painted by the page template; see
        #: xhtml2pdf/builders/position.py.
        self.positioned: list = []
        #: The positioned ancestors of the element being read, innermost
        #: last: what an absolute box is placed against.
        self.positionStack: list = []
        self.fontList: dict[str, str] = copy.copy(default.DEFAULT_FONT)
        self.asianFontList: dict[str, str] = copy.copy(get_default_asian_font())
        self.anchorFrag: list = []
        self.anchorName: list = []
        self.fragAnchor: list = []
        #: The fragment identifiers some <a href="#..."> points at, collected
        #: before the document is laid out, so that an element's id becomes
        #: a destination only when something links to it.
        self.linkTargets: set[str] = set()
        self.fragList: list = []
        self.fragStack: list = []
        self.frameList: list = []
        self.frameStaticList: list = []
        #: The page-margin boxes of the @page being read: name -> declarations.
        self.marginBoxes: dict[str, dict] = {}
        #: What each plain @page declared, for its :first and :left/:right to
        #: build on: name -> (declarations, margin boxes, frames, landscape).
        self.pageRules: dict[str, tuple] = {}
        #: An @page :first read before the @page it belongs to, kept for it.
        self.pendingFirstPages: dict[str, tuple] = {}
        #: (name, text) of string-set, waiting for the next paragraph.
        self.pendingStringSets: list[tuple[str, str]] = []
        self.frameStatioundList: list = []
        self.log: list = []
        self.path: list = []
        self.story: list = []
        self.image: PmlImage | None = None
        self.indexing_story: PmlPageCount | None = None
        self.keepInFrameIndex = None
        self.node: Element | None = None
        self.template = None
        self.tableData: TableData = TableData()
        #: The side padding of <html> and <body>: what indents the page's
        #: content, tables included (see parser._take_page_padding).
        self.pageInset: tuple[float, float] = (0.0, 0.0)
        #: The flex container being collected, if the walk is inside one.
        self.flexData: FlexData = FlexData()
        self.err: int = 0
        self.fontSize: float = 0.0
        self.listCounter: int = 0
        self.uidctr: int = 0
        self.warn: int = 0
        self.cssDefaultText: str = ""
        self.cssText: str = ""
        self.cssCustomNames: frozenset[str] = frozenset()
        #: Each `property: value` var() substitution produced, parsed.
        self.cssVarCache: dict[tuple[str, str], dict] = {}
        #: The var() declarations already reported as unusable.
        self.cssVarWarned: set[tuple[str, str]] = set()
        #: Each stylesheet of the document as (text, name), in document order.
        #: Parsed one by one, so that a warning can say which one it is about
        #: and an @import -- what a <link> becomes -- is still at the top of
        #: its own sheet. Concatenated, a <link> after a <style> was an
        #: @import after the first rule and was dropped.
        self.cssSources: list[tuple[str, str]] = []
        #: Tags some rule selects by position; see parser.getCSSAttrCacheKey.
        self.cssPositionalTags: set[str] = set()
        #: Attributes some rule selects by; see parser.getCSSAttrCacheKey.
        self.cssAttributeNames: frozenset[str] = frozenset()
        #: The CSS properties already resolved for an element shape, keyed by
        #: parser.CSSAttrCacheKey. It belongs to the render rather than to the
        #: module: as a global it was shared by concurrent renders, and its
        #: entries outlived the document that filled them, so a parent node id
        #: reused after a collection could serve one document another's styles.
        #: The resolved CSS of the element being visited. Written by
        #: parser.CSSCollect on every element and read all over the parser;
        #: declared here because addTOC reads it before the walk has set it.
        self.cssAttr: CSSAttrs = CSSAttrs()
        self.cssAttrCache: dict = {}
        #: The same for ::before and ::after, keyed by (that key, pseudo),
        #: holding None for a pseudo-element with no content. See
        #: parser.CSSCollectPseudo.
        self.cssPseudoCache: dict = {}
        #: The CSS counters in scope where the walk of the document is.
        self.counters = Counters()
        #: The font size of <html>, which `rem` is relative to; None until
        #: <html> has been styled. See parser.resolveRootEm.
        self.rootFontSize: float | None = None
        #: Declarations dropped because their value is a CSS function this
        #: library cannot evaluate, as "property: function()". Filled by
        #: parser.CSSCollect and reported once when the document is done, the
        #: way unimplemented property names are.
        self.cssDroppedFunctions: set[str] = set()
        #: The same, by the source each was written in.
        self.cssDroppedFunctionSources: dict[str | None, set[str]] = {}
        #: The RTL language *name* ("arabic", "hebrew", ...) that drives text
        #: reshaping. Not a BCP 47 tag, so it is not what goes in /Lang.
        self.language: str = ""
        #: The document's language tag ("es-CR"), written to the PDF catalog as
        #: /Lang. Kept apart from `language` above: the two are different
        #: things that happen to share a word.
        self.lang_tag: str = ""
        self.text: str = ""
        self.frameStatic: dict = {}
        self.imageData: dict = {}
        self.templateList: dict = {}
        #: Whether the stylesheet wrote "@page body", which is the unnamed
        #: @page under its own name; see document.start_on_leading_template.
        self.bodyPageNamed: bool = False
        self.capacity: int = capacity
        #: Every table of contents in the document, by name; the unnamed one
        #: is under "". One instance per <pdf:toc>, because ReportLab keeps
        #: each index's state on the flowable itself and registers every
        #: appearance of it in the story: one instance shared by two tags is
        #: put in the story twice, runs beforeBuild twice a pass and never
        #: reaches a settled state, failing the whole render with "Index
        #: entries not resolved after 10 passes".
        self.tocs: dict[str, PmlTableOfContents] = {}
        #: Names entries asked for, so a name no <pdf:toc> declares can be
        #: reported once the document has been walked.
        self.tocNamesUsed: set[str] = set()
        self.multiBuild: bool = False
        self.pageSize: tuple[float, float] = A4
        #: The size the unnamed @page gives, which every @page starts from.
        self.bodyPageSize: tuple[float, float] = A4
        #: Background colour propagated from <body> to the page canvas,
        #: per CSS 2.1 14.2. None when body declares no background.
        self.pageCanvasBackground = None
        self.baseFontSize: float = getSize("12pt")
        self.frag: ParaFrag = getParaFrag(ParagraphStyle(f"default{self.UID()}"))
        self.fragBlock: ParaFrag = self.frag
        #: The marker of the list item being built, waiting for the first
        #: paragraph that item actually emits, together with the item's own
        #: frag. It cannot live on a frag: pushFrag clones, clone drops
        #: bulletText, so a block inside the <li> would never see it.
        self.pendingBullet: tuple[list, ParaFrag] | None = None
        self.fragStrip: bool = True
        self.force: bool = False
        self.dir: str = "ltr"

        #: External callback function for path calculations
        self.pathCallback = None

        # Store path to document
        self.pathDocument: str = path or "__dummy__"
        if not hasURLScheme(self.pathDocument) and not _is_windows_drive_path(
            self.pathDocument
        ):
            self.pathDocument = str(Path(self.pathDocument).absolute().resolve())
        self.pathDirectory: str = getDirName(self.pathDocument)
        #: What this document may fetch; see xhtml2pdf.config.resources.
        #: Set by pisaStory/pisaDocument, None outside a build.
        self.resource_policy: ResourceAccessPolicy | None = None

        self.meta: dict[str, str | tuple[float, float]] = {
            "author": "",
            "title": "",
            "subject": "",
            "keywords": "",
            "pagesize": A4,
        }

    @property
    def toc(self) -> PmlTableOfContents:
        """
        The document's table of contents, for callers that assume just one.

        `toc` was a plain attribute for the whole life of the library, always
        present and never None, and it is public enough to keep working. With
        several indexes there is still only one it can sensibly mean: the
        unnamed one, or failing that the first declared. Reading it before any
        <pdf:toc> is parsed creates the unnamed index rather than answering
        None, which is what the attribute promised.
        """
        if "" not in self.tocs:
            if self.tocs:
                return next(iter(self.tocs.values()))
            self.tocs[""] = PmlTableOfContents(notifyKind=tocNotifyKind())
        return self.tocs[""]

    @toc.setter
    def toc(self, value: PmlTableOfContents) -> None:
        self.tocs[""] = value

    @property
    def is_rtl(self) -> bool:
        """Whether the element being walked is written right to left."""
        return bool(getattr(self.frag, "rtl", False))

    def setDir(self, direction):
        """
        The writing direction of the element being walked.

        On the frag rather than on the context, because direction is
        inherited and bounded like any other inherited property: pisaLoop
        pushes a frag for each element and pops it when the element closes,
        so a dir on a <div> reaches what is inside it and stops there. It
        used to be one value for the whole document, set by whichever
        element declared it last and never put back, so a single
        `<p dir="rtl">` left every table after it with its columns reversed.

        A right-to-left line is aligned to the right, and put in the order it
        is drawn in only when it is drawn, line by line (Paragraph.displayLines):
        the text itself stays in the order it was written. An explicit
        text-align on the same element still wins.
        """
        self.dir = direction
        self._applyDir(self.frag, direction)

    def setDirForRest(self, direction) -> None:
        """
        The direction for the rest of the element this one is inside.

        <pdf:language> is a declaration, not a box: it is empty, so a
        direction put on its own frag would be popped again the moment the
        tag closed and reach nothing at all. It goes on the enclosing frag
        instead, where it lasts until that element closes -- which is what
        "from here on" means for a document that declares a language
        halfway down.
        """
        self.dir = direction
        self._applyDir(self.frag, direction)
        if self.fragStack:
            self._applyDir(self.fragStack[-1], direction)

    def _applyDir(self, frag, direction) -> None:
        frag.rtl = direction == "rtl"
        if direction == "rtl" and "text-align" not in self.cssAttr:
            frag.alignment = TA_RIGHT
        elif direction != "rtl" and frag.alignment == TA_RIGHT:
            # Put the alignment back with the direction; a document that
            # turns a language off is not asking to stay right-aligned.
            frag.alignment = TA_LEFT

    def UID(self):
        self.uidctr += 1
        return self.uidctr

    # METHODS FOR CSS
    def addCSS(self, value, sourceName: str | None = None):
        value = value.strip()
        if value.startswith("<![CDATA["):
            value = value[9:-3]
        if value.startswith("<!--"):
            value = value[4:-3]
        self.cssText += value.strip() + "\n"
        if sourceName is None:
            sourceName = f"<style> block {len(self.cssSources) + 1}"
        self.cssSources.append((value.strip(), sourceName))

    # METHODS FOR CSS
    def addDefaultCSS(self, value):
        value = value.strip()
        if value.startswith("<![CDATA["):
            value = value[9:-3]
        if value.startswith("<!--"):
            value = value[4:-3]
        self.cssDefaultText += value.strip() + "\n"

    def parseCSS(self):
        # This self-reference really should be refactored. But for now
        # we'll settle for using weak references. This avoids memory
        # leaks because the garbage collector (at least on cPython
        # 2.7.3) isn't aggressive enough.
        import weakref

        self.cssBuilder = pisaCSSBuilder(mediumSet=["all", "print", "pdf"])
        # self.cssBuilder.c = self
        self.cssBuilder._c = weakref.ref(self)
        pisaCSSBuilder.c = property(lambda self: self._c())

        self.cssParser = pisaCSSParser(self.cssBuilder)
        self.cssParser.rootPath = self.pathDirectory
        # self.cssParser.c = self
        self.cssParser._c = weakref.ref(self)
        pisaCSSParser.c = property(lambda self: self._c())

        self.css = self.cssBuilder.stylesheet(
            list(starmap(self._parseCSSSource, self.cssSources)), []
        )
        self.cssDefault = self._parseCSSSource(
            self.cssDefaultText, parser.DEFAULT_CSS_SOURCE
        )
        self.cssCascade = css.CSSCascadeStrategy(
            userAgent=self.cssDefault, user=self.css
        )
        self.cssCascade.parser = self.cssParser
        # Which tags any rule selects by position; see getCSSAttrCacheKey.
        self.cssPositionalTags = parser.getPositionalTagNames(self.cssCascade)
        self.cssAttributeNames = parser.getAttributeSelectorNames(self.cssCascade)
        #: Every custom property some rule declares, which is all an element
        #: can have besides those in its style attribute.
        self.cssCustomNames = frozenset(
            name for name in self.cssCascade.propertyNames if name.startswith("--")
        )

    def _parseCSSSource(self, text, sourceName):
        self.cssParser.sourceName = sourceName
        try:
            return self.cssParser.parse(text)
        finally:
            self.cssParser.sourceName = None

    # METHODS FOR STORY
    def addStory(self, data):
        self.story.append(data)

    def swapStory(self, story=None):
        story = story if story is not None else []
        self.story, story = copy.copy(story), copy.copy(self.story)
        return story

    def toParagraphStyle(self, first) -> ParagraphStyle:
        style = PmlParagraphStyle(
            "default%d" % self.UID(), keepWithNext=first.keepWithNext
        )

        copy_attrs(
            style,
            first,
            (
                "fontName",
                "fontSize",
                "letterSpacing",
                "wordSpacing",
                "backColor",
                "backgroundImage",
                "backgroundRepeat",
                "backgroundPosition",
                "spaceBefore",
                "spaceAfter",
                "leftIndent",
                "rightIndent",
                "firstLineIndent",
                "textColor",
                "alignment",
                "bulletIndent",
                "bulletRightIndent",
                "wordWrap",
                "borderTopStyle",
                "borderTopWidth",
                "borderTopColor",
                "borderBottomStyle",
                "borderBottomWidth",
                "borderBottomColor",
                "borderLeftStyle",
                "borderLeftWidth",
                "borderLeftColor",
                "borderRightStyle",
                "borderRightWidth",
                "borderRightColor",
                "borderTopLeftRadius",
                "borderTopRightRadius",
                "borderBottomRightRadius",
                "borderBottomLeftRadius",
                "paddingTop",
                "paddingBottom",
                "paddingLeft",
                "paddingRight",
                "borderPadding",
                # carried so PmlTableOfContents can read it off the level style
                "tocLeader",
            ),
        )

        # How a line wider than the paragraph ends: cut ("clip"), cut with a
        # mark ("ellipsis"), or left to stick out (None).
        style.textOverflow = None if first.overflow == "visible" else first.textOverflow

        style.leading = max(first.leading + first.leadingSpace, first.fontSize * 1.25)
        style.bulletFontName = first.bulletFontName or first.fontName
        style.bulletFontSize = first.fontSize

        # Border handling for Paragraph

        # Transfer the styles for each side of the border, *not* the whole
        # border values that reportlab supports. We'll draw them ourselves in
        # PmlParagraph.

        # If no border color is given, the text color is used (XXX Tables!)
        if (style.borderTopColor is None) and style.borderTopWidth:
            style.borderTopColor = first.textColor
        if (style.borderBottomColor is None) and style.borderBottomWidth:
            style.borderBottomColor = first.textColor
        if (style.borderLeftColor is None) and style.borderLeftWidth:
            style.borderLeftColor = first.textColor
        if (style.borderRightColor is None) and style.borderRightWidth:
            style.borderRightColor = first.textColor

        style.fontName = tt2ps(first.fontName, first.bold, first.italic)

        return style

    def addTOC(self, leader: str = "", name: str = "") -> None:
        if not self.node:
            return

        name = getTocName(name)
        if name in self.tocs:
            # Two indexes under one name cannot both be filled: an entry
            # carries a single name and ReportLab routes it by that alone.
            # Dropping the second is what keeps the document renderable:
            # the same flowable in the story twice exhausts the multiBuild
            # passes and fails the render.
            log.warning(
                "Ignoring a second <pdf:toc> for %s; a document can only have"
                " one table of contents per name.",
                f"name={name!r}" if name else "the unnamed table of contents",
            )
            return

        toc = PmlTableOfContents(notifyKind=tocNotifyKind(name))
        # The tag's own leader is the fallback for a level whose stylesheet
        # says nothing; per-level CSS wins over it.
        toc.defaultLeader = getTocLeader(leader) if leader else ""

        # The author's own classes, kept. This loop is the only way author CSS
        # reaches a table of contents, and it rewrites the node's class once
        # per level: a <pdf:toc class="compact"> whose class is not carried
        # through here never sees its own rule. Carrying them through is also
        # what makes one index of several selectable, as
        # `pdftoc.idx-figures.pdftoclevel0`.
        # getAttribute, not attributes["class"]: the map hands back a minidom
        # Attr node, and str() of one is its repr.
        hadClass = self.node.hasAttribute("class")
        authorClass = self.node.getAttribute("class") if hadClass else ""
        prefix = [c for c in (*authorClass.split(), getTocNameClass(name)) if c]

        # CSS2Frag writes into c.frag in place, and the HTML parser leaves
        # <pdf:toc /> open (see pisaTagPDFTOC.start), so the rest of the
        # document are its children and would inherit whatever level 19 left
        # behind. Not pushFrag: that calls newFrag, which would throw away
        # what <body> set. Restoring per level is wrong too -- a level that
        # declares nothing keeping what the level before it had is documented
        # behaviour, so the cascade across the twenty must stay cumulative.
        savedFrag, savedCssAttr = self.frag, self.cssAttr
        self.frag = savedFrag.clone()

        styles = []
        try:
            for i in range(20):
                self.node.setAttribute(
                    "class", " ".join([*prefix, "pdftoclevel%d" % i])
                )
                self.cssAttr = parser.CSSCollect(self.node, self)
                parser.CSS2Frag(
                    self,
                    {
                        "margin-top": 0,
                        "margin-bottom": 0,
                        "margin-left": 0,
                        "margin-right": 0,
                    },
                    isBlock=True,
                )
                pstyle = self.toParagraphStyle(self.frag)
                # A right-to-left index has its page numbers on the left and
                # its levels indented from the right. The stylesheet's
                # margin-left is a physical left: on a line set flush right
                # it only shortened the line, so every level lined up.
                pstyle.tocRTL = bool(self.frag.rtl)
                if pstyle.tocRTL:
                    pstyle.leftIndent, pstyle.rightIndent = (
                        pstyle.rightIndent,
                        pstyle.leftIndent,
                    )
                styles.append(pstyle)
        finally:
            # In a finally because CSS2Frag, unlike CSSCollect, does not
            # swallow what a stylesheet throws: a failure mid-loop would
            # otherwise leave "pdftoclevel13" on the node and poison the CSS
            # cache for everything keyed alongside it.
            if hadClass:
                self.node.setAttribute("class", authorClass)
            else:
                self.node.removeAttribute("class")
            self.frag, self.cssAttr = savedFrag, savedCssAttr

        toc.levelStyles = styles
        self.tocs[name] = toc
        self.addStory(toc)
        self.indexing_story = None

    def addPageCount(self) -> None:
        if not self.multiBuild:
            self.indexing_story = PmlPageCount()
            self.multiBuild = True

    @staticmethod
    def getPageCount(flow: Flowable) -> PageCountText:
        pc = PageCountText()
        pc.setFlowable(flow)
        return pc

    @staticmethod
    def addPageNumber(flow, placeholder: str = ""):
        pgnumber = PageNumberText(placeholder)
        pgnumber.setFlowable(flow)
        return pgnumber

    @staticmethod
    def dumpPara(_frags, _style):
        return

    def addPara(self, *, force: bool = False) -> None:
        force = force or self.force
        self.force = False

        # Find maximum lead
        maxLeading: int = 0
        # fontSize = 0
        for frag in self.fragList:
            leading = leadingFrom(frag.leadingSource, frag.fontSize) + frag.leadingSpace
            maxLeading = max(leading, frag.fontSize + frag.leadingSpace, maxLeading)
            frag.leading = leading

        # A page number or count is text too, only not known yet: it never
        # reaches self.text, and a paragraph holding nothing else -- a
        # footer cell with a lone <pdf:pagenumber/> -- used to be dropped.
        has_page_field = any(
            frag.pageNumber or frag.pageCount for frag in self.fragList
        )
        if force or ((self.text.strip() or has_page_field) and self.fragList):
            # A list item's marker belongs to the item, not to whichever frag
            # happens to be current, and it is claimed here -- by the first
            # paragraph the item really emits, which may well come from a
            # block nested inside the <li>. Inside this branch on purpose: an
            # addPara that emits nothing must not swallow the marker.
            if self.pendingBullet is not None and not self.fragBlock.bulletText:
                bullet, item_frag = self.pendingBullet
                self.fragBlock.bulletText = bullet
                # The indent and the font come from the item too. Taking them
                # from the emitting block would draw the marker at that block's
                # own left indent, pushing the first line right and breaking
                # the hanging indent, and would lose the base-14 font a square
                # or lower-greek marker has to be drawn in.
                self.fragBlock.bulletIndent = item_frag.bulletIndent
                self.fragBlock.bulletRightIndent = item_frag.bulletRightIndent
                self.fragBlock.bulletFontName = item_frag.bulletFontName
                self.pendingBullet = None

            # Update paragraph style by style of first fragment
            first = self.fragBlock
            style = self.toParagraphStyle(first)
            # style.leading = first.leading + first.leadingSpace
            if first.leadingSpace:
                style.leading = maxLeading
            else:
                style.leading = (
                    leadingFrom(first.leadingSource, first.fontSize)
                    + first.leadingSpace
                )

            bulletText = copy.copy(first.bulletText)
            first.bulletText = None

            # Add paragraph to story
            if force or self.fragAnchor or self.fragList:
                # We need this empty fragment to work around problems in
                # Reportlab paragraphs regarding backGround etc.
                if self.fragList:
                    # Reset not only text but also page#, otherwise you might end up with duplicate rendered page#s
                    self.fragList.append(
                        self.fragList[-1].clone(
                            text="", pageNumber=False, pageCount=False
                        )
                    )
                else:
                    blank = self.frag.clone()
                    blank.fontName = "Helvetica"
                    blank.text = ""
                    self.fragList.append(blank)

                # Built here and not earlier: the block above is the last
                # thing to append to fragList.
                frags = self.fragAnchor + self.fragList

                self.dumpPara(frags, style)
                # self.text is accumulated from frags that are already
                # reshaped, so it is not reshaped again here. The direction is
                # the paragraph's own, from its frag: self.dir is whatever was
                # declared last, which may belong to an earlier paragraph.
                para = PmlParagraph(
                    self.text,
                    style,
                    frags=frags,
                    bulletText=bulletText,
                    dir="rtl" if getattr(first, "rtl", False) else "ltr",
                )

                para.outline = first.outline
                para.outlineLevel = first.outlineLevel
                para.outlineOpen = first.outlineOpen
                para.tocName = first.tocName
                if para.outline and para.tocName:
                    # Recorded so a name no <pdf:toc> declares can be
                    # reported; the entry itself is simply never heard.
                    self.tocNamesUsed.add(para.tocName)
                para.keepWithNext = first.keepWithNext
                para.autoLeading = "max"
                if self.pendingStringSets:
                    para.stringSets = self.pendingStringSets
                    self.pendingStringSets = []

                if self.image:
                    para = PmlParagraphAndImage(
                        para, self.image, side=self.imageData.get("align", "left")
                    )

                self.addStory(para)

            self.fragAnchor = []
            first.bulletText = None

        # Reset data

        self.image = None
        self.imageData = {}

        self.clearFrag()

    def addAnchor(self, name: str) -> None:
        """Make `name` a destination at the start of the next paragraph."""
        # Important! Make sure that cbDefn is not inherited by other
        # fragments because of a bug in Reportlab!
        afrag = self.frag.clone()
        # These 3 lines are needed to fix an error with non internal fonts
        afrag.fontName = "Helvetica"
        afrag.bold = 0
        afrag.italic = 0
        afrag.cbDefn = ABag(kind="anchor", name=name, label="anchor")
        self.fragAnchor.append(afrag)
        self.anchorName.append(name)

    # METHODS FOR FRAG
    def clearFrag(self) -> None:
        self.fragList = []
        self.fragStrip = True
        self.text = ""

    def copyFrag(self, **kw):
        return self.frag.clone(**kw)

    def newFrag(self, **kw):
        self.frag = self.frag.clone(**kw)
        return self.frag

    def _appendFrag(self, frag) -> None:
        for part in self._byCoverage(frag):
            if part.link and part.link.startswith("#"):
                self.anchorFrag.append((part, part.link[1:]))
            self.fragList.append(part)

    def _byCoverage(self, frag) -> list:
        """
        `frag` split into runs, each in a family that can draw it.

        Every text fragment passes through here, which is why the split lives
        here rather than in addFrag's several branches. A fragment carrying a
        cbDefn -- an image, an inline block, the edge of an inline box -- has
        no text and is handed back untouched.
        """
        text = getattr(frag, "text", "")
        families = getattr(frag, "fontFamilies", None)
        if not text or not isinstance(text, str) or not families:
            return [frag]

        candidates = [tt2ps(family, frag.bold, frag.italic) for family in families]
        if frag.fontName not in candidates:
            candidates.insert(0, frag.fontName)
        self._warn_missing_glyphs(text, candidates)
        if len(candidates) < 2:
            return [frag]

        runs = split_by_coverage(text, candidates)
        if len(runs) == 1 and runs[0][1] == frag.fontName:
            return [frag]
        # Not `len(runs) < 2`: a fragment whose every character belongs to a
        # later family comes back as one run in that family, and returning
        # the fragment unchanged there threw the answer away. It is the whole
        # paragraph of Cyrillic or Hebrew that this happens to.
        parts = []
        for run, font_name in runs:
            part = frag.clone()
            part.text = run
            part.fontName = part.bulletFontName = font_name
            parts.append(part)
        return parts

    def _warn_missing_glyphs(self, text: str, candidates: list) -> None:
        """Say once per character that no family named has a glyph for it."""
        # Every fragment comes through here, and its characters are mostly
        # ones an earlier fragment in the same families already had looked at.
        checked = self._glyph_checked.setdefault(tuple(candidates), set())
        unchecked = set(text).difference(checked)
        checked.update(unchecked)
        for char in unchecked:
            if char.isspace() or char in self._glyph_warned:
                continue
            if any(font_has_glyph(name, char) for name in candidates):
                continue
            self._glyph_warned.add(char)
            log.warning(
                self.warning(
                    "No font this document has can draw %r (U+%04X); it will "
                    "come out blank or as a box. None of %s has a glyph for "
                    "it -- embed a font that covers the script with @font-face.",
                    char,
                    ord(char),
                    ", ".join(repr(name) for name in candidates),
                )
            )

    def _appendPreservingSpaces(self, line, baseFrag) -> None:
        """
        Append `line` with its spaces intact and unbreakable.

        Reportlab will not keep a run of spaces inside one fragment, so each
        space becomes an NBSP in a fragment of its own.
        """
        for piece in _SPACES.split(line):
            frag = baseFrag.clone()
            frag.text = NBSP if piece == " " else piece
            self._appendFrag(frag)

    # XXX Argument frag is useless!
    def addFrag(self, text="", frag=None):
        frag = baseFrag = self.frag.clone()

        # if sub and super are both on they will cancel each other out
        if frag.sub == 1 and frag.super == 1:
            frag.sub = 0
            frag.super = 0

        # XXX Has to be replaced by CSS styles like vertical-align and
        # font-size
        if frag.sub:
            frag.rise = -frag.fontSize * subFraction
            frag.fontSize = max(frag.fontSize - sizeDelta, 3)
        elif frag.super:
            frag.rise = frag.fontSize * superFraction
            frag.fontSize = max(frag.fontSize - sizeDelta, 3)

        # bold, italic, and underline
        frag.fontName = frag.bulletFontName = tt2ps(
            frag.fontName, frag.bold, frag.italic
        )
        if isinstance(text, PageNumberText | PageCountText):
            frag.text = text
            # self.text += frag.text
            self._appendFrag(frag)
            return

        # Replace &shy; with empty and normalize NBSP
        text = text.replace("\xad", "").replace("\xc2\xa0", NBSP).replace("\xa0", NBSP)

        text = apply_text_transform(text, getattr(frag, "textTransform", "none"))

        # CSS 2.1 16.6. Only `pre` used to have any effect; nowrap, pre-wrap
        # and pre-line all fell through to the collapsing branch below.
        #
        #   pre       newlines kept, spaces kept and unbreakable
        #   pre-wrap  the same; the spaces a browser would wrap inside are
        #             kept unbreakable here, which is as close as this gets
        #   pre-line  newlines kept, runs of spaces collapsed
        #   nowrap    newlines collapsed, spaces kept so the line cannot break
        white_space = frag.whiteSpace
        keeps_newlines = white_space in {"pre", "pre-wrap", "pre-line"}
        keeps_spaces = white_space in {"pre", "pre-wrap", "nowrap"}

        if keeps_newlines:
            # Handle by lines
            for text in _NEWLINES.split(text):
                # This is an exceptionally expensive piece of code
                self.text += text
                if ("\n" in text) or ("\r" in text):
                    # If EOL insert a linebreak
                    frag = baseFrag.clone()
                    frag.text = ""
                    frag.lineBreak = 1
                    self._appendFrag(frag)
                else:
                    # Handle tabs in a simple way
                    text = text.replace("\t", 8 * " ")
                    if keeps_spaces:
                        self._appendPreservingSpaces(text, baseFrag)
                    else:
                        frag = baseFrag.clone()
                        frag.text = " ".join(text.split())
                        self._appendFrag(frag)
        elif keeps_spaces:
            # nowrap: one line, and every space unbreakable so it stays one.
            self.text += text
            self._appendPreservingSpaces(" ".join(text.split()), baseFrag)
        else:
            for text in _NBSP.split(text):
                frag = baseFrag.clone()
                if text == NBSP:
                    self.force = True
                    frag.text = NBSP
                    self.text += text
                    self._appendFrag(frag)
                else:
                    frag.text = " ".join(("x" + text + "x").split())[1:-1]
                    shaped = shape_frag_text(frag.text, frag.fontName)
                    if shaped:
                        frag.text = shaped
                    if self.fragStrip:
                        frag.text = frag.text.lstrip()
                        if frag.text:
                            self.fragStrip = False
                    self.text += frag.text
                    self._appendFrag(frag)

    def pushFrag(self) -> None:
        self.fragStack.append(self.frag)
        self.newFrag()

    def pullFrag(self) -> None:
        self.frag = self.fragStack.pop()

    # XXX
    def _getFragment(self, line=20):
        try:
            return repr(" ".join(self.node.toxml().split()[:line]))
        except Exception:
            return ""

    @staticmethod
    def _getLineNumber() -> int:
        return 0

    def context(self, msg: str) -> str:
        return f"{msg!s}\n{self._getFragment(50)}"

    def warnOnce(self, msg: str) -> None:
        """Log `msg` as a warning the first time this document says it."""
        if msg in self._said_once:
            return
        self._said_once.add(msg)
        log.warning(self.warning(msg))

    def warning(self, msg, *args):
        self.warn += 1
        self.log.append(
            (
                default.PML_WARNING,
                self._getLineNumber(),
                str(msg),
                self._getFragment(50),
            )
        )
        try:
            return self.context(msg % args)
        except Exception:
            return self.context(msg)

    def error(self, msg, *args):
        self.err += 1
        self.log.append(
            (default.PML_ERROR, self._getLineNumber(), str(msg), self._getFragment(50))
        )
        try:
            return self.context(msg % args)
        except Exception:
            return self.context(msg)

    def getFile(self, name, relative=None) -> pisaFileObject | None:
        """Returns a file name or None."""
        if name is None:
            return None
        return getFile(
            name,
            relative or self.pathDirectory,
            callback=self.pathCallback,
            policy=self.resource_policy,
        )

    @staticmethod
    def _familyKeys(names) -> list[str]:
        """
        A font-family list as the font registry keys it.

        loadFont strips a leading "#" before registering -- that is the
        documented way to embed several TTFs that share one internal face
        name -- but the lookup did not, so a family declared as "#MY" and
        used as "#MY" registered under "my" and then found nothing. It has
        been quietly drawing in Helvetica since the convention was added.
        """
        if not isinstance(names, list):
            names = str(names).strip().split(",")
        return [str(name).strip().lstrip("#").lower() for name in names]

    def getFontNames(self, names) -> list[str]:
        """
        Every family of this font-family list that the document knows.

        CSS matches a font-family list per character, not per element: the
        first family that has the character is the one that draws it. Keeping
        the whole list is what makes that possible; getFontName answers the
        first of them, which is what everything that places a whole run wants.
        """
        resolved: list[str] = []
        for family in self._familyKeys(names):
            if family in self.asianFontList:
                font = self.asianFontList.get(family)
                set_asian_fonts(font)
            else:
                font = self.fontList.get(family)
            if font is not None and font not in resolved:
                resolved.append(font)
        return resolved

    def getFontName(self, names, default="helvetica", *, warn: bool = True):
        """
        The face to draw with: the first family this document knows.

        A family nobody registered used to fall through to Helvetica without
        a word, which is the single commonest reason for "my font was
        ignored": a misspelling, a @font-face whose src never arrived, or a
        system font that was never embedded all look the same from here, and
        all of them look like nothing at all.

        `warn` is for the one caller that asks on purpose for a font it does
        not expect to find and has a fallback of its own in mind.
        """
        resolved = self.getFontNames(names)
        if resolved:
            return resolved[0]
        fallback = self.fontList.get(default, None)
        if warn:
            self._warn_unknown_font(self._familyKeys(names), fallback)
        return fallback

    def _warn_unknown_font(self, tried, fallback) -> None:
        """Say once per document that a font-family reached nothing."""
        key = tuple(tried)
        if not key or key in self._font_warned:
            return
        self._font_warned.add(key)
        log.warning(
            self.warning(
                "None of the font families %s is known to this document, so %r "
                "is used instead. Embed the family with @font-face, or use one "
                "of the built-in names.",
                ", ".join(repr(name) for name in tried),
                fallback,
            )
        )

    def registerFont(self, fontname, alias=None):
        alias = alias if alias is not None else []
        self.fontList[str(fontname).lower()] = str(fontname)
        for a in alias:
            self.fontList[str(a)] = str(fontname)

    # TODO: convert to getFile to support remotes fonts
    def loadFont(
        self, names, src, encoding="WinAnsiEncoding", bold=0, italic=0
    ) -> bool:
        """Embed the font in `src` under `names`; return whether it is usable."""
        # XXX Just works for local filenames!
        if names and src:
            file = src
            src = file.uri

            log.debug("Load font %r", src)
            if isinstance(names, str) and names.startswith("#"):
                names = names.strip("#")
            if isinstance(names, list):
                fontAlias = names
            else:
                fontAlias = [x.lower().strip() for x in names.split(",") if x]

            # XXX Problems with unicode here
            fontAlias = [str(x) for x in fontAlias]
            fontName = fontAlias[0]

            font_type = None
            truetype = None
            if isinstance(file.instance, B64InlineURI):
                mimetype = file.getMimeType()
                if mimetype == "font/ttf":
                    font_type = "ttf"
                elif mimetype in SFNT_MIMETYPES:
                    font_type = "sfnt"
            else:
                parts = src.split(".")
                baseName, suffix = ".".join(parts[:-1]), parts[-1]
                suffix = suffix.lower()
                if suffix in {"ttf", "ttc"}:
                    font_type = "ttf"
                elif suffix in {"otf", "woff", "woff2"}:
                    font_type = "sfnt"
                elif suffix in {"afm", "pfb"}:
                    font_type = suffix

            if font_type == "sfnt":
                data = file.getData()
                if data and needs_conversion(data):
                    try:
                        truetype = to_truetype(data)
                    except (ImportError, FontConversionError) as e:
                        log.warning(
                            self.warning("Cannot embed the font %r: %s", src[:120], e)
                        )
                        return False
                font_type = "ttf"

            if font_type == "ttf":
                # determine full font name according to weight and style
                fullFontName = "%s_%d%d" % (fontName, bold, italic)

                # check if font has already been registered
                if fullFontName in self.fontList:
                    log.warning(
                        self.warning(
                            "Repeated font embed for %s, skip new embed ", fullFontName
                        )
                    )
                else:
                    # Register TTF font and special name
                    psName = registerTTFont(fullFontName, file, truetype)

                    # Add or replace missing styles
                    for is_bold in (0, 1):
                        for is_italic in (0, 1):
                            if (
                                "%s_%d%d" % (fontName, is_bold, is_italic)
                            ) not in self.fontList:
                                addMapping(fontName, is_bold, is_italic, psName)

                    # Register "normal" name and the place holder for style
                    self.registerFont(fontName, [*fontAlias, fullFontName, psName])

            elif font_type in {"afm", "pfb"}:
                if font_type == "afm":
                    afm = file.getNamedFile()
                    tfile = pisaFileObject(baseName + ".pfb", basepath=file.basepath)
                    pfb = tfile.getNamedFile()
                else:
                    pfb = file.getNamedFile()
                    tfile = pisaFileObject(baseName + ".afm", basepath=file.basepath)
                    afm = tfile.getNamedFile()

                # determine full font name according to weight and style
                fullFontName = "%s_%d%d" % (fontName, bold, italic)

                # check if font has already been registered
                if fullFontName in self.fontList:
                    log.warning(
                        self.warning(
                            "Repeated font embed for %s, skip new embed", fontName
                        )
                    )
                else:
                    # Include font
                    face = pdfmetrics.EmbeddedType1Face(afm, pfb)
                    fontNameOriginal = face.name
                    pdfmetrics.registerTypeFace(face)
                    # print fontName, fontNameOriginal, fullFontName
                    justFont = pdfmetrics.Font(fullFontName, fontNameOriginal, encoding)
                    pdfmetrics.registerFont(justFont)

                    # Add or replace missing styles
                    for is_bold in (0, 1):
                        for is_italic in (0, 1):
                            if (
                                "%s_%d%d" % (fontName, is_bold, is_italic)
                            ) not in self.fontList:
                                addMapping(
                                    fontName, is_bold, is_italic, fontNameOriginal
                                )

                    # Register "normal" name and the place holder for style
                    self.registerFont(
                        fontName, [*fontAlias, fullFontName, fontNameOriginal]
                    )
            else:
                log.warning(self.warning("wrong attributes for <pdf:font>"))
                return False
            return True
        return False
