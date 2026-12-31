"""Importers: ICD tables (CSV, Excel) and C headers to WireForge projects.

ICD tables have one row per field (docs/IMPORT.md):

    section,name,id,field,type,bits,occurs,count,min,max,default,units,description

- `section` is `message` (default) or `type`; consecutive rows with the same name form one entry,
  the `id` of a message comes from its first row;
- `occurs` is empty (one value), `N` (fixed array), `0..N` (counted array: `count` names the
  count field or holds an expression; `0..1` is an optional field) or `fill..N` (fills the
  payload);
- `min`, `max`, `default` are numbers or expressions; empty cells are left out.

C headers: `#define NAME <integer>` becomes a define, `enum` a WireForge enum (u8, or u16/u32 when
values need it), and every `struct` whose members are fixed-width integers (`uint8_t` ...
`int64_t`), `bool`, `char`, `float`, `double`, earlier structs or enums becomes a type: arrays
`T name[N]` are fixed arrays, bit-fields `T name : n` keep their width. Structs listed as messages
become messages instead, numbered from 1 in the order of the header. Fields follow each other
without padding, so a packed struct is read like any other. Pointers, unions, attributes that change
the layout and other forms of a struct or enum that cannot be read are reported with their line.
"""

from __future__ import annotations

import csv
import importlib
import io
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from ruamel.yaml.scalarint import HexInt

from wireforge.issues import Issue

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence
    from pathlib import Path

COLUMNS = (
    "section",
    "name",
    "id",
    "field",
    "type",
    "bits",
    "occurs",
    "count",
    "min",
    "max",
    "default",
    "units",
    "description",
)
NUMBER = re.compile(r"^[-+]?(0x[0-9A-Fa-f]+|\d+(\.\d+)?([eE][-+]?\d+)?)$")
C_TYPES = {
    "uint8_t": "u8",
    "uint16_t": "u16",
    "uint32_t": "u32",
    "uint64_t": "u64",
    "int8_t": "i8",
    "int16_t": "i16",
    "int32_t": "i32",
    "int64_t": "i64",
    "bool": "bool",
    "_Bool": "bool",
    "char": "char",
    "float": "f32",
    "double": "f64",
}
# `#define NAME` (include guards) has two words and is skipped; longer non-integer ones are errors.
DEFINE_WORDS = 2
BYTE_ORDER_MARK = "\ufeff"  # some editors and spreadsheet programs write it first
U8_LIMIT = 0xFF
U16_LIMIT = 0xFFFF


class IcdImportError(Exception):
    """The source cannot be imported; `issues` locate the problems."""

    def __init__(self, issues: list[Issue]) -> None:
        """Store the problems of the source."""
        super().__init__("; ".join(str(issue) for issue in issues))
        self.issues = issues


@dataclass
class Project:
    """Options of the imported project."""

    name: str
    namespace: str | None = None
    version: str = "0.1.0"
    endian: str | None = None


@dataclass
class _Builder:
    """Collects the sections of the imported project."""

    source: str
    defines: dict[str, int] = field(default_factory=dict)
    enums: dict[str, dict[str, Any]] = field(default_factory=dict)
    types: dict[str, dict[str, Any]] = field(default_factory=dict)
    messages: dict[str, dict[str, Any]] = field(default_factory=dict)
    issues: list[Issue] = field(default_factory=list)

    def problem(self, line: int | None, text: str) -> None:
        self.issues.append(Issue(self.source, line, "", text))

    def document(self, options: Project) -> dict[str, Any]:
        document: dict[str, Any] = {
            "schema_version": 1,
            "project": options.name,
            "version": options.version,
        }
        if options.namespace:
            document["namespace"] = options.namespace
        if options.endian:
            document["defaults"] = {"endian": options.endian}
        sections = {
            "defines": self.defines,
            "enums": self.enums,
            "types": self.types,
            "messages": self.messages,
        }
        document.update({name: value for name, value in sections.items() if value})
        return document


