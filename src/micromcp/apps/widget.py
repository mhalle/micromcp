"""Widgets, hypermedia fragments, and model context.

An MCP Apps widget is a static HTML page the host renders in a sandboxed
iframe. It talks to the host over postMessage JSON-RPC, and the host proxies
its `tools/call` requests to this server. A `Widget` is that page plus its
`ui://` resource; attach it to the tools that show it:

    board = Widget("todos", title="Todos", scripts=[Path("htmx.min.js")], body=
        '<div id="app" hx-post="tool:todo_list" hx-trigger="mcp:ready" hx-target="#app"></div>')

    @board.tool(mcp)                        # registers ui://todos, fills in the tool's _meta
    def show_todos() -> str: ...

    @mcp.tool(visibility="app")             # hidden from the model, callable by the widget
    def todo_list(): return fragment(render())

The page carries `BRIDGE_JS`, which completes the handshake and gives
hypermedia libraries a tool-call transport: `hx-post="tool:todo_add"` calls
the tool `todo_add` with the form's fields as arguments and swaps its
`fragment()` into the page. Other URLs go to the `route=` tool, which is how
Django views serve a widget (`micromcp.apps.django.django_routes`). In the
page, `mcp.setContext(text, data)` and `mcp.say(text)` talk to the model;
from the server, `fragment(..., context=...)` does.
"""

from __future__ import annotations

import html as _html
import itertools
import json
import logging
import os
import pathlib
import re
import weakref
from html.parser import HTMLParser
from collections.abc import Iterable
from typing import Any, Protocol
from urllib.parse import quote, urlencode, urlsplit

from micromcp import Result, result

_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")   # the tool-name grammar micromcp enforces

FRAGMENT_META = "micromcp/http"
CONTEXT_META = "micromcp/context"
CONTEXT_LIMIT = 16_000     # bytes of JSON: context rides along on the model's later turns

BRIDGE_JS = (pathlib.Path(__file__).with_name("bridge.js")).read_text(encoding="utf-8")
# TypeScript declarations for `window.mcp`, to copy into a bundled widget's project.
BRIDGE_TYPES = (pathlib.Path(__file__).with_name("bridge.d.ts")).read_text(encoding="utf-8")

log = logging.getLogger("micromcp.apps")


_HTTPS_RE = re.compile(r"https://[^\s\"'<>]+")
_PATHLIKE_RE = re.compile(r"[\w./-]+\.(?:m?js|css)")
_WIDGET_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_CSP_KEYS = ("connectDomains", "resourceDomains", "frameDomains", "baseUriDomains")
# An origin the way a host's CSP takes it: scheme, host (optionally *.-prefixed), optional port.
_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?"
_ORIGIN_RE = re.compile(rf"(?:https?|wss?)://(?:\*\.)?{_LABEL}(?:\.{_LABEL})*(?::[0-9]{{1,5}})?")
# A string that was meant as a URL, so must not be inlined as source: it starts with http(s):,
# or it is a lone protocol-relative URL. A `// comment` line and CSS such as `a:hover` do not.
_URLISH_RE = re.compile(r"\s*(?:https?:|//[\w-]+\.[\w.-]+(?:[/?#]\S*)?\s*$)", re.I)


def _origin(url, what):
    """The origin of an asset URL, refused unless it is a plain one (no credentials,
    nothing a host could mistake for a CSP directive)."""
    u = urlsplit(url)
    origin = f"{u.scheme}://{u.netloc}"
    if "@" in u.netloc or not _ORIGIN_RE.fullmatch(origin):
        raise ValueError(f"{what} {url!r}: its origin {origin!r} is not a plain host[:port]")
    return origin


def _items(value):
    if isinstance(value, (bytes, bytearray)):
        raise TypeError("an asset is source text (str), a pathlib.Path, or an https URL, "
                        "not bytes")
    return [value] if isinstance(value, (str, os.PathLike)) else list(value or ())


def _asset(item, what):
    """An asset is inline source (str), a file (Path), or an https URL (str).
    Returns (href, origin) for a URL, (text, None) for source."""
    if isinstance(item, os.PathLike):
        return _read_file(item, what), None
    if not isinstance(item, str):
        raise TypeError(f"{what} must be source text, a pathlib.Path, or an https URL")
    if _HTTPS_RE.fullmatch(item):
        return item, _origin(item, what)
    if item.startswith("http://"):
        raise ValueError(f"{what} {item!r}: widgets load only https URLs")
    if _URLISH_RE.match(item):
        raise ValueError(f"{what} {item!r} looks like a URL but is not a usable one: widgets "
                         f"load https URLs with no spaces or quotes (anything else is inlined "
                         f"as source text)")
    if _PATHLIKE_RE.fullmatch(item):
        raise ValueError(f"{what} {item!r} looks like a file name; pass pathlib.Path({item!r}) "
                         f"to inline the file, or an https URL to load it")
    return item, None


_SCRIPT_END_RE = re.compile(r"</(script)", re.I)
# What a browser's script-data states react to (HTML standard, "script data").
_SD_TOKEN_RE = re.compile(r"<!--|-->|<script(?=[\s/>])|</script(?=[\s/>])", re.I)


def _script_state(source) -> int:
    """The script-data state a browser is left in at the end of a script's
    source: 0 plain, 1 escaped (inside `<!--`), 2 double escaped (a `<script`
    inside that). Only 2 is trouble: there the `</script>` meant to close the
    element is consumed instead, and the rest of the page becomes script. A
    closed `<!-- <script> -->` is harmless, since `-->` returns to plain."""
    state = 0
    for m in _SD_TOKEN_RE.finditer(source):
        token = m.group(0).lower()
        if token == "<!--":
            state = state or 1
        elif token == "-->":
            state = 0
        elif token == "<script":
            state = 2 if state else 0        # only inside `<!--` does it double-escape
        else:                                # `</script`
            state = 1 if state == 2 else 0
    return state


def _script(source, module=False, escape=False):
    """An inline script element. `</script` inside the source would end the
    element early: it is refused, or with `escape` rewritten as `<\\/script`,
    which means the same in the strings, templates, and regular expressions
    where it occurs (bundlers such as Vite emit it that way), except in the
    raw text of a `String.raw` template, which keeps the backslash. A source
    that ends inside a `<!--` ... `<script` sequence would swallow the rest of
    the page; `escape` closes the sequence with a `//-->` comment line."""
    if escape:
        source = _SCRIPT_END_RE.sub(r"<\\/\1", source)
    elif "</script" in source.lower():
        raise ValueError("an inlined script contains '</script'; it would end the tag early "
                         "(escape_scripts=True rewrites it as '<\\/script'. A bundler escapes "
                         "it when it writes the HTML itself, but not in a .js output: React's "
                         "production build lands here)")
    if _script_state(source) == 2:
        if not escape:
            raise ValueError("an inlined script ends inside a '<!--' ... '<script' sequence, so "
                             "the </script> closing it would be swallowed and the rest of the "
                             "page parsed as script (escape_scripts=True closes the sequence "
                             "with a '//-->' line, as bundlers escape the '<')")
        source += "\n//-->"
    kind = ' type="module"' if module else ""
    return f"<script{kind}>{source}</script>"


