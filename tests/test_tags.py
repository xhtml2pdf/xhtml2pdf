import base64
import hashlib
import io
import logging
import re
from pathlib import Path
from typing import NamedTuple
from unittest import TestCase
from xml.dom import minidom

from PIL import Image
from pypdf import PdfReader
from pypdf.generic import ArrayObject
from reportlab.pdfbase.pdfmetrics import stringWidth

from xhtml2pdf import pisa, tags
from xhtml2pdf.charts import HorizontalLine
from xhtml2pdf.context import pisaContext
from xhtml2pdf.document import pisaStory
from xhtml2pdf.parser import AttrContainer, pisaGetAttributes
from xhtml2pdf.xhtml2pdf_reportlab import PmlTableOfContents, tocNotifyKind


class PisaTagTestCase(TestCase):
    def test_alphabetic_list_labels_after_z(self) -> None:
        cases = ((26, "Z"), (27, "AA"), (28, "AB"), (52, "AZ"), (53, "BA"), (703, "AAA"))
        for start, expected in cases:
            for style, label in (("A", expected), ("a", expected.lower())):
                with self.subTest(start=start, style=style):
                    output = io.BytesIO()
                    html = f'<ol type="{style}" start="{start}"><li>item</li></ol>'
                    pisa.CreatePDF(html, dest=output)
                    text = PdfReader(output).pages[0].extract_text()
                    self.assertIn(f"{label}. item", text)

    def test_pisa_tag_will_set_attrs_on_init(self) -> None:
        dom = minidom.parseString("<unit>test</unit>")
        element = dom.getElementsByTagName("unit")[0]
        attrs = AttrContainer({})
        instance = tags.pisaTag(element, attrs)
        self.assertEqual(instance.node, element)
        self.assertEqual(instance.tag, "unit")
        self.assertEqual(instance.attr, {})


class PisaTagOLTestCase(TestCase):
    def test_pisa_ol_tag_start_attr(self) -> None:
        dom = minidom.parseString('<ol start="10"><li>item</li></ol>')
        element = dom.getElementsByTagName("ol")[0]
        context = pisaContext()
        attrs = pisaGetAttributes(context, element.tagName.lower(), element.attributes)
        instance = tags.pisaTagOL(element, attrs)
        instance.start(context)
        self.assertEqual(instance.node, element)
        self.assertEqual(context.listCounter, 9)

    def test_a_start_that_is_not_a_number_counts_from_one(self) -> None:
        dom = minidom.parseString('<ol start="abc"><li>item</li></ol>')
        element = dom.getElementsByTagName("ol")[0]
        context = pisaContext()
        attrs = pisaGetAttributes(context, element.tagName.lower(), element.attributes)
        tags.pisaTagOL(element, attrs).start(context)
        self.assertEqual(context.listCounter, 0)


class ListMarkerFaceTestCase(TestCase):
    """
    A list's number is drawn by the first family of the list that has it.

    The marker took the first family alone, so with a face that has no digits
    first -- a Hebrew subset, or ZapfDingbats here -- "1." came out blank or
    as dingbats, with no warning, while the item's text fell back as CSS says.
    """

    @staticmethod
    def marker_run(family: str) -> str:
        dest = io.BytesIO()
        pisa.CreatePDF(
            f'<ol style="font-family: {family}"><li>uno</li></ol>', dest=dest
        )
        page = PdfReader(io.BytesIO(dest.getvalue())).pages[0]
        fonts = {
            str(name): str(font.get_object()["/BaseFont"])
            for name, font in page["/Resources"]["/Font"].items()
        }
        stream = page.get_contents().get_data().decode("latin-1")
        name, text = re.findall(r"(/F\d+) [\d.]+ Tf[^()]*\(([^)]*)\) Tj", stream)[0]
        return f"{fonts[name]} {text}"

    def test_the_number_falls_back_with_the_text(self) -> None:
        self.assertEqual("/Helvetica 1.", self.marker_run("ZapfDingbats, Helvetica"))

    def test_a_number_no_family_can_draw_is_announced(self) -> None:
        with self.assertLogs("xhtml2pdf", level="WARNING") as logged:
            self.marker_run("ZapfDingbats")
        self.assertTrue(any("'1' (U+0031)" in line for line in logged.output))


class ListImageMarkerTestCase(TestCase):
    def test_an_svg_marker_is_drawn_as_vectors(self) -> None:
        """No raster backend is needed: the marker is a path, not an image."""
        svg = (
            '<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10">'
            '<rect width="10" height="10" fill="#00f"/></svg>'
        )
        uri = "data:image/svg+xml;base64," + base64.b64encode(svg.encode()).decode()
        dest = io.BytesIO()
        result = pisa.CreatePDF(
            f"<ul style=\"list-style-image: url('{uri}')\"><li>uno</li></ul>", dest=dest
        )
        self.assertFalse(result.err)
        page = PdfReader(io.BytesIO(dest.getvalue())).pages[0]
        self.assertNotIn("/XObject", page["/Resources"])
        stream = page.get_contents().get_data().decode("latin-1")
        self.assertRegex(stream, r"\b0 0 1 rg\b")


class HollowMarkerTestCase(TestCase):
    """circle is the disc bullet drawn in outline, in the item's colour."""

    @staticmethod
    def stream(html: str) -> str:
        dest = io.BytesIO()
        pisa.CreatePDF(html, dest=dest)
        page = PdfReader(io.BytesIO(dest.getvalue())).pages[0]
        return page.get_contents().get_data().decode("latin-1")

    def test_circle_strokes_the_bullet(self) -> None:
        stream = self.stream(
            '<ul style="list-style-type: circle; color: #ff0000"><li>uno</li></ul>'
        )
        bullet = re.search(r"1 Tr\s*(.*?)\s*0 Tr", stream, re.DOTALL)
        self.assertIsNotNone(bullet)
        self.assertRegex(stream, r"\b1 0 0 RG\b")
        self.assertRegex(stream, r"\b[\d.]+ w\b")

    def test_disc_and_nested_lists_fill_or_stroke_as_they_say(self) -> None:
        self.assertNotIn(" Tr", self.stream("<ul><li>uno</li></ul>"))
        # A list inside a list is circle by default.
        self.assertIn("1 Tr", self.stream("<ul><li>uno<ul><li>dos</li></ul></li></ul>"))

    def test_rtl_circle_strokes_too(self) -> None:
        stream = self.stream(
            '<ul dir="rtl" style="list-style-type: circle"><li>uno</li></ul>'
        )
        self.assertIn("1 Tr", stream)


