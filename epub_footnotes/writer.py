"""Turn the book's HTML into LaTeX source.

Every piece of text goes through `escape`, so nothing in the book can be
mistaken for a LaTeX command. The macros used here are defined in template.tex.
"""
import re
from collections import Counter

from lxml import etree

from .book import text_of
from .notes import HEADINGS, is_block

SKIP = {"script", "style", "head", "title", "template", "removed", "audio", "video", "iframe",
        "object", "form", "input", "button", "rp", "link", "meta", "colgroup"}
INLINE_TAGS = {
    "em": "\\em", "i": "\\em", "cite": "\\em", "dfn": "\\em", "var": "\\em",
    "strong": "\\bfseries", "b": "\\bfseries", "code": "\\ttfamily", "kbd": "\\ttfamily",
    "samp": "\\ttfamily", "tt": "\\ttfamily", "u": "\\uline", "ins": "\\uline",
    "s": "\\sout", "del": "\\sout", "strike": "\\sout",
    "sub": "\\textsubscript", "sup": "\\textsuperscript",
}
# Wrappers that take their text as an argument; the others are switches.
COMMANDS = ("\\uline", "\\sout", "\\textsubscript", "\\textsuperscript", "\\foreignlanguage")
XLINK = "{http://www.w3.org/1999/xlink}href"
MAX_DEPTH = 5  # LaTeX refuses to nest lists more deeply than six levels

LANGUAGES = {
    "af": "afrikaans", "ar": "arabic", "bg": "bulgarian", "ca": "catalan", "cs": "czech",
    "cy": "welsh", "da": "danish", "de": "german", "el": "greek", "en": "english",
    "es": "spanish", "et": "estonian", "eu": "basque", "fa": "persian", "fi": "finnish",
    "fr": "french", "ga": "irish", "gl": "galician", "he": "hebrew", "hr": "croatian",
    "hu": "hungarian", "id": "indonesian", "is": "icelandic", "it": "italian",
    "la": "latin", "lt": "lithuanian", "lv": "latvian", "nl": "dutch", "nb": "norsk",
    "no": "norsk", "pl": "polish", "pt": "portuguese", "ro": "romanian", "ru": "russian",
    "sk": "slovak", "sl": "slovenian", "sr": "serbian", "sv": "swedish", "th": "thai", "tr": "turkish",
    "hi": "hindi", "ja": "japanese", "ko": "korean", "zh": "chinese", "uk": "ukrainian", "yi": "yiddish", "ur": "urdu", "grc": "ancientgreek",
}
RTL = {"arabic", "hebrew", "persian", "urdu", "yiddish"}

ESCAPES = {
    "\\": "\\textbackslash{}", "{": "\\{", "}": "\\}", "$": "\\$", "&": "\\&", "#": "\\#",
    "%": "\\%", "_": "\\_", "^": "\\textasciicircum{}", "~": "\\textasciitilde{}",
    "\u00a0": "~", "\u00ad": "\\-", "\u200b": "\\hspace{0pt}", "\u2060": "", "\ufeff": "",
    "\u202f": "\\,", "\u2009": "\\,", "\u200a": "\\hspace{.08em}",
}


def escape(text):
    text = re.sub(r"[\x00-\x08\x0b-\x1f\x7f\ufffe\uffff]", "", text)
    text = "".join(ESCAPES.get(c, c) for c in text)
    return re.sub(r"([\u2014\u2013])(?=\w)", r"\1\\allowbreak{}", text)


class Context:
    """Formatting that is inherited while walking down the tree."""

    def __init__(self, align=None, in_note=(), in_heading=False, in_table=False,
                 no_labels=False, upper=False, pre=False, depth=0):
        self.align, self.in_note, self.in_heading = align, in_note, in_heading
        self.in_table, self.no_labels, self.upper = in_table, no_labels, upper
        self.pre, self.depth = pre, depth

    def but(self, **changes):
        return Context(**{**self.__dict__, **changes})


class WrittenNote:
    """One footnote as it appears in the PDF."""

    def __init__(self, original, chapter):
        self.original, self.chapter = original, chapter


