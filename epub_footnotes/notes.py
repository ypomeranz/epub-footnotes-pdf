"""Find footnote and endnote links, and lift the notes out of the text.

EPUB 3 books can label notes (epub:type="noteref"), but many books only have a
superscript number that links somewhere. `find_notes` handles both: labels are
trusted, and unlabelled links must look like a note marker *and* lead to
something that looks like a note.
"""
import re

from lxml import etree

from .book import text_of, types

HEADINGS = {"h1", "h2", "h3", "h4", "h5", "h6"}
BLOCKS = HEADINGS | {
    "p", "li", "div", "aside", "section", "article", "dd", "dt", "dl", "td", "th", "tr",
    "table", "tbody", "thead", "tfoot", "blockquote", "body", "ol", "ul", "pre", "figure",
    "figcaption", "header", "footer", "main", "nav", "hr", "address", "center", "details",
    "summary", "hgroup", "removed",
}
NOTE_TYPES = {"footnote", "endnote", "rearnote", "note", "doc-footnote", "doc-endnote"}
NOTE_GROUPS = {"footnotes", "endnotes", "rearnotes", "doc-endnotes"}
REF_TYPES = {"noteref", "doc-noteref"}
BACK_TYPES = {"backlink", "doc-backlink", "referrer"}

ROMAN = r"(?=[ivxlcdm])m{0,3}(?:cm|cd|d?c{0,3})(?:xc|xl|l?x{0,3})(?:ix|iv|v?i{0,3})"
MARKER = re.compile(
    r"^[\[({]?\s*(?:(?:foot|end)?note|fn|n)?\.?\s*"
    r"(\d{1,4}[a-z]?|[a-z]|" + ROMAN + r"|[*†‡§¶‖#⁎∗]{1,6}|[⁰¹²³⁴⁵⁶⁷⁸⁹]{1,4})"
    r"\s*[\])}]?[.:]?$", re.I)
WORDED = re.compile(r"^\W*(?:(?:foot|end)?note|fn|n)\W*\d", re.I)  # "note 7", "n. 7"
SPLIT_NAME = re.compile(r"split_?\d+(?=\.\w+$)")  # a file that was split for size
NOTE_NAME = re.compile(r"(?:^|[\s_-])(?:foot|end|rear)?notes?(?:$|[\s_\d-])|^(?:fn|en|ftn)[\d_-]", re.I)
NOTES_TITLE = re.compile(r"^(?:(?:foot|end)?notes?(?: to .*| and references)?|references)[.:]?$", re.I)
BACK_TEXT = re.compile(r"^(?:\W*|\W*(?:go |jump )?(?:back|return)\b.*)$", re.I | re.S)


class Note:
    def __init__(self, target):
        self.target = target
        self.refs = []       # the <a> elements that cite this note
        self.parts = []      # the elements that hold its text
        self.content = None  # a detached <div> holding the cleaned-up text


def is_block(el):
    return el.tag in BLOCKS


def block_of(el):
    while not is_block(el) and el.getparent() is not None:
        el = el.getparent()
    return el


def contains(outer, inner):
    return outer is inner or any(a is outer for a in inner.iterancestors())


def has_content(el):
    return bool(text_of(el)) or any(True for _ in el.iter("img", "svg", "image", "math"))


def text_before(el, block):
    """The text between the start of `block` and `el`."""
    out = []
    while el is not block and el.getparent() is not None:
        for sibling in el.itersiblings(preceding=True):
            out.append((sibling.tail or ""))
            out.append("".join(sibling.itertext()))
        out.append(el.getparent().text or "")
        el = el.getparent()
    return "".join(reversed(out)).strip()


def next_block(el):
    """The next sibling with something in it, looking outwards if needed."""
    while el is not None and el.tag != "body":
        for sibling in el.itersiblings():
            if has_content(sibling):
                return sibling
        el = el.getparent()
    return None


