"""The trace, the documents and the comments of generated C name only code that is generated."""

from __future__ import annotations

import csv
import io
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from wireforge import cli, generate, impact, lifecycle, lifecycle_c, llr, nodes, service
from wireforge.c_model import block_comment
from wireforge.c_names import CGenerationError, prefix_of
from wireforge.loader import load_project

ROOT = Path(__file__).resolve().parents[2]
EXAMPLES = ROOT / "examples"
BASIC = EXAMPLES / "01_basic_telemetry"
AVIONICS = EXAMPLES / "02_multi_interface_avionics"
SYSTEM = EXAMPLES / "08_system"
NODE_LANGUAGES = {"A": "cpp", "B": "c", "C": "c", "D": "c", "E": "c"}  # with `--language c`
MODELS = sorted(
    path.parent
    for folder in ("examples", "protocols", "tests/models")
    for path in (ROOT / folder).glob("*/project.yaml")
)
UNITS = [
    (path, node)
    for path in MODELS
    if path.name != "04_user_type"
    for node in (list(NODE_LANGUAGES) if path == SYSTEM else [None])
]
CODE_REFERENCE = re.compile(r"[\w./]*\w\.(?:hpp|h|c)\b(?::\d+)?")


def _name(value: object) -> str:
    return value.name if isinstance(value, Path) else str(value or "")


def _generated(location: Path, node: str | None) -> tuple[dict[str, str], str]:
    """Return the files `generate --language c` writes and the prefix of their global names."""
    project = load_project(location).project
    assert project is not None
    files = generate.render(project, "hash", "c", node)
    return files, prefix_of(project if node is None else nodes.node_view(project, node))


def _line(files: dict[str, str], reference: object) -> str:
    file, _, number = str(reference).rpartition(":")
    assert file in files, reference
    return files[file].splitlines()[int(number) - 1]


@pytest.mark.parametrize(("location", "node"), UNITS, ids=_name)
def test_the_trace_names_generated_c_code(location: Path, node: str | None) -> None:
    files, prefix = _generated(location, node)
    result = service.trace_report(location, node=node, language="c")
    assert result.ok, result.text
    if node is not None and NODE_LANGUAGES[node] == "cpp":
        assert "| C++ symbol |" in result.text
        return
    assert "| C symbol |" in result.text
    assert ".hpp" not in result.text
    for row in result.data["rows"]:
        line = _line(files, row["generated"])
        symbol, _, member = str(row["symbol"]).removesuffix(" (wire only)").partition(".")
        assert symbol.startswith(f"{prefix}_"), row
        assert re.search(rf"\b{member or symbol}\b", line), row
        assert re.search(rf"\b{symbol}\b", "".join(files.values())), row
    for item in result.data["llrs"]:
        assert not item["realized_by"], "the runtime requirements are those of the C++ runtime"


def test_every_requirement_of_the_c_code_has_a_test() -> None:
    """The C tests check an unknown message id themselves; no runtime test stands in for them."""
    for example in (BASIC, AVIONICS):
        result = service.trace_report(example, language="c")
        assert "LLRs without tests: none." in result.text
        assert "LLRs verified by the runtime tests: none." in result.text


def test_the_csv_export_names_c_code() -> None:
    result = service.trace_report(BASIC, "csv", language="c")
    rows = {row["element"]: row for row in csv.DictReader(io.StringIO(result.text))}
    reading = rows["/messages/SensorReading"]
    assert reading["symbol"] == "demo_telemetry_SensorReading"
    assert reading["generated"].startswith("basic_telemetry/model.h:")
    assert (
        "demo_telemetry_SensorReading_encode" in rows["/messages/SensorReading/fields/4"]["symbol"]
    )


@pytest.mark.parametrize(
    ("location", "node"), [(BASIC, None), (AVIONICS, None), (SYSTEM, "B")], ids=_name
)
def test_the_documents_name_generated_c_code(
    location: Path, node: str | None, tmp_path: Path
) -> None:
    files, prefix = _generated(location, node)
    options = service.DocsOptions(export=("reqif",), node=node, language="c")
    result = service.lifecycle_docs(location, tmp_path, options=options)
    assert result.ok, result.text
    code = "".join(files.values())
    named: set[str] = set()
    for path in sorted(tmp_path.glob("*.*")):
        if path.suffix == ".reqifz":
            continue
        text = path.read_text(encoding="utf-8")
        assert ".hpp" not in text, path.name
        for reference in CODE_REFERENCE.findall(text):
            if not reference.startswith(f"{next(iter(files)).split('/')[0]}/"):
                continue  # `model.h` and `interfaces/<interface>.h` in running text
            named.add(reference.partition(":")[0])
            assert ":" not in reference or _line(files, reference).strip(), reference
        for symbol in re.findall(rf"\b{prefix}_\w+", text):
            assert re.search(rf"\b{symbol}\b", code), (path.name, symbol)
    assert named == set(files)
    checklist = (tmp_path / "review_checklists.md").read_text(encoding="utf-8")
    assert "[auto: PASS] every generated struct names its model source" in checklist
    assert "| Generated code | C99 |" in (tmp_path / "index.md").read_text(encoding="utf-8")