class SupportsHTML(Protocol):
    """Anything that renders itself as HTML (the markupsafe protocol):
    FastHTML's components, htpy elements, `markupsafe.Markup`."""

    def __html__(self) -> str: ...


# What the HTML arguments take: a str or a `SupportsHTML`. Spelled `Any` because
# fastcore attaches `FT.__html__` at runtime, where static checkers cannot see it.
HTMLLike = Any


def _html_method(value):
    """`value.__html__`, found the way Python finds special methods: in the
    class's MRO, not through a `__getattr__` (the instance's or the
    metaclass's) and not in the instance's own dict. None when absent or
    set to None, Python's spelling of "not supported"."""
    for klass in type(value).__mro__:
        if "__html__" in vars(klass):
            attr = vars(klass)["__html__"]
            if attr is None:
                return None
            get = getattr(type(attr), "__get__", None)
            return get(attr, value, type(value)) if get is not None else attr
    return None


def _markup(value, what) -> str:
    """HTML from an object whose class defines `__html__`, or from a str. As
    in markupsafe, `__html__` wins, so a str subclass that renders itself (a
    badge enum, a text type that escapes itself) is rendered through it, not
    used as its plain str value. Such an object vouches that its output is
    escaped, so it is used as rendered. A proxy that only claims to be a str is refused. The result
    is an exact str: a subclass such as `Markup` escapes whatever is
    concatenated with it, which would escape the page around it."""
    render = _html_method(value)
    if render is not None:
        value = render()
        if not issubclass(type(value), str):
            raise TypeError(f"{what}: __html__() returned {type(value).__name__}, not str")
    elif not issubclass(type(value), str):
        raise TypeError(f"{what} must be a str or an object with __html__ (FastHTML "
                        f"components, htpy, markupsafe.Markup), not {type(value).__name__}")
    return str.__str__(value)


def tool_url(name: str, /, **args) -> str:
    """A `tool:` URL for a hypermedia attribute (`hx-post`, `fx-action`), its
    arguments percent-encoded so that a value can neither add arguments nor
    change others: `tool_url("item_remove", name="milk&role=admin")` carries
    one `name`. The bridge decodes it back exactly (`URLSearchParams`).
    Values travel as text, the way form fields do."""
    if not isinstance(name, str) or not _NAME_RE.fullmatch(name):
        raise ValueError(f"tool_url: {name!r} is not a tool name")
    for k, v in args.items():
        if isinstance(v, bool) or not isinstance(v, (str, int, float)):
            raise TypeError(f"tool_url: {k}={v!r}; values travel as text, so pass a str or "
                            f"a number")
    query = urlencode({k: str(v) for k, v in args.items()}, quote_via=quote)
    return f"tool:{name}?{query}" if query else f"tool:{name}"


# ── pages from bundlers ─────────────────────────────────────────────────────

_FILENAME_RE = re.compile(r"[^<>\s]+\.html?(?:[?#][^<>\s]*)?", re.I)


def _read_file(value, what) -> str:
    """The text of a file passed as a path, a leading BOM dropped (in a page
    built around it, it would put the browser in quirks mode). Errors name the
    argument, and a pipe or a directory is refused rather than read, so a
    widget build cannot block on one."""
    path = pathlib.Path(value)
    if not path.exists():
        raise ValueError(f"{what} {str(path)!r}: no such file")
    if not path.is_file():
        raise ValueError(f"{what} {str(path)!r} is not a regular file")
    try:
        return path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError as e:
        raise ValueError(f"{what} {str(path)!r} is not UTF-8 text ({e})") from e
    except OSError as e:
        raise ValueError(f"{what} {str(path)!r} could not be read: {e}") from e


def _read(value, what):
    """A page argument as a path is the file's text; a str that is only a file
    name or a URL is refused, not taken for a page (an object rendering itself
    through `__html__` is left alone)."""
    if isinstance(value, os.PathLike):
        return _read_file(value, what)
    if type(value) is str and _FILENAME_RE.fullmatch(value.strip()):
        name = value.strip()
        if _SCHEME_RE.match(name):
            raise ValueError(f"{what} {value!r} is a URL, not markup: fetch the page yourself "
                             f"and pass its text, or pass a pathlib.Path to a local file")
        raise ValueError(f"{what} {value!r} looks like a file name; pass "
                         f"pathlib.Path({name!r}) to read the file")
    return value


_DISPLAY_MODES = ("inline", "fullscreen", "pip")


def _display_modes(given) -> tuple:
    """The modes a page declares, from `display_modes=`: this module's own
    constants, in a fixed order whatever order (or set) they came in, with
    `inline` always among them, since every widget starts there and must be
    able to return."""
    if given is None:
        return ("inline",)
    bad = f"display_modes is a list drawn from {', '.join(_DISPLAY_MODES)}, got {given!r}"
    try:
        items = list(given)
    except TypeError:
        raise ValueError(bad) from None
    if not items or not all(isinstance(m, str) for m in items):
        raise ValueError(bad)
    names = [str.__str__(m) for m in items]      # the text itself, however a subclass compares
    if len(set(names)) != len(names) or not set(names) <= set(_DISPLAY_MODES):
        raise ValueError(bad)
    return tuple(m for m in _DISPLAY_MODES if m == "inline" or m in names)


def _bridge_parts(route, fetch, display_modes=None) -> list:
    """The bridge's settings, as the meta elements it reads."""
    display_modes = _display_modes(display_modes)
    if fetch not in ("hooks", "global"):
        raise ValueError("fetch must be 'hooks' (htmx, fixi) or 'global' (replace window.fetch)")
    if route is not None and (not isinstance(route, str) or not _NAME_RE.fullmatch(route)):
        raise ValueError(f"route must be a tool name, got {route!r}")
    parts = []
    if route:
        parts.append(f'<meta name="mcp-route" content="{_html.escape(route)}">')
    if fetch == "global":
        parts.append('<meta name="mcp-fetch" content="global">')
    if display_modes != ("inline",):                         # inline alone is the default
        parts.append(f'<meta name="mcp-display-modes" content="{" ".join(display_modes)}">')
    return parts