class Finder:
    def __init__(self, book):
        self.book = book
        self.links = {}  # every internal <a> -> its target element
        for doc in book.docs.values():
            for a in doc.root.iter("a"):
                path, frag = book.resolve(doc.path, a.get("href")) if a.get("href") else (None, None)
                target_doc = book.docs.get(path)
                if target_doc is None:
                    continue
                target = target_doc.ids.get(frag) if frag else (
                    target_doc.body if target_doc is not doc else None)
                if target is not None:
                    self.links[a] = target

    # Deciding which links are note references -------------------------------

    def superscript(self, a):
        block = block_of(a)
        chain = [a, *a.iterdescendants()]
        for up in a.iterancestors():
            if up is block:
                break
            chain.append(up)
        return any(e.tag == "sup" or self.book.style(e).get("vertical-align", "")
                   in ("super", "top", "text-top") for e in chain)

    def start_block(self, target):
        """The block where the note that `target` points at begins."""
        block = block_of(target)
        if not has_content(block):
            return next_block(block)
        if target is not block and not has_content(target) and not (target.tail or "").strip():
            follower = target.getnext()
            if follower is not None and is_block(follower) and has_content(follower):
                return follower
        return block

    def is_reference(self, a, target):
        text = text_of(a)
        kinds = types(a)
        if kinds & BACK_TYPES:
            return False
        if kinds & REF_TYPES:
            return True
        lineage = [target, *target.iterancestors()]
        labelled = any(types(e) & NOTE_TYPES for e in lineage) or any(
            types(e) & NOTE_GROUPS for e in lineage[1:])
        own = [e for e in a.iterancestors() if types(e) & (NOTE_TYPES | NOTE_GROUPS)]
        marker = MARKER.match(text)
        if not marker or "pagebreak" in types(target) | types(block_of(target)):
            return False
        superscript = self.superscript(a)
        if labelled:
            return superscript or not own
        if own:
            return False  # a link from a labelled note back to the text

        block, start = block_of(a), self.start_block(target)
        if start is None or text_of(block) == text:
            return False
        if any(e.tag in HEADINGS for e in [start, *start.iterancestors(), *start.iterdescendants()]):
            return False
        if target.tag == "body":
            linked_back = any(self.links.get(b) is not None and block_of(self.links[b]) is block
                              for b in target.iter("a"))
            return linked_back
        linked_back = any(self.links.get(b) is not None and block_of(self.links[b]) is block
                          for b in start.iter("a") if b is not a)
        starts = self.starts_with(start, marker.group(1))
        first = not text_before(a, block).strip("[( ")
        target_first = not text_before(target, block_of(target)).strip("[( ")
        later = self.book.order[target] > self.book.order[a]
        if first and not (target_first and later):
            return False  # this is the note's own link back to the text
        if not first and not target_first and not later:
            return False
        if linked_back:
            return True
        around = (text_before(a, block)[-1:] + (a.tail or "")[:1]) in ("[]", "()")
        styled = superscript or around or not marker.group(1).isalnum() or text[0] in "[("
        named = start.tag == "li" or any(
            NOTE_NAME.search(value) for e in {target, start, start.getparent()} if e is not None
            for value in (e.get("id") or "", e.get("class") or ""))
        return styled and (starts or named)

    def cross_reference(self, a):
        """Could this be a mention, as in "see note 7", and not a citation?"""
        return bool(WORDED.match(text_of(a))) and not (types(a) & REF_TYPES or self.superscript(a))

    @staticmethod
    def starts_with(el, marker):
        return re.match(r"[\[({]?\s*(?:(?:foot|end)?note|fn)?\s*" + re.escape(marker)
                        + r"(?![\w])", text_of(el), re.I) is not None

    # Working out how much text belongs to each note -------------------------

    def find(self):
        notes = {}
        skip = self.book.toc_pages
        refs = [(a, target) for a, target in self.links.items()
                if self.book.doc_of[a].path not in skip and self.is_reference(a, target)]
        # Some books cite notes as "(note 7)". In a book where a plain number
        # cites that note, the same words only mention it.
        cited = {self.start_block(target) for a, target in refs if not self.cross_reference(a)}
        for a, target in refs:
            if not self.cross_reference(a) or self.start_block(target) not in cited:
                notes.setdefault(target, Note(target)).refs.append(a)
        self.targets = set(notes)
        self.ref_links = {a for n in notes.values() for a in n.refs}
        self.continuations = set()
        ordered = sorted(notes.values(), key=lambda n: self.book.order[n.target])
        for last_pass in (False, True):
            for note in ordered:
                note.parts = self.parts(note, last_pass)
        # Where two ids point at the same text, keep one note.
        merged, by_part = [], {}
        for note in ordered:
            if not note.parts or any(contains(p, a) for p in note.parts for a in note.refs):
                continue
            same = by_part.get(note.parts[0])
            if same:
                same.refs += note.refs
                continue
            by_part[note.parts[0]] = note
            merged.append(note)
        owner = {p: n for n in merged for p in n.parts}
        merged = [n for n in merged if not any(
            up in owner for p in n.parts for up in p.iterancestors())]
        return self.reachable(merged)

    def targets_in(self, el):
        return [e for e in el.iter() if e in self.targets]

    def parts(self, note, last_pass):
        target = note.target
        if target.tag == "body":
            return list(target)
        root = self.start_block(target)
        if root is None or root.tag == "body" and target is not root and not self.inline_run(target):
            return []
        inside = self.targets_in(root)
        if target is not root and (root.tag == "body" or len(inside) > 1):
            return self.slice(root, target, inside)
        if root.tag in ("td", "th"):
            return [next(e for e in root.iterancestors() if e.tag in ("tr", "body"))]
        if root.tag == "dt":
            parts = [root]
            for sibling in root.itersiblings():
                if sibling.tag != "dd":
                    break
                parts.append(sibling)
            return parts
        climbed = self.climb(root)
        if climbed is not root or root.tag in ("li", "aside", "section", "dd"):
            return [climbed]
        return self.extend(root, last_pass)

    @staticmethod
    def inline_run(target):
        return bool((target.tail or "").strip()) or has_content(target)

    @staticmethod
    def slice(root, target, inside):
        """Several notes share one block: take the children up to the next note."""
        child = target
        while child.getparent() is not root:
            child = child.getparent()
        others = [t for t in inside if t is not target]
        parts = [child]
        for sibling in child.itersiblings():
            if any(contains(sibling, t) for t in others) or sibling.tag in HEADINGS:
                break
            parts.append(sibling)
        return parts

    def climb(self, root):
        """Use the wrapper around a note, such as <div class="footnote">."""
        while True:
            up = root.getparent()
            if up is None or up.tag not in ("div", "aside", "li", "dd", "blockquote", "section"):
                return root
            if len(self.targets_in(up)) != 1 or text_before(root, up):
                return root
            grouped = any(self.targets_in(s) for s in
                          [*up.itersiblings(), *up.itersiblings(preceding=True)]
                          if s.tag == up.tag)
            named = types(up) & NOTE_TYPES or NOTE_NAME.search(up.get("class") or "")
            only = len([c for c in up if has_content(c)]) == 1
            if up.tag not in ("aside", "li", "dd") and not (named or grouped or only):
                return root
            if any(a in self.ref_links and self.links[a] is not None
                   and contains(up, self.links[a]) for a in up.iter("a")):
                return root
            root = up

    def extend(self, root, last_pass):
        """Add the paragraphs that continue a note, if there are any."""
        parts, closed = [root], False
        for sibling in root.itersiblings():
            if self.targets_in(sibling):
                closed = True
                break
            if sibling.tag in HEADINGS or sibling.tag == "hr" or NOTES_TITLE.match(text_of(sibling)):
                break
            if any(a in self.ref_links for a in sibling.iter("a")):
                parts = [root]  # this is the main text carrying on
                break
            parts.append(sibling)
        else:
            more = self.in_next_file(root)
            parts, closed = parts + more, bool(more)
        marker_only = MARKER.match(text_of(root)) and len(parts) > 1
        if closed:
            self.continuations.update((p.tag, p.get("class")) for p in parts[1:])
            return parts
        keep = 2 if marker_only else 1
        while last_pass and keep < len(parts) and (
                parts[keep].tag, parts[keep].get("class")) in self.continuations and (
                parts[keep].get("class")):
            keep += 1
        return parts[:keep]

    def in_next_file(self, root):
        """The rest of a note that was cut in two when its file was split for size."""
        spine, path = self.book.spine, self.book.doc_of[root].path
        following = spine[spine.index(path) + 1:][:1] if path in spine else []
        if not following or next_block(root.getparent()) is not None or not SPLIT_NAME.search(path) or (
                SPLIT_NAME.sub("", path) != SPLIT_NAME.sub("", following[0])):
            return []
        top = self.book.docs[following[0]].body
        while len(top) == 1 and top[0].tag in ("div", "section"):
            top = top[0]
        parts = []
        for el in top:
            if self.targets_in(el):
                return parts  # they lie between two notes, so they belong to the first
            if el.tag in HEADINGS or el.tag == "hr" or any(a in self.ref_links for a in el.iter("a")):
                break
            parts.append(el)
        return []

    def reachable(self, notes):
        """Drop notes that only other dropped notes cite: they'd vanish."""
        owner = {p: n for n in notes for p in n.parts}
        cited_from, by_ref = {}, {a: n for n in notes for a in n.refs}
        for a, note in by_ref.items():
            home = next((owner[e] for e in a.iterancestors() if e in owner), None)
            cited_from.setdefault(home, []).append(note)
        seen, queue = set(), [None]
        while queue:
            for note in cited_from.get(queue.pop(), []):
                if note not in seen:
                    seen.add(note)
                    queue.append(note)
        return [n for n in notes if n in seen]


