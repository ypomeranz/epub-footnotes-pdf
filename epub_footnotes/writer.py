"""Turn the book's HTML into Typst source.

All text is written as string literals inside code expressions, so nothing in
the book can be mistaken for Typst syntax.
"""
import re
from collections import Counter

from lxml import etree

from .book import text_of
from .notes import HEADINGS, is_block

SKIP = {"script", "style", "head", "title", "template", "removed", "audio", "video", "iframe",
        "object", "form", "input", "button", "rp", "link", "meta"}
INLINE_WRAPPERS = {
    "em": "emph", "i": "emph", "cite": "emph", "dfn": "emph", "var": "emph",
    "strong": "strong", "b": "strong", "u": "underline", "ins": "underline",
    "s": "strike", "del": "strike", "strike": "strike", "sub": "sub", "sup": "super",
}
XLINK = "{http://www.w3.org/1999/xlink}href"


def quote(text):
    text = text.replace("\\", "\\\\").replace('"', '\\"')
    text = re.sub(r"[\x00-\x08\x0b-\x1f\ufffe\uffff]", "", text)
    return '"' + text.replace("\n", "\\n") + '"'


class Context:
    """Formatting that is inherited while walking down the tree."""

    def __init__(self, align=None, in_note=None, in_heading=False, no_labels=False):
        self.align, self.in_note = align, in_note or ()
        self.in_heading, self.no_labels = in_heading, no_labels

    def but(self, **changes):
        return Context(**{**self.__dict__, **changes})