def _value(text: str) -> int | float | str:
    """Return a number when the cell is numeric, otherwise the text (an expression or a name)."""
    cell = text.strip()
    if not NUMBER.match(cell):
        return cell
    if cell.lower().lstrip("+-").startswith("0x"):
        digits = cell.lower().lstrip("+-")[2:]
        hex_value: int = HexInt(int(cell, 16), width=len(digits))  # keeps the hex spelling
        return hex_value
    number = float(cell)
    return (
        int(number)
        if number.is_integer() and "." not in cell and "e" not in cell.lower()
        else number
    )


# --- ICD tables ---------------------------------------------------------------------------------


def _occurs(row: dict[str, str]) -> dict[str, Any] | None:
    occurs = row.get("occurs", "").strip()
    if occurs == "":
        return None
    count = row.get("count", "").strip()
    low, separator, high = occurs.partition("..")
    if not separator:
        return {"max": _value(occurs)}
    if low.strip() == "fill":
        return {"max": _value(high), "fill": True}
    result: dict[str, Any] = {"max": _value(high)}
    if low.strip() not in {"", "0"}:
        result["min"] = _value(low)
    if count:
        result["count"] = _value(count)
    return result


def _row_field(row: dict[str, str]) -> dict[str, Any]:
    result: dict[str, Any] = {"name": row["field"].strip(), "type": row["type"].strip()}
    if row.get("bits", "").strip():
        result["bits"] = int(row["bits"])
    for key in ("min", "max", "default"):
        if row.get(key, "").strip():
            result[key] = _value(row[key])
    if row.get("units", "").strip():
        result["units"] = row["units"].strip()
    occurs = _occurs(row)
    if occurs is not None:
        result["occurs"] = occurs
    if row.get("description", "").strip():
        result["description"] = " ".join(row["description"].split())
    return result


def _table(rows: Iterable[dict[str, str]], builder: _Builder) -> None:
    for line, row in enumerate(rows, start=2):
        if not any((value or "").strip() for value in row.values()):
            continue
        name = (row.get("name") or "").strip()
        if not name or not (row.get("field") or "").strip() or not (row.get("type") or "").strip():
            builder.problem(line, "every row needs name, field and type")
            continue
        section = (row.get("section") or "message").strip().lower()
        if section not in {"message", "type"}:
            builder.problem(line, f"section must be message or type, not {section!r}")
            continue
        entries = builder.messages if section == "message" else builder.types
        entry = entries.setdefault(name, {"fields": []})
        if section == "message" and "id" not in entry and (row.get("id") or "").strip():
            entry["id"] = _value(row["id"])
        try:
            entry["fields"].append(_row_field({key: value or "" for key, value in row.items()}))
        except ValueError as error:
            builder.problem(line, str(error))


def _header_row(header: Sequence[str], source: str) -> list[str]:
    names = [(cell or "").strip().lower() for cell in header]
    missing = [column for column in ("name", "field", "type") if column not in names]
    if missing:
        text = f"missing columns: {', '.join(missing)}"
        if len(header) == 1 and ";" in header[0]:
            text += " (the separator must be a comma, not a semicolon)"
        raise IcdImportError([Issue(source, 1, "", text)])
    unknown = [name for name in names if name and name not in COLUMNS]
    if unknown:
        raise IcdImportError([Issue(source, 1, "", f"unknown columns: {', '.join(unknown)}")])
    return names


def from_csv(text: str, options: Project, source: str = "icd.csv") -> dict[str, Any]:
    """Return the project document of an ICD table in CSV form."""
    reader = csv.reader(io.StringIO(text.removeprefix(BYTE_ORDER_MARK)))
    header = _header_row(next(reader, []), source)
    builder = _Builder(source)
    _table((dict(zip(header, row, strict=False)) for row in reader), builder)
    if builder.issues:
        raise IcdImportError(builder.issues)
    return builder.document(options)


