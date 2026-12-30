"""Read the pages of books as a tree, however untidy they are, write them as clean XHTML, and work out their styles."""
from html.parser import HTMLParser
import re
from xml.sax.saxutils import escape, quoteattr

VOID = frozenset("area base br col embed hr img input link meta param source track wbr reference mbp:pagebreak".split())
INLINE = frozenset("a abbr acronym b bdi bdo big cite code del dfn em font i ins kbd label mark q ruby s samp small span strike strong sub sup time tt u var".split())
# A start tag of the first kind ends an open one of the second kind, up to the third.
ENDS = {"li": ({"li"}, {"ul", "ol"}), "dt": ({"dt", "dd"}, {"dl"}), "dd": ({"dt", "dd"}, {"dl"}), "tr": ({"tr", "td", "th"}, {"table"}),
        "td": ({"td", "th"}, {"table", "tr"}), "th": ({"td", "th"}, {"table", "tr"}), "option": ({"option"}, {"select"})}
BLOCKS = frozenset("address article aside blockquote center details dir div dl dt dd fieldset figcaption figure footer form h1 h2 h3 h4 h5 h6 header hr li main menu nav ol p pre section "
                   "table tbody td tfoot th thead tr ul mbp:pagebreak".split())
SVG_NAMES = {name.lower(): name for name in ("viewBox preserveAspectRatio linearGradient radialGradient gradientUnits gradientTransform clipPath clipPathUnits textPath textLength foreignObject "
                                             "patternUnits patternTransform patternContentUnits markerWidth markerHeight markerUnits refX refY spreadMethod startOffset lengthAdjust maskUnits maskContentUnits "
                                             "stdDeviation feGaussianBlur feOffset feBlend feFlood feComposite feMerge feMergeNode feColorMatrix filterUnits primitiveUnits").split()}
PREFIXES = {"xlink": "http://www.w3.org/1999/xlink", "epub": "http://www.idpf.org/2007/ops", "xml": None}
XHTML, SVG, MATH = "http://www.w3.org/1999/xhtml", "http://www.w3.org/2000/svg", "http://www.w3.org/1998/Math/MathML"
NOT_IN_XML = re.compile("[^\t\n\r\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")
DEEPEST = 200


class Node:
    __slots__ = ("tag", "attrs", "children")

    def __init__(self, tag, attrs=None, children=None):
        self.tag, self.attrs, self.children = tag, attrs or {}, children if children is not None else []

    def walk(self):
        waiting = [self]
        while waiting:
            node = waiting.pop()
            yield node
            waiting.extend(child for child in reversed(node.children) if isinstance(child, Node))

    def find(self, tag):
        return next((node for node in self.walk() if node.tag == tag), None)

    def text(self):
        parts, waiting = [], [self]
        while waiting:
            node = waiting.pop()
            if isinstance(node, str):
                parts.append(node)
            else:
                waiting.extend(reversed(node.children))
        return "".join(parts)


