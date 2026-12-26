"""Find literal imports in JavaScript and TypeScript without running a compiler."""

from __future__ import annotations

import json
from collections import OrderedDict
from collections.abc import Iterable, Iterator
from typing import NoReturn

_SCRIPT_SUFFIXES = (".ts", ".tsx", ".js", ".jsx", ".mts", ".cts", ".mjs", ".cjs")
_TS_EQUIVALENTS = {".js": (".ts", ".tsx"), ".jsx": (".tsx",), ".mjs": (".mts",), ".cjs": (".cts",)}
_LINE_ENDS = "\r\n\u2028\u2029"
_QUOTES = "\"'"
_REGEX_KEYWORDS = frozenset(
    "await case default delete do else in instanceof new of return throw typeof void yield".split()
)
_REGEX_PUNCTUATION = frozenset("([{,;:=!?~+-*/%&|^>") | {"...", "=>"}
_HEX = frozenset("0123456789abcdefABCDEF")
_ESCAPES = dict(zip("bfnrtv0", "\b\f\n\r\t\v\0", strict=True))


def source_kind(path: str, *, include_excluded_scripts: bool = False) -> str | None:
    """Classify source paths; exact map patterns may also name excluded scripts."""
    if path.endswith(".py"):
        return "python"
    if not path.endswith(_SCRIPT_SUFFIXES):
        return None
    if not include_excluded_scripts:
        *parents, name = path.split("/")
        if (
            name.endswith((".d.ts", ".d.mts", ".d.cts"))
            or name.rpartition(".")[0].endswith((".test", ".spec"))
            or any(parent in ("__tests__", "__mocks__") for parent in parents)
        ):
            return None
    return "script"


def _normalize_path(directory: str, target: str) -> str | None:
    if target.startswith("/"):
        return None
    parts = directory.split("/") if directory else []
    for component in target.split("/"):
        if component in ("", "."):
            continue
        if component == "..":
            if not parts:
                return None
            parts.pop()
        else:
            parts.append(component)
    return "/".join(parts)


def _resolve_path(directory: str, target: str, sources: set[str]) -> str | None:
    path = _normalize_path(directory, target)
    if path is None or "node_modules" in path.split("/"):
        return None
    if path:
        stem, dot, extension = path.rpartition(".")
        for suffix in _TS_EQUIVALENTS.get(dot + extension, ()):
            if stem + suffix in sources:
                return stem + suffix
        if path in sources:
            return path
        for suffix in _SCRIPT_SUFFIXES:
            if path + suffix in sources:
                return path + suffix
    index = f"{path}/index" if path else "index"
    return next((index + suffix for suffix in _SCRIPT_SUFFIXES if index + suffix in sources), None)


def _comment_end(text: str, start: int) -> int | None:
    if text.startswith("//", start):
        end = start + 2
        while end < len(text) and text[end] not in _LINE_ENDS:
            end += 1
        return end
    end = text.find("*/", start + 2)
    return end + 2 if end >= 0 else None


def _literal_end(text: str, start: int) -> tuple[int | None, int]:
    """Return the closing offset, or the end of the line on a failed probe."""
    delimiter = text[start]
    in_class = False
    i = start + 1
    while i < len(text) and text[i] not in _LINE_ENDS:
        char = text[i]
        if char == "\\":
            i += 1
            if i == len(text) or text[i] in _LINE_ENDS:
                break
        elif char == delimiter and not in_class:
            return i, i
        elif delimiter == "/":
            if char == "[":
                in_class = True
            elif char == "]":
                in_class = False
        i += 1
    return None, i


def _closing_offsets(text: str, start: int, stop: int, delimiter: str) -> list[int]:
    """Tabulate closing offsets for suffixes of a line, treating escapes atomically."""
    outside = [-1] * (stop - start + 2)
    inside = outside.copy() if delimiter == "/" else []
    for i in range(stop - 1, start - 1, -1):
        j = i - start
        char = text[i]
        if char == "\\":
            outside[j] = outside[j + 2]
            if inside:
                inside[j] = inside[j + 2]
        else:
            outside[j] = i if char == delimiter else outside[j + 1]
            if inside:
                if char == "[":
                    outside[j] = inside[j + 1]
                inside[j] = (outside if char == "]" else inside)[j + 1]
    return outside


class _LineLiterals:
    def __init__(self) -> None:
        self._stop = 0
        self._offsets: dict[str, tuple[int, list[int]]] = {}

    def end(self, text: str, start: int) -> int | None:
        if start >= self._stop and self._offsets:
            self._offsets.clear()
        delimiter = text[start]
        table = self._offsets.get(delimiter)
        if table is not None:
            first, offsets = table
            closing = offsets[start + 1 - first]
            return closing if closing >= 0 else None
        end, stop = _literal_end(text, start)
        if end is None:
            # After the first failed probe per delimiter, later probes on this
            # line are constant time, even when escaped openers keep failing.
            self._stop = stop
            first = start + 1
            self._offsets[delimiter] = (first, _closing_offsets(text, first, stop, delimiter))
        return end