def _cell(value: object) -> str:
    """Text of a spreadsheet cell; whole numbers stored as floats lose the fraction."""
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def from_xlsx(path: Path, options: Project) -> dict[str, Any]:
    """Return the project document of the ICD table in the first sheet of a workbook."""
    try:
        openpyxl = importlib.import_module("openpyxl")  # optional: pip install 'wireforge[import]'
    except ImportError as error:
        issue = Issue(
            str(path), None, "", "Excel import needs openpyxl (pip install 'wireforge[import]')"
        )
        raise IcdImportError([issue]) from error
    workbook = openpyxl.load_workbook(path, read_only=True, data_only=True)
    sheet = workbook.worksheets[0]
    rows = [[_cell(cell) for cell in row] for row in sheet.iter_rows(values_only=True)]
    workbook.close()
    if not rows:
        raise IcdImportError([Issue(str(path), None, "", "the first sheet is empty")])
    out = io.StringIO()
    csv.writer(out).writerows(rows)
    return from_csv(out.getvalue(), options, str(path))


# --- C headers ----------------------------------------------------------------------------------

# Numbers are listed because of the digit separator of C++: 1'000.
# No literal starts at an escaped quote; trying them makes an unterminated string slow.
LITERAL = r"""\b\d[\w.]*(?:'\w+)*|(?<!\\)(?:"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])+')"""
COMMENT = re.compile(rf"(?P<comment>/\*.*?\*/|//[^\n]*)|{LITERAL}", re.DOTALL)
DEFINE = re.compile(
    r"^\s*#\s*define\s+([A-Za-z_]\w*)\s+\(?\s*(-?(?:0x[0-9A-Fa-f]+|\d+))[uUlL]*\s*\)?\s*$"
)
# A preprocessor line with its continuation lines.
DIRECTIVE = re.compile(r"^[ \t]*#[ \t]*(?P<word>\w*)(?:.*\\\r?\n)*.*", re.MULTILINE)
BRACE = re.compile(rf"{DIRECTIVE.pattern}|[{{}}]", re.MULTILINE)
KEYWORD = re.compile(r"\b(?:struct|union|enum)\b")
# The start of a function: a type, a name and `(void)`, `()` or a parameter with type and name. The
# arguments of a macro such as `ALIGNED(4)` do not look like this.
FUNCTION = re.compile(
    r"[\w)>][\s*&]+(?:operator\W+|[\w:~]+)\s*"
    r"\((?:\s*(?:void\s*)?\)|[^()]*?[A-Za-z_]\w*>?\s*(?:[*&]|\s\(?\*?\w))"
)
# After the last parenthesis: a block that is entered, the function before it was a macro call.
SCOPE = re.compile(r"\b(?:namespace\b|class\b|extern\s*\")")
# The first member of a struct, and what follows its closing brace.
FIRST_MEMBER = re.compile(r"\s*(?:std::)?\w+[\s*](?:[\w\s,*:]|\[[^\]]*\])*;")
STRUCT_END = re.compile(r"\s*\w*\s*;|[ \t]*[\w*]")
PARENS = r"\([^()]*\)"
for _ in range(3):  # nested parentheses, as in `__attribute__((aligned(sizeof(int))))`
    PARENS = rf"\((?:[^()]|{PARENS})*\)"
ATTRIBUTE = re.compile(
    rf"\b__attribute(?:__)?\s*{PARENS}|\b(?:__declspec|alignas|_Alignas)\s*{PARENS}"
    r"|\[\[[^\[\]]*\]\]|\b__packed\b"
)
ATTRIBUTE_ITEM = re.compile(rf"[\w:]+(?:\s*{PARENS})?")
# Attributes that leave the fields where the importer puts them: one after the other.
HARMLESS_ATTRIBUTES = {
    "packed",
    "aligned(1)",
    "unused",
    "maybe_unused",
    "nodiscard",
    "deprecated",
    "may_alias",
    "visibility",
    "dllexport",
    "dllimport",
}
LAYOUT_ATTRIBUTES = {"aligned", "align", "alignas", "_Alignas", "scalar_storage_order"}
MEMBER = re.compile(
    r"^(?:const\s+)?(?:struct\s+|enum\s+)?(?P<type>\w+)\s+(?P<name>\w+)"
    r"\s*(?:\[(?P<count>[^\]]+)\])?\s*(?::\s*(?P<bits>\d+))?$"
)


