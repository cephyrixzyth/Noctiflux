"""ICU collation, search, and localized report formatting."""

from calendar import month_abbr
import ctypes
from ctypes.util import find_library
from datetime import date
from functools import cache
import os
import re
import sys
import unicodedata


@cache
def _icu_symbols():
    if sys.platform == "darwin":
        library_name = "/usr/lib/libicucore.A.dylib"
    elif sys.platform == "win32":
        library_name = "icu.dll"
    else:
        library_name = find_library("icui18n")
    if not library_name:
        return None
    try:
        library = ctypes.CDLL(library_name)
        version = re.search(r"\.so\.(\d+)", library_name)
        suffix = "_" + version[1] if version else ""
    except OSError:
        return None

    def symbol(name, result, *arguments):
        function = getattr(library, name + suffix)
        function.restype = result
        function.argtypes = arguments
        return function

    return symbol


@cache
def _sort_collator(locale_name):
    if (symbol := _icu_symbols()) is None:
        return None
    try:
        open_collator = symbol("ucol_open", ctypes.c_void_p, ctypes.c_char_p, ctypes.POINTER(ctypes.c_int32))
        sort_key = symbol("ucol_getSortKey", ctypes.c_int32, ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint16),
                          ctypes.c_int32, ctypes.POINTER(ctypes.c_uint8), ctypes.c_int32)
    except AttributeError:
        return None
    error = ctypes.c_int32()
    collator = open_collator(locale_name, ctypes.byref(error))
    if not collator or error.value > 0:
        return None
    # The read-only collator is shared by the queue threads for the process lifetime.
    return collator, sort_key


def utf16(value):
    units = value.encode("utf-16-le" if sys.byteorder == "little" else "utf-16-be", errors="surrogatepass")
    length = len(units) // 2
    array = (ctypes.c_uint16 * max(length, 1))()
    if units:
        ctypes.memmove(array, units, len(units))
    return array, length


def _invariant_collator():
    return _sort_collator(b"root")


def _sort_key(value, backend):
    if backend is None:
        return value.encode("utf-16-be", errors="surrogatepass")
    collator, sort_key = backend
    source, length = utf16(value)
    size = sort_key(collator, source, length, None, 0)
    output = (ctypes.c_uint8 * size)()
    sort_key(collator, source, length, output, size)
    return bytes(output)


def invariant_sort_key(value):
    return _sort_key(value, _invariant_collator())


def culture_sort_key(value):
    return _sort_key(value, _sort_collator(report_locale()))


def invariant_lower(value):
    if value.isascii():
        return value.lower()
    return "".join(lower if len(lower := character.lower()) == 1 else character for character in value)


def search_locale():
    for key in ("LC_ALL", "LC_COLLATE", "LANG"):
        if value := os.environ.get(key):
            name = value.split(".", 1)[0]
            return b"root" if name in ("C", "POSIX") else name.encode("ascii", errors="ignore")
    return b"root"


def report_locale():
    for key in ("LC_ALL", "LC_MESSAGES", "LANG"):
        if key in os.environ:
            name = os.environ[key].split(".", 1)[0]
            return b"en_US" if name in ("", "C", "POSIX") else name.encode("ascii", errors="ignore")
    return b"en_US"


@cache
def _number_symbols():
    if (symbol := _icu_symbols()) is None:
        return None
    pointer, integer = ctypes.c_void_p, ctypes.c_int32
    units, error_ptr = ctypes.POINTER(ctypes.c_uint16), ctypes.POINTER(integer)
    try:
        open_format = symbol("unum_open", pointer, integer, units, integer, ctypes.c_char_p, pointer, error_ptr)
        close_format = symbol("unum_close", None, pointer)
        set_attribute = symbol("unum_setAttribute", None, pointer, integer, integer)
        format_decimal = symbol("unum_formatDecimal", integer, pointer, ctypes.c_char_p, integer, units, integer,
                                pointer, error_ptr)
    except AttributeError:
        return None
    return open_format, close_format, set_attribute, format_decimal