class Reader(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = Node("")
        self.open = [self.root]

    def close_to(self, place):
        """Close everything from this place on. Answers the inline elements that were inside."""
        inner = [Node(node.tag, {key: value for key, value in node.attrs.items() if key != "id"}) for node in self.open[place + 1:] if node.tag in INLINE and node.tag != "a"]
        del self.open[place:]
        return inner

    def reopen(self, nodes):
        for node in nodes:
            self.open[-1].children.append(node)
            self.open.append(node)

    def handle_starttag(self, tag, attrs):
        again = []
        if tag in BLOCKS:
            # A paragraph ends where the next block starts.
            for place in range(len(self.open) - 1, 0, -1):
                if self.open[place].tag == "p":
                    again = self.close_to(place)
                    break
                if self.open[place].tag not in INLINE:
                    break
        if tag in ENDS:
            ended, stop = ENDS[tag]
            for place in range(len(self.open) - 1, 0, -1):
                if self.open[place].tag in stop:
                    break
                if self.open[place].tag in ended:
                    again = self.close_to(place)
        self.reopen(again if tag not in VOID else ())
        found = {}
        for key, value in attrs:
            found.setdefault(SVG_NAMES.get(key, key), value if value is not None else key)
        node = Node(SVG_NAMES.get(tag, tag), found)
        self.open[-1].children.append(node)
        if tag not in VOID and len(self.open) < DEEPEST:
            self.open.append(node)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID and self.open[-1].tag == SVG_NAMES.get(tag, tag):
            self.open.pop()

    def handle_endtag(self, tag):
        tag = SVG_NAMES.get(tag, tag)
        for place in range(len(self.open) - 1, 0, -1):
            if self.open[place].tag == tag:
                self.reopen(self.close_to(place) if tag in INLINE else (self.close_to(place), ())[1])
                return
            if tag in INLINE and self.open[place].tag in BLOCKS:
                return

    def handle_data(self, data):
        if self.open[-1].children and isinstance(self.open[-1].children[-1], str):
            self.open[-1].children[-1] += data
        else:
            self.open[-1].children.append(data)


def parse(text):
    reader = Reader()
    reader.feed(text)
    reader.close()
    return reader.root


def decode(data):
    """The text of a page, in the encoding that it names."""
    for mark, name in ((b"\xef\xbb\xbf", "utf-8"), (b"\xff\xfe", "utf-16-le"), (b"\xfe\xff", "utf-16-be")):
        if data.startswith(mark):
            return data[len(mark):].decode(name, "replace")
    named = re.search(rb"(?:encoding|charset)\s*=\s*[\"']?([A-Za-z0-9_.:-]+)", data[:1024])
    for name in (named and named[1].decode(), "utf-8", "cp1252"):
        try:
            return data.decode(name)
        except (LookupError, TypeError, UnicodeDecodeError):
            pass
    return data.decode("cp1252", "replace")


def write(node):
    """The tree as XHTML."""
    parts = []

    def visit(node):
        if isinstance(node, str):
            parts.append(escape(NOT_IN_XML.sub("", node)))
            return
        name = re.fullmatch(r"[A-Za-z_][\w.-]*", node.tag)
        if name:
            attrs = []
            if node.tag in ("svg", "math", "html"):
                attrs.append(f' xmlns="{ {"svg": SVG, "math": MATH, "html": XHTML}[node.tag] }"')
            for key, value in node.attrs.items():
                prefix, _, own = key.rpartition(":")
                if not re.fullmatch(r"[A-Za-z_][\w.-]*", own) or prefix not in ("", *PREFIXES) or key.startswith("xmlns") or value is None:
                    continue
                if PREFIXES.get(prefix):
                    attrs.append(f' xmlns:{prefix}="{PREFIXES[prefix]}"' if f' xmlns:{prefix}="{PREFIXES[prefix]}"' not in attrs else "")
                attrs.append(f" {key}={quoteattr(NOT_IN_XML.sub('', value))}")
            parts.append(f"<{node.tag}{''.join(attrs)}")
            if node.tag in VOID:
                parts.append("/>")
                return
            parts.append(">")
        for child in node.children:
            visit(child)
        if name:
            parts.append(f"</{node.tag}>")

    visit(node)
    return "".join(parts)


# Styles

SIMPLE = re.compile(r"([a-zA-Z][\w-]*|\*)?((?:[.#][\w-]+)*)")
PARTS = re.compile(r"([.#])([\w-]+)")


def declarations(text):
    found = {}
    for part in text.split(";"):
        name, sign, value = part.partition(":")
        if sign:
            value = re.sub(r"\s*!\s*important\s*$", "", value.strip().lower())
            name = name.strip().lower()
            if name == "margin":
                sides = value.split()
                if 0 < len(sides) < 5:
                    top, right, bottom, left = {1: sides * 4, 2: sides * 2, 3: [*sides, sides[1]] if len(sides) == 3 else (), 4: sides}[len(sides)]
                    found.update({"margin-top": top, "margin-bottom": bottom, "margin-left": left, "margin-right": right})
            elif name in ("break-before", "break-after"):
                found["page-" + name] = value
            elif name == "text-decoration-line":
                found["text-decoration"] = value
            else:
                found[name] = value
    return found


class Styles:
    """The rules of style sheets, as far as simple readers can show them."""

    def __init__(self):
        self.rules, self.count, self.parent, self.siblings = {}, 0, None, {}

    def add(self, text, load=None, depth=0):
        """Add a style sheet. `load` gives the text of an imported one."""
        text = re.sub(r"/\*.*?\*/|<!--|-->", "", text, flags=re.S)
        if load and depth < 5:
            for match in re.finditer(r"@import\s+(?:url\()?\s*[\"']?([^\"')\s;]+)", text):
                if (inner := load(match[1])) is not None:
                    self.add(inner, None, depth + 1)
        text = re.sub(r"@(?:import|charset|namespace)[^;]*;", "", text)
        place = 0
        while (start := text.find("{", place)) >= 0:
            head = text[place:start].strip()
            end, depth_now = start + 1, 1
            while end < len(text) and depth_now:
                depth_now += {"{": 1, "}": -1}.get(text[end], 0)
                end += 1
            body, place = text[start + 1:end - 1], end
            if head.startswith("@"):
                if re.match(r"@media\b(?!.*\bnot\b)(?=.*\b(?:all|screen|amzn-mobi)\b)(?!.*(?:width|height|kf8))", head, re.S | re.I):
                    self.add(body)
                elif head.startswith("@supports"):
                    self.add(body)
                continue
            values = declarations(body)
            if values:
                for selector in head.split(","):
                    self.rule(selector.strip(), values)

    def rule(self, selector, values):
        pieces = re.sub(r"\s*([>+])\s*", r" \1 ", selector).split()
        chain, sign_before = [], " "
        for piece in pieces:
            if piece in (">", "+"):
                sign_before = piece
                continue
            match = SIMPLE.fullmatch(piece)
            if not match or not piece:
                return  # This kind of rule is about states or attributes.
            named = PARTS.findall(match[2])
            tag = match[1].lower() if match[1] and match[1] != "*" else None
            chain.append((tag, {name for sign, name in named if sign == "."}, next((name for sign, name in named if sign == "#"), None), sign_before))
            sign_before = " "
        if not chain:
            return
        self.count += 1
        weight = sum(bool(own) for *_, own, _ in chain), sum(len(classes) for _, classes, _, _ in chain), sum(bool(tag) for tag, *_ in chain), self.count
        tag, classes, own, _ = chain[-1]
        key = "#" + own if own else "." + min(classes) if classes else tag or "*"
        self.rules.setdefault(key, []).append((weight, chain, values))

    @staticmethod
    def fits(part, node):
        tag, classes, own, _ = part
        return (not tag or node.tag == tag) and (not own or node.attrs.get("id") == own) and (not classes or classes <= set(node.attrs.get("class", "").split()))

    def of(self, node, above):
        """The declarations for a node whose ancestors are `above`, the outermost first."""
        keys = ["*", node.tag, *("." + name for name in node.attrs.get("class", "").split())]
        if node.attrs.get("id"):
            keys.append("#" + node.attrs["id"])
        found = []
        for key in keys:
            for weight, chain, values in self.rules.get(key, ()):
                if self.fits(chain[-1], node) and self.around(chain, len(chain) - 1, node, above):
                    found.append((weight, values))
        merged = {}
        for _, values in sorted(found, key=lambda item: item[0]):
            merged.update(values)
        if node.attrs.get("style"):
            merged.update(declarations(node.attrs["style"]))
        return merged

    def around(self, chain, place, node, above):
        """Whether the elements around a node fit the rest of a rule."""
        if place == 0:
            return True
        sign, before = chain[place][3], chain[place - 1]
        if sign == "+":
            node = above and self.sibling(node, above[-1])
            return bool(node) and self.fits(before, node) and self.around(chain, place - 1, node, above)
        for index in range(len(above) - 1, -1, -1):
            if self.fits(before, above[index]) and self.around(chain, place - 1, above[index], above[:index]):
                return True
            if sign == ">":
                return False
        return False

    def sibling(self, node, parent):
        """The element right before a node."""
        if self.parent is not parent:
            inner = [child for child in parent.children if isinstance(child, Node)]
            self.parent, self.siblings = parent, {id(child): before for before, child in zip(inner, inner[1:])}
        return self.siblings.get(id(node))


def ems(value, size=1.0, whole=None):
    """A length in em, or None when it is not one."""
    match = re.fullmatch(r"([+-]?(?:\d+\.?\d*|\.\d+))(em|rem|ex|px|pt|pc|cm|mm|in|%)?", value or "")
    if not match or not match[2] and float(match[1]):
        return None
    amount = float(match[1])
    if match[2] == "%":
        return amount / 100 * whole if whole is not None else None
    return amount * {"em": 1, "ex": .5, "rem": 1 / size, "px": 1 / 16 / size, "pt": 1 / 12 / size, "pc": 1 / size, "cm": 28.35 / 12 / size, "mm": 2.835 / 12 / size, "in": 6 / size}.get(match[2], 1)