class _Start(HTMLParser):
    """Where a page's head begins, found by parsing, so that a `<head>` in a
    comment, a script, or an attribute value is not taken for it: the end of
    the first `<head>` start tag, else of the `<html>` start tag, else of the
    doctype."""

    def __init__(self, doc):
        super().__init__(convert_charrefs=True)
        self._lines = [0] + [m.end() for m in re.finditer("\n", doc)]
        self.head = self.html = self.doctype = self.first = None
        self.feed(doc)
        self.close()

    def _at(self):
        line, col = self.getpos()                 # where the construct being handled starts
        return self._lines[line - 1] + col

    def handle_starttag(self, tag, attrs):
        at = self._at()
        if tag == "noscript" and hasattr(self, "set_cdata_mode"):
            self.set_cdata_mode("noscript")   # raw text in a browser, with scripting on
            return
        if tag in ("script", "style", "link") and self.first is None:
            self.first = at                   # the bridge belongs ahead of this
        end = at + len(self.get_starttag_text())
        if tag == "head" and self.head is None:
            self.head = end
        elif tag == "html" and self.html is None:
            self.html = end

    def handle_decl(self, decl):
        if self.doctype is None and decl.lower().startswith("doctype"):
            self.doctype = self._at() + len(decl) + 3        # "<!" decl ">"


def _with_bridge(doc, route, fetch, display_modes=None) -> str:
    """A complete document with the bridge, and its settings, first in its head."""
    if BRIDGE_JS in doc:
        raise ValueError("html already carries micromcp's bridge; leave bridge=True off")
    # The bridge carries its own charset, since 16 KB of it would otherwise push the
    # page's own <meta charset> past the 1024 bytes a browser prescans for one.
    prelude = ('<meta charset="utf-8">' + "".join(_bridge_parts(route, fetch, display_modes))
               + _script(BRIDGE_JS))
    start = _Start(doc)
    at = next((p for p in (start.head, start.html, start.doctype) if p is not None), 0)
    if start.first is not None:
        at = min(at, start.first)        # never after a script the page runs
    return doc[:at] + prelude + doc[at:]


# Attributes whose URL a page loads, by element. `a`, `form`, and hypermedia
# attributes (hx-get, fx-action) navigate or go through the bridge; they are not loads.
# `<image>` is HTML's alias of `<img>`; `input src` loads only for type=image.
_LOADING = {"script": ("src", "href", "xlink:href"), "img": ("src", "srcset"),
            "image": ("src", "srcset", "href", "xlink:href"), "source": ("src", "srcset"),
            "video": ("src", "poster"), "audio": ("src",), "track": ("src",),
            "iframe": ("src",), "embed": ("src",), "object": ("data",), "frame": ("src",),
            "use": ("href", "xlink:href"), "feimage": ("href", "xlink:href"),
            "body": ("background",), "table": ("background",), "td": ("background",),
            "th": ("background",)}
# `prefetch` is what webpack emits for a prefetched chunk, and a browser fetches it.
_LINK_LOADS = {"stylesheet", "modulepreload", "preload", "prefetch"}   # an icon breaks nothing
# `/>` closes only these (and anything in foreign content); on `<style/>` a browser
# keeps reading the element, so the parser has to as well.
_VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta",
         "param", "source", "track", "wbr"}
# Elements whose content a browser reads as text, so `<textarea/>` hides what follows.
_RAW_TEXT = {"script", "style", "textarea", "title", "xmp", "noscript", "noembed",
             "noframes", "iframe"}
_FOREIGN = {"svg", "math"}                  # a <base> in there is not the page's base
# How another MCP Apps client shows up in a page: the handshake it speaks, the
# package it came from, or the global it installs. Other ui/notifications/ names are
# what a page listens for through this bridge (mcp.on), so they are no sign of one.
_OTHER_CLIENT_RE = re.compile(r"ui/notifications/initialized|ui/initialize|modelcontextprotocol"
                              r"|mcp-?apps|window\.mcp\s*=|globalThis\.mcp\s*=", re.I)
_SCHEME_RE = re.compile(r"[a-z][a-z0-9+.-]*:", re.I)
_SPECIAL_RE = re.compile(r"https?:(?!//)", re.I)   # `http:x` is x, resolved against the page
_URL_TRIM = "".join(map(chr, range(0x21)))  # what a browser trims around a URL
_HTML_WS = " \t\n\r\f"
_HTML_TOKEN_RE = re.compile(r"[^ \t\n\r\f]+")
def _no_comments(css) -> str:
    """CSS with its comments blanked out, by scanning: a regex for this
    backtracks quadratically on a file full of unclosed `/*`."""
    if "/*" not in css:
        return css
    out, i = [], 0
    while (j := css.find("/*", i)) >= 0:
        out.append(css[i:j])
        end = css.find("*/", j + 2)
        if end < 0:
            return " ".join(out)
        i = end + 2
    out.append(css[i:])
    return " ".join(out)

_CSS_URL_RE = re.compile(r"""url\(\s*(?:"([^"]*)"|'([^']*)'|([^)\s("']*))\s*\)"""
                         r"""|@import\s*(?:layer\([^)]*\)\s*)?["']([^"']*)["']""", re.I)
_CSS_IMAGE_SET_RE = re.compile(r"image-set\(([^)]{0,2000})\)", re.I)
# An inlined font: a host's policy lists origins for font-src, never `data:`.
_CSS_DATA_FONT_RE = re.compile(r"@font-face[^{}]{0,200}\{[^{}]{0,4000}?"
                               r"url\(\s*[\"\']?data:", re.I)
_CSS_STRING_RE = re.compile(r"""["']([^"']*)["']""")
# Inline-script heuristics. Quotes include backticks, which Vite 8 writes for most
# strings; a string followed by `:` or `(` is an object key or method, not a load.
_JS_IMPORT_RE = re.compile(r"""(?:\bfrom|\bimport)\s*(?:\(\s*)?(["'`])"""
                           r"""((?:\.{1,2})?/[\w.@%+~-][^"'`\s$]*)\1""")
# A static import in a module: `import x from "spec"` or `import "spec"`, at a
# statement start, so a specifier quoted inside a string is not taken for one.
# Two shapes, kept apart so neither can backtrack into the other: `import "spec"`
# and `import ... from "spec"` (the same for a re-export).
_MODULE_IMPORT_RE = re.compile(r"""(?:^|[;}])\s*(?:import|export)\b"""
                               r"""(?:\s*["']([^"']+)["']"""
                               r"""|[^'"();]*?\bfrom\s*["']([^"']+)["'])""", re.M)