def test_the_comments_of_c_are_those_of_cpp() -> None:
    """Every `Defined in` and `Requirements:` text of the C++ code is in the C code as well."""

    def comments(files: dict[str, str], prefix: str) -> tuple[set[str], set[str]]:
        text = re.sub(rf"\n{re.escape(prefix)}(?=LLR-|HLR-)", " ", "".join(files.values()))
        ends = text.replace(" */", "\n")
        return (
            set(re.findall(r"Defined in .*", ends)),
            {item.strip() for item in re.findall(r"Requirements: .*", ends)},
        )

    for location, node in UNITS:
        project = load_project(location).project
        assert project is not None
        view = project if node is None else nodes.node_view(project, node)
        cpp = comments(generate.render(view, "hash"), "/// ")
        c_code = comments(generate.render(view, "hash", "c"), " * ")
        assert cpp == c_code, (location.name, node)
        assert cpp[0]
        assert len(cpp[1]) == len(llr.requirement_notes(view))


def test_a_project_without_a_catalog_has_no_requirement_comments() -> None:
    files, _ = _generated(EXAMPLES / "03_edge_cases", None)
    text = "".join(files.values())
    assert "Defined in " in text
    assert "Requirements:" not in text
    assert block_comment("A text.") == ["/** A text. */"]


def test_a_file_name_cannot_end_a_comment(tmp_path: Path) -> None:
    directory = tmp_path / "odd*"
    try:
        directory.mkdir()
    except OSError:
        pytest.skip("the file system refuses the name")
    (tmp_path / "project.yaml").write_text(
        "schema_version: 1\nproject: p\nversion: '1.0.0'\ninclude: ['odd*/*.yaml']\n",
        encoding="utf-8",
    )
    (directory / "m.yaml").write_text(
        "schema_version: 1\nmessages:\n  M:\n    id: 1\n"
        "    fields:\n      - { name: a, type: u8 }\n",
        encoding="utf-8",
    )
    files, _ = _generated(tmp_path, None)
    assert " * Defined in odd* /m.yaml:3 (/messages/M).\n" in files["p/model.h"]
    assert "/**< a (odd* /m.yaml:6) */" in files["p/model.h"]


COMMENT_MODEL = """\
schema_version: 1
project: p
version: "1.0.0"
messages:
  M:
    id: 1
    description: "ends */ int broken; /* here"
    fields:
      - { name: a, type: u8, description: 'Rate in counts */s /* raw', units: '*/ m/*s' }
      - { name: b, type: u8, units: "m\\ns" }
  N:
    id: 2
    description: 'a path C:\\'
    fields:
      - { name: c, type: u8, description: 'C:\\' }
interfaces:
  link:
    version: "1.0.0"
    direction: both
    header:
      fields:
        - { name: id, type: u8, role: message_id }
        - { name: x, type: u8, description: 'x */ y' }
        - { name: y, type: u8, description: 'z\\' }
        - { name: z, type: u8, description: "two\\nlines" }
    framing: { kind: none }
    messages: [M, N]
"""


def _without_comments(text: str) -> str:
    """Return what a compiler keeps: lines joined at a backslash first, then comments removed."""
    joined = text.replace("\\\n", "")
    return re.sub(r"/\*.*?\*/|//[^\n]*", " ", joined, flags=re.DOTALL)


@pytest.mark.parametrize("language", ["c", "cpp"])
def test_a_text_of_the_model_cannot_leave_its_comment(language: str, tmp_path: Path) -> None:
    plain = re.sub(r"description: (?:'[^']*'|\"[^\"]*\")", "description: d", COMMENT_MODEL)
    plain = re.sub(r"units: (?:'[^']*'|\"[^\"]*\")", "units: u", plain)
    code = []
    for name, text in (("odd", COMMENT_MODEL), ("plain", plain)):
        directory = tmp_path / name
        directory.mkdir()
        (directory / "project.yaml").write_text(text, encoding="utf-8")
        project = load_project(directory).project
        assert project is not None
        code.append(generate.render(project, "hash", language))
    odd, clean = code
    assert "Rate in counts" in "".join(odd.values())
    for file, text in odd.items():
        assert _without_comments(text) == _without_comments(clean[file]), file
        if language == "c":
            assert not re.search(r"/\*(?:(?!\*/).)*/\*", text, re.DOTALL), "gcc: -Wcomment"


