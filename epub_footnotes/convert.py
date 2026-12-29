"""Convert an EPUB file to a PDF file."""
import re
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

import typst

from .book import Book, EpubError
from .notes import extract_notes
from .writer import Writer, quote, symbols_only

PAGE_SIZES = {
    "book": ("Book (6 × 9 in)", "152.4mm", "228.6mm"),
    "a5": ("A5", "148mm", "210mm"),
    "a4": ("A4", "210mm", "297mm"),
    "letter": ("US Letter", "215.9mm", "279.4mm"),
}
MARGINS = {"narrow": ("Narrow", 0.08), "normal": ("Normal", 0.12), "wide": ("Wide", 0.17)}
SPACING = {"tight": ("Tight", 0.55), "normal": ("Normal", 0.7), "loose": ("Loose", 0.95)}
NUMBERING = {
    "original": "Same as in the book",
    "chapter": "Restart every chapter",
    "page": "Restart every page",
    "book": "1, 2, 3… through the whole book",
}
DEFAULT_FONT = "Libertinus Serif"


@dataclass
class Options:
    page: str = "book"
    font: str = DEFAULT_FONT
    size: float = 11
    margins: str = "normal"
    spacing: str = "normal"
    numbering: str = "original"
    justify: bool = True
    contents: bool = True

    def __post_init__(self):
        for name, allowed in (("page", PAGE_SIZES), ("margins", MARGINS),
                              ("spacing", SPACING), ("numbering", NUMBERING)):
            if getattr(self, name) not in allowed:
                raise ValueError(f"{name} must be one of: {', '.join(allowed)}")
        if not 6 <= self.size <= 30:
            raise ValueError("The text size must be between 6 and 30.")


@dataclass
class Result:
    title: str
    notes: int
    warnings: list


class Images:
    """Copies the book's images into the folder that Typst reads."""

    SIGNATURES = ((b"\x89PNG", "png"), (b"\xff\xd8", "jpg"), (b"GIF8", "gif"))

    def __init__(self, book, folder):
        self.book, self.folder, self.known = book, folder, {}

    def add(self, path):
        if path not in self.known:
            self.known[path] = self._save(self.book.read(path) if path else None)
        return self.known[path]

    def add_svg(self, data):
        return self._save(data)

    def _save(self, data):
        if not data:
            return None
        kind = next((k for sig, k in self.SIGNATURES if data.startswith(sig)), None)
        if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            kind = "webp"
        elif kind is None and b"<svg" in data[:4000]:
            kind = "svg"
        if kind is None:
            return None
        name = f"image{len(list(self.folder.iterdir()))}.{kind}"
        (self.folder / name).write_bytes(data)
        return name


def font_names():
    """Fonts that can be used: Typst's own first, then the system's."""
    own = typst.Fonts(include_system_fonts=False).families()
    system = [f for f in typst.Fonts().families() if f not in own and not f.startswith(".")]
    return [f for f in own if "Math" not in f], system


def preamble(book, options, broken_images):
    _, width, height = PAGE_SIZES[options.page]
    edge = MARGINS[options.margins][1]
    leading = SPACING[options.spacing][1]
    lang = re.match(r"[a-z]{2,3}(?=-|_|$)", book.lang)
    reset = "counter(footnote).update(0)" if options.numbering == "page" else "none"
    return f"""
#let broken = ({"".join(quote(n) + ", " for n in sorted(broken_images))})
#set document(title: {quote(book.title)}, author: ({"".join(quote(a) + ", " for a in book.authors)}))
#set page(width: {width}, height: {height},
  margin: (x: {width} * {edge}, top: {height} * {edge * .85:.3f}, bottom: {height} * {edge * .95:.3f}),
  header: {reset},
  footer: context {{
    let n = counter(page).get().first()
    if n > 1 {{ align(center, text(size: 0.85em, [#n])) }}
  }})
#set text(font: {quote(options.font)}, size: {options.size}pt, lang: {quote(lang.group(0) if lang else "en")},
  hyphenate: {"true" if options.justify else "auto"})
#set par(justify: {str(options.justify).lower()}, leading: {leading}em, spacing: {leading}em, first-line-indent: 1.4em)
#set block(spacing: {leading + .35:.2f}em)
#set list(spacing: {leading}em, indent: 0.6em)
#set enum(spacing: {leading}em, indent: 0.6em)
#set footnote.entry(gap: 0.45em, indent: 0em)
#show footnote.entry: set par(leading: {leading * .85:.2f}em, spacing: {leading * .85:.2f}em)
#show raw: set text(size: 1em)
#let title(level, side, body) = block(
  width: 100%, sticky: true,
  above: (2.2em, 2em, 1.8em, 1.5em, 1.3em, 1.3em).at(level - 1),
  below: (1.4em, 1.2em, 1em, 0.9em, 0.8em, 0.8em).at(level - 1),
  align(side, text(
    size: (1.6em, 1.4em, 1.2em, 1.05em, 1em, 1em).at(level - 1),
    weight: "bold", hyphenate: false,
    {{ set par(justify: false, first-line-indent: 0em); body }})))
#let bookmark(level, name, label) = place(hide[#heading(level: level, outlined: false, bookmarked: true, name)#label])
#let rule = align(center, block(above: 1.4em, below: 1.4em, line(length: 25%, stroke: 0.5pt)))
#let goto(name, body) = if name in targets {{ link(label(name), body) }} else {{ body }}
#let picture(name, alt) = if name in broken {{ alt }} else {{ layout(area => {{
  let natural = measure(image(name))
  let scale = calc.min(0.75, area.width / natural.width, area.height * 0.92 / natural.height)
  box(image(name, alt: alt, width: natural.width * scale))
}}) }}
#let small-picture(name, alt) = if name in broken {{ alt }} else {{ context {{
  let natural = measure(image(name))
  box(image(name, alt: alt, width: calc.min(natural.width * 0.75, 12em.to-absolute())))
}} }}
#let grid-table(columns, ..cells) = {{
  set par(justify: false, first-line-indent: 0em)
  set text(size: 0.9em)
  table(columns: columns, stroke: (x: none, y: 0.4pt + gray), inset: (x: 0.5em, y: 0.4em), ..cells)
}}
#let contents-line(level, name, target) = pad(left: (level - 1) * 1.2em, link(target)[
  #name #box(width: 1fr, repeat(gap: 0.3em)[.]) #context counter(page).at(target).first()])
"""


