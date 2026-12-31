from __future__ import annotations

import base64
import csv
import importlib
import io
import shutil
from pathlib import Path

import openpyxl
import pytest
from fastapi.testclient import TestClient

from wireforge import cli, importers, service
from wireforge.codec import ReferenceCodec
from wireforge.golden import Sampler
from wireforge.loader import load_project
from wireforge.server.app import create_app

ICD = Path(__file__).resolve().parents[2] / "examples" / "icd"
CSV = ICD / "telemetry_icd.csv"
HEADER = ICD / "sensors.h"
OPTIONS = importers.Project("telemetry", "demo::imu", endian="little")


def _round_trip(location: Path) -> None:
    project = load_project(location).project
    assert project is not None
    codec = ReferenceCodec(project)
    for message in project.messages.values():
        value = Sampler(codec).struct(message.fields)
        payload = codec.encode_message(message.name, value)
        assert (
            codec.encode_message(message.name, codec.decode_message(message.name, payload))
            == payload
        )


def test_sample_csv_imports_to_a_valid_project(tmp_path: Path) -> None:
    result = service.import_icd(CSV, tmp_path / "telemetry", OPTIONS)
    assert result.ok, result.text
    text = (tmp_path / "telemetry" / "project.yaml").read_text(encoding="utf-8")
    assert "    id: 0x0110\n" in text
    assert "        occurs: { max: 8, count: sampleCount }\n" in text
    assert (
        "      - { name: mode, type: u8, bits: 3, min: 0, max: 5, description: Operating mode }"
        in text
    )
    assert service.format_project(tmp_path / "telemetry", check=True).ok
    assert service.generate_code(tmp_path / "telemetry", tmp_path / "out").ok
    _round_trip(tmp_path / "telemetry")


def test_excel_matches_csv(tmp_path: Path) -> None:
    workbook = openpyxl.Workbook()
    sheet = workbook.active
    assert sheet is not None
    for row in csv.reader(io.StringIO(CSV.read_text(encoding="utf-8"))):
        sheet.append([float(cell) if cell.lstrip("-").isdigit() else cell for cell in row])
    path = tmp_path / "icd.xlsx"
    workbook.save(path)
    assert importers.from_xlsx(path, OPTIONS) == importers.from_csv(
        CSV.read_text(encoding="utf-8"), OPTIONS
    )
    empty = tmp_path / "empty.xlsx"
    openpyxl.Workbook().save(empty)
    with pytest.raises(importers.IcdImportError, match="empty"):
        importers.from_xlsx(empty, OPTIONS)


