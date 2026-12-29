"""Read an EPUB: metadata, reading order, table of contents, links and styles."""
import html.entities
import posixpath
import re
import zipfile
from urllib.parse import unquote

import cssselect
import lxml.html
import tinycss2
from lxml import etree

EPUB_TYPE = "{http://www.idpf.org/2007/ops}type"
HTML_TYPES = {"application/xhtml+xml", "text/html", "application/x-dtbook+xml"}
FONT_OBFUSCATION = {
    "http://www.idpf.org/2008/embedding",
    "http://ns.adobe.com/pdf/enc#RC",
}
CSS_PROPERTIES = {
    "font-style", "font-weight", "font-variant", "font-variant-caps", "font-size",
    "text-align", "text-transform", "text-decoration", "text-decoration-line",
    "vertical-align", "display", "list-style-type", "list-style", "direction", "left",
}


class EpubError(Exception):
    """The file can't be converted, with a message meant for the user."""


def _parser():
    return etree.XMLParser(
        recover=True, resolve_entities=False, no_network=True, huge_tree=True,
        remove_comments=True, remove_pis=True,
    )


def parse_xml(data):
    root = etree.fromstring(data, _parser())
    if root is None:
        raise EpubError("A required file inside this EPUB is empty or damaged.")
    return root


def _entity(match):
    name = match.group(1)
    if name in ("amp", "lt", "gt", "quot", "apos"):
        return match.group(0)
    return html.entities.html5.get(name + ";", match.group(0))


def decode(data):
    declared = re.search(rb'(?:encoding|charset)\s*=\s*["\']?([\w-]+)', data[:1024])
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return data.decode("utf-16", "replace")
    for encoding in ("utf-8-sig", declared and declared.group(1).decode(), "cp1252"):
        try:
            if encoding:
                return data.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            pass
    return data.decode("utf-8", "replace")


def parse_html(data):
    """Parse a content document. Tags end up without namespaces."""
    text = re.sub(r"&([A-Za-z][A-Za-z0-9]*);", _entity, decode(data))
    text = re.sub(r"&(?!(?:amp|lt|gt|quot|apos|#\d+|#[xX][0-9a-fA-F]+);)", "&amp;", text)
    text = re.sub(r"^\s*<\?xml[^>]*\?>", "", text)
    root = None
    try:
        root = etree.fromstring(text.encode(), _parser())
    except etree.XMLSyntaxError:
        pass
    if root is None or local(root) != "html":
        root = lxml.html.document_fromstring(text or "<html><body/></html>")
    for el in root.iter(etree.Element):
        el.tag = local(el).lower() if local(el).isupper() else local(el)
    return root


def local(el):
    return etree.QName(el).localname if isinstance(el.tag, str) else ""


def types(el):
    """The element's epub:type and ARIA role words."""
    words = el.get(EPUB_TYPE) or el.get("epub:type") or ""
    return set((words + " " + (el.get("role") or "")).lower().split())


def text_of(el):
    return re.sub(r"\s+", " ", "".join(el.itertext())).strip()


class Doc:
    def __init__(self, path, data):
        self.path = path
        self.root = parse_html(data)
        self.body = self.root.find(".//body")
        if self.body is None:
            self.body = self.root
        # Holding every element keeps lxml's wrapper objects alive, so that
        # elements can be used as dictionary keys.
        self.elements = list(self.root.iter(etree.Element))
        self.ids = {}
        for el in self.elements:
            for key in (el.get("id"), el.get("name") if el.tag == "a" else None):
                if key:
                    self.ids.setdefault(key, el)