def contents_page(book, writer):
    lines = [f"#contents-line({min(level, 6)}, {quote(title)}, <toc{number}>)"
             for number, (level, title, _, _) in enumerate(book.toc)
             if number in writer.toc_written]
    if len(lines) < 2:
        return ""
    return ("#pagebreak(weak: true)\n#title(1, center)[Contents]\n#[\n"
            "#set par(justify: false, first-line-indent: 0em)\n"
            + "\n".join(lines) + "\n]\n#pagebreak(weak: true)\n")


def convert(source, target, options=None):
    """Convert the EPUB at `source` to a PDF at `target`."""
    options = options or Options()
    sys.setrecursionlimit(max(sys.getrecursionlimit(), 5000))
    book = Book(source)
    warnings = []
    notes, originals, links = extract_notes(book)
    if options.numbering == "original" and originals and symbols_only(originals):
        options = Options(**{**options.__dict__, "numbering": "page"})
        warnings.append("The book marks its notes with symbols only, so they are numbered per page.")
    if not notes:
        warnings.append("No linked footnotes or endnotes were found in this book.")

    with tempfile.TemporaryDirectory() as folder:
        folder = Path(folder)
        images = Images(book, folder)
        writer = Writer(book, notes, originals, links, options, images)
        chapters = writer.book_source()
        if not chapters:
            raise EpubError("This EPUB has no text to convert.")
        front = ""
        if book.cover and not writer.has_cover_page:
            name = images.add(book.cover)
            if name:
                front = f'#align(center + horizon, picture({quote(name)}, "Cover"))\n#pagebreak()\n'
        if options.contents:
            # After the cover, or first if there isn't one.
            chapters.insert(1 if writer.has_cover_page else 0, contents_page(book, writer))
        targets = "#let targets = (" + "".join(f"{n}: 1, " for n in writer.written_labels) + ")\n"
        if not writer.written_labels:
            targets = "#let targets = (:)\n"
        body = front + "\n\n".join(chapters)

        broken = set()
        while True:
            main = folder / "book.typ"
            main.write_text(targets + preamble(book, options, broken) + body, encoding="utf-8")
            try:
                pdf = typst.compile(str(main), root=str(folder))
                break
            except typst.TypstError as err:
                # Leave out an image that can't be read, rather than give up.
                bad = _broken_image(err, folder, broken)
                if bad is None:
                    raise EpubError(f"The PDF could not be laid out: {err}") from err
                broken.add(bad)
        if broken:
            warnings.append(f"{len(broken)} damaged image(s) were left out.")
        Path(target).write_bytes(pdf)
    return Result(book.title, writer.note_count, warnings)


def _broken_image(err, folder, known):
    if "image" not in str(err) and "SVG" not in str(err):
        return None
    for path in sorted(folder.glob("image*")):
        if path.name in known:
            continue
        try:
            typst.compile(f'#image("{path.name}")'.encode(), root=str(folder))
        except typst.TypstError:
            return path.name
        except Exception:
            return None
    return None