_JS_META_URL_RE = re.compile(r"""\bnew\s+URL\(\s*"""
                             r"""(["'`])([^"'`$]+)\1\s*,\s*(?:(?:``|""|'')\s*\+\s*)?"""
                             r"""(?:self\.location|import\.meta\.url)""")
# A path, not a word: it has a slash in it somewhere ("Node.js" is a word).
_JS_ASSET_RE = re.compile(r"""(["'`])((?=[^"'`\s]*/)[\w./@%+~-]+"""
                          r"""\.(?:png|jpe?g|gif|svg|webp|avif|ico|bmp|woff2?|ttf|otf|eot|"""
                          r"""css|m?js|json|wasm|mp3|mp4|webm|ogg|wav))\1(?!\s*[:(])""", re.I)


def _check_module_imports(source, what, imports):
    """Refuse a module whose static imports cannot resolve: a relative path
    (the widget has no origin to resolve it against) or a bare specifier with
    no `imports` entry. In a module these are syntax, never strings, so the
    module would not run at all."""
    mapped = set(imports or ())
    for m in _MODULE_IMPORT_RE.finditer(source):
        spec = (m.group(1) or m.group(2)).strip()
        if _SCHEME_RE.match(spec) or spec in mapped \
                or any(k.endswith("/") and spec.startswith(k) for k in mapped):
            continue
        if "${" in m.group(0) or source.count("`", 0, m.start()) % 2:
            continue                     # inside a template literal: code that writes code
        kind = "a relative path" if spec.startswith((".", "/")) else "a bare module specifier"
        raise ValueError(f"{what} imports {spec!r}, {kind} a widget cannot resolve: it has no "
                         f"origin and no bundler to resolve it for them. Bundle the dependency "
                         f"into this module, or map it to an https URL with imports=. See "
                         f"'Bundling widgets' in docs/apps.md")


def _relative(url) -> bool:
    """As a browser's URL parser sees it: C0 controls and spaces trimmed, tabs
    and newlines removed, then relative unless it has a scheme or is a
    #fragment."""
    url = re.sub(r"[\t\n\r]", "", url.strip(_URL_TRIM))
    if not url or url.startswith("#"):
        return False
    return bool(_SPECIAL_RE.match(url)) or not _SCHEME_RE.match(url)


def _srcset(value) -> list:
    """The URLs of a srcset: comma-separated candidates, each a URL and then
    optional descriptors (a data: URL may itself contain a comma). Only HTML
    whitespace separates them, as in a browser."""
    urls, i, n = [], 0, len(value)
    while True:
        while i < n and value[i] in _HTML_WS + ",":
            i += 1
        m = _HTML_TOKEN_RE.match(value, i)
        if not m:
            return urls
        url, i = m.group(0), m.end()
        if url.endswith(","):
            url = url.rstrip(",")
        else:
            k = value.find(",", i)
            i = n if k < 0 else k + 1
        urls.append(url)


def _css_urls(css) -> list:
    """The URLs a stylesheet loads: `url()`, `@import`, and `image-set()`
    strings, comments aside."""
    css = _no_comments(css)
    urls = [next(g for g in m.groups() if g is not None) for m in _CSS_URL_RE.finditer(css)]
    for m in _CSS_IMAGE_SET_RE.finditer(css):
        urls += [s.group(1) for s in _CSS_STRING_RE.finditer(m.group(1))]
    return urls


class _Loads(HTMLParser):
    """The URLs a page loads (with where they appear), its `<base href>` and
    how many loads come before it, and the text of its inline scripts."""

    def __init__(self, doc="", depth=0):
        super().__init__(convert_charrefs=True)
        self.base = self.base_at = None
        self.loads, self.scripts, self.styles, self._open, self._buf = [], [], [], None, []
        self.mapped: set[str] = set()             # specifiers the page's import map resolves
        self._doc, self._depth, self._template, self._foreign = doc, depth, 0, 0

    def handle_startendtag(self, tag, attrs):
        """`<style/>` and friends: outside foreign content a browser ignores the
        slash and keeps reading the element, so only void tags close here."""
        self.handle_starttag(tag, attrs)
        if tag in _VOID or self._foreign:
            self.handle_endtag(tag)
        elif tag in _RAW_TEXT and hasattr(self, "set_cdata_mode"):
            self.set_cdata_mode(tag)      # its content is text, not markup

    def handle_starttag(self, tag, attrs):
        a = {}
        for k, v in attrs:                        # a browser keeps the first of a duplicate
            a.setdefault(k, "" if v is None else v)
        if tag == "noscript" and hasattr(self, "set_cdata_mode"):
            self.set_cdata_mode("noscript")       # raw text in a browser, with scripting on
            return
        if tag == "template":
            self._template += 1
        elif tag in _FOREIGN:
            self._foreign += 1
        if tag == "base":                         # the first with href is the page's base
            if self.base is None and "href" in a and not (self._template or self._foreign):
                self.base, self.base_at = a["href"].strip(_URL_TRIM), len(self.loads)
            return
        names = _LOADING.get(tag, ())
        if tag == "input" and a.get("type", "").strip().lower() == "image":
            names = ("src",)
        elif tag == "link" and set(a.get("rel", "").lower().split()) & _LINK_LOADS:
            names = ("href", "imagesrcset")
        for name in names:
            if a.get(name):
                for url in (_srcset(a[name]) if name.endswith("srcset") else [a[name]]):
                    self.loads.append((url, f"<{tag} {name}>"))
        for url in _css_urls(a.get("style", "")):
            self.loads.append((url, f"<{tag} style>"))
        if tag == "iframe" and a.get("srcdoc") and self._depth < 3:   # resolves against us
            inner = _Loads(a["srcdoc"], self._depth + 1)
            inner.feed(a["srcdoc"])
            inner.close()
            self.loads += [(url, f"<iframe srcdoc> {where}") for url, where in inner.loads]
        if tag in ("script", "style"):
            self._open, self._buf = (tag, a.get("type", "").strip().lower()), []

    def handle_data(self, data):
        if self._open:
            self._buf.append(data)

    def close(self):
        """A style or script left unclosed at the end of the page still counts:
        a browser parses it to the end of the file. Some Python versions drop
        that trailing text, so take it from the document instead."""
        super().close()
        if not self._open:
            return
        kind = self._open[0]
        if not self._buf:
            start = self._doc.lower().rfind(f"<{kind}")
            end = self._doc.find(">", start) if start >= 0 else -1
            if end >= 0:
                self._buf = [self._doc[end + 1:]]
        self._flush(kind)

    def handle_endtag(self, tag):
        if tag == "template" and self._template:
            self._template -= 1
        elif tag in _FOREIGN and self._foreign:
            self._foreign -= 1
        self._flush(tag)

    def _flush(self, tag):
        if not self._open or tag != self._open[0]:
            return
        (kind, kind_type), text, self._open = self._open, "".join(self._buf), None
        if kind == "style":
            self.styles.append(text)
            self.loads += [(url, "<style>") for url in _css_urls(text)]
        elif kind_type == "importmap":
            try:
                spec = json.loads(text)
            except ValueError:
                return
            if not isinstance(spec, dict):
                return
            maps = [spec.get("imports")]
            if isinstance(spec.get("scopes"), dict):
                maps += list(spec["scopes"].values())
            # Only the top-level imports apply to every script, and a key that
            # is itself a path ("./", "/") would excuse the very paths the
            # warnings are about.
            top = spec.get("imports")
            self.mapped |= {k for k in (top if isinstance(top, dict) else ())
                            if isinstance(k, str) and k and k[0] not in "./"}
            self.loads += [(url, "<script type=importmap>") for m in maps if isinstance(m, dict)
                           for url in m.values() if isinstance(url, str)]
        elif kind_type in ("", "module", "text/javascript", "application/javascript"):
            self.scripts.append(text)