# Lifting the notes out ------------------------------------------------------

def remove_keeping_tail(el):
    parent, previous, tail = el.getparent(), el.getprevious(), el.tail or ""
    if previous is not None:
        previous.tail = (previous.tail or "") + tail
    else:
        parent.text = (parent.text or "") + tail
    el.tail = None
    parent.remove(el)


def text_slots(root):
    """Every piece of text under root, as (element, attribute), in order."""
    yield root, "text"
    for child in root:
        yield from text_slots(child)
        yield child, "tail"


def strip_leading(root, pattern):
    """Delete a pattern from the start of the text, even across elements."""
    slots, text = [], ""
    for el, attr in text_slots(root):
        value = getattr(el, attr) or ""
        slots.append((el, attr, value))
        text += value
        if len(text.strip()) > 40:
            break
    match = re.match(pattern, text, re.I)
    left = match.end() if match else 0
    for el, attr, value in slots:
        cut = min(left, len(value))
        if cut:
            setattr(el, attr, value[cut:])
        left -= cut


def clean(note, links, originals, strip_text_markers):
    """Remove the note's own number and its links back to the text."""
    root = note.content
    lead = False
    marker = originals[note.refs[0]]
    ref_blocks = {block_of(a) for a in note.refs}
    for a in list(root.iter("a")):
        text = text_of(a)
        target = links.get(a)
        back = bool(types(a) & BACK_TYPES)
        if target is not None and not back:
            back = block_of(target) in ref_blocks or target in ref_blocks
        if not back or a in note.refs:
            continue
        at_start = not text_before(a, root).strip("[(")
        if BACK_TEXT.match(text) or (MARKER.match(text) and (at_start or types(a) & BACK_TYPES)):
            lead = lead or (at_start and bool(MARKER.match(text)))
            remove_keeping_tail(a)
    number = r"(?:(?:foot|end)?note|fn)?\s*" + re.escape(marker)
    if lead:
        strip_leading(root, r"\s*(?:\[\s*\]|\(\s*\)|[\])])?[.:]?\s*")
    else:
        end = r"(?!\w)[\])}]?[.:]?\s*" if strip_text_markers else r"[\])}.:]+(?!\d)\s*"
        strip_leading(root, r"\s*[\[({]?\s*" + number + end)
        strip_leading(root, r"\s+")