def _name_char(char: str) -> bool:
    return (
        char.isalnum()
        or char in "_$\u200c\u200d"
        or (not char.isascii() and ("a" + char).isidentifier())
    )


def _jsx_name_end(text: str, start: int) -> int:
    if start == len(text) or not _name_char(text[start]) or text[start].isdigit():
        return start
    end = start + 1
    while end < len(text) and (_name_char(text[end]) or text[end] in ".:-"):
        end += 1
    return end


def _jsx_closer(text: str, start: int) -> tuple[str, int] | None:
    end = _jsx_name_end(text, start)
    name = text[start:end]
    while end < len(text) and text[end].isspace():
        end += 1
    return (name, end + 1) if text.startswith(">", end) else None


def _jsx_closing_positions(text: str, start: int) -> dict[str, int]:
    # Index once: searching for a matching close from every ambiguous '<Name>'
    # (which could be a TS type assertion) would be quadratic.
    positions = {}
    while (start := text.find("</", start)) >= 0:
        start += 2
        if (closer := _jsx_closer(text, start)) is not None:
            positions[closer[0]] = start - 2
    return positions


def _tokens(text: str) -> Iterator[tuple[str, str]]:
    i = 0
    # None means the previous token is member access: a keyword after it is a name.
    regex_allowed: bool | None = True
    literals = _LineLiterals()
    # Resume the surrounding mode after a JSX/template expression or a JSX
    # type argument list. Nested delimiters within either resume ordinary code.
    holes: list[tuple[str, str]] = []
    jsx_parents: list[str] = []
    closing_positions: dict[str, int] | None = None
    mode = "code"
    while i < len(text):
        char = text[i]
        if char == "/" and mode in ("code", "jsx_tag") and text.startswith(("//", "/*"), i):
            end = _comment_end(text, i)
            if end is None:
                return
            i = end
            continue
        if (mode in ("jsx_text", "jsx_tag") and char == "{") or (mode == "jsx_tag" and char == "<"):
            holes.append((mode, "}" if char == "{" else ">"))
            mode = "code"
            regex_allowed = char == "{"
            yield "boundary", ""
        elif mode == "jsx_text":
            # JSX text is not code; quotes here cannot start a string literal.
            if char == "<":
                if text.startswith("</", i):
                    if (closer := _jsx_closer(text, i + 2)) is not None:
                        mode = jsx_parents.pop()
                        regex_allowed = False
                        yield "boundary", ""
                        i = closer[1]
                        continue
                else:
                    name_end = _jsx_name_end(text, i + 1)
                    if name_end > i + 1 or text.startswith("<>", i):
                        jsx_parents.append(mode)
                        mode = "jsx_tag"
                        i = name_end
                        continue
        elif mode == "jsx_tag":
            if char == "/" and text.startswith("/>", i):
                mode = jsx_parents.pop()
                regex_allowed = False
                yield "boundary", ""
                i += 2
                continue
            if char == ">":
                mode = "jsx_text"
            elif char in _QUOTES:
                # Quoted JSX attributes can span lines and do not recognize backslash escapes.
                quote_end = text.find(char, i + 1)
                if quote_end < 0:
                    return
                i = quote_end + 1
                continue
        elif mode == "template":
            if char == "\\":
                i += 2
                continue
            if char == "`":
                mode = "code"
                regex_allowed = False
                yield "boundary", ""
            elif char == "$" and text.startswith("${", i):
                holes.append((mode, "}"))
                mode = "code"
                regex_allowed = True
                yield "boundary", ""
                i += 2
                continue
        elif char.isspace() or char == "\ufeff":
            pass
        elif char == "`":
            mode = "template"
            yield "boundary", ""
        elif holes and char == holes[-1][1]:
            mode, _ = holes.pop()
            # A matched '>' ends a type list, not an operator before a regex.
            regex_allowed = False
            yield ("punct", char) if mode == "code" else ("boundary", "")
        else:
            delimiter = holes[-1][1] if holes else None
            if char == "<" and regex_allowed and delimiter != ">":
                name_end = _jsx_name_end(text, i + 1)
                if name_end > i + 1 and closing_positions is None:
                    closing_positions = _jsx_closing_positions(text, name_end)
                if text.startswith("<>", i) or (
                    name_end > i + 1
                    and closing_positions is not None
                    and closing_positions.get(text[i + 1 : name_end], -1) >= name_end
                ):
                    jsx_parents.append(mode)
                    mode = "jsx_tag"
                    yield "boundary", ""
                    i = name_end
                    continue
                if name_end > i + 1 and text.startswith("<", name_end):
                    # With no named closing tag, <Table<Row> may start either
                    # a self-closing component or a TS assertion. Both have
                    # type arguments, but neither should enter JSX text.
                    holes.append(("code", ">"))
                    regex_allowed = False
                    yield "boundary", ""
                    i = name_end + 1
                    continue
            if char in _QUOTES or (char == "/" and regex_allowed):
                end = literals.end(text, i)
                if end is not None:
                    regex_allowed = False
                    if char == "/":
                        yield "boundary", ""
                        i = end + 1
                        while i < len(text) and _name_char(text[i]):
                            i += 1
                    else:
                        yield "string", text[i + 1 : end]
                        i = end + 1
                    continue
            if _name_char(char):
                start = i
                i += 1
                while i < len(text) and _name_char(text[i]):
                    i += 1
                word = text[start:i]
                regex_allowed = regex_allowed is not None and word in _REGEX_KEYWORDS
                yield ("number" if char.isdigit() else "name"), word
                continue
            # The arrow in a function type does not close a type argument list.
            if char in ".?=":
                for punct in ("...", "?.", "=>"):
                    if text.startswith(punct, i):
                        char = punct
                        break
            if char == "{" and delimiter == "}":
                holes.append(("code", "}"))
            elif char == "<" and delimiter == ">":
                holes.append(("code", ">"))
            regex_allowed = None if char in (".", "?.") else char in _REGEX_PUNCTUATION
            yield "punct", char
        i += len(char)