class Book:
    def __init__(self, path):
        try:
            self.zip = zipfile.ZipFile(path)
        except (zipfile.BadZipFile, OSError) as err:
            raise EpubError("This file is not a valid EPUB (it could not be opened).") from err
        self.names = {n.lower(): n for n in self.zip.namelist()}
        self._check_drm()
        self._read_package()
        self.docs = {}
        for item in self.spine + [h for h in self.html_items if h not in self.spine]:
            data = self.read(item)
            if data is not None:
                self.docs[item] = Doc(item, data)
        self.spine = [p for p in self.spine if p in self.docs]
        if not self.spine:
            raise EpubError("This EPUB has no readable chapters.")
        self.order, self.doc_of = {}, {}
        for doc in self.docs.values():
            for el in doc.elements:
                self.order[el] = len(self.order)
                self.doc_of[el] = doc
        self._read_toc()
        self._read_styles()

    # Files ---------------------------------------------------------------

    def read(self, path):
        name = self.names.get(path.lower())
        try:
            return self.zip.read(name) if name else None
        except (RuntimeError, zipfile.BadZipFile, NotImplementedError):
            return None

    def _check_drm(self):
        data = self.read("META-INF/encryption.xml")
        if not data:
            return
        for el in parse_xml(data).iter("{*}EncryptionMethod"):
            if el.get("Algorithm") not in FONT_OBFUSCATION:
                raise EpubError("This EPUB is copy-protected (DRM), so it can't be converted.")

    def _read_package(self):
        container = self.read("META-INF/container.xml")
        rootfile = None
        if container:
            rootfile = parse_xml(container).find(".//{*}rootfile")
        opf = unquote(rootfile.get("full-path", "")) if rootfile is not None else next(
            (n for n in self.names.values() if n.lower().endswith(".opf")), "")
        data = self.read(opf)
        if data is None:
            raise EpubError("This file is not a valid EPUB (it has no package file).")
        package = parse_xml(data)

        def meta(name):
            return [text_of(e) for e in package.iter("{http://purl.org/dc/elements/1.1/}" + name)
                    if text_of(e)]

        self.title = (meta("title") or ["Untitled"])[0]
        self.authors = meta("creator")
        self.lang = (meta("language") or ["en"])[0].lower()
        self.manifest, self.html_items = {}, []
        self.nav = self.ncx = self.cover = None
        cover_id = next((m.get("content") for m in package.iter("{*}meta")
                         if m.get("name") == "cover"), None)
        for item in package.iterfind(".//{*}manifest/{*}item"):
            path = self.resolve(opf, item.get("href", ""))[0]
            kind = item.get("media-type", "")
            props = (item.get("properties") or "").split()
            self.manifest[item.get("id")] = path
            if kind in HTML_TYPES:
                self.html_items.append(path)
            if "nav" in props:
                self.nav = path
            if kind == "application/x-dtbncx+xml":
                self.ncx = path
            if "cover-image" in props or (
                    item.get("id") == cover_id and kind.startswith("image/")):
                self.cover = path
        self.spine = []
        for ref in package.iterfind(".//{*}spine/{*}itemref"):
            path = self.manifest.get(ref.get("idref"))
            if path and path not in self.spine:
                self.spine.append(path)
        # The printed contents page, which we replace with one that has page numbers.
        self.toc_pages = {self.nav} if self.nav else set()
        for ref in package.iterfind(".//{*}guide/{*}reference"):
            if ref.get("type") == "toc":
                self.toc_pages.add(self.resolve(opf, ref.get("href", ""))[0])

    @staticmethod
    def resolve(base, href):
        """Turn a link in file `base` into (path inside the EPUB, fragment)."""
        href = (href or "").strip()
        if re.match(r"[a-zA-Z][\w+.-]*:", href):
            return None, None
        path, _, frag = href.partition("#")
        path = unquote(path.partition("?")[0])
        full = posixpath.normpath(posixpath.join(posixpath.dirname(base), path)) if path else base
        return full.lstrip("/"), unquote(frag)

    # Table of contents ---------------------------------------------------

    def _read_toc(self):
        """self.toc is a list of (level, title, path, fragment)."""
        self.toc = []

        def add(level, title, base, href):
            path, frag = self.resolve(base, href)
            if title and path in self.docs:
                self.toc.append((level, title, path, frag))

        def walk_nav(ol, level):
            for li in ol.iterfind("li"):
                label = li.find("a") if li.find("a") is not None else li.find(".//a")
                sub = li.find("ol")
                if label is not None and (sub is None or sub not in label.iterancestors()):
                    add(level, text_of(label), self.nav, label.get("href"))
                if sub is not None:
                    walk_nav(sub, level + 1)

        def walk_ncx(parent, level):
            for point in parent.iterfind("{*}navPoint"):
                label, content = point.find("{*}navLabel"), point.find("{*}content")
                if label is not None and content is not None:
                    add(level, text_of(label), self.ncx, content.get("src"))
                walk_ncx(point, level + 1)

        if self.nav in self.docs:
            navs = list(self.docs[self.nav].root.iter("nav"))
            nav = next((n for n in navs if "toc" in types(n)), None)
            if nav is not None and nav.find(".//ol") is not None:
                walk_nav(nav.find(".//ol"), 1)
        if not self.toc and self.ncx and self.read(self.ncx):
            nav_map = parse_xml(self.read(self.ncx)).find(".//{*}navMap")
            if nav_map is not None:
                walk_ncx(nav_map, 1)

    # Styles ----------------------------------------------------------------

    def _read_styles(self):
        """Work out the few CSS properties we honour for every element."""
        self.styles = {}
        sheets = {}
        for doc in self.docs.values():
            rules = []
            for el in doc.root.iter("link", "style"):
                if el.tag == "style":
                    rules += self._rules("".join(el.itertext()), doc.path, sheets)
                elif "stylesheet" in (el.get("rel") or "").lower():
                    path = self.resolve(doc.path, el.get("href"))[0]
                    rules += self._sheet(path, sheets)
            found = {}
            for position, (xpath, weight, props) in enumerate(rules):
                try:
                    matches = xpath(doc.root)
                except etree.XPathError:
                    continue
                for el in matches:
                    found.setdefault(el, []).append((weight, position, props))
            for el, matches in found.items():
                style = self.styles[el] = {}
                for _, _, props in sorted(matches, key=lambda m: m[:2]):
                    style.update(props)
            for el in doc.elements:
                if el.get("style"):
                    self.styles.setdefault(el, {}).update(self._declarations(
                        tinycss2.parse_declaration_list(el.get("style"))))

    def _sheet(self, path, sheets):
        if path not in sheets:
            sheets[path] = []  # also stops @import loops
            data = self.read(path) if path else None
            if data:
                sheets[path] = self._rules(decode(data), path, sheets)
        return sheets[path]

    def _rules(self, css, base, sheets):
        out = []
        for rule in tinycss2.parse_stylesheet(css, skip_comments=True, skip_whitespace=True):
            if rule.type == "at-rule" and rule.lower_at_keyword == "import":
                url = next((getattr(t, "value", None) for t in rule.prelude
                            if t.type in ("string", "url")), None)
                if url is None:
                    url = next((t.arguments[0].value for t in rule.prelude
                                if t.type == "function" and t.arguments), "")
                out += self._sheet(self.resolve(base, url)[0], sheets)
            if rule.type != "qualified-rule":
                continue
            props = self._declarations(
                tinycss2.parse_declaration_list(rule.content))
            if not props:
                continue
            try:
                for selector in cssselect.parse(tinycss2.serialize(rule.prelude)):
                    if selector.pseudo_element:
                        continue
                    xpath = cssselect.HTMLTranslator().selector_to_xpath(selector)
                    out.append((etree.XPath(xpath), selector.specificity(), props))
            except (cssselect.SelectorError, etree.XPathError):
                continue
        return out

    @staticmethod
    def _declarations(items):
        return {d.lower_name: tinycss2.serialize(d.value).strip().lower()
                for d in items if d.type == "declaration" and d.lower_name in CSS_PROPERTIES}

    def style(self, el):
        return self.styles.get(el, {})