def test_a_requirement_verified_by_test_needs_a_test_of_the_c_code(tmp_path: Path) -> None:
    """The C test project runs no requirement vectors, and the strict check says so."""
    assert service.lifecycle_docs(BASIC, tmp_path / "cpp", strict=True).ok
    options = service.DocsOptions(language="c")
    result = service.lifecycle_docs(BASIC, tmp_path / "c", strict=True, options=options)
    assert not result.ok
    assert {item["rule"] for item in result.data["strict"]} == {"DS-10"}
    assert "the generated C tests do not run the vectors of HLR-SNS-001" in result.text


def test_what_c_documents_refuse(tmp_path: Path) -> None:
    in_c = service.DocsOptions(language="c")
    with pytest.raises(service.ServiceError, match=r"name a unit with --node .*\(A, B, C, D, E\)"):
        service.trace_report(SYSTEM, language="c")
    with pytest.raises(service.ServiceError, match="name a unit"):
        service.lifecycle_docs(SYSTEM, tmp_path, options=in_c)
    with pytest.raises(service.ServiceError, match="only be read for C\\+\\+"):
        service.lifecycle_docs(BASIC, tmp_path, results=tmp_path, options=in_c)
    user_type = EXAMPLES / "04_user_type"
    for result in (
        service.trace_report(user_type, language="c"),
        service.lifecycle_docs(user_type, tmp_path, options=in_c),
    ):
        assert not result.ok
        assert "user types" in result.text