def culture_number(value, *, percent=False, digits=None, grouping=True):
    precision = (1 if percent else 0) if digits is None else digits
    grouping_flag = "," if grouping else ""
    fallback = (f"{value:.{precision}%}" if percent else
                f"{value:{grouping_flag}}" if digits is None else f"{value:{grouping_flag}.{precision}f}")
    if (backend := _number_symbols()) is None:
        return fallback
    open_format, close_format, set_attribute, format_decimal = backend
    decimal_style, percent_style = 1, 3
    maximum_fraction_digits, minimum_fraction_digits = 7, 8
    error = ctypes.c_int32()
    style = percent_style if percent else decimal_style
    formatter = open_format(style, None, 0, report_locale(), None, ctypes.byref(error))
    if not formatter:
        return fallback
    try:
        if error.value > 0:
            return fallback
        set_attribute(formatter, maximum_fraction_digits, precision)
        set_attribute(formatter, minimum_fraction_digits, precision)
        if not grouping:
            set_attribute(formatter, 1, 0)  # UNUM_GROUPING_USED
        number = str(value).encode("ascii")
        result = (ctypes.c_uint16 * (2 * len(number) + 32))()
        error.value = 0
        written = format_decimal(formatter, number, len(number), result, len(result), None, ctypes.byref(error))
        if error.value > 0 or not 0 < written <= len(result):
            return fallback
        encoding = "utf-16-le" if sys.byteorder == "little" else "utf-16-be"
        return ctypes.string_at(result, 2 * written).decode(encoding)
    finally:
        close_format(formatter)


@cache
def _date_symbols():
    if (symbol := _icu_symbols()) is None:
        return None
    pointer, integer = ctypes.c_void_p, ctypes.c_int32
    units, error_ptr = ctypes.POINTER(ctypes.c_uint16), ctypes.POINTER(integer)
    try:
        open_format = symbol("udat_open", pointer, integer, integer, ctypes.c_char_p,
                             units, integer, units, integer, error_ptr)
        close_format = symbol("udat_close", None, pointer)
        format_date = symbol("udat_format", integer, pointer, ctypes.c_double, units, integer, pointer, error_ptr)
        get_calendar = symbol("udat_getCalendar", pointer, pointer)
        calendar_type = symbol("ucal_getType", ctypes.c_char_p, pointer, error_ptr)
    except AttributeError:
        return None
    return open_format, close_format, format_date, get_calendar, calendar_type


def culture_day_month(day):
    fallback = f"{day.day} {month_abbr[day.month]}"
    if (backend := _date_symbols()) is None:
        return fallback
    open_format, close_format, format_date, get_calendar, calendar_type = backend
    pattern, pattern_length = utf16("d MMM")
    utc, utc_length = utf16("UTC")
    pattern_style = -2
    error = ctypes.c_int32()
    formatter = open_format(pattern_style, pattern_style, report_locale(),
                            utc, utc_length, pattern, pattern_length, ctypes.byref(error))
    if not formatter:
        return fallback
    try:
        if error.value > 0:
            return fallback
        if day.year < 1583:
            error.value = 0
            kind = calendar_type(get_calendar(formatter), ctypes.byref(error))
            if kind in (b"gregorian", b"buddhist"):
                # These month and day fields use the Gregorian calendar before ICU's cutover as well.
                day = day.replace(year=2000)
        result = (ctypes.c_uint16 * 64)()
        milliseconds = (day - date(1970, 1, 1)).days * 86_400_000
        error.value = 0
        written = format_date(formatter, milliseconds, result, len(result), None, ctypes.byref(error))
        if error.value > 0 or not 0 < written <= len(result):
            return fallback
        encoding = "utf-16-le" if sys.byteorder == "little" else "utf-16-be"
        formatted = ctypes.string_at(result, 2 * written).decode(encoding)
        return "".join(str(unicodedata.decimal(character)) if character.isdecimal() else character
                       for character in formatted)
    finally:
        close_format(formatter)


