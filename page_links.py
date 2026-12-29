"""Finds the links and pictures of a web page, for the elements HTML Link Parser and HTML Image Parser."""
from html.parser import HTMLParser
import re
from urllib.parse import urljoin

ABSOLUTE = re.compile(r"https?://", re.I)
SCHEME = re.compile(r"[a-z][a-z0-9+.-]*:", re.I)


class Finder(HTMLParser):
    def __init__(self, tag, attributes):
        super().__init__()
        self.tag, self.attributes, self.found = tag, attributes, []

    def handle_starttag(self, tag, attributes):
        if tag == self.tag:
            values = dict(reversed(attributes))  # The first of two attributes with one name counts.
            self.found += [values[name].strip() for name in self.attributes if values.get(name)]


def chooser(pattern):
    """A pattern is a regular expression. Text that contains a whole address also selects that address."""
    if not pattern.strip():
        return lambda address: True
    try:
        search = re.compile(re.sub(r"\(\?<(?=[^=!])", "(?P<", pattern), re.I).search
    except re.error:
        search = lambda address: None
    return lambda address: bool(search(address)) or address.lower() in pattern.lower()


def addresses(html, *, images=False, base="", pattern=""):
    finder = Finder("img", ("src", "content")) if images else Finder("a", ("href",))
    finder.feed(html)
    finder.close()
    if base and not SCHEME.match(base):
        raise ValueError("The address of the page is not complete: " + base)
    found = []
    for value in finder.found:
        if ABSOLUTE.match(value):
            found.append(value)
        elif base and value and not SCHEME.match(value):
            try:
                found.append(urljoin(base, value))
            except ValueError:
                pass  # Such as a broken IPv6 address.
    return list(filter(chooser(pattern), found))