def _check_urls(doc, what):
    """Refuse a page that loads a relative URL: a widget is a document with no
    origin, so the host cannot fetch it (a bundler's split chunks, hashed
    assets, and `public/` files all end up this way). Relative paths inside
    inline scripts are only logged, since they may be mere strings. Loads that
    follow a valid https `<base href>` resolve against it and pass."""
    parser = _Loads(doc)
    try:
        parser.feed(doc)
        parser.close()
    except Exception as e:               # never a silent pass: say the page went unchecked
        log.warning("%s: its page could not be checked for relative URLs (%s: %s)", what,
                    type(e).__name__, e)
        return []
    base = urlsplit(parser.base or "")
    exempt = parser.base_at if base.scheme.lower() == "https" and base.hostname else None
    bad = [(url, where) for i, (url, where) in enumerate(parser.loads)
           if _relative(url) and (exempt is None or i < exempt)]
    if bad:
        url, where = bad[0]
        more = f" (and {len(bad) - 1} more)" if len(bad) > 1 else ""
        if _hashed(url.rsplit("/", 1)[-1]):
            hint = ("your bundler wrote a split build: rebuild it as one file (Vite's "
                    "codeSplitting: false or vite-plugin-singlefile, Bun's --compile "
                    "--target=browser)")
        elif where in ("<style>", "<link href>"):
            hint = ("a vendored stylesheet does not bring the fonts and images beside it, so "
                    "pass its CDN https URL to styles= instead of the file")
        else:
            hint = ("inline it (data: URLs, or scripts=/styles= with a pathlib.Path) or load "
                    "it from an https URL")
        raise ValueError(f"{what} loads {url!r} ({where}){more}, a relative URL, and a widget "
                         f"has no origin to load it from: {hint}. See 'Bundling widgets' in "
                         f"docs/apps.md")
    if any(_CSS_DATA_FONT_RE.search(css) for css in parser.styles):
        log.warning("%s: it inlines a font as a data: URL, which a host's font-src refuses "
                    "(images and CSS inline fine, fonts do not); serve the font from an https "
                    "origin instead. See 'Bundling widgets' in docs/apps.md", what)
    if exempt is not None:
        return parser.scripts
    for source in parser.scripts:
        imports = {m.group(2) for m in _JS_IMPORT_RE.finditer(source)}
        refs = {m.group(2) for m in _JS_META_URL_RE.finditer(source) if _relative(m.group(2))}
        refs |= {m.group(2) for m in _JS_ASSET_RE.finditer(source)} - imports
        imports, refs = _unmapped(imports, parser.mapped), _unmapped(refs, parser.mapped)
        if imports:
            log.warning("%s: a script imports %s at run time, which a widget cannot fetch "
                        "(harmless if the import never runs; otherwise bundle that chunk in, "
                        "or map it to an https URL with imports=)", what, _some(imports))
        if refs:
            log.warning("%s: a script in the page refers to %s, paths a widget cannot load "
                        "(harmless if they are only strings; if a bundler wrote them, inline "
                        "those assets — Vite's assetsInlineLimit, esbuild's "
                        "--loader:.png=dataurl)", what, _some(refs))
    return parser.scripts


_ASSET_SUFFIXES = {".js", ".mjs", ".css", ".wasm", ".json", ".png", ".jpg", ".jpeg", ".gif",
                   ".svg", ".webp", ".avif", ".bmp", ".woff", ".woff2", ".ttf", ".otf",
                   ".eot", ".mp3", ".mp4", ".webm", ".ogg", ".wav"}
# Where a bundler puts what it did not inline. An icon is not one: a missing
# icon breaks nothing, which is why `<link rel=icon>` is not a load either.
_BUILD_DIRS = {"assets", "chunks", "_app", "_next", "static", "public", "js", "css",
               "fonts", "img", "images", "media"}
# A worker is never inlined by default, and its name rarely carries a hash.
_WORKER_RE = re.compile(r"(?:^|[-.])(?:sw|service-worker|.*worker)\.m?js$", re.I)


def _walk(folder):
    """The files in a folder and in its immediate subfolders, dotfiles, source
    maps, and node_modules aside. `scandir`, so a huge tree costs one pass and
    an unreadable folder is skipped rather than raised."""
    for base in [folder, *_subdirs(folder)]:
        for f in _subdirs(base, files=True):
            if f.suffix != ".map":
                yield f


def _subdirs(folder, files=False):
    """The subfolders of `folder` (or its files), skipping dotted names and
    node_modules, and skipping the folder entirely if it cannot be read."""
    out = []
    try:
        with os.scandir(folder) as it:
            for entry in it:
                if entry.name.startswith(".") or entry.name == "node_modules":
                    continue
                try:
                    if entry.is_file(follow_symlinks=False) if files \
                            else entry.is_dir(follow_symlinks=False):
                        out.append(pathlib.Path(entry.path))
                except OSError:
                    continue
    except OSError:
        return []
    return out