def _unescape(value: str) -> str:
    if "\\" not in value:
        return value
    pieces = []
    start = i = 0
    while i < len(value):
        if value[i] != "\\" or i + 1 == len(value):
            i += 1
            continue
        pieces.append(value[start:i])
        i += 2
        char = value[i - 1]
        size = {"x": 2, "u": 4}.get(char, 0)
        if size and char == "u" and value.startswith("{", i):
            end = i + 1
            code = 0
            while end < len(value) and value[end] in _HEX and code <= 0x10FFFF:
                code = code * 16 + int(value[end], 16)
                end += 1
            if end > i + 1 and value.startswith("}", end) and code <= 0x10FFFF:
                char = chr(code)
                i = end + 1
        elif size:
            digits = value[i : i + size]
            if len(digits) == size and all(digit in _HEX for digit in digits):
                char = chr(int(digits, 16))
                i += size
        else:
            char = _ESCAPES.get(char, char)
        pieces.append(char)
        start = i
    pieces.append(value[start:])
    # Join UTF-16 surrogate pairs supplied as two \u escapes.
    return "".join(pieces).encode("utf-16-le", "surrogatepass").decode("utf-16-le", "surrogatepass")


def scan_imports(text: str) -> tuple[str, ...]:
    """Return the literal import specifiers in source order, including repeats."""
    imports = []
    require_with_comma: str | None = None
    a = b = c = d = ("boundary", "")
    for token in _tokens(text):
        if require_with_comma is not None:
            if token == ("punct", ")"):
                imports.append(_unescape(require_with_comma))
            require_with_comma = None
        if token[0] == "string" and (
            (d == ("name", "import") and c not in (("punct", "."), ("punct", "?.")))
            or (d == ("name", "from") and (c[0] == "name" or c in (("punct", "}"), ("punct", "*"))))
        ):
            imports.append(_unescape(token[1]))
        elif (
            token in (("punct", ")"), ("punct", ","))
            and d[0] == "string"
            and c == ("punct", "(")
            and a not in (("punct", "."), ("punct", "?."))
            and b in (("name", "import"), ("name", "require"))
        ):
            if b[1] == "require" and token[1] == ",":
                require_with_comma = d[1]
            else:
                imports.append(_unescape(d[1]))
        a, b, c, d = b, c, d, token
    return tuple(imports)


_SCAN_CACHE_SIZE = 4096
_scan_cache: OrderedDict[str, tuple[str, ...] | None] = OrderedDict()


def scan_blob(oid: str, content: bytes) -> tuple[str, ...] | None:
    """Cache unresolved specifiers by Git blob ID, without retaining source text."""
    if oid in _scan_cache:
        _scan_cache.move_to_end(oid)
        return _scan_cache[oid]
    try:
        specifiers = scan_imports(content.decode("utf-8"))
    except UnicodeDecodeError:
        specifiers = None
    _scan_cache[oid] = specifiers
    if len(_scan_cache) > _SCAN_CACHE_SIZE:
        _scan_cache.popitem(last=False)
    return specifiers


def is_script_config(path: str) -> bool:
    name = path.rpartition("/")[2]
    return name == "jsconfig.json" or (name.startswith("tsconfig") and name.endswith(".json"))


