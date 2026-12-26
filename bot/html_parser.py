from __future__ import annotations

import re
from typing import Optional

try:
    from selectolax.lexbor import LexborHTMLParser as _SelectolaxParser  # type: ignore
except ImportError:
    try:
        from selectolax.parser import HTMLParser as _SelectolaxParser  # type: ignore
    except ImportError:
        _SelectolaxParser = None

try:
    import lxml.html as _lxml_html  # type: ignore
except ImportError:
    _lxml_html = None


def active_html_engine() -> str:
    if _SelectolaxParser is not None:
        return "selectolax"
    if _lxml_html is not None:
        return "lxml"
    return "stdlib"


class SimpleNode:
    __slots__ = ("_engine", "_node", "_html")

    def __init__(self, engine: str, node, html_text: str = ""):
        self._engine = engine
        self._node = node
        self._html = html_text

    def text(self, separator: str = " ") -> str:
        if self._engine == "selectolax":
            return " ".join(self._node.text(separator=separator).split())
        if self._engine == "lxml":
            return " ".join(self._node.text_content().split())
        txt = re.sub(r"<[^>]+>", separator, self._html)
        return " ".join(txt.split())

    def attr(self, name: str, default: str = "") -> str:
        if self._engine == "selectolax":
            val = self._node.attributes.get(name)
            return str(val) if val is not None else default
        if self._engine == "lxml":
            return str(self._node.attrib.get(name, default))
        m = re.search(rf'{re.escape(name)}=["\']([^"\']+)["\']', self._html, re.I)
        return m.group(1) if m else default

    def parent(self) -> Optional["SimpleNode"]:
        if self._engine == "selectolax":
            p = getattr(self._node, "parent", None)
            return SimpleNode("selectolax", p) if p is not None else None
        if self._engine == "lxml":
            p = self._node.getparent()
            return SimpleNode("lxml", p) if p is not None else None
        return None

    def css(self, selector: str) -> list["SimpleNode"]:
        if self._engine == "selectolax":
            return [SimpleNode("selectolax", n) for n in self._node.css(selector)]
        if self._engine == "lxml":
            try:
                return [SimpleNode("lxml", n) for n in self._node.cssselect(selector)]
            except Exception:
                return []
        return []

    def css_first(self, selector: str) -> Optional["SimpleNode"]:
        if self._engine == "selectolax":
            n = self._node.css_first(selector)
            return SimpleNode("selectolax", n) if n is not None else None
        items = self.css(selector)
        return items[0] if items else None


def parse_html(html_text: str) -> SimpleNode:
    if _SelectolaxParser is not None:
        return SimpleNode("selectolax", _SelectolaxParser(html_text))
    if _lxml_html is not None:
        return SimpleNode("lxml", _lxml_html.fromstring(html_text))
    return SimpleNode("stdlib", None, html_text=html_text)


def extract_plain_text(html_text: str) -> str:
    if _SelectolaxParser is not None:
        tree = _SelectolaxParser(html_text)
        body = tree.body
        return " ".join((body.text(separator=" ") if body else tree.text(separator=" ")).split())
    if _lxml_html is not None:
        return " ".join(_lxml_html.fromstring(html_text).text_content().split())
    txt = re.sub(r"<script[^>]*>.*?</script>", " ", html_text, flags=re.S | re.I)
    txt = re.sub(r"<style[^>]*>.*?</style>", " ", txt, flags=re.S | re.I)
    txt = re.sub(r"<[^>]+>", " ", txt)
    return " ".join(txt.split())