def _hashed(name) -> bool:
    """A bundler's content-hashed file name: `index-a1b2c3d4.js`, `main.3f2a1b.css`,
    `lazy-DuOUKcfe.js` (Vite 8 writes base64, which may hold no digit at all).
    A hand-kept `jquery.min.js` or `three.module.js` is not one."""
    stem, _, _ = name.rpartition(".")
    tail = re.split(r"[-.]", stem)[-1] if re.search(r"[-.]", stem) else ""
    if len(tail) < 6:
        return False                     # min, esm, core: a word, not a hash
    mixed = any(c.isupper() for c in tail) and any(c.islower() for c in tail)
    hexish = len(tail) >= 8 and all(c in "0123456789abcdefABCDEF" for c in tail)
    return any(c.isdigit() for c in tail) or mixed or hexish


def _unmapped(names, mapped) -> set:
    """The names an import map does not resolve: a specifier it names outright, or one
    under a prefix key of its own (`"three/addons/"` covers `three/addons/x.js`)."""
    prefixes = tuple(k for k in mapped if k.endswith("/"))
    return {n for n in names if n not in mapped and not n.startswith(prefixes)}


# A page this large is worth a word: the host fetches a widget whole, in one resources/read
# result, and caches it per connector. Tens of KB cost nothing; hundreds mean something was
# inlined that did not need to be.
_BIG_PAGE = 250 * 1024


def _size(what, html, inline) -> None:
    """Warn about a page big enough to be felt, naming its largest script."""
    size = len(html.encode("utf-8", "surrogatepass"))     # a lone surrogate is still a byte count
    if size < _BIG_PAGE:
        return
    biggest = max((len(s.encode("utf-8", "surrogatepass")) for s in inline), default=0)
    log.warning("%s: its page is %.0f KB, and a host fetches it whole, in one resources/read "
                "result, and caches it per connector%s. Something is inlined that need not "
                "be: a library from an https URL is fetched once by the browser instead, and "
                "a bundler's namespace import can pull in far more than the code uses",
                what, size / 1024,
                f" (its largest script is {biggest / 1024:.0f} KB)" if biggest else "")


def _some(names) -> str:
    """A few of them, quoted, for a log line."""
    return ", ".join(repr(n) for n in sorted(names)[:5]) + (" ..." if len(names) > 5 else "")


def _leftovers(what, checked, passed):
    """Warn about a bundler's output left next to a page or module that was
    passed as a path but not passed itself: a widget inlines everything, so a
    split chunk, a worker, or a copied `public/` file in the build folder is
    something it will fail to load. Only build output counts, a hashed name or
    a file in an assets folder, so a folder of hand-kept libraries or sibling
    pages stays quiet; source folders are skipped outright."""
    passed = {pathlib.Path(p).resolve() for p in passed if isinstance(p, os.PathLike)}
    for folder in {pathlib.Path(p).resolve().parent for p in checked if isinstance(p, os.PathLike)}:
        if (folder / "package.json").exists() or (folder / "pyproject.toml").exists() \
                or next(folder.glob("*.py"), None):
            continue                     # a source folder, not a build folder
        extra = []
        for f in itertools.islice(_walk(folder), 20000):
            rel = f.relative_to(folder)
            if f.suffix.lower() in _ASSET_SUFFIXES and f not in passed \
                    and (_hashed(f.name) or rel.parts[0] in _BUILD_DIRS
                         or _WORKER_RE.match(f.name)):
                extra.append(rel.as_posix())
        if extra:
            log.warning("%s: %s also holds %s, which the widget cannot load (a bundler's split "
                        "chunks, workers, and public/ files end up there); see 'Bundling "
                        "widgets' in docs/apps.md", what, folder,
                        ", ".join(sorted(extra)[:5]) + (" ..." if len(extra) > 5 else ""))


def _document(body, *, title, head, scripts, modules, styles, route, fetch, imports=None,
              escape_scripts=False, display_modes=None):
    """The widget page and the https origins it loads from."""
    body, head = _markup(_read(body, "body"), "body"), _markup(head, "head")
    if not issubclass(type(title), str):
        raise TypeError("title must be a str")
    title = str.__str__(title)           # plain text: a Markup title would be escaped twice
    settings = _bridge_parts(route, fetch, display_modes)
    origins = set()
    parts = ['<meta charset="utf-8">', f"<title>{_html.escape(title)}</title>", *settings]
    for item in _items(styles):
        text, origin = _asset(item, "style")
        if origin:
            origins.add(origin)
            parts.append(f'<link rel="stylesheet" href="{_html.escape(text)}">')
        elif "</style" in text.lower():
            raise ValueError("an inlined style contains '</style'; it would end the tag early")
        else:
            parts.append(f"<style>{text}</style>")
    if imports:                                  # an import map, before any module script
        if not isinstance(imports, dict):
            raise TypeError("imports must map module specifiers to https URLs")
        for spec, url in imports.items():
            if not isinstance(spec, str) or not spec:
                raise ValueError(f"imports keys are module specifiers (str), got {spec!r}")
            if not isinstance(url, str) or not _HTTPS_RE.fullmatch(url):
                raise ValueError(f"imports[{spec!r}] must be an https URL, got {url!r}")
            origins.add(_origin(url, f"imports[{spec!r}]"))
        parts.append('<script type="importmap">'
                     + json.dumps({"imports": imports}).replace("</", "<\\/") + "</script>")
    parts.append(head)                           # after it: a page's own map would win
    parts.append(_script(BRIDGE_JS))
    # The page's own scripts follow the body, so they can reach its elements when they run;
    # the bridge and the import map stay in the head, ahead of anything that needs them.
    tail = []
    for module, group in ((False, scripts), (True, modules)):
        for item in _items(group):
            text, origin = _asset(item, "module" if module else "script")
            if origin:
                origins.add(origin)
                kind = ' type="module"' if module else ""
                tail.append(f'<script{kind} src="{_html.escape(text)}"></script>')
            else:
                if module:
                    _check_module_imports(
                        text, f"module {pathlib.Path(item).name!r}"
                        if isinstance(item, os.PathLike) else "a module", imports)
                tail.append(_script(text, module, escape_scripts))
    return ("<!doctype html><html><head>" + "".join(parts) + "</head><body>" + body
            + "".join(tail) + "</body></html>"), origins