class Writer:
    def __init__(self, book, notes, originals, links, options, images):
        self.book, self.notes, self.originals = book, notes, originals
        self.links, self.options, self.images = links, options, images
        self.label_of = {}
        for a, target in links.items():
            if a not in notes:
                self.label_of.setdefault(target, f"x{len(self.label_of)}")
        self.written_labels = set()
        self.pending = []        # labels waiting for some text to attach to
        self.bookmarks = {}      # element -> indexes into book.toc
        self.pending_marks = []
        self.toc_written = set()
        self.at_space = True
        self.note_count = 0
        self.written_notes = {}
        for number, (_, _, path, frag) in enumerate(book.toc):
            doc = book.docs[path]
            self.bookmarks.setdefault(doc.ids.get(frag, doc.body), []).append(number)

    # Whole book ------------------------------------------------------------

    def book_source(self):
        self.chapters = self.chapter_starts()
        out = []
        self.has_cover_page = False
        for number, path in enumerate(self.book.spine):
            doc = self.book.docs[path]
            if self.options.contents and path in self.book.toc_pages and self.book.toc:
                continue
            if not self.printable(doc.body):
                continue
            new_page = self.starts_page(path, doc)
            self.at_space = True
            self.visit(doc.root)
            self.visit(doc.body)
            text = self.flow(doc.body, Context(align=self.alignment(doc.body, None)))
            text += self.flush_marks() + self.flush_labels()
            if number == 0 and not text_of(doc.body):
                self.has_cover_page = True
            out.append(("#pagebreak(weak: true)\n" if new_page else "") + text)
        return out

    def printable(self, el):
        if el.tag in SKIP or not isinstance(el.tag, str) or self.hidden(el):
            return False
        if (el.text or "").strip() or el.tag in ("img", "svg", "image", "math"):
            return True
        return any(self.printable(c) or (c.tail or "").strip() for c in el)

    def starts_page(self, path, doc):
        """Files normally start a page, except those split only for size."""
        if not re.search(r"split_?\d+\.\w+$", path) or any(t[2] == path for t in self.book.toc):
            return True
        first = next((e for e in doc.body.iter() if is_block(e) and text_of(e)
                      and not any(is_block(c) for c in e)), None)
        return first is None or first.tag in HEADINGS

    def chapter_starts(self):
        """Elements where note numbers restart when numbering by chapter."""
        paths = {t[2] for t in self.book.toc}
        if len(paths) > 3 or not self.book.toc:
            paths = paths or set(self.book.spine)
            return {self.book.docs[p].body for p in paths}
        top = min(t[0] for t in self.book.toc)
        entries = [t for t in self.book.toc if t[0] == top]
        if len(entries) == 1:
            entries = [t for t in self.book.toc if t[0] <= top + 1]
        return {self.book.docs[p].ids.get(f, self.book.docs[p].body) for _, _, p, f in entries}

    # Labels and bookmarks ----------------------------------------------------

    def visit(self, el, ctx=None):
        """Note that `el` starts here: it may be a link target or a chapter."""
        if ctx and ctx.no_labels:
            return
        if el in self.label_of and self.label_of[el] not in self.written_labels:
            self.written_labels.add(self.label_of[el])
            self.pending.append(self.label_of[el])
        if ctx and ctx.in_note:
            return
        if el in self.bookmarks:
            self.pending_marks += self.bookmarks.pop(el)
        if el in self.chapters and self.options.numbering == "chapter":
            self.pending_marks.append("restart")

    def flush_labels(self):
        out = "".join(f"#[#metadata(none)<{name}>];" for name in self.pending)
        self.pending = []
        return out

    def flush_marks(self):
        out = ""
        for mark in self.pending_marks:
            if mark == "restart":
                out += "#counter(footnote).update(0)\n"
            else:
                level, title, _, _ = self.book.toc[mark]
                self.toc_written.add(mark)
                out += f"#bookmark({min(level, 6)}, {quote(title)}, <toc{mark}>)\n"
        self.pending_marks = []
        return out

    # Styles --------------------------------------------------------------------

    def hidden(self, el):
        return self.book.style(el).get("display", "").startswith("none")

    def alignment(self, el, inherited):
        value = self.book.style(el).get("text-align") or (el.get("align") or "").lower()
        if el.tag == "center":
            value = "center"
        value = value.replace("-webkit-", "").replace("!important", "").strip()
        return {"center": "center", "right": "right", "end": "end", "left": None, "start": None,
                "justify": None}.get(value, inherited)

    def wrappers(self, el, ctx):
        """Typst functions for the element's tag and CSS, outermost first."""
        style = self.book.style(el)
        out = []
        tag = INLINE_WRAPPERS.get(el.tag)
        if tag in ("super", "sub") and style.get("vertical-align", "").startswith("baseline"):
            tag = None
        if tag == "emph" and style.get("font-style", "").startswith("normal"):
            tag = None
        if tag == "strong" and re.match(r"normal|[1-4]00", style.get("font-weight", "")):
            tag = None
        if tag:
            out.append(f"#{tag}")
        slant = style.get("font-style", "")
        if tag != "emph" and re.match(r"italic|oblique", slant):
            out.append('#text(style: "italic")')
        elif slant.startswith("normal") and el.tag not in ("body", "html"):
            out.append('#text(style: "normal")')
        if tag != "strong" and re.match(r"bold|[6-9]00", style.get("font-weight", "")):
            out.append('#text(weight: "bold")')
        if "small-caps" in style.get("font-variant", "") + style.get("font-variant-caps", ""):
            out.append("#smallcaps")
        case = style.get("text-transform", "")
        if case.startswith("uppercase"):
            out.append("#upper")
        elif case.startswith("lowercase"):
            out.append("#lower")
        line = style.get("text-decoration", "") + style.get("text-decoration-line", "")
        if el.tag not in ("a", "u", "ins", "s", "del", "strike"):
            if "underline" in line:
                out.append("#underline")
            elif "line-through" in line:
                out.append("#strike")
        if not is_block(el) and tag not in ("super", "sub"):
            vertical = style.get("vertical-align", "")
            if vertical.startswith(("super", "text-top")):
                out.append("#super")
            elif vertical.startswith("sub"):
                out.append("#sub")
        size = re.match(r"([\d.]+)(em|rem|%)", style.get("font-size", ""))
        if size and is_block(el) and el.tag not in HEADINGS and el.tag not in ("body", "div"):
            scale = float(size.group(1)) / (100 if size.group(2) == "%" else 1)
            if scale >= 1.15 and not ctx.in_note:
                out.append(f"#text(size: {min(scale, 1.8):.2f}em)")
        direction = el.get("dir") or style.get("direction")
        if direction in ("rtl", "ltr") and el.tag not in ("html", "body"):
            out.append(f"#text(dir: {direction})" if is_block(el) else "")
        lang = (el.get("lang") or el.get("{http://www.w3.org/XML/1998/namespace}lang") or "")
        lang = lang.split("-")[0].lower()
        if re.fullmatch(r"[a-z]{2,3}", lang) and el.tag not in ("html", "body"):
            out.append(f'#text(lang: "{lang}")')
        return [w for w in out if w]

    @staticmethod
    def wrap(functions, content):
        for function in reversed(functions):
            content = f"{function}[{content}]"
        return content

    # Block content ----------------------------------------------------------------

    def flow(self, el, ctx):
        """The element's content as paragraphs and blocks separated by blank lines."""
        blocks, line = [], []

        def end_line():
            text = "".join(line)
            line.clear()
            self.at_space = True
            if text.strip():
                blocks.append(self.paragraph(text, ctx))

        def add(node):
            if is_block(node) or self.has_blocks(node):
                end_line()
                text = self.block(node, ctx)
                if text.strip():
                    blocks.append(text)
                self.at_space = True
            else:
                line.append(self.inline(node, ctx))

        line.append(self.text(el.text))
        for child in el:
            if isinstance(child.tag, str) and child.tag not in SKIP and not self.hidden(child):
                add(child)
            elif child.tag == "removed":
                end_line()
            line.append(self.text(child.tail))
        end_line()
        return "\n\n".join(blocks)

    def has_blocks(self, el):
        if self.book.style(el).get("display", "").startswith("block"):
            return True
        return any(is_block(d) for d in el.iterdescendants()) and el.tag not in ("svg", "math")

    def paragraph(self, text, ctx):
        marks = self.flush_marks()
        body = f"#align({ctx.align})[{text}]" if ctx.align and not ctx.in_heading else text
        return marks + body

    def block(self, el, ctx):
        if not self.printable(el) and el.tag != "hr":
            for sub in el.iter(etree.Element):
                self.visit(sub, ctx)
            return ""
        self.visit(el, ctx)
        ctx = ctx.but(align=self.alignment(el, ctx.align))
        method = getattr(self, "block_" + el.tag, None)
        if el.tag in HEADINGS:
            method = self.block_heading
        if method:
            before = self.flush_marks() if not ctx.in_note else ""
            text = method(el, ctx)
        else:
            before, text = "", self.flow(el, ctx)
        styles = self.wrappers(el, ctx)
        if text.strip() and styles:
            # Keep chapter marks outside, and let paragraphs stay paragraphs.
            text = self.wrap(styles, text)
        return before + text

    def block_heading(self, el, ctx):
        level = int(el.tag[1])
        body = self.flow(el, ctx.but(in_heading=True))
        if ctx.in_note:
            return f"#strong[{body}]"
        align = ctx.align or ("center" if level <= 2 else "start")
        return f"#title({level}, {align})[{body}]"

    def block_hr(self, el, ctx):
        return "#rule"

    def block_blockquote(self, el, ctx):
        return f"#pad(x: 1.5em)[{self.flow(el, ctx)}]"

    def block_figure(self, el, ctx):
        return f"#block(width: 100%)[{self.flow(el, ctx.but(align=ctx.align or 'center'))}]"

    def block_figcaption(self, el, ctx):
        return f"#text(size: 0.9em)[{self.flow(el, ctx)}]"

    def block_dd(self, el, ctx):
        return f"#pad(left: 1.5em)[{self.flow(el, ctx)}]" if not ctx.in_note else self.flow(el, ctx)

    def block_dt(self, el, ctx):
        return f"#strong[{self.flow(el, ctx)}]" if not ctx.in_note else self.flow(el, ctx)

    def block_pre(self, el, ctx):
        lines = "".join(el.itertext()).strip("\n")
        if any(a in self.notes for a in el.iter("a")):
            return f"#text(font: \"DejaVu Sans Mono\", size: 0.8em)[{self.flow(el, ctx)}]"
        return f"#raw(block: true, {quote(lines)})"

    def block_ul(self, el, ctx):
        items = [c for c in el if c.tag == "li" and self.printable(c)]
        style = self.book.style(el)
        kind = style.get("list-style-type") or style.get("list-style") or ""
        if "none" in kind or not items:
            return f"#pad(left: 1em)[{self.flow(el, ctx)}]"
        out = []
        ordered = el.tag == "ol"
        number = int(el.get("start")) if re.fullmatch(r"\d+", el.get("start") or "") else 1
        for li in items:
            self.visit(li, ctx)
            if re.fullmatch(r"\d+", li.get("value") or ""):
                number = int(li.get("value"))
            body = self.wrap(self.wrappers(li, ctx), self.flow(li, ctx))
            out.append(f"enum.item({number})[{body}]" if ordered else f"[{body}]")
            number += 1
        if not ordered:
            return "#list(" + ", ".join(out) + ")"
        named = {"lower-alpha": "a.", "upper-alpha": "A.", "lower-roman": "i.",
                 "upper-roman": "I.", "lower-latin": "a.", "upper-latin": "A."}
        pattern = {"a": "a.", "A": "A.", "i": "i.", "I": "I."}.get(el.get("type")) or next(
            (p for name, p in named.items() if name in kind), "1.")
        return f'#enum(numbering: "{pattern}", ' + ", ".join(out) + ")"

    block_ol = block_ul

    def block_table(self, el, ctx):
        if ctx.in_note:
            return self.flow(el, ctx)
        rows = [r for r in el.iter("tr") if next(r.iterancestors("table")) is el]
        # Place every cell on a grid so that spans can never overlap.
        used, cells, width = set(), [], 0
        for y, row in enumerate(rows):
            x = 0
            for cell in row:
                if cell.tag not in ("td", "th"):
                    continue
                while (x, y) in used:
                    x += 1

                def span(name, limit):
                    value = cell.get(name) or ""
                    return max(1, min(int(value), limit)) if re.fullmatch(r"\d{1,4}", value) else 1
                across, down = span("colspan", 60), span("rowspan", len(rows) - y)
                while any((x + i, y) in used for i in range(across)):
                    across -= 1
                used.update((x + i, y + j) for i in range(across) for j in range(down))
                self.visit(cell, ctx)
                body = self.flow(cell, ctx.but(align=self.alignment(cell, ctx.align)))
                if cell.tag == "th":
                    body = f"#strong[{body}]"
                cells.append(f"table.cell(x: {x}, y: {y}, colspan: {across}, rowspan: {down})[{body}]")
                x += across
                width = max(width, x)
        caption = el.find("caption")
        title = f"#align(center)[{self.flow(caption, ctx)}]\n\n" if caption is not None else ""
        if not cells:
            return title
        return f"{title}#grid-table({width}, " + ", ".join(cells) + ")"

    # Inline content -----------------------------------------------------------------

    def text(self, value):
        if not value:
            return ""
        value = re.sub(r"[ \t\r\n\f]+", " ", value)
        if self.at_space and value.startswith(" "):
            value = value[1:]
        if not value:
            return ""
        self.at_space = value.endswith(" ")
        labels = self.flush_labels() if value.strip() else ""
        return f"{labels}#{quote(value)};"

    def children(self, el, ctx):
        out = [self.text(el.text)]
        for child in el:
            if isinstance(child.tag, str) and child.tag not in SKIP and not self.hidden(child):
                out.append(self.inline(child, ctx))
            out.append(self.text(child.tail))
        return "".join(out)

    def inline(self, el, ctx):
        self.visit(el, ctx)
        if el in self.notes:
            return self.reference(el, ctx)
        if el.tag == "br":
            self.at_space = True
            return "#linebreak();"
        if el.tag in ("img", "image"):
            return self.image(el, ctx)
        if el.tag == "svg":
            inner = next(iter(el.iter("image")), None)
            if inner is not None:
                return self.image(inner, ctx)
            name = self.images.add_svg(etree.tostring(el, with_tail=False))
            return self.picture(name, el, ctx)
        if el.tag == "math":
            return self.text(el.get("alttext") or text_of(el))
        if el.tag in ("code", "kbd", "samp", "tt") and len(el) == 0:
            self.at_space = False
            return f"#raw({quote(text_of(el))});" if text_of(el) else ""
        if el.tag == "rt":
            return self.text(" (") + self.children(el, ctx) + self.text(")")
        if el.tag == "q":
            return self.text("“") + self.children(el, ctx) + self.text("”")

        body = self.children(el, ctx)
        if not body:
            return ""
        styles = self.wrappers(el, ctx)
        if any(a in self.notes for a in el.iter("a")):
            # The number of a footnote is already superscript.
            styles = [s for s in styles if s != "#super"]
        body = self.wrap(styles, body)
        if el.tag == "a":
            body = self.link(el, body)
        return body + (";" if body.startswith("#") and body.endswith("]") else "")

    def link(self, a, body):
        target = self.links.get(a)
        if target is not None:
            return f"#goto({quote(self.label_of[target])})[{body}]"
        href = (a.get("href") or "").strip()
        if re.match(r"(https?|mailto):.", href, re.I):
            return f"#link({quote(href)})[{body}]"
        return body

    def reference(self, a, ctx):
        note = self.notes[a]
        marker = self.originals[a]
        if note in ctx.in_note:  # a note that cites itself
            return f"#super[{self.text(marker)}]"
        labels, waiting = self.flush_labels(), self.pending_marks
        self.pending_marks = []
        inner = ctx.but(in_note=(*ctx.in_note, note), align=None, in_heading=False,
                        no_labels=note in self.written_notes)
        self.written_notes[note] = True
        self.note_count += 1
        self.at_space = True
        body = self.flow(note.content, inner)
        body += self.flush_labels()
        self.at_space = False
        self.pending_marks = waiting
        style = f"numbering: _ => {quote(marker)}, " if self.options.numbering == "original" else ""
        return f"{labels}#footnote({style})[{body}];"

    # Images ----------------------------------------------------------------------------

    def image(self, el, ctx):
        src = el.get("src") or el.get(XLINK) or el.get("href")
        doc = self.book.doc_of.get(el)
        name = self.images.add(self.book.resolve(doc.path, src)[0]) if src and doc else None
        if name is None:
            return self.text(el.get("alt") or "")
        return self.picture(name, el, ctx)

    def picture(self, name, el, ctx):
        labels = self.flush_labels()
        self.at_space = False
        block, alone = el, True
        while block.getparent() is not None and not is_block(block):
            block = block.getparent()
        alone = not text_of(block)
        alt = quote(el.get("alt") or "")
        if alone and not ctx.in_note:
            return f"{labels}#picture({quote(name)}, {alt});"
        return f"{labels}#small-picture({quote(name)}, {alt});"


def symbols_only(originals):
    """True when most notes are marked "*", which can't tell them apart."""
    counts = Counter(any(c.isalnum() for c in m) for m in originals.values())
    return counts[False] > counts[True]