class BadInputKeepsTheDocumentTestCase(TestCase):
    """
    Three tags used to let an exception from the value they were given escape
    and abort the conversion.

    A mistyped barcode, a chart whose JSON names no type and a <pdf:spacer/>
    without a height are all author mistakes worth a warning, not worth the
    document. Everything else in a stylesheet or in the markup degrades; these
    three did not. Nor did an integer attribute, <ol start> or <td colspan>,
    whose value was not a number.
    """

    @staticmethod
    def convert(body: str):
        story = io.BytesIO()
        html = f"<html><body>{body}</body></html>"
        return pisa.pisaDocument(io.StringIO(html), story)

    def assert_warns_and_converts(self, body: str, expected: str) -> None:
        with self.assertLogs("xhtml2pdf", level="WARNING") as logged:
            result = self.convert(body)

        self.assertEqual(0, result.err)
        self.assertTrue(any(expected in line for line in logged.output), logged.output)

    def test_a_value_the_symbology_cannot_encode(self) -> None:
        """The EAN13 widget in reportlab raised AttributeError."""
        self.assert_warns_and_converts(
            '<pdf:barcode value="abc" type="ean13"/>', "Cannot draw the EAN13 barcode"
        )

    def test_a_postal_code_that_does_not_fit(self) -> None:
        """And ValueError from the four-state one, hence the broad except."""
        self.assert_warns_and_converts(
            '<pdf:barcode value="abc" type="usps4s"/>',
            "Cannot draw the USPS_4State barcode",
        )

    def test_a_barcode_that_does_fit_is_untouched(self) -> None:
        with self.assertNoLogs("xhtml2pdf", level="WARNING"):
            self.assertEqual(
                0, self.convert('<pdf:barcode value="4006381333931" type="ean13"/>').err
            )

    def test_a_chart_with_no_type(self) -> None:
        """self.shapes[data["type"]] raised KeyError."""
        self.assert_warns_and_converts(
            '<canvas type="graph" width="200" height="100">'
            '{"data": [[1, 2]], "labels": ["a", "b"]}</canvas>',
            "with chart type None",
        )

    def test_a_chart_of_an_unknown_type(self) -> None:
        self.assert_warns_and_converts(
            '<canvas type="graph" width="200" height="100">'
            '{"type": "nosuch", "data": [[1, 2]], "labels": ["a", "b"]}</canvas>',
            "with chart type 'nosuch'",
        )

    def test_a_chart_whose_json_is_not_an_object(self) -> None:
        """data.get() on a list raised AttributeError."""
        self.assert_warns_and_converts(
            '<canvas type="graph" width="200" height="100">[1, 2]</canvas>',
            "with chart type None",
        )

    def test_a_chart_that_is_well_formed_still_draws(self) -> None:
        with self.assertNoLogs("xhtml2pdf", level="WARNING"):
            result = self.convert(
                '<canvas type="graph" width="200" height="100">'
                '{"type": "pie", "data": [1, 2], "labels": ["a", "b"]}</canvas>'
            )
        self.assertEqual(0, result.err)

    def test_a_spacer_with_no_height(self) -> None:
        """Spacer(1, None) raised TypeError on None + int."""
        self.assert_warns_and_converts(
            "<p>a</p><pdf:spacer/><p>b</p>", "Ignoring <pdf:spacer> with no height"
        )

    def test_a_list_start_that_is_not_a_number(self) -> None:
        """int("abc") raised ValueError while reading the attributes."""
        self.assert_warns_and_converts(
            '<ol start="abc"><li>a</li></ol>', "Attribute 'start' expects an integer"
        )

    def test_a_colspan_that_is_not_a_number(self) -> None:
        self.assert_warns_and_converts(
            '<table><tr><td colspan="x">a</td><td>b</td></tr></table>',
            "Attribute 'colspan' expects an integer",
        )

    def test_a_rowspan_that_is_not_a_number(self) -> None:
        self.assert_warns_and_converts(
            '<table><tr><td rowspan="x">a</td></tr><tr><td>b</td></tr></table>',
            "Attribute 'rowspan' expects an integer",
        )