class Writer:
    def __init__(self, book, notes, originals, links, options, images):
        self.book, self.notes, self.originals = book, notes, originals
        self.links, self.options, self.images = links, options, images
        self.label_of = {}
        for a, target in links.items():
            if a not in notes:
                self.label_of.setdefault(target, f"x{len(self.label_of)}")
        self.written_labels = set()
        self.pending = []         # labels and bookmarks waiting for text to attach to
        self.toc_entries = {}     # element -> indexes into book.toc
        self.toc_written = set()
        self.at_space = True
        self.chapter = 0
        self.written = []         # every WrittenNote; the index is its id
        self.already_shown = set()
        self.queue = []           # notes whose text must wait (see `reference`)
        self.languages = set()
        self.has_cover_page = False
        for number, (_, _, path, frag) in enumerate(book.toc):
            doc = book.docs[path]
            self.toc_entries.setdefault(doc.ids.get(frag, doc.body), []).append(number)
        self.chapters = self.chapter_starts()

    # Whole book ------------------------------------------------------------

    def book_source(self):
        """A list with the LaTeX source of every file in the book."""
        out = []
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
            if self.pending:
                text += "\n\n" + self.flush_pending()
            if number == 0 and not text_of(doc.body):
                self.has_cover_page = True
            out.append(("\\clearpage\n" if new_page else "") + text)
        return [self.settle_links(t) for t in out]

    def settle_links(self, text):
        """Links to places that didn't make it into the PDF become plain text."""
        return re.sub(r"\\goto\{(\w+)\}", lambda m: m.group(0)
                      if m.group(1) in self.written_labels else "\\nolink", text)

    def printable(self, el):
        if not isinstance(el.tag, str) or el.tag in SKIP or self.hidden(el):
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
        docs, toc = self.book.docs, self.book.toc
        paths = {t[2] for t in toc}
        if len(paths) > 3 or not toc:
            return {docs[p].body for p in paths or self.book.spine}
        top = min(t[0] for t in toc)
        entries = [t for t in toc if t[0] == top]
        if len(entries) == 1:
            entries = [t for t in toc if t[0] <= top + 1]
        return {docs[p].ids.get(f, docs[p].body) for _, _, p, f in entries}

    # Labels and bookmarks ----------------------------------------------------

    def visit(self, el, ctx=None):
        """Note that `el` starts here: it may be a link target or a chapter."""
        if ctx and ctx.no_labels:
            return
        label = self.label_of.get(el)
        if label and label not in self.written_labels:
            self.written_labels.add(label)
            self.pending.append(f"\\target{{{label}}}")
        if ctx and ctx.in_note:
            return
        if el in self.chapters:
            self.chapter += 1
        for number in self.toc_entries.pop(el, ()):
            level, title, _, _ = self.book.toc[number]
            self.toc_written.add(number)
            self.pending.append(f"\\chaptermark{{{min(level, 6)}}}{{{escape(title)}}}{{toc{number}}}")

    def flush_pending(self):
        out, self.pending = "".join(self.pending), []
        return out

    # Styles --------------------------------------------------------------------

    def hidden(self, el):
        style = self.book.style(el)
        return style.get("display", "").startswith("none") or style.get("left", "").startswith("-999")

    def alignment(self, el, inherited):
        value = self.book.style(el).get("text-align") or (el.get("align") or "").lower()
        if el.tag == "center":
            value = "center"
        value = value.replace("-webkit-", "").replace("!important", "").strip()
        return {"center": "center", "right": "right", "end": "right", "left": None,
                "start": None, "justify": None}.get(value, inherited)

    def upper(self, el, ctx):
        case = self.book.style(el).get("text-transform", "")
        if case.startswith("uppercase"):
            return ctx.but(upper=True)
        return ctx.but(upper=False) if case.startswith("none") else ctx

    def language(self, el):
        """The babel name of the element's own language, if it differs from the book's."""
        lang = el.get("lang") or el.get("{http://www.w3.org/XML/1998/namespace}lang") or ""
        name = LANGUAGES.get(re.split("[-_]", lang.lower())[0])
        direction = el.get("dir") or self.book.style(el).get("direction")
        if direction == "rtl" and name not in RTL:
            name = "arabic" if re.search("[\u0600-\u06ff]", text_of(el)) else "hebrew"
        if el.tag in ("html", "body") or name in (None, self.book_language):
            return None
        self.languages.add(name)
        return name

    @property
    def book_language(self):
        return LANGUAGES.get(re.split("[-_]", self.book.lang)[0])

    def wrappers(self, el, ctx):
        """LaTeX for the element's tag and CSS, outermost first."""
        style = self.book.style(el)
        out = []
        language = self.language(el)
        if language:
            out.append(f"\\begin{{otherlanguage}}{{{language}}}" if is_block(el)
                       else f"\\foreignlanguage{{{language}}}")
        slant, weight = style.get("font-style", ""), style.get("font-weight", "")
        tag = INLINE_TAGS.get(el.tag)
        vertical = style.get("vertical-align", "")
        if (tag == "\\em" and slant.startswith("normal")
                or tag == "\\bfseries" and re.match(r"normal|[1-4]00", weight)
                or el.tag in ("sup", "sub") and vertical.startswith("baseline")):
            tag = None
        if re.match(r"italic|oblique", slant):
            if tag != "\\em":
                out.append("\\itshape")
        elif slant.startswith("normal") and el.tag not in ("body", "html"):
            out.append("\\upshape")
        if re.match(r"bold|[6-9]00", weight) and tag != "\\bfseries":
            out.append("\\bfseries")
        elif re.match(r"normal|[1-4]00", weight) and el.tag not in ("body", "html"):
            out.append("\\mdseries")
        if "small-caps" in style.get("font-variant", "") + style.get("font-variant-caps", ""):
            out.append("\\scshape")
        if not is_block(el):
            line = style.get("text-decoration", "") + style.get("text-decoration-line", "")
            if tag not in ("\\uline", "\\sout") and el.tag != "a":
                if "underline" in line:
                    out.append("\\uline")
                elif "line-through" in line:
                    out.append("\\sout")
            if el.tag not in ("sup", "sub"):
                if vertical.startswith(("super", "text-top")):
                    out.append("\\textsuperscript")
                elif vertical.startswith("sub"):
                    out.append("\\textsubscript")
        size = re.match(r"([\d.]+)(em|rem|%)", style.get("font-size", ""))
        if size and is_block(el) and el.tag not in HEADINGS and el.tag not in ("body", "div"):
            scale = float(size.group(1)) / (100 if size.group(2) == "%" else 1)
            if scale >= 1.15 and not ctx.in_note:
                out.append("\\LARGE" if scale > 1.6 else "\\Large" if scale > 1.3 else "\\large")
        if tag:
            out.append(tag)
        return out

    @staticmethod
    def wrap(styles, content, block=False):
        for style in reversed(styles):
            if style.startswith("\\begin"):
                content = f"{style}\n{content}\n\\end{{otherlanguage}}"
            elif style.startswith(COMMANDS):
                if style in ("\\uline", "\\sout") and re.search(r"\\[A-Za-z]{3,}", content):
                    continue  # ulem can only underline simple text
                content = f"{style}{{{content}}}"
            else:
                content = f"{{{style} {content}" + ("\\par}" if block else "}")
        return content

    # Block content ----------------------------------------------------------------

    def flow(self, el, ctx):
        """The element's content as paragraphs and blocks separated by blank lines."""
        ctx = self.upper(el, ctx)
        blocks, line = [], []

        def end_line():
            text = re.sub(r"(?:\\Br\{\}\s*)+$", "", "".join(line))
            line.clear()
            self.at_space = True
            if text.strip():
                blocks.append(self.paragraph(text, ctx))

        line.append(self.text(el.text, ctx))
        for child in el:
            if not isinstance(child.tag, str) or child.tag in SKIP or self.hidden(child):
                if child.tag == "removed":
                    end_line()
            elif is_block(child) or self.has_blocks(child):
                end_line()
                text = self.block(child, ctx)
                if text.strip():
                    blocks.append(text)
                self.at_space = True
            else:
                line.append(self.inline(child, ctx))
            line.append(self.text(child.tail, ctx))
        end_line()
        return "\n\n".join(blocks)

    def has_blocks(self, el):
        if self.book.style(el).get("display", "").startswith("block"):
            return True
        return el.tag not in ("svg", "math") and any(is_block(d) for d in el.iterdescendants())

    @staticmethod
    def paragraph(text, ctx):
        if ctx.align and not ctx.in_heading and not ctx.in_table:
            return f"{{\\align{ctx.align} {text}\\par}}"
        return text

    def block(self, el, ctx):
        if not self.printable(el) and el.tag != "hr":
            for sub in el.iter(etree.Element):
                self.visit(sub, ctx)
            return ""
        self.visit(el, ctx)
        ctx = ctx.but(align=self.alignment(el, ctx.align))
        method = self.block_heading if el.tag in HEADINGS else getattr(
            self, "block_" + el.tag, self.flow)
        text = method(el, ctx)
        if not text.strip() or el.tag in HEADINGS and not ctx.in_note:
            return text
        return self.wrap(self.wrappers(el, ctx), text, block=True)

    def nested(self, environment, el, ctx):
        if ctx.depth >= MAX_DEPTH or ctx.in_table:
            return self.flow(el, ctx)
        text = self.flow(el, ctx.but(depth=ctx.depth + 1))
        return f"\\begin{{{environment}}}\n{text}\n\\end{{{environment}}}" if text.strip() else ""

    def block_heading(self, el, ctx):
        level = int(el.tag[1])
        if ctx.in_note or ctx.in_table:
            return self.flow(el, ctx)
        styles = [s for s in self.wrappers(el, ctx) if s in ("\\itshape", "\\scshape")]
        body = self.wrap(styles, self.flow(el, ctx.but(in_heading=True)), block=True)
        align = ctx.align or ("center" if level <= 2 else "left")
        return f"\\Heading{{{level}}}{{{align}}}{{{body}}}"

    def block_hr(self, el, ctx):
        return "" if ctx.in_note or ctx.in_table else "\\Rule{}"

    def block_blockquote(self, el, ctx):
        return self.nested("Quoted", el, ctx)

    def block_figure(self, el, ctx):
        return self.flow(el, ctx.but(align=ctx.align or "center"))

    def block_figcaption(self, el, ctx):
        return f"{{\\small {self.flow(el, ctx)}\\par}}"

    def block_dd(self, el, ctx):
        return self.flow(el, ctx) if ctx.in_note else self.nested("Indented", el, ctx)

    def block_dt(self, el, ctx):
        text = self.flow(el, ctx)
        return text if ctx.in_note else f"{{\\bfseries {text}\\par}}"

    def block_pre(self, el, ctx):
        return f"\\begin{{Preformatted}}{self.flow(el, ctx.but(pre=True))}\\end{{Preformatted}}"

    def block_ul(self, el, ctx):
        items = [c for c in el if c.tag == "li" and self.printable(c)]
        style = self.book.style(el)
        kind = style.get("list-style-type") or style.get("list-style") or ""
        if "none" in kind or not items or ctx.depth >= MAX_DEPTH or ctx.in_table:
            return self.flow(el, ctx)
        ordered = el.tag == "ol"
        number = int(el.get("start")) if re.fullmatch(r"\d{1,6}", el.get("start") or "") else 1
        inner = ctx.but(depth=ctx.depth + 1, align=None)
        out = []
        for li in items:
            self.visit(li, ctx)
            if re.fullmatch(r"\d{1,6}", li.get("value") or ""):
                number = int(li.get("value"))
            label = f"{self.count(number, el.get('type') or kind)}." if ordered else "\\textbullet"
            body = self.wrap(self.wrappers(li, inner), self.flow(li, inner), block=True)
            out.append(f"\\item[{label}] {body}")
            number += 1
        return "\\begin{Items}\n" + "\n".join(out) + "\n\\end{Items}"

    block_ol = block_ul

    @staticmethod
    def count(number, kind):
        if kind in ("a", "A") or "alpha" in kind or "latin" in kind:
            text = ""
            while number > 0:
                number, digit = divmod(number - 1, 26)
                text = chr(97 + digit) + text
            return text.upper() if kind == "A" or "upper" in kind else text
        if kind in ("i", "I") or "roman" in kind and 0 < number < 4000:
            text = ""
            for value, digits in ((1000, "m"), (900, "cm"), (500, "d"), (400, "cd"), (100, "c"),
                                  (90, "xc"), (50, "l"), (40, "xl"), (10, "x"), (9, "ix"),
                                  (5, "v"), (4, "iv"), (1, "i")):
                text += digits * (number // value)
                number %= value
            return text.upper() if kind == "I" or "upper" in kind else text
        return str(number)

    def block_table(self, el, ctx):
        if ctx.in_note or ctx.in_table or ctx.in_heading:
            return self.flow(el, ctx)
        # Lay the cells out on a grid, so that spans can never collide.
        rows = [r for r in el.iter("tr") if next(r.iterancestors("table")) is el]
        used, grid, width = set(), [], 0

        def span(cell, name, limit):
            value = cell.get(name) or ""
            return max(1, min(int(value), limit)) if re.fullmatch(r"\d{1,4}", value) else 1

        for y, row in enumerate(rows):
            x, line = 0, []
            for cell in row:
                if cell.tag not in ("td", "th"):
                    continue
                while (x, y) in used:
                    x += 1
                across, down = span(cell, "colspan", 40), span(cell, "rowspan", len(rows) - y)
                while any((x + i, y) in used for i in range(across)):
                    across -= 1
                used.update((x + i, y + j) for i in range(across) for j in range(down))
                line.append((x, across, cell))
                x += across
                width = max(width, x)
            grid.append(line)
        caption = el.find("caption")
        title = self.flow(caption, ctx.but(align="center")) + "\n\n" if caption is not None else ""
        if not width:
            return title
        if width > 14:  # too many columns to fit across a page
            return title + self.flow(el, ctx)

        longest = [1] * width
        for line in grid:
            for x, across, cell in line:
                if across == 1:
                    longest[x] = max(longest[x], min(len(text_of(cell)) + 2, 60))
        share = [n / max(sum(longest), 70) * (1 - 0.02 * width) for n in longest]
        out = []
        for line in grid:
            cells, position = [], 0
            for x, across, cell in line:
                cells += [""] * (x - position)
                self.visit(cell, ctx)
                align = self.alignment(cell, ctx.align) or "left"
                body = self.flow(cell, ctx.but(in_table=True, depth=0)).replace("\n\n", "\\par ")
                body = self.wrap(self.wrappers(cell, ctx), body)
                if cell.tag == "th":
                    body = f"{{\\bfseries {body}}}"
                body = f"\\cell{align}{{}}{body}"
                if across > 1:
                    total = sum(share[x:x + across]) + 0.02 * (across - 1)
                    body = f"\\multicolumn{{{across}}}{{p{{{total:.4f}\\linewidth}}}}{{{body}}}"
                cells.append(body)
                position = x + across
            out.append(" & ".join(cells) + " \\tabularnewline")
            notes = self.flush_queue()
            if notes:
                out.append(f"\\noalign{{{notes}}}")
        columns = "".join(f"p{{{s:.4f}\\linewidth}}" for s in share)
        return (f"{title}\\begin{{Table}}{{{columns}}}\n" + "\n".join(out) + "\n\\end{Table}")

    # Inline content -----------------------------------------------------------------

    def text(self, value, ctx):
        if not value:
            return ""
        if ctx.upper:
            value = value.upper()
        if ctx.pre:
            lines = value.replace("\t", "    ").split("\n")
            pending = self.flush_pending() if value.strip() else ""
            return pending + "\\Br{}\n".join(
                "\\mbox{}" + "~" * (len(t) - len(t.lstrip(" "))) + escape(t.lstrip(" ")) for t in lines)
        value = re.sub(r"[ \t\r\n\f]+", " ", value)
        if self.at_space:
            value = value.lstrip(" ")
        if not value:
            return ""
        self.at_space = value.endswith(" ")
        return (self.flush_pending() if value.strip() else "") + escape(value)

    def children(self, el, ctx):
        ctx = self.upper(el, ctx)
        out = [self.text(el.text, ctx)]
        for child in el:
            if isinstance(child.tag, str) and child.tag not in SKIP and not self.hidden(child):
                out.append(self.inline(child, ctx))
            out.append(self.text(child.tail, ctx))
        return "".join(out)

    def inline(self, el, ctx):
        self.visit(el, ctx)
        if el in self.notes:
            return self.reference(el, ctx)
        if el.tag == "br":
            self.at_space = True
            return "\\Br{}"
        if el.tag in ("img", "image"):
            return self.image(el, ctx)
        if el.tag == "svg":
            inner = next(iter(el.iter("image")), None)
            if inner is not None:
                return self.image(inner, ctx)
            return self.picture(self.images.add_data(etree.tostring(el, with_tail=False)), el, ctx)
        if el.tag == "math":
            return self.text(el.get("alttext") or text_of(el), ctx)
        if el.tag == "rt":
            return self.text(" (", ctx) + self.children(el, ctx) + self.text(")", ctx)
        if el.tag == "q":
            return self.text("\u201c", ctx) + self.children(el, ctx) + self.text("\u201d", ctx)

        body = self.children(el, ctx)
        if not body.strip():
            return body
        styles = self.wrappers(el, ctx)
        if any(a in self.notes for a in el.iter("a")):
            # The number of a footnote is already superscript.
            styles = [s for s in styles if s != "\\textsuperscript"]
        body = self.wrap(styles, body)
        return self.link(el, body) if el.tag == "a" else body

    def link(self, a, body):
        target = self.links.get(a)
        if target is not None:
            return f"\\goto{{{self.label_of[target]}}}{{{body}}}"
        href = (a.get("href") or "").strip()
        if re.match(r"(https?://|mailto:).", href, re.I):
            href = re.sub(r"[^\x21-\x7e]|[\\{}^`\"<>|]", lambda m: "".join(
                f"%{b:02X}" for b in m.group(0).encode()), href)
            return "\\weblink{" + re.sub(r"([%#&_~$])", r"\\\1", href) + f"}}{{{body}}}"
        return body

    def reference(self, a, ctx):
        """Write a footnote.

        LaTeX loses footnotes that sit inside a table or another footnote, so
        those leave only their number there, and their text goes in a queue
        that is written out right after the table row or the outer note.
        """
        note = self.notes[a]
        if note in ctx.in_note:  # a note that cites itself
            return f"\\textsuperscript{{{escape(self.originals[a])}}}"
        number = len(self.written)
        self.written.append(WrittenNote(self.originals[a], self.chapter))
        waits = bool(ctx.in_note or ctx.in_table)
        labels = self.flush_pending()
        if waits:
            place = len(self.queue)
            self.queue.append(None)
        self.at_space = True
        body = self.flow(note.content, Context(
            in_note=(*ctx.in_note, note), no_labels=note in self.already_shown))
        self.already_shown.add(note)
        body += self.flush_pending()
        self.at_space = False
        if waits:
            self.queue[place] = f"\\NoteText{{{number}}}{{{body}}}"
            return f"{labels}\\NoteMark{{{number}}}"
        return f"{labels}\\NoteMark{{{number}}}\\NoteText{{{number}}}{{{body}}}{self.flush_queue()}"

    def flush_queue(self):
        out, self.queue = "".join(self.queue), []
        return out

    # Images ----------------------------------------------------------------------------

    def image(self, el, ctx):
        src = el.get("src") or el.get(XLINK) or el.get("href")
        doc = self.book.doc_of.get(el)
        path = self.book.resolve(doc.path, src)[0] if src and doc else None
        return self.picture(self.images.add(path), el, ctx)

    def picture(self, name, el, ctx):
        if name is None:
            return self.text(el.get("alt") or "", ctx)
        self.at_space = False
        return f"{self.flush_pending()}\\Picture{{{name}}}"


def symbols_only(originals):
    """True when most notes are marked "*", which can't tell them apart."""
    counts = Counter(any(c.isalnum() for c in m) for m in originals.values())
    return counts[False] > counts[True]