def _strip_jsonc(text: str) -> str:
    pieces: list[str] = []
    previous = ""
    comma: int | None = None
    i = 0
    while i < len(text):
        char = text[i]
        if char in " \t\r\n":
            pieces.append(char)
        elif char == "/" and text.startswith(("//", "/*"), i):
            end = _comment_end(text, i)
            if end is None:
                raise ValueError("unfinished JSONC comment")
            pieces.append(" ")
            i = end
            continue
        else:
            if comma is not None and char in "}]":
                pieces[comma] = " "
            comma = (
                len(pieces) if char == "," and previous not in ("", "{", "[", ",", ":") else None
            )
            previous = char
            if char == '"':
                end, _ = _literal_end(text, i)
                if end is None:
                    raise ValueError("unfinished JSONC string")
                pieces.append(text[i : end + 1])
                i = end + 1
                continue
            pieces.append(char)
        i += 1
    return "".join(pieces)


def _reject_json_constant(value: str) -> NoReturn:
    raise ValueError(f"not a JSON value: {value}")


def _read_paths(raw: bytes) -> tuple[str, dict[str, list[str]]] | None:
    config = json.loads(_strip_jsonc(raw.decode("utf-8")), parse_constant=_reject_json_constant)
    if not isinstance(config, dict):
        raise ValueError("expected a config object")
    options = config.get("compilerOptions", {})
    if not isinstance(options, dict):
        raise ValueError("expected a compilerOptions object")
    base = options.get("baseUrl", "")
    if not isinstance(base, str):
        raise ValueError("expected a baseUrl string")
    if "paths" not in options:
        return None
    paths = options["paths"]
    if not isinstance(paths, dict) or any(
        pattern.count("*") > 1
        or not isinstance(targets, list)
        or any(not isinstance(target, str) for target in targets)
        for pattern, targets in paths.items()
    ):
        raise ValueError("expected aliases with lists of target strings")
    return base, paths


type _Aliases = dict[str, tuple[str | None, list[str]]]


class ScriptResolver:
    """Resolve literal specifiers in one committed tree; never load anything from disk."""

    def __init__(self, sources: set[str], configs: dict[str, bytes | None]) -> None:
        self._sources = sources
        self._configs: dict[str, list[tuple[str, bytes | None]]] = {}
        for path, content in sorted(configs.items()):
            if "node_modules" not in path.split("/"):
                self._configs.setdefault(path.rpartition("/")[0], []).append((path, content))
        self._aliases: dict[str, _Aliases | None] = {}
        self.unparsed: set[str] = set()

    def _directory_aliases(self, directory: str) -> _Aliases | None:
        if directory not in self._aliases:
            aliases: _Aliases | None = None
            for path, content in self._configs.get(directory, ()):
                try:
                    if content is None:
                        raise ValueError("unreadable config")
                    parsed = _read_paths(content)
                except (ValueError, RecursionError):
                    self.unparsed.add(path)
                    continue
                if parsed is not None:
                    base, paths = parsed
                    root = _normalize_path(directory, base)
                    if aliases is None:
                        aliases = {}
                    for key, targets in paths.items():
                        aliases.setdefault(key, (root, targets))
            self._aliases[directory] = aliases
        return self._aliases[directory]

    def _nearest_aliases(self, directory: str) -> _Aliases:
        while True:
            aliases = self._directory_aliases(directory)
            if aliases is not None:
                return aliases
            if not directory:
                return {}
            directory = directory.rpartition("/")[0]

    def _alias_target(self, specifier: str, aliases: _Aliases) -> str | None:
        alias = aliases.get(specifier)
        capture = None
        if alias is None:
            best = -1
            for pattern, candidate in aliases.items():
                prefix, star, suffix = pattern.partition("*")
                if (
                    star
                    and len(prefix) > best
                    and len(specifier) >= len(prefix) + len(suffix)
                    and specifier.startswith(prefix)
                    and specifier.endswith(suffix)
                ):
                    best = len(prefix)
                    alias = candidate
                    capture = specifier[best : len(specifier) - len(suffix)]
        if alias is not None:
            base, targets = alias
            if base is not None:
                for target in targets:
                    if capture is not None:
                        target = target.replace("*", capture)
                    resolved = _resolve_path(base, target, self._sources)
                    if resolved is not None:
                        return resolved
        return None

    def targets(self, importer: str, specifiers: Iterable[str]) -> Iterator[str]:
        directory = importer.rpartition("/")[0]
        aliases = self._nearest_aliases(directory)
        for specifier in specifiers:
            if specifier in (".", "..") or specifier.startswith(("./", "../")):
                path = _resolve_path(directory, specifier, self._sources)
            else:
                path = self._alias_target(specifier, aliases)
            if path is not None:
                yield path