def _line_of(text: str, position: int) -> int:
    return text.count("\n", 0, position) + 1


def _blank(match: re.Match[str]) -> str:
    """Return spaces in place of a match (positions and line numbers stay)."""
    return re.sub(r"[^\n]", " ", match.group(0))


def _blank_comments(text: str) -> str:
    """Return the text without comments."""
    return COMMENT.sub(lambda match: _blank(match) if match["comment"] else match.group(0), text)


def _neutral_literals(clean: str) -> str:
    """Return the text without punctuation in its string and character literals."""
    return re.sub(LITERAL, lambda match: re.sub(r"[{}()\[\];=,#]", "_", match.group(0)), clean)


def _enum(body: str, line: int, builder: _Builder) -> dict[str, Any] | None:
    values: dict[str, int] = {}
    current = -1
    for item in (part.strip() for part in body.split(",")):
        if not item:
            continue
        name, _, raw = (part.strip() for part in item.partition("="))
        if raw:
            number = _value(raw)
            if not isinstance(number, int):
                builder.problem(line, f"enum value {raw!r} is not an integer")
                return None
            current = number
        else:
            current += 1
        values[name] = current
    high, low = max(values.values(), default=0), min(values.values(), default=0)
    base = (
        "i32" if low < 0 else ("u8" if high <= U8_LIMIT else "u16" if high <= U16_LIMIT else "u32")
    )
    return {"type": base, "values": values}


def _member(statement: str, line: int, builder: _Builder, known: set[str]) -> dict[str, Any] | None:
    text = " ".join(statement.split())
    if "*" in text or "union" in text.split():
        builder.problem(line, f"pointers and unions are not wire data: {text!r}")
        return None
    match = MEMBER.match(text)
    if match is None:
        builder.problem(line, f"cannot read member {text!r}")
        return None
    c_type = match["type"]
    wire = C_TYPES.get(c_type, c_type if c_type in known else None)
    if wire is None:
        builder.problem(line, f"unknown type {c_type!r} (use fixed-width types)")
        return None
    member: dict[str, Any] = {"name": match["name"], "type": wire}
    if match["bits"]:
        member["bits"] = int(match["bits"])
    if match["count"]:
        member["occurs"] = {"max": _value(match["count"])}
    return member


def _struct(body: str, line: int, builder: _Builder, known: set[str]) -> dict[str, Any] | None:
    fields = []
    offset = 0
    for statement in body.split(";"):
        if statement.strip():
            start = offset + len(statement) - len(statement.lstrip())
            member = _member(statement, line + body.count("\n", 0, start), builder, known)
            if member is None:
                return None
            fields.append(member)
        offset += len(statement) + 1
    return {"fields": fields}


def _defines(clean: str, builder: _Builder) -> None:
    for number, text in enumerate(clean.splitlines(), start=1):
        match = DEFINE.match(text)
        if match:
            builder.defines[match[1]] = int(match[2], 0)
        elif text.strip().startswith("#define") and len(text.split()) > DEFINE_WORDS:
            builder.problem(number, f"only integer defines are imported: {text.strip()!r}")


def _attribute_problem(attribute: str) -> str:
    """Return what is wrong with an attribute (list); empty when it leaves the layout as it is."""
    text = "".join(attribute.split())
    if text.startswith("[["):
        text = text[2:-2].removeprefix("usinggnu:")  # [[using gnu: packed]]
    elif text.startswith("__attribute"):
        text = text[text.index("(") + 2 : -2]
    elif text.startswith("__declspec"):
        text = text[text.index("(") + 1 : -1]
    problem = ""
    for item in ATTRIBUTE_ITEM.findall(text):
        name, parenthesis, arguments = item.partition("(")
        name = name.removeprefix("gnu::")
        if name.startswith("__"):  # __packed__, __packed
            name = name[2:].removesuffix("__")
        if name in LAYOUT_ATTRIBUTES and name + parenthesis + arguments not in HARMLESS_ATTRIBUTES:
            return "attribute can change the layout, not imported"
        if name not in HARMLESS_ATTRIBUTES | LAYOUT_ATTRIBUTES:
            problem = "unknown attribute, may change the layout"
    return problem