def page(body: HTMLLike, *, title: str = "", head: HTMLLike = "",
         scripts=(), modules=(), styles=(), imports: dict | None = None,
         route: str | None = None, fetch: str = "hooks", escape_scripts: bool = False,
         display_modes: Iterable[str] | None = None) -> str:
    """A complete widget document around `body`: `styles`, `head`, the
    `imports` map and `BRIDGE_JS` in the head, then `body`, then `scripts` and
    `modules` in order, so a script can reach the page's elements. Each
    asset is source text, a `pathlib.Path` (inlined), or an https URL (loaded;
    the host must allow its origin — `Widget` declares that for you).
    `imports` maps module specifiers to https URLs (`{"three": ".../three.module.js"}`)
    so modules can `import ... from "three"`. `route` names the tool that
    serves non-`tool:` URLs; `fetch="global"` lets libraries without a hook
    (Datastar) reach tools through `window.fetch`. `body` and `head` are a
    str or an object with `__html__`, as for `fragment`; `body` may also be a
    path. `escape_scripts=True` rewrites `</script` inside inlined scripts as
    `<\\/script` instead of refusing them. `display_modes` lists the modes
    the page declares to the host (`inline`, `fullscreen`, `pip`). A page
    that loads a relative URL is refused here as it is in `Widget`. Most code
    wants `Widget`."""
    doc = _document(body, title=title, head=head, scripts=scripts, modules=modules,
                    styles=styles, route=route, fetch=fetch, imports=imports,
                    escape_scripts=escape_scripts, display_modes=display_modes)[0]
    _check_urls(doc, "page()")
    return doc


class Widget:
    """An MCP Apps widget: a static page, published as a `ui://` resource and
    shown by the tools registered with `@widget.tool(mcp)`.

        Widget("todos", body="...", scripts=[Path("htmx.min.js")])   # a page around the bridge
        Widget("chart", html=open("chart.html").read())              # your own complete document

    name     the resource is `ui://<name>` unless `uri=` says otherwise
    title    the page title and the resource title
    body / scripts / modules / styles / imports / head / route / fetch / escape_scripts
             build the page with `page()`; https URLs among the assets and the
             import map become `csp.resourceDomains` entries automatically
    html     a complete document used verbatim, such as a bundler's single-file
             build: bring your own bridge, or `bridge=True` to put micromcp's
             first in its head (`route`/`fetch`/`display_modes` then apply to it)
    display_modes
             the modes the page declares to the host, from `inline`,
             `fullscreen`, and `pip`; `inline` alone by default. A host
             never switches a page to a mode it did not declare, so
             `mcp.requestDisplayMode("fullscreen")` needs it listed here;
             `inline` is always declared. Kept as the `display_modes` tuple
    csp      extra `_meta.ui.csp` origins: connectDomains, resourceDomains,
             frameDomains, baseUriDomains
    border   `_meta.ui.prefersBorder`

    `body`, `head`, and `html` are a str or an object with `__html__`
    (FastHTML components, htpy, `markupsafe.Markup`), rendered once, here;
    `body` and `html` may also be a path to a file. A page that loads a
    relative URL is refused: a widget has no origin to load it from.

    Widgets are static: hosts fetch them under their own identity and cache
    them per connector, so a changed page needs a new connector to show up.
    Per-user data belongs in tool results and fragments.
    """

    def __init__(self, name: str, *, body: HTMLLike | None = None,
                 html: HTMLLike | None = None,
                 title: str = "", scripts=(), modules=(), styles=(),
                 head: HTMLLike = "",
                 imports: dict | None = None, route: str | None = None, fetch: str = "hooks",
                 csp: dict | None = None,
                 border: bool | None = None, uri: str | None = None,
                 bridge: bool = False, escape_scripts: bool = False,
                 display_modes: Iterable[str] | None = None):
        if not isinstance(name, str) or not _WIDGET_NAME_RE.fullmatch(name):
            raise ValueError(f"widget name {name!r}: letters, digits, '.', '_' and '-' only")
        self.name, self.title, self.route = name, title or name, route
        self.display_modes = _display_modes(display_modes)
        self.uri = f"ui://{name}" if uri is None else uri
        if not isinstance(self.uri, str) or not self.uri.startswith("ui://") \
                or "{" in self.uri or len(self.uri) <= len("ui://") \
                or re.search(r"[\s\x00-\x1f\x7f]", self.uri):
            raise ValueError(f"widget uri {self.uri!r} must be a plain ui:// URI")
        if (body is None) == (html is None):
            raise TypeError("Widget: give exactly one of body= (a page built around the "
                            "bridge) or html= (a complete document of your own); you passed "
                            + ("both" if body is not None else "neither"))
        if html is not None:
            if scripts or modules or styles or head or imports or escape_scripts:
                raise TypeError("Widget(html=...) is used verbatim; scripts/modules/styles/"
                                "head/imports/escape_scripts apply only to body=")
            if not bridge and (route or fetch != "hooks" or display_modes is not None):
                raise TypeError("route/fetch/display_modes are settings of micromcp's bridge: "
                                "with html=, they need bridge=True")
            self.html, origins = _markup(_read(html, "html"), "html"), set()
            if bridge:
                self.html = _with_bridge(self.html, route, fetch, display_modes)
        else:
            if bridge:
                raise TypeError("a body= page always carries the bridge; bridge= is for html=")
            self.html, origins = _document(body, title=self.title, head=head, scripts=scripts,
                                           modules=modules, styles=styles, route=route,
                                           fetch=fetch, imports=imports,
                                           escape_scripts=escape_scripts,
                                           display_modes=display_modes)
        what = f"widget {name!r}"
        inline = _check_urls(self.html, what)
        if any(_script_state(s) == 2 for s in inline):
            raise ValueError(f"{what}: one of its inline scripts ends inside a '<!--' ... "
                             f"'<script' sequence, so a browser reads the rest of the page as "
                             f"script and nothing runs. Rebuild it with a bundler that escapes "
                             f"the '<' (esbuild and Vite do), or inline that script with "
                             f"scripts=/modules= and escape_scripts=True")
        _size(what, self.html, inline)
        has_other = any(_OTHER_CLIENT_RE.search(s) for s in inline if BRIDGE_JS not in s)
        if BRIDGE_JS in self.html and has_other:
            log.warning("%s: the page carries another MCP Apps client as well as micromcp's "
                        "bridge (it names ui/notifications/initialized): that is two "
                        "handshakes with the host. Use one: drop bridge=True, or the other "
                        "client", what)
        elif BRIDGE_JS not in self.html and not has_other:
            log.warning("%s: no MCP Apps client is visible in its page, so window.mcp may be "
                        "undefined and its tool calls would not reach the host. Pass "
                        "bridge=True for micromcp's bridge; if the page bundles a client "
                        "micromcp cannot recognise, ignore this", what)
        _leftovers(what, [html, body, *_items(modules)],
                   [html, body, *_items(scripts), *_items(modules), *_items(styles)])
        if csp is not None and not isinstance(csp, dict):
            raise TypeError(f"csp maps {'/'.join(_CSP_KEYS)} to lists of origins")
        domains = {}
        for k, v in (csp or {}).items():
            if k not in _CSP_KEYS:
                raise ValueError(f"csp key {k!r}; expected one of {', '.join(_CSP_KEYS)}")
            bad = f"csp {k} must be a list of origins such as https://api.example.com or " \
                  f"https://*.example.com"
            if isinstance(v, str):
                raise ValueError(bad)
            try:
                v = list(v)                  # a generator is spent by the check below
            except TypeError:
                raise ValueError(bad) from None
            if not all(isinstance(d, str) and _ORIGIN_RE.fullmatch(d) for d in v):
                raise ValueError(bad)
            domains[k] = v
        if origins:
            domains["resourceDomains"] = sorted(set(domains.get("resourceDomains", ())) | origins)
        ui = {}
        if domains:
            ui["csp"] = domains
        if border is not None:
            if not isinstance(border, bool):
                raise TypeError("border must be True, False, or None")
            ui["prefersBorder"] = border
        self.meta = {"ui": ui} if ui else None

        self._servers = weakref.WeakSet()      # the MCP registries this widget is published on

    def __repr__(self):
        return f"Widget({self.name!r}, uri={self.uri!r})"

    @property
    def tool_meta(self) -> dict:
        """The `_meta` naming this widget, for a tool registered by hand:
        the spec's `ui.resourceUri`, plus the flat legacy `ui/resourceUri`
        that hosts of the reference servers read."""
        return {"ui": {"resourceUri": self.uri}, "ui/resourceUri": self.uri}

    def _check(self, mcp) -> bool:
        """True when this widget is already published on `mcp`; refuses a
        different resource at the same URI."""
        if mcp in self._servers:
            return True
        if self.uri in mcp.resources:
            raise ValueError(f"resource {self.uri!r} is already registered; give this widget "
                             f"another name or uri=")
        return False

    def register(self, mcp) -> str:
        """Publish this widget's `ui://` resource on `mcp` (once) and return
        its URI. `tool()` does this for you."""
        if self._check(mcp):
            return self.uri
        doc, route, checked = self.html, self.route, []

        def widget() -> str:
            # The host is fetching the page, so every tool is registered by now: this is the
            # first moment a route= can be checked against the server it routes to.
            if route and not checked:
                checked.append(True)
                if route not in getattr(mcp, "tools", {}):
                    log.warning("widget %r sends its non-tool: URLs to %r, which is not a tool "
                                "on this server; those requests fail in the frame with a "
                                "mcp-route error", self.name, route)
            return doc
        widget.__name__ = re.sub(r"\W", "_", self.name) + "_widget"
        widget.__doc__ = f"MCP Apps widget {self.title!r}."
        mcp.resource(self.uri, title=self.title, meta=self.meta)(widget)
        self._servers.add(mcp)
        return self.uri

    def tool(self, mcp, fn=None, *, meta: dict | None = None, **options):
        """Register a tool on `mcp` that shows this widget: `mcp.tool(**options)`
        with the widget named in its `_meta`, and the widget's resource
        published on first use.

            @board.tool(mcp, read_only=True)
            def show_todos() -> str: ...
        """
        merged = dict(meta or {})
        ui = merged.get("ui", {})
        if not isinstance(ui, dict):
            raise ValueError("meta 'ui' must be a dict to add a widget")
        if ui.get("resourceUri", self.uri) != self.uri \
                or merged.get("ui/resourceUri", self.uri) != self.uri:
            raise ValueError(f"meta names another resource than this widget's {self.uri!r}")
        merged["ui"] = {**ui, "resourceUri": self.uri}
        merged["ui/resourceUri"] = self.uri

        def wrap(f):
            published = self._check(mcp)       # refuse a conflict before registering anything
            mcp.tool(f, meta=merged, **options)
            if not published:
                self.register(mcp)
            return f
        return wrap(fn) if fn is not None else wrap