def test_the_runtime_documents_are_not_offered_for_c(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    arguments = ["docs", "--runtime", "--language", "c", "-o", str(tmp_path / "out")]
    assert cli.main(arguments) == cli.EXIT_USAGE
    assert "C++ headers only" in capsys.readouterr().out
    assert not (tmp_path / "out").exists()


def _documents(location: Path, node: str | None, output: Path) -> dict[str, str]:
    options = service.DocsOptions(node=node, language="c")
    assert service.lifecycle_docs(location, output, options=options).ok
    return {path.name: path.read_text(encoding="utf-8") for path in output.glob("*.*")}


def test_the_test_specification_of_c_uses_c_names(tmp_path: Path) -> None:
    for location, node in ((BASIC, None), (AVIONICS, None), (SYSTEM, "B"), (SYSTEM, "C")):
        documents = _documents(location, node, tmp_path / f"{location.name}{node}")
        text = documents["test_spec.md"] + documents["test_spec.csv"]
        assert "deserialize returns WF_TRUNCATED" in text
        assert "validate WF_OK; encodes to" in text
        assert "a value set by `_init`" in text
        names = "|".join(name for name, _ in lifecycle.STATUS_KINDS)
        assert not re.search(rf"\b({names}|Ok|NotForThisNode)\b|default-constructed|Endpoint", text)


def test_the_coupling_of_c_follows_framing_and_direction(tmp_path: Path) -> None:
    """Unit C receives on one interface without framing; unit B sends and receives with framing."""
    receiver = _documents(SYSTEM, "C", tmp_path / "C")
    coupling = receiver["interfaces_coupling.md"]
    assert "into `rx_frame`; each read is one frame" in coupling
    assert "ring and frame decoder are not used" in coupling
    assert "wf_frame_decoder" not in coupling
    assert "_encode_" not in coupling
    assert "Sending (" not in coupling
    assert "system_C/interfaces/a_c.c | Dispatcher and link of" in receiver["design.md"]
    assert "the payload with the golden bytes, give the golden frame" in receiver["test_spec.md"]
    unit = _documents(SYSTEM, "B", tmp_path / "B")
    coupling = unit["interfaces_coupling.md"]
    assert "Without framing" not in coupling
    assert "With framing (a_b, can_bus)" in coupling
    assert "system_B/interfaces/a_b.c | Frame encoders, dispatcher" in unit["design.md"]
    a_b = coupling.partition("### Interface a_b")[2].partition("###")[0]
    assert "`demo_system_B_a_b_dispatch_counted`" in a_b
    assert "`demo_system_B_a_b_encode_Status`" in a_b
    assert "`Golden.a_b_Status_default`" in a_b
    assert "Golden.a_b_Command" not in a_b, "the unit only receives it"
    # Both kinds of interface in one project.
    both = _documents(AVIONICS, None, tmp_path / "both")["interfaces_coupling.md"]
    assert "With framing (our_to_nodeA, our_to_nodeC)" in both
    assert "Without framing (nodeB_to_our)" in both


def test_the_overview_of_c_is_true_of_types_in_bit_groups() -> None:
    """A type that is only part of a bit group has `_init` and `_validate`, no codec functions."""
    files, prefix = _generated(AVIONICS, None)
    header = files["avionics_demo/model.h"]
    for name, found in (("init", True), ("validate", True), ("encode", False), ("decode", False)):
        assert (f"{prefix}_NavFlags_{name}(" in header) == found
        assert f"{prefix}_TrackRef_{name}(" in header
    assert "for types that are not only part of a bit group" in lifecycle_c.OVERVIEW
    assert "element counts" not in header
    assert "not that its counts fit their arrays" in header


def test_a_unit_is_traced_in_its_own_language(tmp_path: Path) -> None:
    assert "system_B/model.c:" in service.trace_report(SYSTEM, node="B").text
    assert "system_A/model.hpp:" in service.trace_report(SYSTEM, node="A", language="c").text
    assert "system_C/model.hpp:" in service.trace_report(SYSTEM, node="C").text
    output = tmp_path / "docs"
    assert cli.main(["docs", str(SYSTEM), "-o", str(output), "--node", "B"]) == cli.EXIT_OK
    table = (output / "traceability.csv").read_text(encoding="utf-8")
    assert "system_B/model.c:" in table


def test_the_command_line_option(tmp_path: Path) -> None:
    trace = tmp_path / "trace.md"
    arguments = ["trace", str(BASIC), "--language", "c", "-o", str(trace)]
    assert cli.main(arguments) == cli.EXIT_OK
    assert "basic_telemetry/model.c:" in trace.read_text(encoding="utf-8")
    output = tmp_path / "docs"
    assert cli.main(["docs", str(BASIC), "--language", "c", "-o", str(output)]) == cli.EXIT_OK
    text = (output / "traceability.md").read_text(encoding="utf-8")
    assert "basic_telemetry/model.h:" in text
    assert "basic_telemetry/model.c:" in text


def test_findings_in_c_files_count_for_c_documents(tmp_path: Path) -> None:
    report = tmp_path / "cppcheck.xml"
    locations = ("gen/basic_telemetry/model.c", "include/wireforge/c/link.h", "app/main.c")
    errors = "".join(
        f'<error id="x" severity="style" msg="m"><location file="{name}" line="3"/></error>'
        for name in locations
    )
    report.write_text(
        f'<results version="2"><cppcheck version="2"/><errors>{errors}</errors></results>',
        encoding="utf-8",
    )
    for language, scope in (("c", "2 findings"), ("cpp", "0 findings")):
        options = service.DocsOptions(rule_findings=(report,), language=language)
        output = tmp_path / language
        assert service.lifecycle_docs(BASIC, output, options=options).ok
        assert scope in (output / "code_standard.md").read_text(encoding="utf-8")


def test_the_impact_of_a_change_on_c_code(tmp_path: Path) -> None:
    changed = tmp_path / "basic"
    shutil.copytree(BASIC, changed)
    root = changed / "project.yaml"
    root.write_text(
        root.read_text(encoding="utf-8").replace("max: 150.0", "max: 180.0"), encoding="utf-8"
    )
    sides = []
    for location in (BASIC, changed):
        project = load_project(location).project
        assert project is not None
        sides.append(impact.side(project, str(location), language="c"))
    report = impact.compare(sides[0], sides[1], labels=("old", "new"))
    code = {item.id: item.detail for item in report.changes if item.area == "code"}
    assert code["basic_telemetry/model.h"] == "(banner only)"
    assert "demo_telemetry_SensorReading_validate" in code["basic_telemetry/model.c"].split(", ")


def test_the_impact_documents_of_c(tmp_path: Path) -> None:
    git = shutil.which("git")
    if git is None:
        pytest.skip("needs git")
    target = tmp_path / "basic"
    shutil.copytree(BASIC, target)
    identity = ["-c", "user.email=t@t", "-c", "user.name=t"]
    for arguments in (["init", "-q"], ["add", "-A"], [*identity, "commit", "-qm", "base"]):
        subprocess.run([git, *arguments], cwd=target, check=True, capture_output=True)
    options = service.DocsOptions(since="HEAD", language="c")
    result = service.lifecycle_docs(target, tmp_path / "docs", options=options)
    assert "impact.md" in result.data["files"]


def test_user_types_stay_refused() -> None:
    with pytest.raises(CGenerationError):
        _generated(EXAMPLES / "04_user_type", None)