def _brace_pairs(text: str) -> dict[int, int]:
    """Return the closing brace of every opening one.

    Each branch of an `#if` starts with the braces that were open before it, so branches that open
    the same block twice do not hide the rest of the header.
    """
    pairs: dict[int, int] = {}
    opened: list[int] = []
    branches: list[list[int]] = []
    for match in BRACE.finditer(text):
        word = match["word"]
        if word is None:
            if match.group(0) == "{":
                opened.append(match.start())
            elif opened:
                pairs[opened.pop()] = match.start()
        elif word.startswith("if"):
            branches.append(opened.copy())
        elif word.startswith("el") and branches:
            opened = branches[-1].copy()
        elif word == "endif" and branches:
            branches.pop()
    return pairs


@dataclass
class _Definition:
    """A struct, union or enum with a body: `[typedef] kind head { body } tail;`."""

    kind: str
    typedef: bool
    head: str
    body: str
    tail: str
    first: int  # position after the statement before it
    start: int  # position of the keyword
    opening: int  # position of the opening brace
    end: int

    @property
    def name(self) -> str | None:
        """The name the importer uses; None when the definition has a form it does not read."""
        tag, alias = self.head.strip(), self.tail.strip()
        if self.typedef:
            return alias if re.fullmatch(r"\w*", tag) and re.fullmatch(r"\w+", alias) else None
        return tag if re.fullmatch(r"\w+", tag) and not alias else None


def _is_struct_macro(head: str, body: str, text: str, closing: int) -> bool:
    """Return whether a block is a struct whose keyword is in a macro: `PACKED_STRUCT(name) {`."""
    return (
        re.search(r"struct|union", head, re.IGNORECASE) is not None
        and re.search(r"\b(?:namespace|class)\b", head) is None
        and FIRST_MEMBER.match(body) is not None
        and re.search(r"\breturn\b", body) is None
        and STRUCT_END.match(text, closing + 1) is not None
    )


def _definitions(text: str, pairs: dict[int, int], builder: _Builder) -> list[_Definition]:
    """Return the definitions of the header.

    The text is read statement by statement. Function bodies and initial values are passed over;
    any other block (`extern "C" {`, `namespace x {`) is entered.
    """
    found: list[_Definition] = []
    first = 0
    boundary = re.compile(r"[{};]")
    while match := boundary.search(text, first):
        opening, before = match.start(), first
        first = match.end()
        if match.group(0) != "{":
            continue
        statement = text[before:opening]
        closing = pairs.get(opening, -1)
        body = text[opening + 1 : closing] if closing >= 0 else ""
        typedef = re.search(r"\btypedef\b", statement) is not None
        function = (
            not typedef
            and FUNCTION.search(statement) is not None
            and SCOPE.search(statement, statement.rfind(")") + 1) is None
        )
        outside = re.sub(PARENS, _blank, statement)
        keyword = KEYWORD.search(outside)
        if keyword is None:
            if closing >= 0 and function:
                first = closing + 1
            elif closing >= 0 and _is_struct_macro(statement, body, text, closing):
                line = _line_of(text, opening - len(statement.lstrip()))
                builder.problem(line, f"cannot read the macro {' '.join(statement.split())!r}")
                first = closing + 1
            continue
        start = before + keyword.start()
        if closing < 0:
            builder.problem(_line_of(text, start), f"{keyword.group(0)} without closing brace")
            continue
        if "=" in outside[keyword.end() :] or (function and re.search(r"\breturn\b", body)):
            first = closing + 1
            continue
        end = text.find(";", closing)
        first = end if end >= 0 else len(text)
        found.append(
            _Definition(
                keyword.group(0),
                typedef,
                statement[keyword.end() :],
                body,
                text[closing + 1 : first],
                before,
                start,
                opening,
                first,
            )
        )
    return found