class CorruptImageTestCase(TestCase):
    """
    An image that cannot be decoded is left out, not the whole document.

    Its header is all that is read until it is drawn, so a truncated PNG got
    through and then raised from inside ReportLab's drawImage, ending the
    conversion -- as an <img>, a list marker, a background or a page
    background alike.
    """

    PNG = (Path(__file__).parent / "samples" / "img" / "denker.png").read_bytes()

    def assert_left_out(self, html: str) -> None:
        uri = (
            "data:image/png;base64,"
            + base64.b64encode(self.PNG[: len(self.PNG) // 2]).decode()
        )
        dest = io.BytesIO()
        with self.assertLogs("xhtml2pdf", level="WARNING") as logged:
            result = pisa.pisaDocument(
                io.StringIO(f"<html><body>{html.format(uri=uri)}</body></html>"), dest
            )
        self.assertEqual(0, result.err)
        self.assertIn(
            "after", PdfReader(io.BytesIO(dest.getvalue())).pages[0].extract_text()
        )
        self.assertTrue(
            any("decode" in line or "background" in line for line in logged.output),
            logged.output,
        )

    def test_an_img(self) -> None:
        self.assert_left_out('<img src="{uri}"><p>after</p>')

    def test_a_list_marker(self) -> None:
        self.assert_left_out(
            "<ul style=\"list-style-image: url('{uri}')\"><li>after</li></ul>"
        )

    def test_a_background(self) -> None:
        self.assert_left_out("<p style=\"background-image: url('{uri}')\">after</p>")

    def test_a_page_background(self) -> None:
        self.assert_left_out(
            "<style>@page {{ background-image: url('{uri}') }}</style><p>after</p>"
        )


class DistinctImagesTestCase(TestCase):
    """Every image is drawn with its own pixels; a repeated one is embedded once."""

    @staticmethod
    def png_uri(color: tuple[int, int, int, int]) -> str:
        buf = io.BytesIO()
        Image.new("RGBA", (64, 48), color).save(buf, format="PNG")
        return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()

    def image_digests(self, uris: list[str]) -> list[str]:
        imgs = "".join(f'<img src="{uri}" width="64" height="48"/> ' for uri in uris)
        dest = io.BytesIO()
        result = pisa.pisaDocument(
            io.StringIO(f"<html><body><p>{imgs}</p></body></html>"), dest
        )
        self.assertEqual(0, result.err)
        xobjects = PdfReader(io.BytesIO(dest.getvalue())).pages[0]["/Resources"][
            "/XObject"
        ]
        return [
            hashlib.md5(x.get_object().get_data()).hexdigest()
            for x in xobjects.values()
        ]

    def test_different_pngs_stay_different(self) -> None:
        colors = [(255, 0, 0, 255), (0, 160, 0, 255), (0, 0, 255, 255)]
        digests = self.image_digests([self.png_uri(c) for c in colors])
        self.assertEqual(3, len(set(digests)))

    def test_the_same_png_twice_is_embedded_once(self) -> None:
        uri = self.png_uri((255, 0, 0, 255))
        self.assertEqual(1, len(self.image_digests([uri, uri])))


class ChartParametersTestCase(TestCase):
    """
    What a chart's JSON declares reaches the drawing as a value it can use.

    barWidth and barSpacing were read as strings, which the bar chart then
    added to numbers: the conversion ended in a TypeError. fontName had to be
    the face ReportLab registered ("noto sans_00"), not the family the
    stylesheet names; and a line chart's strokeColor was read as an int, so
    any colour was dropped without a word.
    """

    FONT = (
        Path(__file__).parent
        / "samples"
        / "font"
        / "Noto_Sans"
        / "NotoSans-Regular.ttf"
    )

    def convert(self, chart: str, head: str = "") -> bytes:
        dest = io.BytesIO()
        html = (
            f"<html><head>{head}</head><body>"
            f'<canvas type="graph" width="300" height="200">{chart}</canvas>'
            "</body></html>"
        )
        result = pisa.pisaDocument(io.StringIO(html), dest)
        self.assertEqual(0, result.err)
        return dest.getvalue()

    @staticmethod
    def fonts(pdf: bytes) -> set[str]:
        page = PdfReader(io.BytesIO(pdf)).pages[0]
        return {
            str(font.get_object()["/BaseFont"])
            for font in page["/Resources"]["/Font"].values()
        }

    def test_bar_lengths_are_numbers(self) -> None:
        for key in ("barWidth", "barSpacing"):
            with self.subTest(key):
                self.convert(
                    f'{{"type": "verticalbar", "data": [[1, 2, 3]], "{key}": 10}}'
                )

    def test_a_line_colour_is_kept(self) -> None:
        pdf = self.convert(
            '{"type": "horizontalline", "data": [[1, 2, 3]],'
            ' "strokeColor": "#ff00ff"}'
        )
        stream = PdfReader(io.BytesIO(pdf)).pages[0].get_contents().get_data()
        self.assertIn(b"1 0 1 RG", stream)

    def test_a_font_is_named_by_its_family(self) -> None:
        face = f'<style>@font-face {{ font-family: "Noto Sans"; src: url("{self.FONT}") }}</style>'
        pdf = self.convert(
            '{"type": "verticalbar", "data": [[1, 2]], "labels": ["a", "b"],'
            ' "categoryAxis": {"labels": {"fontName": "Noto Sans"}}}',
            head=face,
        )
        self.assertTrue(any("NotoSans" in name for name in self.fonts(pdf)))

    def test_a_base_14_face_is_left_alone(self) -> None:
        pdf = self.convert(
            '{"type": "verticalbar", "data": [[1, 2]], "labels": ["a", "b"],'
            ' "categoryAxis": {"labels": {"fontName": "Helvetica-Bold"}}}'
        )
        self.assertIn("/Helvetica-Bold", self.fonts(pdf))

    def axis_labels(self, chart: str) -> list[str]:
        text = PdfReader(io.BytesIO(self.convert(chart))).pages[0].extract_text()
        return text.split()

    def test_the_value_axis_starts_where_it_is_told(self) -> None:
        """The axis began at the smallest value, 40: valueAxis was not read."""
        for kind in ("verticalbar", "horizontalline"):
            with self.subTest(kind):
                labels = self.axis_labels(
                    f'{{"type": "{kind}", "data": [[40, 45, 50]],'
                    ' "labels": ["a", "b", "c"],'
                    ' "valueAxis": {"valueMin": 0, "valueMax": 60, "valueStep": 20}}'
                )
                self.assertEqual(["0", "20", "40", "60"], labels[3:])

    def test_the_value_axis_can_be_forced_to_zero(self) -> None:
        labels = self.axis_labels(
            '{"type": "verticalbar", "data": [[40, 45, 50]],'
            ' "labels": ["a", "b", "c"], "valueAxis": {"forceZero": true}}'
        )
        self.assertEqual("0", labels[3])

    def test_the_value_axis_grid_and_label_format(self) -> None:
        pdf = self.convert(
            '{"type": "verticalbar", "data": [[40, 50]], "labels": ["a", "b"],'
            ' "valueAxis": {"visibleGrid": true, "gridStrokeColor": "#ff00ff",'
            ' "labelTextFormat": "%d%%"}}'
        )
        page = PdfReader(io.BytesIO(pdf)).pages[0]
        self.assertIn(b"1 0 1 RG", page.get_contents().get_data())
        self.assertIn("50%", page.extract_text())

    LEGEND = '"legend": {"x": 230, "y": 150}'

    def test_a_bar_chart_has_a_legend_per_series(self) -> None:
        """The legend of a bar or line chart was always empty."""
        for kind in ("verticalbar", "horizontalline"):
            with self.subTest(kind):
                labels = self.axis_labels(
                    f'{{"type": "{kind}", "data": [[1, 2], [3, 4]],'
                    f' "labels": ["a", "b"], {self.LEGEND},'
                    ' "seriesNames": ["North", "South"]}'
                )
                self.assertEqual(["North", "South"], labels[:2])

    def test_a_series_without_a_name_is_numbered(self) -> None:
        labels = self.axis_labels(
            '{"type": "verticalbar", "data": [[1, 2], [3, 4]],'
            f' "labels": ["a", "b"], {self.LEGEND}}}'
        )
        self.assertEqual(["Series", "1", "Series", "2"], labels[:4])

    def test_the_authors_legend_is_kept(self) -> None:
        """ColorNamePairs from the JSON was emptied and refilled."""
        pdf = self.convert(
            '{"type": "verticalbar", "data": [[1, 2]], "labels": ["a", "b"],'
            ' "legend": {"x": 230, "y": 150,'
            ' "colorNamePairs": [["#ff00ff", "Mine"]]}}'
        )
        page = PdfReader(io.BytesIO(pdf)).pages[0]
        self.assertEqual("Mine", page.extract_text().split()[0])
        self.assertIn(b"1 0 1 rg", page.get_contents().get_data())

    def test_a_fourth_series_has_a_colour_of_its_own(self) -> None:
        """Three series styles, picked modulo three: the fourth was red again."""
        pdf = self.convert(
            '{"type": "verticalbar", "data": [[1], [2], [3], [4]], "labels": ["a"],'
            ' "seriesColors": ["#ff0000", "#00ff00", "#0000ff", "#ff00ff"]}'
        )
        stream = PdfReader(io.BytesIO(pdf)).pages[0].get_contents().get_data()
        self.assertIn(b"1 0 1 rg", stream)

    def test_a_pie_legend_is_unchanged(self) -> None:
        labels = self.axis_labels(
            '{"type": "pie", "data": [[1, 2, 3]], "labels": ["a", "b", "c"],'
            f" {self.LEGEND}}}"
        )
        self.assertEqual(["a", "1", "b", "2", "c", "3"], labels[:6])


class ChartWarningsTestCase(TestCase):
    """A chart property that does nothing says so."""

    @staticmethod
    def render(chart: str) -> None:
        pisa.pisaDocument(
            io.StringIO(
                f'<html><body><canvas type="graph" width="300" height="150">{chart}'
                "</canvas></body></html>"
            ),
            io.BytesIO(),
        )

    def json_warnings(self, chart: str) -> list[str]:
        """What is said about the chart's JSON, and only that."""
        found: list[str] = []
        handler = logging.Handler(logging.WARNING)
        handler.emit = lambda record: found.append(record.getMessage())
        logger = logging.getLogger("xhtml2pdf")
        level = logger.level
        logger.addHandler(handler)
        logger.setLevel(logging.WARNING)
        try:
            self.render(chart)
        finally:
            logger.removeHandler(handler)
            logger.setLevel(level)
        return [line for line in found if "in the JSON of" in line]

    def warnings(self, chart: str) -> list[str]:
        found = self.json_warnings(chart)
        self.assertTrue(found)
        return found

    def test_a_key_the_chart_does_not_read(self) -> None:
        (line,) = self.warnings(
            '{"type": "verticalbar", "data": [[1, 2]], "labels": ["a", "b"],'
            ' "barThickness": 5, "legend": {"x": 1, "colour": "red"}}'
        )
        self.assertIn("'barThickness'", line)
        self.assertIn("'legend.colour'", line)

    def test_a_value_the_property_does_not_take(self) -> None:
        (line,) = self.warnings(
            '{"type": "verticalbar", "data": [[1, 2]], "labels": ["a", "b"],'
            ' "barWidth": "wide"}'
        )
        self.assertIn("'barWidth'", line)
        self.assertIn("'wide'", line)

    def test_a_line_chart_takes_its_category_axis(self) -> None:
        chart = HorizontalLine()
        chart.set_properties(
            {
                "data": [[1, 2, 3]],
                "labels": ["a", "b", "c"],
                "categoryAxis": {"strokeColor": "red", "labels": {"angle": 30}},
            }
        )
        self.assertEqual(30, chart.categoryAxis.labels.angle)
        self.assertEqual(
            [],
            self.json_warnings(
                '{"type": "horizontalline", "data": [[1, 2, 3]],'
                ' "labels": ["a", "b", "c"], "categoryAxis": {"labels": {"angle": 30}}}'
            ),
        )

    def test_a_chart_that_uses_every_key_says_nothing(self) -> None:
        for chart in (
            (
                '{"type": "verticalbar", "data": [[1, 2]], "labels": ["a", "b"],'
                ' "barWidth": 5, "valueAxis": {"valueMin": 0},'
                ' "categoryAxis": {"labels": {"angle": 30}}}'
            ),
            (
                '{"type": "pie", "data": [3, 1], "labels": ["x", "y"],'
                ' "title": {"_text": "T", "x": 10, "y": 10},'
                ' "legend": {"x": 10, "y": 10}, "slices": {"strokeColor": "white"}}'
            ),
        ):
            with self.subTest(chart):
                self.assertEqual([], self.json_warnings(chart))


class SelfClosingTocTestCase(TestCase):
    """
    <pdf:toc /> puts the table of contents where it is written.

    The HTML parser ignores the self-closing slash on an element it does not
    know, so the tag stayed open and swallowed the rest of the document; with
    the contents emitted on the closing tag, they came out at the very end of
    the PDF. Both examples shipped with this repository are written that way.
    """

    HTML = "<html><body>{toc}<h1>One</h1><p>body text</p><h1>Two</h1></body></html>"

    def text(self, toc: str) -> str:
        dest = io.BytesIO()
        result = pisa.pisaDocument(io.StringIO(self.HTML.format(toc=toc)), dest)
        self.assertEqual(0, result.err)
        dest.seek(0)
        return PdfReader(dest).pages[0].extract_text() or ""

    def assert_contents_come_first(self, toc: str) -> None:
        text = self.text(toc)
        # The heading appears twice: once in the contents, once as itself. The
        # body text sits between them only if the contents came first.
        self.assertEqual(2, text.count("One"), text)
        self.assertLess(text.index("One"), text.index("body text"), text)
        self.assertLess(text.index("Two"), text.index("body text"), text)

    def test_the_self_closing_form(self) -> None:
        self.assert_contents_come_first("<pdf:toc />")

    def test_the_paired_form(self) -> None:
        self.assert_contents_come_first("<pdf:toc></pdf:toc>")


class CanvasGraphTestCase(TestCase):
    """
    A chart fills the box its <canvas> reserved, and stays inside it.

    The two were unrelated: the canvas reserved width x height while the chart
    kept reportlab's default geometry of 180x85 at (20, 10), so it sat small in
    a corner; and a chart that asked for more in its JSON simply drew past the
    box, over whatever was beside it. On top of that the drawing carried a pale
    rectangle pinned at (115, 25) and the size of the whole canvas, so it always
    stuck out to the right and above.
    """

    CSS = (
        "@page { size: a4;"
        " @frame f { left: 10mm; right: 10mm; top: 10mm; bottom: 10mm; } }"
    )
    CHART = (
        '{{"type": "verticalbar", "data": [[1, 2, 3]],'
        ' "labels": ["a", "b", "c"]{extra}}}'
    )

    def stream(self, canvas: str) -> str:
        dest = io.BytesIO()
        html = (
            f"<html><head><style>{self.CSS}</style></head>"
            f"<body><p>before</p>{canvas}<p>after</p></body></html>"
        )
        result = pisa.pisaDocument(io.StringIO(html), dest)
        self.assertEqual(0, result.err)
        dest.seek(0)
        page = PdfReader(dest).pages[0]
        contents = page.get("/Contents").get_object()
        if isinstance(contents, ArrayObject):
            data = b"".join(item.get_object().get_data() for item in contents)
        else:
            data = contents.get_data()
        return data.decode("latin-1")

    def drawn_size(self, canvas: str) -> tuple[float, float]:
        """How wide and tall what was actually drawn is, in its own space."""
        points = [
            (float(x), float(y))
            for x, y in re.findall(
                r"([\d.-]+) ([\d.-]+) (?:l|m)\b", self.stream(canvas)
            )
        ]
        xs = [x for x, _ in points]
        ys = [y for _, y in points]
        return max(xs) - min(xs), max(ys) - min(ys)

    @staticmethod
    def canvas(width: int, height: int, extra: str = "", style: str = "") -> str:
        chart = CanvasGraphTestCase.CHART.format(extra=extra)
        return (
            f'<canvas type="graph" width="{width}" height="{height}"{style}>'
            f"{chart}</canvas>"
        )

    def test_the_chart_fills_the_canvas(self) -> None:
        """It used to keep reportlab's 180x85 whatever the canvas asked for."""
        small = self.drawn_size(self.canvas(200, 100))
        large = self.drawn_size(self.canvas(350, 180))

        self.assertGreater(large[0], small[0] + 100)
        self.assertGreater(large[1], small[1] + 50)

    def test_a_chart_that_asks_for_more_gets_room_and_says_so(self) -> None:
        with self.assertLogs("xhtml2pdf", level="WARNING") as logged:
            width, height = self.drawn_size(
                self.canvas(200, 100, extra=', "width": 400, "height": 300')
            )

        self.assertGreater(width, 200)
        self.assertGreater(height, 100)
        self.assertTrue(
            any("do not fit in its" in line for line in logged.output), logged.output
        )

    def test_css_says_how_big_the_canvas_is(self) -> None:
        """Only the width and height attributes were read before."""
        attribute_only = self.drawn_size(self.canvas(200, 100))
        with_css = self.drawn_size(
            self.canvas(200, 100, style=' style="width:300pt;height:150pt"')
        )

        self.assertGreater(with_css[0], attribute_only[0] + 50)

    def test_a_chart_wider_than_the_frame_is_scaled_down(self) -> None:
        """The frame is about 538 points wide; the canvas asks for 900."""
        scales = set(
            re.findall(
                r"([\d.]+) 0 0 ([\d.]+) [\d.-]+ [\d.-]+ cm",
                self.stream(self.canvas(900, 200)),
            )
        )

        self.assertTrue(
            any(scale != ("1", "1") for scale in scales),
            f"nothing was scaled down: {scales}",
        )

    def test_no_background_unless_it_is_asked_for(self) -> None:
        """#f8fce8, the colour of the rectangle that used to be there."""
        self.assertNotIn(".972549 .988235 .909804", self.stream(self.canvas(200, 100)))

    def test_a_background_is_drawn_where_it_belongs(self) -> None:
        canvas = self.canvas(200, 100, extra=', "background": {"fillColor": "#ff0000"}')
        stream = self.stream(canvas)

        self.assertIn("1 0 0 rg", stream)
        self.assertIn("n 0 0 200 100 re", stream)


class CanvasPlacementTestCase(TestCase):
    """A chart takes the margins, padding and text-align of the block it is in."""

    CHART = (
        '<canvas type="graph" width="300" height="120">'
        '{"type": "verticalbar", "data": [[1, 2, 3]], "labels": ["a", "b", "c"]}'
        "</canvas>"
    )

    def runs(self, body: str) -> dict[str, tuple[float, float]]:
        """The (x, y) of each run of text, y up from the bottom of the page."""
        dest = io.BytesIO()
        result = pisa.pisaDocument(
            io.StringIO(
                "<html><head><style>p { margin: 0 }</style></head>"
                f"<body><p>before</p>{body}<p>after</p></body></html>"
            ),
            dest,
        )
        self.assertEqual(0, result.err)
        found: dict[str, tuple[float, float]] = {}

        def visit(text, cm, tm, _font, _size) -> None:
            if text.strip() and text.strip() not in found:
                found[text.strip()] = (
                    tm[4] * cm[0] + tm[5] * cm[2] + cm[4],
                    tm[4] * cm[1] + tm[5] * cm[3] + cm[5],
                )

        PdfReader(io.BytesIO(dest.getvalue())).pages[0].extract_text(visitor_text=visit)
        return found

    def test_the_margins_of_the_block_around_it(self) -> None:
        plain = self.runs(self.CHART)
        spaced = self.runs(f"<div style='margin: 40pt 0'>{self.CHART}</div>")
        self.assertAlmostEqual(plain["a"][1] - 40, spaced["a"][1], places=1)
        self.assertAlmostEqual(plain["after"][1] - 80, spaced["after"][1], places=1)

    def test_the_padding_of_the_block_around_it(self) -> None:
        plain = self.runs(self.CHART)
        padded = self.runs(
            f"<div style='padding: 30pt; border: 1pt solid red'>{self.CHART}</div>"
        )
        self.assertAlmostEqual(plain["a"][0] + 31, padded["a"][0], places=1)
        self.assertAlmostEqual(plain["a"][1] - 31, padded["a"][1], places=1)

    def test_the_text_around_it_in_its_block_is_kept(self) -> None:
        with self.assertNoLogs("xhtml2pdf", level="WARNING"):
            found = self.runs(f"<div>lead {self.CHART} tail</div>")
        # y grows up the page: the lead above the chart, the tail below it.
        self.assertGreater(found["lead"][1], found["a"][1])
        self.assertGreater(found["a"][1], found["tail"][1])

    def test_text_align_center_centres_it(self) -> None:
        plain = self.runs(self.CHART)
        centred = self.runs(f"<div style='text-align: center'>{self.CHART}</div>")
        self.assertGreater(centred["a"][0] - plain["a"][0], 100)


class FormFieldTestCase(TestCase):
    """
    A form describes fields; what is written inside the controls is not page
    content.

    <select> and <option> had classes but were never imported into the parser,
    so they were never dispatched -- the names sat commented out in the import
    list from #518 until #716 deleted the comment. The class would not have
    worked anyway: its options were the literal ["One", "Two", "Three"], its
    <option> handler did nothing, and the labels were typeset as ordinary text
    beside the widget.

    Around them, three more: <input value=""> and the contents of a <textarea>
    never reached the field, and <input type="radio"> was not an accepted type
    even though PmlInput has always drawn one.
    """

    @staticmethod
    def convert(body: str):
        dest = io.BytesIO()
        html = f"<html><body><form>{body}</form></body></html>"
        result = pisa.pisaDocument(io.StringIO(html), dest)
        dest.seek(0)
        return result, PdfReader(dest)

    def fields(self, body: str) -> dict:
        result, reader = self.convert(body)
        self.assertEqual(0, result.err)
        return reader.get_fields() or {}

    def page_text(self, body: str) -> str:
        _, reader = self.convert(body)
        return reader.pages[0].extract_text() or ""

    SELECT = (
        '<select name="claim">'
        "<option>Damage</option>"
        '<option selected="selected">Delay</option>'
        "<option>Shortage</option>"
        "</select>"
    )

    def test_a_select_becomes_a_choice_field(self) -> None:
        field = self.fields(self.SELECT)["claim"]

        self.assertEqual("/Ch", field.get("/FT"))
        self.assertEqual(["Damage", "Delay", "Shortage"], list(field.get("/Opt")))

    def test_the_selected_option_is_the_one_chosen(self) -> None:
        self.assertEqual("Delay", self.fields(self.SELECT)["claim"].get("/V"))

    def test_the_first_option_is_chosen_by_default(self) -> None:
        select = self.SELECT.replace(' selected="selected"', "")

        self.assertEqual("Damage", self.fields(select)["claim"].get("/V"))

    def test_the_labels_are_not_typeset_on_the_page(self) -> None:
        text = self.page_text(f"<p>Claim</p>{self.SELECT}")

        self.assertIn("Claim", text)
        self.assertNotIn("Damage", text)
        self.assertNotIn("Delay", text)

    def test_a_select_without_a_name_says_so(self) -> None:
        with self.assertLogs("xhtml2pdf", level="WARNING") as logged:
            self.assertEqual({}, self.fields("<select><option>a</option></select>"))

        self.assertTrue(any("no name" in line for line in logged.output), logged.output)

    def test_an_input_keeps_its_value(self) -> None:
        field = self.fields('<input type="text" name="ref" value="MER-4181">')["ref"]

        self.assertEqual("/Tx", field.get("/FT"))
        self.assertEqual("MER-4181", field.get("/V"))

    def test_a_textarea_keeps_its_contents(self) -> None:
        body = '<textarea name="notes" cols="20" rows="3">two lines</textarea>'
        field = self.fields(body)["notes"]

        self.assertEqual("two lines", field.get("/V"))
        self.assertNotIn("two lines", self.page_text(body))

    def test_a_hidden_input_is_a_field(self) -> None:
        body = '<input type="hidden" name="form_id" value="MER-CLAIM-2026">'
        field = self.fields(body)["form_id"]

        self.assertEqual("MER-CLAIM-2026", field.get("/V"))

    def test_a_radio_is_drawn_but_says_it_is_not_a_field(self) -> None:
        """A radio has no counterpart in pdfform; it used to become a text field."""
        with self.assertLogs("xhtml2pdf", level="WARNING") as logged:
            fields = self.fields('<input type="radio" name="mode" value="air">')

        self.assertNotIn("mode", fields)
        self.assertTrue(
            any("not a form field" in line for line in logged.output), logged.output
        )

    def test_a_checkbox_still_works(self) -> None:
        """What already worked has to keep working."""
        self.assertEqual(
            "/Btn", self.fields('<input type="checkbox" name="ok">')["ok"].get("/FT")
        )


class TocRun(NamedTuple):
    """One run of text drawn on a page: where, at what size, what."""

    x: float
    y: float
    size: float
    text: str


def toc_runs(html: str, page: int = 0) -> list[TocRun]:
    """
    Every run of text drawn on ``page``, left to right, top down.

    A table of contents is judged by where things land, not only by what the
    text says: whether the page number reaches the margin and whether a fill
    covers the gap are both positions, and extracted text alone shows neither.
    The size tells a page number drawn properly from one shrunk to fit.
    """
    dest = io.BytesIO()
    result = pisa.pisaDocument(io.StringIO(html), dest)
    assert result.err == 0
    out: list[TocRun] = []

    def visit(text, cm, tm, font_dict, font_size) -> None:  # noqa: ARG001
        if text and text.strip():
            out.append(
                TocRun(
                    round(tm[4] * cm[0], 1),
                    round(tm[5] * cm[3] + cm[5], 1),
                    round(font_size * tm[0], 2),
                    text.strip(),
                )
            )

    dest.seek(0)
    reader = PdfReader(dest)
    reader.pages[page].extract_text(visitor_text=visit)
    return sorted(out, key=lambda run: (-run.y, run.x))


def toc_chunks(html: str, page: int = 0) -> list[tuple[float, str]]:
    """``(x, text)`` for every chunk drawn on ``page``; see toc_runs."""
    return [(run.x, run.text) for run in toc_runs(html, page)]


def title_filling_the_line(html: str, word: str, filler: str) -> str:
    """
    A title for the index ``html`` lays out (``html % title``) that fits on
    one line by itself but leaves less room than its page number takes: the
    case where the number used to be shrunk to fit (#664).

    The line's width is read off a one-word entry, from where its text
    starts to where its number ends. The title is built out of ``word``, then
    of ``filler``, a narrow word that lands it close to the edge.
    """
    (toc,) = [
        flowable
        for flowable in pisaStory(html % word).story
        if isinstance(flowable, PmlTableOfContents)
    ]
    style = toc.levelStyles[0]

    def width(text: str) -> float:
        return stringWidth(text, style.fontName, style.fontSize)

    runs = toc_runs(html % word)
    line = max(run.x + width(run.text) for run in runs) - min(run.x for run in runs)

    title = word
    while width(f"{title} {word}") < line - 4 * width(word):
        title = f"{title} {word}"
    while width(f"{title} {filler}") <= line:
        title = f"{title} {filler}"
    assert line - width(title) < width("1"), (line, width(title))
    return title


class TocLeaderTestCase(TestCase):
    """
    The fill between a table of contents entry and its page number.

    The entry used to be one cell of a two-column table and the number
    another, of ReportLab's default 72pt, so the number stopped an inch short
    of the margin, nothing could sit between the two, and a long entry ran
    into the number. There is one column now, and ReportLab's own
    drawPageNumbers measures the gap and fills it.
    """

    BODY = (
        '<div style="page-break-after:always"><pdf:toc {attr}/></div>'
        "<h1>One</h1><h2>Sub</h2>"
    )

    def render(self, attr: str = "", css: str = "") -> list[tuple[float, str]]:
        return toc_chunks(
            "<html><head><style>%s</style></head><body>%s</body></html>"
            % (css, self.BODY.format(attr=attr))
        )

    #: The right edge of the default frame: A4 less a 1cm margin each side.
    RIGHT_EDGE = 555.3

    @staticmethod
    def numbers(chunks: list[tuple[float, str]]) -> list[tuple[float, str]]:
        return [(x, text) for x, text in chunks if text and text[-1].isdigit()]

    def test_the_page_number_reaches_the_margin(self) -> None:
        """It used to stop an inch short, at the two-column boundary."""
        numbers = self.numbers(self.render())

        self.assertTrue(numbers)
        for x, text in numbers:
            self.assertGreater(x + len(text) * 2, self.RIGHT_EDGE - 40, numbers)

    def test_nothing_is_drawn_between_by_default(self) -> None:
        entries = [text for _, text in self.render()]

        self.assertNotIn(".", "".join(entries))

    def test_each_named_fill(self) -> None:
        for name, glyph in (("dots", "."), ("dashes", "-"), ("line", "_")):
            with self.subTest(leader=name):
                drawn = "".join(
                    text for _, text in self.render(attr=f'leader="{name}"')
                )

                self.assertIn(glyph * 8, drawn)

    def test_space_leaves_no_mark(self) -> None:
        drawn = "".join(text for _, text in self.render(attr='leader="space"'))

        self.assertNotIn("..", drawn)
        self.assertTrue(self.numbers(self.render(attr='leader="space"')))

    def test_a_stylesheet_can_set_it(self) -> None:
        drawn = "".join(
            text for _, text in self.render(css="pdftoc { -pdf-toc-leader: dots }")
        )

        self.assertIn("........", drawn)

    def test_a_stylesheet_beats_the_attribute(self) -> None:
        drawn = "".join(
            text
            for _, text in self.render(
                attr='leader="dashes"', css="pdftoc { -pdf-toc-leader: dots }"
            )
        )

        self.assertIn("........", drawn)
        self.assertNotIn("--------", drawn)

    def test_a_level_can_differ_from_another(self) -> None:
        chunks = self.render(
            css=(
                "pdftoc.pdftoclevel0 { -pdf-toc-leader: none }"
                "pdftoc.pdftoclevel1 { -pdf-toc-leader: dots }"
            )
        )
        filled = [text for _, text in chunks if "...." in text]

        self.assertEqual(1, len(filled), chunks)

    def test_an_arbitrary_pattern_keeps_its_spacing(self) -> None:
        """
        The CSS engine strips the quotes before the value is converted, so a
        pattern arrives looking like a keyword; anything unrecognised is used
        as the fill, spacing included.
        """
        drawn = "".join(
            text for _, text in self.render(css='pdftoc { -pdf-toc-leader: "* " }')
        )

        self.assertIn("* * * * ", drawn)

    def test_a_level_is_indented_under_the_one_above(self) -> None:
        """DEFAULT_CSS indents .pdftoclevelN; there was no such rule at all."""
        chunks = self.render()
        entries = {text: x for x, text in chunks}

        self.assertLess(entries["One"], entries["Sub"])

    def test_a_long_entry_does_not_collide_with_its_number(self) -> None:
        """
        The two-column layout let a title run into the number. Here the number
        is placed from the right, after whatever the title left free.
        """
        title = "A heading long enough to reach across the whole line by itself"
        chunks = toc_chunks(
            "<html><body>"
            f'<div style="page-break-after:always"><pdf:toc leader="dots"/></div>'
            f"<h1>{title}</h1></body></html>"
        )
        joined = "".join(text for _, text in chunks)

        # the fill separates them; the number is never glued to the title
        self.assertNotIn(title + "1", joined)
        self.assertIn("..", joined)

    LONG = (
        '<html><body><div style="page-break-after:always"><pdf:toc leader="dots"/>'
        "</div><h1>%s</h1></body></html>"
    )

    def assertNumberOnTheLastLine(self, runs: list[TocRun]) -> None:
        """The number at the level's size, on the last line, after a fill."""
        (number,) = [run for run in runs if run.text.endswith("2")]
        lines = sorted({run.y for run in runs}, reverse=True)
        self.assertEqual(2, len(lines), runs)
        self.assertEqual(lines[-1], number.y, runs)
        self.assertEqual(max(run.size for run in runs), number.size, runs)
        self.assertIn("..", number.text)

    def test_a_title_filling_its_last_line_keeps_a_full_size_number(self) -> None:
        """
        A title that fit the line by itself left the number no room, and
        ReportLab shrank it in 10% steps to under a point (#664). Its last
        word goes to a line of its own instead, with the number after it.
        """
        title = title_filling_the_line(self.LONG, "heading", "i")

        self.assertNumberOnTheLastLine(toc_runs(self.LONG % title))

    def test_a_title_ending_in_a_space_keeps_its_number_full_size(self) -> None:
        """The marker sticks to the last word, not to a space after it."""
        title = title_filling_the_line(self.LONG, "heading", "i")

        self.assertNumberOnTheLastLine(toc_runs(self.LONG % f"{title} "))

    def test_a_short_title_is_unchanged(self) -> None:
        runs = toc_runs(self.LONG % "Short")

        self.assertEqual(1, len({run.y for run in runs}), runs)
        self.assertEqual(1, len({run.size for run in runs}), runs)

    def test_the_page_number_links_to_its_heading(self) -> None:
        """
        The fourth element of a TOCEntry. It also guards the bookmark key:
        a key that differs between multiBuild passes leaves the link dangling
        and ReportLab refuses to save the document at all.
        """
        dest = io.BytesIO()
        result = pisa.pisaDocument(
            io.StringIO(
                "<html><body>"
                '<div style="page-break-after:always"><pdf:toc /></div>'
                "<h1>One</h1><h2>Sub</h2></body></html>"
            ),
            dest,
        )
        self.assertEqual(0, result.err)

        dest.seek(0)
        annotations = PdfReader(dest).pages[0].get("/Annots")

        self.assertEqual(2, len(annotations or []))
        for annotation in annotations:
            self.assertEqual("/Link", annotation.get_object()["/Subtype"])


class NamedTocTestCase(TestCase):
    """
    More than one table of contents in a document.

    ReportLab has always been able to route several: notify broadcasts to
    every indexing flowable and each keeps what matches its own notifyKind.
    xhtml2pdf kept a single shared PmlTableOfContents and put that same object
    in the story once per tag, so two <pdf:toc> did not merely duplicate their
    entries -- beforeBuild ran twice a pass, the entries never settled, and
    the render failed with "Index entries not resolved after 10 passes".
    """

    CSS = "p.cap { -pdf-outline: true; -pdf-outline-level: 0; %s }"
    BODY = (
        '<div style="page-break-after:always"><pdf:toc {general}/></div>'
        '<div style="page-break-after:always"><pdf:toc name="figures" {figures}/></div>'
        "<h1>One</h1><h2>Sub</h2>"
        '<p class="cap">Figure 1. A diagram</p>'
        '<p class="cap">Figure 2. Another</p>'
    )

    def html(self, css: str = "", general: str = "", figures: str = "") -> str:
        return "<html><head><style>%s%s</style></head><body>%s</body></html>" % (
            self.CSS % "-pdf-toc-name: figures;",
            css,
            self.BODY.format(general=general, figures=figures),
        )

    def render(self, page: int, **kwargs) -> list[tuple[float, str]]:
        return toc_chunks(self.html(**kwargs), page=page)

    @staticmethod
    def texts(chunks: list[tuple[float, str]]) -> str:
        return "".join(text for _, text in chunks)

    def test_two_indexes_no_longer_exhaust_the_passes(self) -> None:
        """This document used to raise IndexError instead of rendering."""
        dest = io.BytesIO()

        result = pisa.pisaDocument(io.StringIO(self.html()), dest)

        self.assertEqual(0, result.err)

    def test_an_entry_goes_only_to_the_index_it_names(self) -> None:
        general = self.texts(self.render(0))
        figures = self.texts(self.render(1))

        self.assertIn("One", general)
        self.assertIn("Sub", general)
        self.assertNotIn("Figure 1", general)

        self.assertIn("Figure 1", figures)
        self.assertIn("Figure 2", figures)
        self.assertNotIn("Sub", figures)

    def test_each_index_keeps_its_own_fill(self) -> None:
        """
        The fill was a class attribute: with one index per document that never
        showed, but with two the last <pdf:toc> parsed set the fill for every
        index in the document.
        """
        kwargs = {"general": 'leader="dots"', "figures": 'leader="dashes"'}
        general = self.texts(self.render(0, **kwargs))
        figures = self.texts(self.render(1, **kwargs))

        self.assertIn("........", general)
        self.assertNotIn("--------", general)
        self.assertIn("--------", figures)
        self.assertNotIn("........", figures)

    def test_an_index_can_be_styled_by_its_name(self) -> None:
        """The idx-<name> class is the only handle a stylesheet has on one."""
        css = "pdftoc.idx-figures.pdftoclevel0 { margin-left: 4cm }"
        moved = {text: x for x, text in self.render(1, css=css)}
        plain = {text: x for x, text in self.render(1)}

        self.assertGreater(moved["Figure 1. A diagram"], plain["Figure 1. A diagram"])
        self.assertEqual(
            {text: x for x, text in self.render(0, css=css)}["One"],
            {text: x for x, text in self.render(0)}["One"],
        )

    def test_a_name_is_matched_whatever_its_case(self) -> None:
        chunks = toc_chunks(
            "<html><head><style>"
            "p.cap { -pdf-outline: true; -pdf-toc-name: FIGURES; }"
            "</style></head><body>"
            '<div style="page-break-after:always"><pdf:toc name="Figures"/></div>'
            '<p class="cap">Figure 1</p></body></html>'
        )

        self.assertIn("Figure 1", self.texts(chunks))

    def test_an_entry_naming_no_index_is_reported(self) -> None:
        """It is dropped -- but its bookmark and destination still happen."""
        dest = io.BytesIO()

        with self.assertLogs("xhtml2pdf.parser", level="WARNING") as logs:
            result = pisa.pisaDocument(
                io.StringIO(
                    "<html><head><style>h1 { -pdf-toc-name: nowhere }</style>"
                    "</head><body><pdf:toc /><h1>One</h1></body></html>"
                ),
                dest,
            )

        self.assertEqual(0, result.err)
        self.assertIn("nowhere", "".join(logs.output))
        dest.seek(0)
        self.assertTrue(PdfReader(dest).outline)

    def test_a_second_index_with_the_same_name_is_dropped(self) -> None:
        dest = io.BytesIO()

        with self.assertLogs("xhtml2pdf.context", level="WARNING") as logs:
            result = pisa.pisaDocument(
                io.StringIO(
                    "<html><body><pdf:toc /><pdf:toc />"
                    '<div style="page-break-after:always"></div>'
                    "<h1>One</h1></body></html>"
                ),
                dest,
            )

        self.assertEqual(0, result.err)
        self.assertIn("second <pdf:toc>", "".join(logs.output))
        dest.seek(0)
        text = PdfReader(dest).pages[0].extract_text()
        self.assertEqual(1, text.count("One"), text)

    def test_the_unnamed_kind_is_what_reportlab_expects(self) -> None:
        """A third party calling doc.notify("TOCEntry", ...) must still land."""
        self.assertEqual("TOCEntry", tocNotifyKind())
        self.assertEqual("TOCEntry", tocNotifyKind(""))
        self.assertNotEqual("TOCEntry", tocNotifyKind("figures"))


class TocWithoutEntriesTestCase(TestCase):
    """
    ReportLab's placeholder row is scaffolding for the pass that has no page
    numbers yet. Nothing stopped the build settling while it was still on the
    page, so a table of contents nobody wrote to shipped the words
    "Placeholder for table of contents" to the reader -- a failure that named
    indexes make easy to hit.
    """

    def text(self, html: str) -> str:
        dest = io.BytesIO()
        result = pisa.pisaDocument(io.StringIO(html), dest)
        self.assertEqual(0, result.err)
        dest.seek(0)
        return "".join(page.extract_text() for page in PdfReader(dest).pages)

    def test_an_index_nobody_writes_to_prints_nothing(self) -> None:
        text = self.text("<html><body><pdf:toc /><p>Body</p></body></html>")

        self.assertNotIn("Placeholder", text)
        self.assertIn("Body", text)

    def test_a_named_index_nobody_writes_to_prints_nothing(self) -> None:
        text = self.text(
            '<html><body><pdf:toc /><pdf:toc name="figures" />'
            "<h1>One</h1></body></html>"
        )

        self.assertNotIn("Placeholder", text)
        self.assertIn("One", text)


class TocFromContainersTestCase(TestCase):
    """
    A heading inside a table cell is an entry of the index.

    Its outline entry was made as it was drawn, but the index heard only of
    what the frame placed -- the table -- so the heading was in the PDF's
    outline and missing from <pdf:toc>. A cell's content is also wrapped in
    a keep-in-frame, which hid it the same way.
    """

    def index(self, body: str) -> str:
        dest = io.BytesIO()
        result = pisa.pisaDocument(
            io.StringIO(f"<html><body><pdf:toc /><pdf:nextpage />{body}</body></html>"),
            dest,
        )
        self.assertEqual(0, result.err)
        dest.seek(0)
        return PdfReader(dest).pages[0].extract_text()

    def test_a_heading_in_a_cell(self) -> None:
        index = self.index(
            "<h2>Outside</h2><table><tr><td><h2>Inside</h2></td></tr></table>"
        )
        self.assertIn("Outside", index)
        self.assertIn("Inside", index)

    def test_a_repeated_header_row_is_one_entry(self) -> None:
        rows = "".join(f"<tr><td>row {i}</td></tr>" for i in range(80))
        index = self.index(
            '<table repeat="1"><thead><tr><th><h3>Header</h3></th></tr></thead>'
            f"{rows}</table>"
        )
        self.assertEqual(1, index.count("Header"))

    def test_a_heading_in_a_keep_in_frame_block(self) -> None:
        index = self.index(
            '<div style="-pdf-keep-in-frame-mode: shrink"><h2>Kept</h2><p>x</p></div>'
        )
        self.assertIn("Kept", index)


class TocLevelStylesTestCase(TestCase):
    """
    addTOC reads the .pdftoclevelN styles by rewriting the class of the
    <pdf:toc> node twenty times and running the cascade again for each.
    """

    @staticmethod
    def positions(html: str, page: int = 1) -> dict[str, float]:
        return {text: x for x, text in toc_chunks(html, page=page)}

    def test_the_author_class_survives(self) -> None:
        """
        The loop used to overwrite the class outright, so <pdf:toc
        class="compact"> never saw its own rule -- and the leftover
        "pdftoclevel19" stayed on the node afterwards, where CSSCollect keys
        its cache on it.
        """
        body = (
            '<div style="page-break-after:always"><pdf:toc class="compact"/></div>'
            "<h1>One</h1>"
        )
        styled = self.positions(
            "<html><head><style>"
            "pdftoc.compact.pdftoclevel0 { margin-left: 3cm }"
            f"</style></head><body>{body}</body></html>",
            page=0,
        )
        plain = self.positions(f"<html><body>{body}</body></html>", page=0)

        self.assertGreater(styled["One"], plain["One"])

    def test_the_levels_do_not_leak_past_the_index(self) -> None:
        """
        CSS2Frag writes into c.frag in place, and the HTML parser leaves
        <pdf:toc /> open, so the rest of the document are its children and
        inherited whatever the twentieth level left behind.
        """
        body = "<pdf:toc /><h1>One</h1><p>Body text</p>"
        leaked = self.positions(
            "<html><head><style>"
            "pdftoc.pdftoclevel19 { margin-left: 6cm; color: #ff0000 }"
            f"</style></head><body>{body}</body></html>",
            page=0,
        )
        plain = self.positions(f"<html><body>{body}</body></html>", page=0)

        self.assertEqual(plain["Body text"], leaked["Body text"])


class OutlineNestingTestCase(TestCase):
    """
    A heading's outline entry goes under the nearest entry before it with a
    lower level, or at the top with none -- as Chrome's document outline does.
    """

    @staticmethod
    def outline(body: str) -> list[tuple[int, str]]:
        output = io.BytesIO()
        pisa.CreatePDF(f"<html><body>{body}</body></html>", dest=output)

        def flat(items, depth=0):
            for item in items:
                if isinstance(item, list):
                    yield from flat(item, depth + 1)
                else:
                    yield depth, item["/Title"]

        return list(flat(PdfReader(output).outline))

    def test_a_document_that_starts_at_h2(self) -> None:
        self.assertEqual(
            [(0, "A"), (1, "A1"), (0, "B")],
            self.outline("<h2>A</h2><h3>A1</h3><h2>B</h2>"),
        )

    def test_a_skipped_level_in_the_middle(self) -> None:
        self.assertEqual(
            [(0, "T"), (1, "Skip"), (1, "B")],
            self.outline("<h1>T</h1><h3>Skip</h3><h2>B</h2>"),
        )

    def test_a_deep_heading_before_a_top_one(self) -> None:
        self.assertEqual(
            [(0, "Deep"), (0, "Top")], self.outline("<h3>Deep</h3><h1>Top</h1>")
        )

    def test_headings_in_order_are_nested_as_before(self) -> None:
        self.assertEqual(
            [(0, "T"), (1, "S"), (2, "SS"), (1, "S2"), (0, "T2")],
            self.outline("<h1>T</h1><h2>S</h2><h3>SS</h3><h2>S2</h2><h1>T2</h1>"),
        )

    def test_a_table_of_contents_still_links_to_them(self) -> None:
        body = "<pdf:toc/><h2>A</h2><h4>Deep</h4><h2>B</h2>"

        self.assertEqual([(0, "A"), (1, "Deep"), (0, "B")], self.outline(body))


class ImageBorderRadiusTestCase(TestCase):
    """border-radius clips an image; with none it is drawn as before."""

    IMAGE = (
        Path(__file__).parent.parent
        / "testrender"
        / "data"
        / "source"
        / "img"
        / "test.jpg"
    ).as_uri()

    def _page(self, style: str, align: str = "") -> str:
        html = f'<p><img src="{self.IMAGE}" {align} style="width: 60pt; {style}"></p>'
        out = io.BytesIO()
        self.assertFalse(pisa.CreatePDF(html, dest=out).err)
        page = PdfReader(out).pages[0]
        return page.get_contents().get_data().decode("latin-1")

    def test_a_rounded_image_is_drawn_inside_a_curved_clip(self) -> None:
        for align in ("", 'align="left"'):
            with self.subTest(align=align or "inline"):
                content = self._page("border-radius: 50%", align)
                clip = re.search(r" W\*? n", content)
                assert clip is not None
                self.assertGreater(content.index(" Do"), clip.start())
                # An ellipse: four quarter curves.
                self.assertEqual(4, len(re.findall(r" c\b", content[: clip.start()])))

    def test_an_image_without_a_radius_has_no_clip(self) -> None:
        self.assertIsNone(re.search(r" W\*? n", self._page("")))


class LinkTargetTestCase(TestCase):
    """<a href="#x"> reaches any element with id="x" (#615)."""

    @staticmethod
    def links(html: str) -> tuple[list[int], PdfReader]:
        out = io.BytesIO()
        pisa.CreatePDF(html, dest=out)
        reader = PdfReader(io.BytesIO(out.getvalue()))
        targets = []
        for annot in reader.pages[0].get("/Annots", []):
            dest = annot.get_object().get("/Dest")
            if dest is not None:
                targets.append(reader.get_page_number(dest[0].get_object()))
        return targets, reader

    def test_a_heading_id_is_a_destination(self) -> None:
        targets, _reader = self.links(
            '<p><a href="#intro">intro</a></p><pdf:nextpage/><h2 id="intro">Intro</h2>'
        )
        self.assertEqual([1], targets)

    def test_ids_on_block_and_cell(self) -> None:
        targets, _reader = self.links(
            '<p><a href="#d">div</a> <a href="#c">cell</a></p><pdf:nextpage/>'
            '<div id="d">div</div><pdf:nextpage/><table><tr><td id="c">cell</td></tr></table>'
        )
        self.assertEqual([1, 2], targets)

    def test_a_name_still_works(self) -> None:
        targets, _reader = self.links(
            '<p><a href="#n">n</a></p><pdf:nextpage/><a name="n"></a><p>x</p>'
        )
        self.assertEqual([1], targets)

    def test_a_link_to_nothing_is_dropped(self) -> None:
        targets, _reader = self.links(
            '<p><a href="#missing">x</a></p><p id="other">y</p>'
        )
        self.assertEqual([], targets)


class RelativeLinkTestCase(TestCase):
    """<a href="other.pdf"> links to that file (#660); it used to be no link."""

    @staticmethod
    def actions(html: str) -> list[dict]:
        out = io.BytesIO()
        pisa.CreatePDF(html, dest=out)
        page = PdfReader(io.BytesIO(out.getvalue())).pages[0]
        return [
            {k: v for k, v in annot.get_object()["/A"].items() if k != "/D"}
            for annot in page.get("/Annots", [])
            if "/A" in annot.get_object()
        ]

    def test_a_pdf_is_opened(self) -> None:
        self.assertEqual(
            [{"/Type": "/Action", "/S": "/GoToR", "/F": "my file.pdf"}],
            self.actions('<p><a href="my%20file.pdf">x</a></p>'),
        )

    def test_anything_else_is_a_uri(self) -> None:
        for href in ("page.html", "docs/a.pdf#page=2", "../up.txt"):
            with self.subTest(href=href):
                self.assertEqual(
                    [{"/Type": "/Action", "/S": "/URI", "/URI": href}],
                    self.actions(f'<p><a href="{href}">x</a></p>'),
                )

    def test_on_an_image(self) -> None:
        image = Path(__file__).parent / "samples" / "img" / "denker.png"
        (action,) = self.actions(
            f'<p><a href="b.pdf"><img src="{image}" width="20" height="20"></a></p>'
        )
        self.assertEqual("/GoToR", action["/S"])

    def test_javascript_is_not_a_link(self) -> None:
        self.assertEqual(
            [], self.actions('<p><a href=" JavaScript:alert(1)">x</a></p>')
        )


class ImageLinkTestCase(TestCase):
    """<a href><img></a> is a link over the image (#491)."""

    IMAGE = Path(__file__).parent / "samples" / "img" / "denker.png"

    def annotations(self, html: str) -> list:
        out = io.BytesIO()
        pisa.CreatePDF(html.replace("IMG", str(self.IMAGE)), dest=out)
        page = PdfReader(io.BytesIO(out.getvalue())).pages[0]
        return [annot.get_object() for annot in page.get("/Annots", [])]

    def test_the_link_covers_the_image(self) -> None:
        (annot,) = self.annotations(
            '<p>x <a href="https://example.com/"><img src="IMG" width="40" height="80"></a></p>'
        )
        self.assertEqual("https://example.com/", annot["/A"]["/URI"])
        x1, y1, x2, y2 = (float(v) for v in annot["/Rect"])
        # 40x80 px is 30x60 pt.
        self.assertAlmostEqual(30, x2 - x1, places=0)
        self.assertAlmostEqual(60, y2 - y1, places=0)

    def test_an_internal_link_on_an_image(self) -> None:
        (annot,) = self.annotations(
            '<p><a href="#end"><img src="IMG" width="20" height="20"></a></p>'
            '<pdf:nextpage/><p id="end">end</p>'
        )
        self.assertIn("/Dest", annot)

    def test_a_link_to_nothing_on_an_image_is_dropped(self) -> None:
        self.assertEqual(
            [],
            self.annotations(
                '<p><a href="#missing"><img src="IMG" width="20" height="20"></a></p>'
            ),
        )


class RightToLeftTocTestCase(TestCase):
    """
    A right-to-left table of contents (#664): its page numbers were measured
    from the end of a title set flush right, found no room, shrank below a
    point and landed on the title's last letter; its levels were indented
    from the left, which a right-aligned line does not show.
    """

    FONT = Path(__file__).parent / "samples" / "font" / "Arabic_font"
    HTML = (
        "<html><head><style>@font-face {{ font-family: A; src: url({font}) }}"
        " body {{ font-family: A }}</style></head>"
        '<body dir="{dir}"><div style="page-break-after:always">'
        '<pdf:toc leader="dots"/></div>'
        "<h1>{h1}</h1><h2>{h2}</h2></body></html>"
    )

    def render(self, direction: str) -> list[tuple[float, str]]:
        h1, h2 = ("مقدمة", "الفصل") if direction == "rtl" else ("One", "Sub")
        return toc_chunks(
            self.HTML.format(
                font=self.FONT / "MarkaziText-Regular.ttf", dir=direction, h1=h1, h2=h2
            )
        )

    @staticmethod
    def numbers(chunks: list[tuple[float, str]]) -> list[tuple[float, str]]:
        return [(x, text) for x, text in chunks if text[0].isdigit()]

    def test_the_page_numbers_are_on_the_left(self) -> None:
        numbers = self.numbers(self.render("rtl"))
        self.assertEqual(2, len(numbers), self.render("rtl"))
        for x, text in numbers:
            # The left margin, with the fill running on from the number.
            self.assertLess(x, 40, numbers)
            self.assertIn(".", text)

    def test_left_to_right_is_unchanged(self) -> None:
        chunks = self.render("ltr")
        self.assertEqual([], self.numbers(chunks))
        self.assertEqual(2, sum(text[-1].isdigit() for _, text in chunks), chunks)

    def test_a_long_right_to_left_title_keeps_a_full_size_number(self) -> None:
        """
        The number of a title filling its last line shrank on the left just
        as it did on the right; the last word moves down to leave it room.
        """
        html = self.HTML.format(
            font=self.FONT / "MarkaziText-Regular.ttf", dir="rtl", h1="%s", h2="b"
        ).replace("<h2>b</h2>", "")
        title = title_filling_the_line(
            html, "مقدمة", "\u0627"
        )  # alef, the narrowest letter

        runs = toc_runs(html % title)
        (number,) = [run for run in runs if run.text[0].isdigit()]
        lines = sorted({run.y for run in runs}, reverse=True)
        self.assertEqual(2, len(lines), runs)
        self.assertEqual(lines[-1], number.y, runs)
        self.assertEqual(max(run.size for run in runs), number.size, runs)
        self.assertLess(number.x, 40, runs)

    def test_levels_are_indented_from_the_right(self) -> None:
        html = self.HTML.format(
            font=self.FONT / "MarkaziText-Regular.ttf", dir="rtl", h1="a", h2="b"
        )
        (toc,) = [
            flowable
            for flowable in pisaStory(html).story
            if isinstance(flowable, PmlTableOfContents)
        ]
        level0, level1 = toc.levelStyles[:2]
        self.assertTrue(level1.tocRTL)
        self.assertEqual(0, level1.leftIndent)
        self.assertGreater(level1.rightIndent, level0.rightIndent)
