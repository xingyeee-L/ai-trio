"""Read TOML with a small schema-specific fallback for Python 3.10."""

import re

try:
    import tomllib
except ModuleNotFoundError:
    tomllib = None


BARE_KEY = r"[A-Za-z0-9_-]+"
TABLE = re.compile(rf"\[({BARE_KEY}(?:\.{BARE_KEY})*)\]")
KEY = re.compile(rf"({BARE_KEY})[ \t]*=[ \t]*")
LAYOUT = re.compile(r"(?:[ \t\n]+|#[^\n]*)*")
LINE_END = re.compile(r"[ \t]*(?:#[^\n]*)?(?:\n|\Z)")
NUMBER = re.compile(r"[+-]?(?:0|[1-9](?:_?[0-9])*)(?:\.[0-9](?:_?[0-9])*)?(?:[eE][+-]?[0-9](?:_?[0-9])*)?")
STRINGS = (
    re.compile(r'"""(?:\\[\s\S]|"(?!"")|[^"\\])*"{3,5}'),
    re.compile(r"'''(?:'(?!'')|[^'])*'{3,5}"),
    re.compile(r'"(?:\\[^\n]|[^"\\\n])*"'),
    re.compile(r"'[^'\n]*'"),
)
ESCAPES = {"b": "\b", "t": "\t", "n": "\n", "f": "\f", "r": "\r", '"': '"', "\\": "\\"}


def load(path):
    try:
        source = path.read_text(encoding="utf-8")
        return tomllib.loads(source) if tomllib else parse_subset(source)
    except ValueError as exc:
        raise ValueError(f"{path}: {exc}") from exc


def parse_string(source, position):
    for pattern in STRINGS:
        match = pattern.match(source, position)
        if match:
            raw = match.group()
            size = 3 if pattern in STRINGS[:2] else 1
            value = raw[size:-size]
            if size == 3:
                value = value.removeprefix("\n")
            if raw[0] == '"':
                def unescape(escape):
                    code = escape.group()[1:]
                    if code in ESCAPES:
                        return ESCAPES[code]
                    if code.startswith(("u", "U")) and len(code) > 1:
                        scalar = int(code[1:], 16)
                        if 0xD800 <= scalar <= 0xDFFF:
                            raise ValueError("Invalid Unicode scalar in TOML string")
                        return chr(scalar)
                    if size == 3 and not code.strip() and "\n" in code:
                        return ""
                    raise ValueError(f"Invalid TOML escape {escape.group()!r}")

                value = re.sub(r"\\(?:[ \t]*\n\s*|u[0-9a-fA-F]{4}|U[0-9a-fA-F]{8}|[\s\S])", unescape, value)
            return value, match.end()
    raise ValueError("Expected a TOML string")


def parse_value(source, position):
    if source.startswith("[", position):
        values = []
        position += 1
        while True:
            position = LAYOUT.match(source, position).end()
            if source.startswith("]", position):
                return values, position + 1
            value, position = parse_string(source, position)
            values.append(value)
            position = LAYOUT.match(source, position).end()
            if source.startswith("]", position):
                return values, position + 1
            if not source.startswith(",", position):
                raise ValueError("Expected a comma or closing bracket in TOML array")
            position += 1
    number = NUMBER.match(source, position)
    if number:
        raw = number.group()
        return (float(raw) if any(char in raw for char in ".eE") else int(raw)), number.end()
    return parse_string(source, position)


def parse_subset(source):
    """Handle bare keys, named tables, numbers, strings and arrays of strings."""
    root = table = {}
    declared_tables = set()
    position = 0
    while True:
        position = LAYOUT.match(source, position).end()
        if position == len(source):
            return root
        line = source.count("\n", 0, position) + 1
        try:
            header = TABLE.match(source, position)
            if header:
                name = header[1]
                if name in declared_tables:
                    raise ValueError(f"Duplicate table {name!r}")
                declared_tables.add(name)
                table = root
                for part in name.split("."):
                    table = table.setdefault(part, {})
                    if not isinstance(table, dict):
                        raise ValueError(f"Expected a table for {name!r}")
                position = header.end()
            else:
                key = KEY.match(source, position)
                if not key:
                    raise ValueError("Expected a key assignment or named table")
                if key[1] in table:
                    raise ValueError(f"Duplicate key {key[1]!r}")
                table[key[1]], position = parse_value(source, key.end())
            tail = LINE_END.match(source, position)
            if not tail:
                raise ValueError("Unexpected text after TOML value or table")
            position = tail.end()
        except ValueError as exc:
            raise ValueError(f"Line {line}: {exc}") from exc