def _is_readable(
    item: _Definition,
    line: int,
    clean: str,
    attributes: list[tuple[int, str]],
    builder: _Builder,
) -> bool:
    """Report what keeps a definition from being imported."""
    layout = [entry for entry in attributes if item.first <= entry[0] < item.end]
    for place, problem in layout:
        builder.problem(_line_of(clean, place), problem)
    if layout:
        return False
    if item.kind == "union":
        builder.problem(line, "pointers and unions are not wire data: union")
        return False
    if item.name is None:
        shown = " ".join(f"{item.kind} {item.head} {{...}} {item.tail.partition('{')[0]}".split())
        builder.problem(line, f"cannot read {shown!r} (use one name and no macros)")
        return False
    directive = DIRECTIVE.search(clean, item.start, item.end)
    if directive:
        shown = " ".join(directive.group(0).split())
        text = f"preprocessor lines inside {item.kind} {item.name!r} are not imported: {shown!r}"
        builder.problem(_line_of(clean, directive.start()), text)
        return False
    if "{" in item.body:
        nested = item.opening + 1 + item.body.index("{")
        builder.problem(
            _line_of(clean, nested),
            f"definitions inside {item.kind} {item.name!r} are not imported (move them before it)",
        )
        return False
    return True


def _blocks(clean: str, builder: _Builder) -> dict[str, dict[str, Any]]:
    """Read enums into `builder` and return the structs in header order."""
    structs: dict[str, dict[str, Any]] = {}
    known: set[str] = set()
    text = _neutral_literals(clean)
    pairs = _brace_pairs(text)
    text = DIRECTIVE.sub(_blank, text)
    attributes = [
        (match.start(), f"{problem}: {' '.join(match.group(0).split())!r}")
        for match in ATTRIBUTE.finditer(text)
        if (problem := _attribute_problem(match.group(0)))
    ]
    line, counted = 1, 0
    for item in _definitions(ATTRIBUTE.sub(_blank, text), pairs, builder):
        line += clean.count("\n", counted, item.start)  # from the last one, headers can be long
        counted = item.start
        tag = item.head.partition(":")[0].strip()  # without the type of `enum : uint8_t`
        if item.kind == "enum" and not (item.typedef or tag or item.tail.strip()):
            continue  # constants without a type name
        if not _is_readable(item, line, clean, attributes, builder):
            continue
        name = str(item.name)
        if item.kind == "enum":
            entries, content = builder.enums, "values"
            entry = _enum(item.body, line, builder)
        else:
            entries, content = structs, "members"
            body_line = line + clean.count("\n", item.start, item.opening)
            entry = _struct(item.body, body_line, builder, known)
        if entry is None:
            continue
        if entries.get(name, entry) != entry:
            builder.problem(line, f"{item.kind} {name!r} is defined twice with different {content}")
        entries[name] = entry
        known.add(name)
    return structs


def _assign(
    structs: dict[str, dict[str, Any]], messages: Sequence[str] | None, builder: _Builder
) -> None:
    used = {member["type"] for struct in structs.values() for member in struct["fields"]}
    chosen = (
        list(messages) if messages is not None else [name for name in structs if name not in used]
    )
    for name in chosen:
        if name not in structs:
            builder.problem(None, f"no struct {name!r} in the header")
    next_id = 1
    for name, struct in structs.items():
        if name in chosen:
            builder.messages[name] = {"id": next_id, **struct}
            next_id += 1
        else:
            builder.types[name] = struct


def from_c_header(
    text: str, options: Project, messages: Sequence[str] | None = None, source: str = "icd.h"
) -> dict[str, Any]:
    """Return the project document of the defines, enums and structs of a C header.

    Structs named in `messages` become messages (ids 1, 2, ... in header order); without
    `messages` every struct that no other struct uses becomes a message. A header from which
    nothing is imported is an error.
    """
    clean = _blank_comments(text.removeprefix(BYTE_ORDER_MARK))
    builder = _Builder(source)
    _defines(clean, builder)
    structs = _blocks(clean, builder)
    _assign(structs, messages, builder)
    if not (structs or builder.enums or builder.defines or builder.issues):
        builder.problem(None, "no struct, named enum or integer define found in the header")
    if builder.issues:
        raise IcdImportError(builder.issues)
    return builder.document(options)