def strip_brackets(a):
    """Turn [<a>1</a>] into <a>1</a>: the footnote number needs no brackets."""
    el = a
    while el is not None and not is_block(el):
        previous, parent = el.getprevious(), el.getparent()
        holder, attr = (previous, "tail") if previous is not None else (parent, "text")
        before, after = getattr(holder, attr) or "", el.tail or ""
        if (before.rstrip()[-1:], after.lstrip()[:1]) in (("[", "]"), ("(", ")")):
            setattr(holder, attr, before.rstrip()[:-1])
            el.tail = after.lstrip()[1:]
            return
        if before.strip() or after.strip():
            return
        el = parent


def tidy(body):
    """Remove headings such as "Notes" that have nothing left under them."""
    items = []
    for el in body.iter(etree.Element):
        if el.tag in HEADINGS or el.tag in ("removed", "hr", "img", "svg", "math"):
            items.append(el)
        elif el.tag in BLOCKS and not any(is_block(c) for c in el) and text_of(el):
            if not any(a.tag in HEADINGS for a in el.iterancestors()):
                items.append(el)
        elif (el.text or "").strip() and is_block(el):
            items.append(el)
    level_after, removed_after = 0, False
    for el in reversed(items):
        if el.tag == "removed":
            removed_after = True
            continue
        title = el.tag in HEADINGS or el.tag == "hr" or (
            el.tag in ("p", "div") and NOTES_TITLE.match(text_of(el)))
        level = int(el.tag[1]) if el.tag in HEADINGS else 6
        if title and removed_after and level_after <= level:
            remove_keeping_tail(el)
            continue
        level_after = level if title else 99
        removed_after = False


def extract_notes(book):
    """Find the notes and move them out of the text.

    Returns ({reference <a>: Note}, {reference <a>: original marker}, all links).
    """
    finder = Finder(book)
    notes = finder.find()
    originals = {}
    for note in notes:
        for a in note.refs:
            match = MARKER.match(text_of(a))
            originals[a] = match.group(1) if match else (text_of(a).strip("[]() ")[:12] or "*")
    plain = [n for n in notes if n.parts[0].tag not in ("li",)]
    numbered = sum(finder.starts_with(n.parts[0], originals[n.refs[0]]) for n in plain)
    majority = len(plain) > 0 and numbered > len(plain) / 2

    touched = set()
    for note in notes:
        note.content = etree.Element("div")
        first = note.parts[0]
        inline = not is_block(first)
        hole = etree.Element("removed")
        first.addprevious(hole)
        for part in note.parts:
            if not inline and part.tail and part.tail.strip():
                tail, part.tail = part.tail, None
                hole.tail = (hole.tail or "") + tail
            note.content.append(part)
        touched.add(book.doc_of[note.target])
    for note in notes:
        clean(note, finder.links, originals, majority and note.parts[0].tag != "li")
    for a in originals:
        strip_brackets(a)
    for doc in touched:
        tidy(doc.body)
    return {a: n for n in notes for a in n.refs}, originals, finder.links