def _context(context) -> dict:
    """Normalize model context to {"text": str, "data"?: dict}, JSON-clean and bounded."""
    if isinstance(context, str):
        context = {"text": context}
    if not isinstance(context, dict) or not set(context) <= {"text", "data"} \
            or not isinstance(context.get("text", ""), str) \
            or not isinstance(context.get("data", {}), dict):
        raise ValueError("context must be a str or {'text': str, 'data': dict}")
    try:
        encoded = json.dumps(context, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"context is not JSON-serializable: {exc}") from None
    if len(encoded) > CONTEXT_LIMIT:
        raise ValueError(f"context is {len(encoded)} bytes; keep it under {CONTEXT_LIMIT}")
    return json.loads(encoded)


def fragment(html: HTMLLike, *, status: int = 200,
             content_type: str = "text/html; charset=utf-8", context=None) -> Result:
    """A tool result carrying an HTML fragment for the widget to swap in. A
    status of 400 or more marks the result `isError`; the bridge then reports
    the text instead of swapping it. The HTML goes to the widget only when the
    tool is app-only (`visibility="app"`) and the host honors that; a client
    without MCP Apps may show it to its model.

    `html` is a str, or an object whose class defines `__html__` (the protocol
    Jinja and markupsafe use): FastHTML components, htpy elements,
    `markupsafe.Markup`. Those escape text and attribute values; a str is used
    as is, so escape everything you interpolate into one. Escaping does not
    protect a value that is parsed again: build `tool:` URLs with `tool_url()`
    and `hx_vals` with `json.dumps()`, never by concatenating strings.

    `context` (a str, or `{"text": str, "data": dict}`) is what the model
    should know about the view after this action — "2 of 5 rows selected". The
    bridge forwards it as `ui/update-model-context`, so it reaches the model's
    next turn without starting one. Each update replaces the widget's previous
    one, so describe the whole current state, not just the change. `data` is
    sent both as `structuredContent` and as a labeled JSON text block, since
    Claude shows the model only text; keep what users wrote in `data`, and
    keep the sentence yours."""
    html = _markup(html, "fragment: html")
    if not isinstance(status, int) or not 100 <= status <= 599:
        raise ValueError("fragment: status must be an HTTP status code")
    if not isinstance(content_type, str) or re.search(r"[\x00-\x1f\x7f]", content_type):
        raise ValueError("fragment: content_type must be a media type such as "
                         "'text/html; charset=utf-8'")
    meta = {FRAGMENT_META: {"status": status, "contentType": content_type}}
    if context is not None:
        meta[CONTEXT_META] = _context(context)
    return result([{"type": "text", "text": html}], is_error=status >= 400, meta=meta)