def search_rules():
    """Keep width and kana distinctions when the ICU collator ignores case."""
    def token(character):
        return "\\" + character if character.isascii() and not character.isalnum() else character

    rules = []
    kana = [*range(0x3041, 0x3097), 0x309D, 0x309E]
    for code in kana:
        character = chr(code)
        if unicodedata.normalize("NFD", character) == character:
            rules.append(f"&{character}<{chr(code + 0x60)}")
    for code in (0x3000, *range(0xFF00, 0xFFF0)):
        character = chr(code)
        fields = unicodedata.decomposition(character).split()
        if len(fields) != 2 or fields[0] not in ("<wide>", "<narrow>") or character.lower() != character:
            continue
        base = chr(int(fields[1], 16))
        if unicodedata.category(base).startswith("M"):
            continue
        entry = f"&{token(base)}<{character}"
        if 0xFF41 <= code <= 0xFF5A:
            entry += f"={character.upper()}"
        rules.append(entry)
    return "".join(rules)


@cache
def _search_backend(locale_name):
    if (symbol := _icu_symbols()) is None:
        return None
    pointer, integer = ctypes.c_void_p, ctypes.c_int32
    units, error_ptr = ctypes.POINTER(ctypes.c_uint16), ctypes.POINTER(integer)
    try:
        open_collator = symbol("ucol_open", pointer, ctypes.c_char_p, error_ptr)
        close_collator = symbol("ucol_close", None, pointer)
        get_rules = symbol("ucol_getRules", units, pointer, error_ptr)
        open_rules = symbol("ucol_openRules", pointer, units, integer, integer, integer, pointer, error_ptr)
        open_search = symbol("usearch_openFromCollator", pointer, units, integer, units, integer,
                             pointer, pointer, error_ptr)
        first = symbol("usearch_first", integer, pointer, error_ptr)
        close_search = symbol("usearch_close", None, pointer)
    except AttributeError:
        return None
    error = integer()
    original = open_collator(locale_name, ctypes.byref(error))
    if not original or error.value > 0:
        return None
    try:
        size = integer()
        original_rules = get_rules(original, ctypes.byref(size))
        extra, length = utf16(search_rules())
        rules = (ctypes.c_uint16 * (size.value + length))()
        if size.value:
            ctypes.memmove(rules, original_rules, size.value * 2)
        ctypes.memmove(ctypes.byref(rules, size.value * 2), extra, length * 2)
        error.value = 0
        collator = open_rules(rules, len(rules), -1, 1, None, ctypes.byref(error))
    finally:
        close_collator(original)
    if not collator or error.value > 0:
        return None
    return collator, open_search, first, close_search


def culture_contains(value, needle):
    if value is None:
        return False
    if not needle:
        return True
    locale_name = search_locale()
    if (value.isascii() and needle.isascii() and value.isprintable() and needle.isprintable()
            and (locale_name in (None, b"root") or locale_name.startswith(b"en"))):
        return needle.lower() in value.lower()
    backend = _search_backend(locale_name)
    if backend is None:
        def fold(text):
            visible = "".join(character for character in text if unicodedata.category(character) != "Cf")
            return unicodedata.normalize("NFC", invariant_lower(visible))

        return fold(needle) in fold(value)
    if not value:
        return all(unicodedata.category(character) == "Cf" for character in needle)
    collator, open_search, first, close_search = backend
    search, search_length = utf16(needle)
    source, source_length = utf16(value)
    error = ctypes.c_int32()
    iterator = open_search(search, search_length, source, source_length, collator, None, ctypes.byref(error))
    if not iterator:
        return False
    try:
        return error.value <= 0 and first(iterator, ctypes.byref(error)) >= 0 and error.value <= 0
    finally:
        close_search(iterator)