def test_excel_needs_openpyxl(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = importlib.import_module

    def missing(name: str) -> object:
        if name == "openpyxl":
            raise ImportError(name)
        return real(name)

    monkeypatch.setattr(importlib, "import_module", missing)
    with pytest.raises(importers.IcdImportError, match="openpyxl"):
        importers.from_xlsx(tmp_path / "x.xlsx", OPTIONS)


def test_sample_header_imports_to_a_valid_project(tmp_path: Path) -> None:
    result = service.import_icd(HEADER, tmp_path / "sensors", importers.Project("sensors"))
    assert result.ok, result.text
    project = load_project(tmp_path / "sensors").project
    assert project is not None
    assert list(project.messages) == ["SensorFrame", "Ping"]
    assert list(project.types) == ["Flags"]
    assert project.enums["Mode"].values == {"MODE_IDLE": 0, "MODE_RUN": 1, "MODE_FAULT": 7}
    _round_trip(tmp_path / "sensors")
    chosen = importers.from_c_header(
        HEADER.read_text(encoding="utf-8"), importers.Project("s"), ["Ping"]
    )
    assert list(chosen["messages"]) == ["Ping"]
    assert set(chosen["types"]) == {"Flags", "SensorFrame"}


def test_header_enum_widths_and_errors() -> None:
    options = importers.Project("p")
    wide = importers.from_c_header(
        "enum Big { A = 0x1FFFF };\nenum Mid { B = 300 };\nenum Neg { C = -1, D };\n", options, []
    )
    assert {name: enum["type"] for name, enum in wide["enums"].items()} == {
        "Big": "u32",
        "Mid": "u16",
        "Neg": "i32",
    }
    assert wide["enums"]["Neg"]["values"] == {"C": -1, "D": 0}
    cases = {
        "#define GAIN 1.5f\n": "only integer defines",
        "struct S {\n  uint8_t *p;\n};\n": ":2: /: pointers and unions",
        "struct S { long x; };": "unknown type 'long'",
        "struct S { uint8_t a b c; };": "cannot read member",
        "enum E { A = X };": "is not an integer",
    }
    for text, message in cases.items():
        with pytest.raises(importers.IcdImportError, match=message):
            importers.from_c_header(text, options, source="h")
    with pytest.raises(importers.IcdImportError, match="no struct 'Missing'"):
        importers.from_c_header("struct S { uint8_t a; };", options, ["Missing"])


MEMBERS = "{ uint8_t node; uint32_t time_ms; }"


@pytest.mark.parametrize(
    "text",
    [
        f"struct reading {MEMBERS};",
        f"struct __attribute__((packed)) reading {MEMBERS};",
        f"struct __attribute__((__packed__)) reading\n{MEMBERS};",
        f"struct reading {MEMBERS} __attribute__((packed));",
        f"struct __attribute__ ((packed, aligned(1), __unused__)) reading {MEMBERS};",
        f'struct __attribute__((packed)) __attribute__((deprecated("a, b"))) reading {MEMBERS};',
        f"typedef struct __attribute__((packed)) {MEMBERS} reading;",
        f"typedef struct __attribute__((packed)) reading_s {MEMBERS} reading;",
        f"typedef struct {MEMBERS} __attribute__((packed)) reading;",
        f"typedef struct {MEMBERS} reading __attribute__((packed));",
        f"__packed struct reading {MEMBERS};",
        f"typedef __packed struct {MEMBERS} reading;",
        f"struct reading {MEMBERS} __packed;",
        f"struct [[gnu::packed]] reading {MEMBERS};",
        f"#pragma pack(push, 1)\nstruct reading {MEMBERS};\n#pragma pack(pop)\n",
        "struct reading { uint8_t node; uint32_t time_ms __attribute__((packed)); };",
        f"struct [[using gnu: packed]] reading {MEMBERS};",
        f"struct [[nodiscard]] reading {MEMBERS};",
        f'struct __attribute__((packed, visibility("default"))) reading {MEMBERS};',
        f"struct __declspec(dllexport) reading {MEMBERS};",
        f"struct __declspec(dllimport) reading {MEMBERS};",
    ],
)
def test_packed_structs_are_imported(text: str) -> None:
    document = importers.from_c_header(text, importers.Project("p"))
    assert document["messages"] == {
        "reading": {
            "id": 1,
            "fields": [{"name": "node", "type": "u8"}, {"name": "time_ms", "type": "u32"}],
        }
    }


def test_packed_struct_and_enum_as_members() -> None:
    document = importers.from_c_header(
        "enum __attribute__((packed)) mode { IDLE, RUN };\n"
        "typedef struct { uint8_t a : 3; uint8_t b : 5; } __attribute__((packed)) bits_t;\n"
        "struct frame { bits_t bits; enum mode mode; uint16_t v[4]; } __attribute__((packed));\n",
        importers.Project("p"),
    )
    assert document["enums"]["mode"]["type"] == "u8"
    assert document["types"]["bits_t"]["fields"][1] == {"name": "b", "type": "u8", "bits": 5}
    assert [item["type"] for item in document["messages"]["frame"]["fields"]] == [
        "bits_t",
        "mode",
        "u16",
    ]


@pytest.mark.parametrize(
    ("text", "problem"),
    [
        ("struct __attribute__((packed, aligned(4))) S {\nuint8_t a; };", ":2: .*aligned"),
        ("struct S {\nuint8_t a; uint32_t b __attribute__((aligned(8))); };", ":3: .*aligned"),
        ("struct S { uint8_t a; }\n__attribute__((aligned(sizeof(int))));", ":3: .*aligned"),
        ("struct S { uint8_t a; } __attribute__((aligned));", ":2: .*aligned"),
        ("struct [[using gnu: aligned(8)]] S { uint8_t a; };", ":2: .*aligned"),
        ("struct alignas(8) S { uint8_t a; };", ":2: .*alignas"),
        ("__declspec(align(8)) struct S { uint8_t a; };", ":2: .*declspec"),
        (
            'struct __attribute__((scalar_storage_order("big-endian"))) S { uint8_t a; };',
            ":2: .*scalar_storage_order",
        ),
        ("struct PACKED S { uint8_t a; };", ":2: .*cannot read 'struct PACKED S"),
        ("struct ALIGNED(4) S { uint8_t a; };", ":2: .*cannot read"),
        ("struct S { uint8_t a; } PACKED;", ":2: .*cannot read"),
        ("typedef struct { uint8_t a; } S, *P;", ":2: .*cannot read"),
        ("PACK(struct S { uint8_t a; });", ":2: .*cannot read"),
        ("typedef struct ALIGNED(4) { uint8_t y; } b, *pb;", ":2: .*cannot read"),
        ("typedef struct ALIGNED(4) { uint8_t y; } PACKED A;", ":2: .*cannot read"),
        ("struct ALIGNED(4) X { uint8_t y; } v[3];", ":2: .*cannot read"),
        ("struct ATTR(x) X { uint8_t y; } ALIGN(4);", ":2: .*cannot read"),
        ("struct X ALIGNED(4) { uint8_t y; };", ":2: .*cannot read"),
        ("struct X ALIGNED(4) { uint8_t y; int f() { return y; } };", ":2: .*cannot read"),
        ("PACKED_STRUCT(S) { uint8_t a; };", ":2: .*cannot read the macro"),
        ("packed_struct(X) { uint8_t a, b; };", ":2: .*cannot read the macro 'packed_struct"),
        ("PACKED(struct) X { uint8_t a[2]; };", ":2: .*cannot read the macro 'PACKED.struct. X"),
        ("typedef PACKED_STRUCT(X) { uint8_t a; }\nY;", ":2: .*cannot read the macro"),
        ("struct __attribute__((novel(1))) X { uint8_t a; };", ":2: .*unknown attribute, may"),
        ("__declspec(novtable) struct X { uint8_t a; };", ":2: .*unknown attribute, may"),
        ("struct X {\n#ifdef WIDE\nuint8_t a;\n#endif\n};", ":3: .*preprocessor .*#ifdef WIDE"),
        ("enum E { A };\nenum E { A, B };", ":3: .*enum 'E' is defined twice with different val"),
        ("__PACKED_STRUCT S { uint8_t a; };", ":2: .*cannot read the macro"),
        ("__PACKED_STRUCT S { uint8_t a[N + 1]; };", ":2: .*cannot read the macro"),
        ("__PACKED_STRUCT S { uint8_t a[2][(N + 1) * 2], b; };", ":2: .*cannot read the macro"),
        ("__PACKED_STRUCT S { std::uint8_t a; };", ":2: .*cannot read the macro"),
        ("struct S { uint8_t a;\nstruct T { uint8_t b; } t; };", ":3: .*definitions inside"),
        ("typedef union { uint8_t a; uint8_t b; } U;", ":2: .*unions"),
        ("enum class E : uint8_t { A };", ":2: .*cannot read"),
        ("struct S { uint16_t a; };", ":2: .*defined twice"),
        ("struct S { uint8_t a;", ":2: .*without closing brace"),
    ],
)
def test_unread_definitions_are_reported(text: str, problem: str) -> None:
    good = "struct S { uint8_t first; };\n"
    with pytest.raises(importers.IcdImportError, match=problem):
        importers.from_c_header(good + text, importers.Project("p"), source="h")


def test_declarations_and_functions_are_passed_over() -> None:
    document = importers.from_c_header(
        "#ifndef MY_STRUCT_H\n#define MY_STRUCT_H\n"
        "enum { FIRST = 1, SECOND };\n"
        "struct S;\ntypedef struct S S_t;\nextern struct S table[2];\n"
        "struct S { uint8_t a; };\n"
        "void put(const struct S *s) __attribute__((aligned(16)));\n"
        "static struct S zero = { 0 };\n"
        "static inline struct S *same(struct S *s) { return s; }\n"
        "static inline int size(struct S *s) { return (struct S){ 1 }.a + (int)sizeof(*s); }\n"
        "static inline struct S make(void) { struct S s = { 1 }; return s; }\n"
        "#endif\n",
        importers.Project("p"),
    )
    assert list(document["messages"]) == ["S"]
    assert "types" not in document
    last = "struct S { uint8_t a; };\nstruct S make(void) { struct S s = { 1 }; return s; }"
    assert list(importers.from_c_header(last, importers.Project("p"))["messages"]) == ["S"]


@pytest.mark.parametrize(
    "text",
    [
        '#include "proto/struct.h"',
        "#include <proto/union/types.h>",
        '#include "my-enum.h"',
        '#error "no packed struct support"',
        "#warning this struct isn't new {",
        "#pragma redefine_extname union my_union",
        "#pragma message \\\n  struct Old { \\\n  union",
        (
            "static inline float to_float(uint32_t x) {\n"
            "  union { uint32_t i; float f; } u; u.i = x; return u.f; }"
        ),
        "INLINE(void) f(const struct T *t) NOINLINE { struct { int a; } s; (void)s; }",
        "struct T { uint8_t b; };\nclass C { int f(void) const noexcept { union { int a; } u; } };",
        "bool operator==(const T& a, const T& b) { struct { int a; } s; return true; }",
        "template <class T> int size(T t) { struct { int a; } s; return 1; }",
        "struct S make(void) { struct S s = { 1 }; return s; };",
        "namespace MY_STRUCTS {\nint x;\n}",
        "DECLARE_STRUCT_OPS(x) { return 1; }",
        "INIT_STRUCT(x) { int i; }\nint y;",
        "static inline int f(char c) { if (c == '{') { return 1; } return c == '\\''; }",
        'static inline const char *f(void) { return "}\\"{ // /*"; }',
        'static const char *const text = "struct S { /*";',
        "enum { MILLION = 1'000'000, OTHER = 2'000 };",
        "enum : uint8_t { MAXIMUM = 4 };",
        (
            "static inline int f(int x) {\n#ifdef A\nif (x) {\n#else\nif (!x) {\n#endif\n"
            "union { int a; } u; }\nreturn 1; }"
        ),
    ],
)
def test_other_code_does_not_hide_or_reject_a_struct(text: str) -> None:
    for before, after in (("", ""), ('extern "C" {\n', "}\n"), ("namespace x {\n", "}\n")):
        header = f"{before}{text}\nstruct S {{ uint8_t a; }};\n{after}"
        document = importers.from_c_header(header, importers.Project("p"))
        assert "S" in document["messages"]


@pytest.mark.parametrize(
    "opening",
    [
        "namespace x {",
        "inline namespace x::y {",
        "namespace {",
        'extern "C" {',
        "class K { public:",
        "class API K final : public Base<int> { public:",
    ],
)
@pytest.mark.parametrize("macros", ["DECLARE(Foo)\nREGISTER()", "BEGIN\nREGISTER(unsigned int)"])
def test_macro_calls_do_not_hide_the_block_after_them(macros: str, opening: str) -> None:
    header = f"struct T {{ uint8_t q; }};\n{macros}\n{opening}\nstruct S {{ uint8_t a; }};\n}};\n"
    document = importers.from_c_header(header, importers.Project("p"))
    assert list(document["messages"]) == ["T", "S"]


def test_header_without_struct_is_imported_with_a_note(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    header = tmp_path / "a.h"
    for number, text in enumerate(("#include <stdint.h>\n#define N 4\n", "enum E { A };\n")):
        header.write_text(text, encoding="utf-8")
        target = tmp_path / str(number)
        assert cli.main(["import-icd", str(header), str(target), "--name", "p"]) == cli.EXIT_OK
        assert "note: no struct found in a.h" in capsys.readouterr().out
        assert (target / "project.yaml").exists()
    result = service.import_icd(header, tmp_path / "json", importers.Project("p"))
    assert result.to_dict()["data"]["notes"] == [
        "no struct found in a.h, the project has no messages"
    ]
    header.write_text("struct S { uint8_t a; };\n", encoding="utf-8")
    result = service.import_icd(header, tmp_path / "struct", importers.Project("p"))
    assert result.data["notes"] == []


def test_header_without_definitions_is_an_error(tmp_path: Path) -> None:
    for text in ("", "#include <stdint.h>\n", "enum { A };\n", "struct S;\n"):
        header = tmp_path / "a.h"
        header.write_text(text, encoding="utf-8")
        result = service.import_icd(header, tmp_path / "a", importers.Project("p"))
        assert not result.ok
        assert "no struct, named enum or integer define found" in result.text
        assert not (tmp_path / "a").exists()


def test_csv_errors() -> None:
    options = importers.Project("p")
    cases = {
        "name,type\nM,u8\n": "missing columns: field",
        "name,field,type,colour\nM,a,u8,red\n": "unknown columns: colour",
        "section,name,field,type\nthing,M,a,u8\n": "section must be",
        "name,field,type\nM,,u8\n": "needs name, field and type",
        "name,field,type,bits\nM,a,u8,x\n": "invalid literal",
    }
    for text, message in cases.items():
        with pytest.raises(importers.IcdImportError, match=message):
            importers.from_csv(text, options)
    document = importers.from_csv(
        "name,field,type,occurs,min,max,default\nM,a,u8,fill..16,,,\n,,,,,,\nN,b,f32,1..4,-1.5,2e3,0.25\n",
        options,
    )
    assert document["messages"]["M"]["fields"] == [
        {"name": "a", "type": "u8", "occurs": {"max": 16, "fill": True}}
    ]
    assert document["messages"]["N"]["fields"][0] == {
        "name": "b",
        "type": "f32",
        "min": -1.5,
        "max": 2000.0,
        "default": 0.25,
        "occurs": {"max": 4, "min": 1},
    }


def test_byte_order_mark_is_ignored(tmp_path: Path) -> None:
    table = tmp_path / "bom.csv"
    table.write_bytes(b"\xef\xbb\xbfname,id,field,type\nReading,1,node,u8\n")
    result = service.import_icd(table, tmp_path / "table", importers.Project("t"))
    assert result.ok, result.text
    header = tmp_path / "bom.h"
    header.write_bytes(b"\xef\xbb\xbf#define N 4\nstruct S { uint8_t a[N]; };\n")
    result = service.import_icd(header, tmp_path / "header", importers.Project("t"))
    assert result.ok, result.text
    project = load_project(tmp_path / "header").project
    assert project is not None
    assert list(project.defines) == ["N"]


def test_semicolon_table_names_the_separator() -> None:
    options = importers.Project("p")
    with pytest.raises(importers.IcdImportError, match="separator must be a comma"):
        importers.from_csv("name;id;field;type\nReading;1;node;u8\n", options)
    with pytest.raises(importers.IcdImportError) as error:
        importers.from_csv("name,type\n", options)
    assert "separator" not in str(error.value)


def test_service_and_cli(tmp_path: Path) -> None:
    occupied = tmp_path / "occupied"
    occupied.mkdir()
    (occupied / "x").write_text("x", encoding="utf-8")
    with pytest.raises(service.ServiceError, match="not empty"):
        service.import_icd(CSV, occupied, OPTIONS)
    with pytest.raises(service.ServiceError, match=r"reads \.csv"):
        service.import_icd(Path("icd.txt"), tmp_path / "t", OPTIONS)
    bad = tmp_path / "bad.csv"
    bad.write_text("name,type\n", encoding="utf-8")
    assert not service.import_icd(bad, tmp_path / "bad", OPTIONS).ok
    target = tmp_path / "cli"
    code = cli.main(
        ["import-icd", str(HEADER), str(target), "--name", "sensors", "--message", "Ping"]
    )
    assert code == cli.EXIT_OK
    assert cli.main(["import-icd", str(HEADER), str(target), "--name", "sensors"]) == cli.EXIT_ERROR


def test_server_import(tmp_path: Path) -> None:
    client = TestClient(create_app(tmp_path))
    csv_text = CSV.read_text(encoding="utf-8")
    created = client.post(
        "/api/import", json={"id": "imu", "name": "telemetry", "format": "csv", "content": csv_text}
    )
    assert created.status_code == 201
    assert created.json()["ok"]
    assert (
        client.post(
            "/api/import", json={"id": "imu", "name": "x", "format": "csv", "content": csv_text}
        ).status_code
        == 409
    )
    header = client.post(
        "/api/import",
        json={
            "id": "sensors",
            "name": "sensors",
            "format": "h",
            "content": HEADER.read_text(encoding="utf-8"),
        },
    )
    assert header.json()["ok"]
    workbook = openpyxl.Workbook()
    sheet = workbook.active
    assert sheet is not None
    for row in csv.reader(io.StringIO(csv_text)):
        sheet.append(row)
    buffer = io.BytesIO()
    workbook.save(buffer)
    excel = client.post(
        "/api/import",
        json={
            "id": "excel",
            "name": "telemetry",
            "format": "xlsx",
            "content": base64.b64encode(buffer.getvalue()).decode(),
        },
    )
    assert excel.json()["ok"]
    assert (
        client.post(
            "/api/import", json={"id": "x", "name": "x", "format": "xlsx", "content": "%%%"}
        ).status_code
        == 400
    )
    failed = client.post(
        "/api/import", json={"id": "broken", "name": "x", "format": "csv", "content": "name,type\n"}
    )
    assert not failed.json()["ok"]
    assert not (tmp_path / "broken").exists()
    assert [item["id"] for item in client.get("/api/projects").json()] == [
        "excel",
        "imu",
        "sensors",
    ]
    shutil.rmtree(tmp_path / "excel")
