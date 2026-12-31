"""Service layer shared by the CLI, the Python API, the server and the MCP server.

Every operation returns a `Result`: success flag, issues, JSON-compatible data and a human-readable
text. Operations never print and never exit; front ends decide how to present results.

Editing operations (`get`, `set_value`, `upsert`, `remove`) address model elements by JSON pointer
(`/messages/NavSolution/fields/2/max`). The first two segments locate the entry; the file that
defines it (root project file or fragment) is edited in place with comments, styles and key order
kept, then written in the canonical layout of `wireforge.fmt`, so tool edits and hand edits
produce minimal diffs. With `dry_run` nothing is written and the result carries the diff.
"""

from __future__ import annotations

import dataclasses
import difflib
import hashlib
import io
import json
import math
import re
import shutil
import subprocess
import tarfile
import tempfile
import zipfile
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap, CommentedSeq
from ruamel.yaml.scalarstring import DoubleQuotedScalarString

from wireforge import (
    bundle,
    compat,
    dbc,
    fmt,
    generate,
    golden,
    hlr_import,
    impact,
    importers,
    layout,
    lifecycle,
    lifecycle_runtime,
    llr,
    llr_ids,
    mavlink_xml,
    nodes,
    reqif,
    resources,
    runtime_reqs,
    schema,
    system_docs,
    system_tests,
    test_project,
    trace,
    vcs,
    vectors,
    versioning,
    wireshark,
)
from wireforge import (
    findings as rule_checkers,
)
from wireforge import results as test_results
from wireforge.c_names import CGenerationError
from wireforge.codec import CodecError, ReferenceCodec
from wireforge.cpp_interface import InterfaceError
from wireforge.issues import Issue, errors_only
from wireforge.loader import SECTIONS, load_project
from wireforge.plain import to_plain
from wireforge.scaling import physical_values
from wireforge.validate import Validator

if TYPE_CHECKING:
    from collections.abc import Iterator

    from wireforge.codec import ChecksumPlugin
    from wireforge.model import IdMap, Project

SIMPLE_FLOW_KEYS = 8
# Pointer segments that name a section entry: /<section>/<name>.
ENTRY_DEPTH = 2


class ServiceError(Exception):
    """An operation could not run (bad argument, missing file or tool)."""


@dataclass
class Result:
    """Outcome of a service operation."""

    ok: bool
    issues: list[Issue] = field(default_factory=list)
    data: dict[str, Any] = field(default_factory=dict)
    text: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Return the result as JSON-compatible data."""
        return {
            "ok": self.ok,
            "issues": [asdict(issue) for issue in self.issues],
            "data": self.data,
            "text": self.text,
        }


def _issues_text(issues: list[Issue]) -> str:
    return "".join(f"{issue}\n" for issue in issues)


def _root(location: Path) -> Path:
    return location / schema.ROOT_FILE_NAME if location.is_dir() else location


def _load_valid(location: Path) -> tuple[Project | None, list[Issue]]:
    result = load_project(location)
    if result.project is None:
        return None, result.issues
    issues = result.issues + Validator(result.project).run()
    if not errors_only(issues):
        plugins = load_plugins(find_plugins(location))
        issues += vectors.check(result.project, plugins)
    return (None if errors_only(issues) else result.project), issues


def _unit(project: Project, node: str | None) -> Project:
    """Return the view of a unit, or the project itself without `node`."""
    if node is None:
        return project
    if not project.nodes:
        message = "--node needs a project that defines `nodes`"
        raise ServiceError(message)
    try:
        return nodes.node_view(project, node)
    except nodes.NodeError as error:
        raise ServiceError(str(error)) from error


def _unit_hash(project: Project, content_hash: str, node: str | None) -> str:
    _unit(project, node)
    return content_hash if node is None else nodes.node_hash(project, node)


def _code_language(project: Project, node: str | None, language: str) -> str:
    """Return the language of the code a report describes, chosen as `generate` chooses it.

    The unit's own `language` wins over `language`. The code of a project with `nodes` is that of
    its units, so C files can only be named for one unit.
    """
    if node is not None:
        return project.nodes[node].language or language
    if language == "c" and project.nodes:
        units = ", ".join(project.nodes)
        message = f"the project has nodes: name a unit with --node for the C code ({units})"
        raise ServiceError(message)
    return language


# --- init ---------------------------------------------------------------------------------------

TEMPLATES = Path(__file__).resolve().parent / "templates"
DEFAULT_TEMPLATE = "telemetry"
IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def templates() -> list[str]:
    """Return the names of the project templates `init_project` knows."""
    return sorted(path.parent.name for path in TEMPLATES.glob("*/project.yaml"))


def protocols() -> list[str]:
    """Return the names of the published-protocol models `init_project` can start from."""
    return sorted(path.parent.name for path in resources.protocols_dir().glob("*/project.yaml"))


def _protocol_summary(name: str) -> str:
    readme = resources.protocols_dir() / name / "README.md"
    first = readme.read_text(encoding="utf-8").splitlines()[0] if readme.exists() else name
    return first.lstrip("# ").strip()


def template_summaries() -> list[dict[str, str]]:
    """Return name, kind and one-line description of every template and published protocol."""
    result = []
    for name in templates():
        first = (TEMPLATES / name / "project.yaml").read_text(encoding="utf-8").splitlines()[0]
        result.append({"name": name, "kind": "template", "summary": first.lstrip("# ").strip()})
    result += [
        {"name": name, "kind": "protocol", "summary": _protocol_summary(name)}
        for name in protocols()
    ]
    return result


def _identifier(text: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_]", "_", text)
    return cleaned if IDENTIFIER.match(cleaned) else f"p_{cleaned}"


def _renamed(text: str, name: str, namespace: str | None, version: str | None) -> str:
    """Return a root file with its project name, namespace and version replaced."""
    if not IDENTIFIER.match(name):
        message = f"'{name}' is not a valid project name (letters, digits and _; not first digit)"
        raise ServiceError(message)
    for key, value in (
        ("project", name),
        ("namespace", namespace),
        ("version", f'"{version}"' if version else None),
    ):
        if value is not None:
            text = re.sub(rf"^{key}: .*$", f"{key}: {value}", text, count=1, flags=re.MULTILINE)
    return text


def render_template(
    template: str, name: str, namespace: str | None = None, version: str | None = None
) -> str:
    """Return the `project.yaml` of a template with its name, namespace and version replaced."""
    source = TEMPLATES / template / "project.yaml"
    if template not in templates():
        known = ", ".join([*templates(), *protocols()])
        message = f"unknown template or protocol '{template}' (known: {known})"
        raise ServiceError(message)
    text = source.read_text(encoding="utf-8")
    return _renamed(text, name, namespace or name, version)


def _copy_protocol(
    directory: Path, protocol: str, name: str, namespace: str | None, version: str | None
) -> None:
    """Copy a published-protocol model and replace its project name (and, if given, more)."""
    source = resources.protocols_dir() / protocol
    shutil.copytree(
        source, directory, dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__")
    )
    root = directory / schema.ROOT_FILE_NAME
    root.write_text(
        _renamed(root.read_text(encoding="utf-8"), name, namespace, version), encoding="utf-8"
    )


def init_project(
    directory: Path,
    template: str = DEFAULT_TEMPLATE,
    name: str | None = None,
    namespace: str | None = None,
    version: str | None = None,
) -> Result:
    """Create a project directory from a template or a published protocol and validate it.

    An existing directory must be empty; nothing is overwritten.
    """
    if directory.exists() and (not directory.is_dir() or any(directory.iterdir())):
        message = f"{directory} exists and is not an empty directory"
        raise ServiceError(message)
    project_name = name or _identifier(directory.resolve().name)
    kind = "protocol" if template in protocols() else "template"
    if kind == "protocol":
        directory.mkdir(parents=True, exist_ok=True)
        _copy_protocol(directory, template, project_name, namespace, version)
    else:
        text = render_template(template, project_name, namespace, version)
        directory.mkdir(parents=True, exist_ok=True)
        (directory / schema.ROOT_FILE_NAME).write_text(text, encoding="utf-8")
    checked = validate(directory)
    steps = (
        f"created {directory / schema.ROOT_FILE_NAME} from the {kind} '{template}'\n"
        f"next: wireforge validate {directory}\n"
        f"      wireforge generate {directory} -o gen --tests\n"
        f"      wireforge test {directory} -o build/{directory.name}\n"
    )
    data = {"template": template, "kind": kind, "file": str(directory / schema.ROOT_FILE_NAME)}
    return Result(checked.ok, checked.issues, data, steps + checked.text)


# --- validate, fmt, migrate ---------------------------------------------------------------------


def validate(location: Path) -> Result:
    """Load and validate a project (structural and semantic rules)."""
    if not _root(location).exists():
        message = f"{_root(location)}: no such project file"
        raise ServiceError(message)
    result = load_project(location)
    issues = list(result.issues)
    if result.project is not None:
        issues += Validator(result.project).run()
        if not errors_only(issues):
            issues += vectors.check(result.project, load_plugins(find_plugins(location)))
    ok = not errors_only(issues)
    files = result.project.files if result.project is not None else []
    text = _issues_text(issues) or f"{location}: OK\n"
    return Result(ok, issues, {"files": files}, text)


def project_files(location: Path) -> list[Path]:
    """Return the root file and every fragment it includes."""
    root = _root(location)
    if not root.exists():
        message = f"{root}: no such project file"
        raise ServiceError(message)
    result = load_project(location)
    if result.documents:
        return [Path(name) for name in result.documents]
    return [root]


def format_project(location: Path, *, check: bool = False) -> Result:
    """Canonical layout of every project file; with `check` only report files that would change."""
    changed = [str(path) for path in project_files(location) if fmt.format_file(path, check=check)]
    verb = "would reformat" if check else "reformatted"
    text = "".join(f"{verb} {name}\n" for name in changed) or "all files canonical\n"
    return Result(not (check and changed), data={"changed": changed}, text=text)


def migrate(location: Path, *, check: bool = False) -> Result:
    """Upgrade every project file to the current file format and refresh its stamps."""
    applied: dict[str, list[str]] = {}
    for path in project_files(location):
        document = fmt.load(path.read_text(encoding="utf-8"))
        if not isinstance(document, CommentedMap):
            continue
        steps = versioning.migrate_document(document)
        versioning.stamp(document)
        fmt.canonicalize(document)
        text = fmt.dump(document)
        if text != path.read_text(encoding="utf-8"):
            applied[str(path)] = steps
            if not check:
                path.write_text(text, encoding="utf-8")
    lines = [f"{name}: {', '.join(steps) or 'stamped'}\n" for name, steps in applied.items()]
    return Result(
        not (check and applied), data={"migrated": applied}, text="".join(lines) or "up to date\n"
    )


# --- generate, analyze, compat ------------------------------------------------------------------


def generate_code(
    location: Path,
    output: Path,
    tests: test_project.TestOptions | None = None,
    *,
    language: str | None = None,
    node: str | None = None,
) -> Result:
    """Generate the C++ or C code (and with `tests` the GoogleTest project) below `output`.

    A project with `nodes` is generated unit by unit (`node` limits it to one unit).
    """
    issues = generate.generate(location, output, tests, language=language, node=node)
    result = load_project(location)
    name = result.project.name if result.project is not None else ""
    data = {"output": str(output), "project": name, "tests": tests is not None}
    text = _issues_text(issues) or f"generated {name} in {output}\n"
    return Result(not issues, issues, data, text)


def analyze(
    location: Path,
    profile: str | None = None,
    export: str = "markdown",
    node: str | None = None,
) -> Result:
    """Layout report of a valid project (`export`: markdown, csv or json); `node`: of one unit."""
    project, issues = _load_valid(location)
    if project is None:
        return Result(ok=False, issues=issues, text=_issues_text(issues))
    try:
        report = layout.analyze(_unit(project, node), profile)
    except layout.LayoutError as error:
        raise ServiceError(str(error)) from error
    text = layout.EXPORTERS[export](report)
    return Result(ok=True, issues=issues, data=report.to_dict(), text=text)


def _report_data(report: compat.InterfaceReport) -> dict[str, object]:
    return {
        "old_version": report.old_version,
        "new_version": report.new_version,
        "required_bump": report.required_bump,
        "actual_bump": report.actual_bump,
        "version_ok": report.version_ok,
        "changes": [str(change) for change in report.changes],
        "advice": report.advice,
    }


def compatibility(
    old: Path, new: Path, interfaces: list[str] | None = None, node: str | None = None
) -> Result:
    """Compare two versions of a project; fails when a version bump is insufficient.

    With `node` only the interfaces of that unit are compared and the first line says whether the
    unit is affected. A project with units ends the report with the affected units. Messages that no
    interface covers are checked against the project version (`data["messages"]`); they belong to
    no unit, so with `node` the report only says that they changed.
    """
    reports, issues = compat.compare_paths(old, new, interfaces)
    loose = next((item for item in reports if isinstance(item, compat.MessagesReport)), None)
    valid = not errors_only(issues)
    known = {name for report in reports for name in report.nodes}
    affected = compat.affected_nodes(reports)
    lines = [_issues_text(issues)]
    if node is not None and valid:
        if node not in known:
            message = f"node {node!r} takes part in no interface of either version"
            raise ServiceError(message)
        reports = [report for report in reports if node in report.nodes]
        touched = [report for report in reports if report.changes]
        yes = "yes" if touched else "no"
        lines.insert(0, f"affects {node}: {yes}\n")
        if touched:
            lines.insert(1, f"  interfaces: {', '.join(report.name for report in touched)}\n")
            names = sorted({name for report in touched for name in report.messages})
            lines.insert(2, f"  messages: {', '.join(names) or '-'}\n")
    lines += [report.text() for report in reports]
    if valid and not reports:
        lines.append(f"{compat.NOTHING_COMPARED}\n")
    if node is not None and loose is not None and loose.changes:
        lines.append(
            f"not checked for {node}: {len(loose.changes)} change(s) of messages outside compared "
            "interfaces; compare without a node to see them\n"
        )
    data = [
        {"interface": item.name, "renamed_from": item.renamed_from, **_report_data(item)}
        for item in reports
        if item is not loose
    ]
    if node is None and known:
        lines.append(f"affected nodes: {', '.join(affected) or 'none'}\n")
    ok = valid and all(report.version_ok for report in reports)
    extra: dict[str, object] = {"interfaces": data, "affected_nodes": affected}
    extra["messages"] = None if loose is None else _report_data(loose)
    if reports:
        before, after = reports[0].project_versions
        extra["project"] = {"old_version": before, "new_version": after}
    if node is not None:
        extra |= {"node": node, "affects": any(report.changes for report in reports)}
    return Result(ok, issues, extra, "".join(lines))


# --- test ---------------------------------------------------------------------------------------


@dataclass(frozen=True)
class BuildOptions:
    """How `run_tests` builds the generated test project."""

    build_dir: Path | None = None
    coverage: bool = False
    coverage_runtime: bool = False
    generator: str | None = None
    extra_cmake_args: tuple[str, ...] = ()
    node: str | None = None
    system: bool = False


def _run(command: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, cwd=cwd, capture_output=True, text=True, check=False)


def _test_project_directory(output: Path, name: str, build: BuildOptions) -> Path:
    if build.system:
        return output / system_tests.DIRECTORY
    if build.node is None:
        return output / name / test_project.DIRECTORY
    return output / "nodes" / build.node / test_project.DIRECTORY


def _build_steps(
    cmake: str, project: Path, build_dir: Path, build: BuildOptions
) -> list[list[str]]:
    """Return the configure, build and run commands of a generated test project."""
    # The configuration is named for multi-config generators (Visual Studio); others ignore it.
    configure = [cmake, "-S", str(project), "-B", str(build_dir), "-DCMAKE_BUILD_TYPE=Debug"]
    if build.generator:
        configure += ["-G", build.generator]
    if build.coverage:
        configure.append("-DWIREFORGE_COVERAGE=ON")
    if build.coverage_runtime:
        configure.append("-DWIREFORGE_COVERAGE_RUNTIME=ON")
    configure += list(build.extra_cmake_args)
    steps = [configure, [cmake, "--build", str(build_dir), "--config", "Debug"]]
    if build.coverage:
        steps.append(
            [cmake, "--build", str(build_dir), "--config", "Debug", "--target", "coverage"]
        )
    else:
        ctest = shutil.which("ctest") or "ctest"
        steps.append([ctest, "--test-dir", str(build_dir), "-C", "Debug", "--output-on-failure"])
    return steps


def run_tests(
    location: Path,
    output: Path,
    tests: test_project.TestOptions | None = None,
    build: BuildOptions | None = None,
) -> Result:
    """Generate the code and the test project, build it with CMake and run its tests.

    A project with `nodes` needs `node` (the tests of that unit are built and run) or `system`
    (the test of every sender's encoder against every receiver's decoder).

    With `build.coverage` the coverage target runs instead (tests plus the coverage threshold);
    `build.coverage_runtime` adds the runtime headers to the coverage report. The machine-readable
    results are written to `<build_dir>/results` (`wireforge docs --results <build_dir>`).
    """
    build = build or BuildOptions()
    cmake = shutil.which("cmake")
    if cmake is None:
        message = "cmake is not installed"
        raise ServiceError(message)
    if build.system and build.node is not None:
        message = "give --node or --system, not both"
        raise ServiceError(message)
    if build.system:
        build = dataclasses.replace(build, coverage=False, coverage_runtime=False)
    options = tests or test_project.TestOptions()
    generated = generate_code(location, output, options, node=build.node)
    if not generated.ok:
        return generated
    project = _test_project_directory(output, generated.data["project"], build)
    build_dir = build.build_dir or project / "build" / ("coverage" if build.coverage else "test")
    steps = _build_steps(cmake, project, build_dir, build)
    log = []
    for command in steps:
        completed = _run(command)
        log.append(completed.stdout + completed.stderr)
        if completed.returncode != 0:
            text = "".join(log)
            return Result(
                ok=False, data={"build_dir": str(build_dir), "failed": command}, text=text
            )
    data = {"build_dir": str(build_dir), "results_dir": str(build_dir / "results")}
    if "No tests were found" in log[-1]:
        log.append("nothing to test: the generated test project has no tests\n")
    if build.coverage:
        log.append(f"results in {build_dir}\n")
    return Result(ok=True, data=data, text="".join(log))


# --- bundles ------------------------------------------------------------------------------------


def export_project(location: Path, output: Path) -> Result:
    """Write the single-file bundle of a valid project."""
    try:
        bundle.export_bundle(location, output)
    except bundle.BundleError as error:
        return Result(ok=False, issues=error.issues, text=f"{error}\n{_issues_text(error.issues)}")
    return Result(ok=True, data={"bundle": str(output)}, text=f"exported {output}\n")


def import_project(
    source: Path, destination: Path, *, verify: bool = True, single_file: bool = False
) -> Result:
    """Unpack a bundle into the standard layout and validate the result."""
    try:
        issues = bundle.import_bundle(source, destination, verify=verify, single_file=single_file)
    except bundle.BundleError as error:
        return Result(ok=False, issues=error.issues, text=f"{error}\n{_issues_text(error.issues)}")
    text = _issues_text(issues) or f"imported into {destination}\n"
    return Result(not errors_only(issues), issues, {"destination": str(destination)}, text)


# --- encode / decode ----------------------------------------------------------------------------


@dataclass(frozen=True)
class CodecTarget:
    """Which message (and interface/profile) a codec operation uses."""

    message: str | None = None
    interface: str | None = None
    profile: str | None = None
    plugins: dict[str, ChecksumPlugin] | None = None


def _codec(location: Path, target: CodecTarget) -> ReferenceCodec:
    project, issues = _load_valid(location)
    if project is None:
        raise ServiceError(_issues_text(issues))
    try:
        return ReferenceCodec(project, target.profile, target.plugins)
    except ValueError as error:
        raise ServiceError(str(error)) from error


def _jsonable(value: object) -> object:
    if isinstance(value, float) and math.isnan(value):
        return "NaN"
    if isinstance(value, dict):
        return {key: _jsonable(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_jsonable(item) for item in value]
    return value


def encode(location: Path, value: dict[str, Any], target: CodecTarget) -> Result:
    """Encode a message value (payload, and the frame when an interface is given)."""
    codec = _codec(location, target)
    message = target.message or ""
    try:
        payload = codec.encode_message(message, value, target.interface)
        frame = codec.encode_frame(target.interface, message, value) if target.interface else None
    except CodecError as error:
        return Result(
            ok=False, data={"status": error.status, "path": error.path}, text=f"{error}\n"
        )
    data: dict[str, Any] = {"payload": payload.hex()}
    if frame is not None:
        data["frame"] = frame.hex()
    return Result(ok=True, data=data, text=f"{(frame or payload).hex()}\n")


def decode(location: Path, data: bytes, target: CodecTarget) -> Result:
    """Decode a payload (with `message`) or a complete frame (with `interface` only)."""
    codec = _codec(location, target)
    try:
        if target.message is None:
            if target.interface is None:
                message = "decode needs a message or an interface"
                raise ServiceError(message)
            frame = codec.decode_frame(target.interface, data)
            decoded: dict[str, Any] = {
                "message": frame.message,
                "value": _jsonable(frame.value),
                "header": _jsonable(frame.header),
                "trailer": _jsonable(frame.trailer),
            }
            name, raw = frame.message, frame.value
        else:
            value = codec.decode_message(target.message, data, target.interface)
            decoded = {"message": target.message, "value": _jsonable(value)}
            name, raw = target.message, value
        struct = codec.project.messages.get(name)
        found = physical_values(codec.project, struct, raw) if struct is not None else {}
        if found:
            decoded["physical"] = _jsonable(found)
    except CodecError as error:
        return Result(
            ok=False, data={"status": error.status, "path": error.path}, text=f"{error}\n"
        )
    return Result(ok=True, data=decoded, text=json.dumps(decoded, indent=2) + "\n")


# --- editing ------------------------------------------------------------------------------------


def _segments(pointer: str) -> list[str]:
    if pointer in {"", "/"}:
        return []
    if not pointer.startswith("/"):
        message = f"{pointer!r} is not a JSON pointer"
        raise ServiceError(message)
    return [part.replace("~1", "/").replace("~0", "~") for part in pointer[1:].split("/")]


def _owner(location: Path, segments: list[str]) -> Path:
    """File that defines the element at `segments` (or where a new section entry goes).

    A new entry goes to the file that already holds its section; when every holder holds just
    one entry and they share a directory (one file per entry, e.g. `interfaces/<name>.yaml`),
    it gets a new file `<directory>/<name>.yaml` in that directory instead.
    """
    files = project_files(location)
    if len(segments) < ENTRY_DEPTH or segments[0] not in SECTIONS:
        return files[0]
    section, name = segments[0], segments[1]
    holders: list[tuple[Path, int]] = []
    for path in files:
        document = fmt.load(path.read_text(encoding="utf-8"))
        entries = document.get(section) if isinstance(document, CommentedMap) else None
        if isinstance(entries, CommentedMap):
            if name in entries:
                return path
            holders.append((path, len(entries)))
    if not holders:
        return files[0]
    directories = {path.parent for path, _ in holders}
    one_each = all(count == 1 for _, count in holders) and len(holders) > 1
    if one_each and len(directories) == 1 and holders[0][0] != files[0]:
        return _new_fragment(location, holders[0][0].parent / f"{name}.yaml", section)
    return holders[0][0]


def _new_fragment(location: Path, path: Path, section: str) -> Path:
    """Return the path of a new fragment for `section` when the root's `include` covers it."""
    root = _root(location)
    document = fmt.load(root.read_text(encoding="utf-8"))
    patterns = document.get("include", []) if isinstance(document, CommentedMap) else []
    relative = path.relative_to(root.parent)
    if not any(relative.match(str(pattern)) for pattern in patterns):
        message = f"{relative} would not be included by {root.name}"
        raise ServiceError(message)
    del section
    return path


def _text(path: Path, segments: list[str]) -> str:
    """Return the text of a project file; a fragment that does not exist yet starts empty."""
    if path.exists():
        return path.read_text(encoding="utf-8")
    return f"schema_version: 1\n{segments[0]}: {{}}\n"


def _child(node: object, key: str) -> object:
    if isinstance(node, CommentedSeq):
        return node[int(key)]
    if isinstance(node, CommentedMap):
        return node[key]
    message = f"cannot index {type(node).__name__} with {key!r}"
    raise KeyError(message)


def _resolve(document: object, segments: list[str]) -> object:
    node = document
    for key in segments:
        node = _child(node, key)
    return node


def _section(location: Path, name: str) -> Result | None:
    """Return a whole section merged from every file of the project, None when none has it."""
    merged: dict[str, object] = {}
    for path in project_files(location):
        document = fmt.load(path.read_text(encoding="utf-8"))
        entries = document.get(name) if isinstance(document, CommentedMap) else None
        if isinstance(entries, CommentedMap):
            plain = to_plain(entries)
            if isinstance(plain, dict):
                merged.update(plain)
    if not merged:
        return None
    data = {"file": str(project_files(location)[0]), "value": merged}
    return Result(ok=True, data=data, text=json.dumps(merged) + "\n")


def get(location: Path, pointer: str) -> Result:
    """Return the value at `pointer` as written in the project files.

    A whole section (`/nodes`, `/messages`, ...) is merged from every file that holds a part of it.
    """
    segments = _segments(pointer)
    if len(segments) == 1 and segments[0] in SECTIONS:
        merged = _section(location, segments[0])
        if merged is not None:
            return merged
    path = _owner(location, segments)
    document = fmt.load(path.read_text(encoding="utf-8"))
    try:
        value = to_plain(_resolve(document, segments))
    except (KeyError, IndexError, ValueError) as error:
        message = f"{pointer}: not found"
        raise ServiceError(message) from error
    return Result(ok=True, data={"file": str(path), "value": value}, text=json.dumps(value) + "\n")


def _flow_like(container: object) -> bool:
    """Whether new mappings in `container` should be written in flow style (like siblings)."""
    if isinstance(container, CommentedSeq):
        maps = [item for item in container if isinstance(item, CommentedMap)]
        return bool(maps) and all(item.fa.flow_style() for item in maps)
    return False


def _yamlify(value: object, *, flow: bool = False) -> object:
    """Convert plain data to ruamel nodes; small flat mappings use flow style when `flow`."""
    if isinstance(value, dict):
        node = CommentedMap()
        for key, item in value.items():
            node[key] = _yamlify(item)
        simple = all(not isinstance(item, (dict, list)) for item in value.values())
        if flow and simple and len(value) <= SIMPLE_FLOW_KEYS:
            node.fa.set_flow_style()
        return node
    if isinstance(value, list):
        sequence = CommentedSeq()
        flow_items = all(not isinstance(item, (dict, list)) for item in value)
        for item in value:
            sequence.append(_yamlify(item, flow=True))
        if flow_items:
            sequence.fa.set_flow_style()
        return sequence
    return value


def _merge(target: object, value: object) -> object:
    """Update `target` to equal `value`, keeping nodes (and their comments) that survive."""
    if isinstance(target, CommentedMap) and isinstance(value, dict):
        for key in [key for key in target if key not in value]:
            del target[key]
        for key, item in value.items():
            target[key] = _merge(target[key], item) if key in target else _yamlify(item)
        return target
    if isinstance(target, CommentedSeq) and isinstance(value, list):
        return _merge_sequence(target, value)
    if isinstance(value, (dict, list)):
        return _yamlify(value)
    if (
        not isinstance(target, (CommentedMap, CommentedSeq))
        and type(value) is not bool
        and target == value
    ):
        return target  # keep the written form, e.g. 0xA55A
    return value


def _merge_sequence(target: CommentedSeq, value: list[object]) -> CommentedSeq:
    named = {
        item.get("name"): item
        for item in target
        if isinstance(item, CommentedMap) and item.get("name") is not None
    }
    flow = _flow_like(target)
    items = []
    for index, item in enumerate(value):
        name = item.get("name") if isinstance(item, dict) else None
        if name is not None and name in named:
            items.append(_merge(named[name], item))
        elif name is None and index < len(target):
            items.append(_merge(target[index], item))
        else:
            items.append(_yamlify(item, flow=flow))
    for index in range(len(target) - 1, -1, -1):
        if all(target[index] is not item for item in items):
            del target[index]
    for index, item in enumerate(items):
        if index < len(target):
            if target[index] is not item:
                target.insert(index, item)
        else:
            target.append(item)
    while len(target) > len(items):
        del target[len(items)]
    return target


@dataclass(frozen=True)
class EditOptions:
    """How an edit is applied: `dry_run` writes nothing, `strict` refuses invalid results."""

    dry_run: bool = False
    strict: bool = False


def _diff(path: Path, before: str, after: str) -> str:
    lines = difflib.unified_diff(
        before.splitlines(keepends=True),
        after.splitlines(keepends=True),
        fromfile=f"a/{path.name}",
        tofile=f"b/{path.name}",
    )
    return "".join(lines)


def _write(location: Path, path: Path, document: object, options: EditOptions) -> Result:
    existed = path.exists()
    before = path.read_text(encoding="utf-8") if existed else ""
    fmt.canonicalize(document)
    after = fmt.dump(document)
    diff = _diff(path, before, after)
    data = {"file": str(path), "diff": diff, "written": False}
    if options.dry_run or after == before:
        return Result(ok=True, data=data, text=diff)
    path.write_text(after, encoding="utf-8")
    checked = validate(location)
    if options.strict and not checked.ok:
        if existed:
            path.write_text(before, encoding="utf-8")
        else:
            path.unlink()
        return Result(ok=False, issues=checked.issues, data=data, text=checked.text)
    data["written"] = True
    return Result(ok=True, issues=checked.issues, data=data, text=diff)


def set_value(
    location: Path, pointer: str, value: object, options: EditOptions | None = None
) -> Result:
    """Set the element at `pointer` (missing mappings on the way are created)."""
    options = options or EditOptions()
    segments = _segments(pointer)
    if not segments:
        message = "set needs a pointer below the document root"
        raise ServiceError(message)
    path = _owner(location, segments)
    original = _text(path, segments)
    document = fmt.load(original)
    parent: object = document
    for key in segments[:-1]:
        if isinstance(parent, CommentedMap) and key not in parent:
            parent[key] = CommentedMap()
        parent = _child(parent, key)
    last = segments[-1]
    if isinstance(parent, CommentedSeq):
        index = int(last) if last != "-" else len(parent)
        node = _yamlify(value, flow=_flow_like(parent))
        if index == len(parent):
            parent.append(node)
        else:
            parent[index] = _merge(parent[index], value)
    elif isinstance(parent, CommentedMap):
        parent[last] = _merge(parent[last], value) if last in parent else _yamlify(value)
    else:
        message = f"{pointer}: the parent is not a mapping or sequence"
        raise ServiceError(message)
    return _write(location, path, document, options)


def upsert(
    location: Path,
    section: str,
    name: str,
    definition: dict[str, Any],
    options: EditOptions | None = None,
) -> Result:
    """Create or update the entry `name` of `section` (types, messages, interfaces, ...)."""
    if section not in SECTIONS:
        message = f"unknown section {section!r}; choose one of {', '.join(SECTIONS)}"
        raise ServiceError(message)
    return set_value(location, f"/{section}/{name}", definition, options)


def _delete(parent: object, key: str) -> None:
    if isinstance(parent, CommentedSeq):
        del parent[int(key)]
    elif isinstance(parent, CommentedMap):
        del parent[key]
    else:
        raise KeyError(key)


def remove(location: Path, pointer: str, options: EditOptions | None = None) -> Result:
    """Delete the element at `pointer`."""
    options = options or EditOptions()
    segments = _segments(pointer)
    if not segments:
        message = "remove needs a pointer below the document root"
        raise ServiceError(message)
    path = _owner(location, segments)
    document = fmt.load(path.read_text(encoding="utf-8"))
    try:
        _delete(_resolve(document, segments[:-1]), segments[-1])
    except (KeyError, IndexError, ValueError) as error:
        message = f"{pointer}: not found"
        raise ServiceError(message) from error
    return _write(location, path, document, options)


def load_plugins(path: Path | None) -> dict[str, ChecksumPlugin] | None:
    """Load checksum plugins of the reference codec (None without a file)."""
    return golden.load_plugins(path) if path is not None else None


# --- archives and previews ----------------------------------------------------------------------

ARCHIVE_README = """\
# {name}: generated code

Generated by WireForge {version}. Layout:

- `include/{name}/`: generated {code} (include paths: `include/`, `runtime/include/`);
- `include/{name}/generated_tests/`: GoogleTest project with coverage target, self-test, harnesses;
- `runtime/include/wireforge/`: the WireForge runtime (header-only);
- `model/`: the project definition (and its `user_includes` directories).

Build and run the tests:

```sh
cmake -S include/{name}/generated_tests -B build -DCMAKE_BUILD_TYPE=Debug
cmake --build build
ctest --test-dir build --output-on-failure
```
"""


def find_plugins(location: Path) -> Path | None:
    """Return the checksum plugin file of a project (`plugins/*.py` defining PLUGINS), if any."""
    directory = (location if location.is_dir() else location.parent) / "plugins"
    for path in sorted(directory.glob("*.py")) if directory.is_dir() else []:
        if path.name != "__init__.py" and "PLUGINS" in path.read_text(encoding="utf-8"):
            return path
    return None


ARCHIVE_CODE = {"cpp": "C++17 headers", "c": "C99 sources and headers"}


def generate_archive(
    location: Path, *, tests: bool = True, language: str = "cpp", node: str | None = None
) -> tuple[Result, bytes]:
    """Return the zip of generated C++ or C code, test project, runtime and model.

    With `node` the archive holds that unit only and is named `<project>-<node>-generated.zip`;
    the file name is in `data["archive"]`.
    """
    with tempfile.TemporaryDirectory(prefix="wireforge-") as temporary:
        root = Path(temporary)
        model = root / "model"
        shutil.copytree(location if location.is_dir() else location.parent, model)
        runtime = root / "runtime" / "include"
        shutil.copytree(test_project.RUNTIME_INCLUDE, runtime)
        options = test_project.TestOptions(
            plugins=find_plugins(model), runtime=runtime, language=language
        )
        result = generate_code(
            model, root / "include", options if tests else None, language=language, node=node
        )
        if not result.ok:
            return result, b""
        name = str(result.data["project"])
        suffix = "-c" if language == "c" else ""
        result.data["archive"] = (
            f"{name}-{node}-generated.zip" if node else f"{name}{suffix}-generated.zip"
        )
        (root / "README.md").write_text(
            ARCHIVE_README.format(
                name=name, version=versioning.TOOL_VERSION, code=ARCHIVE_CODE[language]
            ),
            encoding="utf-8",
        )
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            for path in sorted(root.rglob("*")):
                if path.is_file() and "__pycache__" not in path.parts:
                    archive.write(path, f"{name}/{path.relative_to(root).as_posix()}")
        data = buffer.getvalue()
    result.data["bytes"] = len(data)
    return result, data


def preview(location: Path, language: str = "cpp", node: str | None = None) -> Result:
    """Return the generated C++ or C files of a valid project (path -> text), writing nothing.

    A project with `nodes` needs `node`: the files are those of that unit.
    """
    project, issues = _load_valid(location)
    if project is None:
        return Result(ok=False, issues=issues, text=_issues_text(issues))
    if project.nodes and node is None:
        message = "the project has nodes: name a unit with `node`"
        raise ServiceError(message)
    _unit(project, node)
    try:
        content_hash = bundle.build_bundle(location)["bundle"]["content_hash"]
        files = generate.render(project, content_hash, language, node)
    except (bundle.BundleError, InterfaceError, CGenerationError) as error:
        return Result(ok=False, issues=issues, text=f"{error}\n")
    return Result(ok=True, issues=issues, data={"files": files}, text="".join(files))


def wireshark_plugin(location: Path) -> tuple[Result, str]:
    """Return the Wireshark Lua plugin of a valid project (and its protocol names in `data`)."""
    plugin = wireshark.build(location)
    if plugin.issues:
        return Result(ok=False, issues=plugin.issues, text=_issues_text(plugin.issues)), ""
    data = {"project": plugin.project, "protocols": list(plugin.protocols)}
    text = (
        f"Wireshark plugin of {plugin.project}: {', '.join(plugin.protocols) or 'no protocols'}\n"
    )
    return Result(ok=True, data=data, text=text), plugin.text


def wireshark_dissector(location: Path, output: Path) -> Result:
    """Write the Wireshark Lua plugin of a valid project to `output`."""
    result, text = wireshark_plugin(location)
    if result.ok:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(text, encoding="utf-8")
        result.data["output"] = str(output)
        result.text = f"wrote {output} ({', '.join(result.data['protocols'])})\n"
    return result


# --- version history ----------------------------------------------------------------------------


def _git(directory: Path, *args: str) -> subprocess.CompletedProcess[str]:
    git = shutil.which("git")
    if git is None:
        message = "git is not installed"
        raise ServiceError(message)
    return _run([git, "-C", str(directory), *args])


def history(location: Path, limit: int = 50) -> Result:
    """Return the commits that changed the project directory (none outside a git repository)."""
    directory = location if location.is_dir() else location.parent
    completed = _git(
        directory, "log", f"-{limit}", "--format=%H%x1f%h%x1f%an%x1f%aI%x1f%s", "--", "."
    )
    if completed.returncode != 0:
        return Result(ok=True, data={"commits": []}, text="not a git repository\n")
    commits = []
    for line in completed.stdout.splitlines():
        full, short, author, date, subject = line.split("\x1f")
        commits.append(
            {"commit": full, "short": short, "author": author, "date": date, "subject": subject}
        )
    text = "".join(f"{item['short']} {item['date']} {item['subject']}\n" for item in commits)
    return Result(ok=True, data={"commits": commits}, text=text)


@contextmanager
def _checkout_revision(location: Path, revision: str) -> Iterator[Path]:
    """Yield a temporary copy of the project directory as it was at a git revision."""
    directory = (location if location.is_dir() else location.parent).resolve()
    top = _git(directory, "rev-parse", "--show-toplevel")
    if top.returncode != 0:
        message = f"{directory} is not in a git repository"
        raise ServiceError(message)
    root = Path(top.stdout.strip())
    relative = directory.relative_to(root).as_posix() or "."
    with tempfile.TemporaryDirectory(prefix="wireforge-rev-") as temporary:
        archive = Path(temporary) / "old.tar"
        exported = _git(root, "archive", "--format=tar", "-o", str(archive), revision, relative)
        if exported.returncode != 0:
            message = f"cannot read {relative} at {revision}: {exported.stderr.strip()}"
            raise ServiceError(message)
        with tarfile.open(archive) as tar:
            tar.extractall(temporary, filter="data")
        yield Path(temporary) / relative


def compatibility_with_revision(
    location: Path, revision: str, interfaces: list[str] | None = None, node: str | None = None
) -> Result:
    """Compare the project at a git revision (old) with the working copy (new)."""
    directory = (location if location.is_dir() else location.parent).resolve()
    with _checkout_revision(location, revision) as old:
        result = compatibility(old, directory, interfaces, node)
    result.data["revision"] = revision
    return result


# --- importers ----------------------------------------------------------------------------------


def _flow_field(item: object) -> None:
    """Write a field like the examples: nested mappings inline, the field inline when flat."""
    if not isinstance(item, CommentedMap):
        return
    nested = [value for value in item.values() if isinstance(value, CommentedMap)]
    for value in nested:
        value.fa.set_flow_style()
    if not nested:
        item.fa.set_flow_style()


def _document_text(document: dict[str, Any]) -> str:
    if isinstance(document.get("version"), str):
        document = {**document, "version": DoubleQuotedScalarString(document["version"])}
    node = _yamlify(document)
    enums = node.get("enums") if isinstance(node, CommentedMap) else None
    for enum in enums.values() if isinstance(enums, CommentedMap) else []:
        values = enum.get("values") if isinstance(enum, CommentedMap) else None
        if isinstance(values, CommentedMap):
            values.fa.set_flow_style()
    for section in ("types", "messages"):
        entries = node.get(section) if isinstance(node, CommentedMap) else None
        for entry in entries.values() if isinstance(entries, CommentedMap) else []:
            fields = entry.get("fields") if isinstance(entry, CommentedMap) else None
            for item in fields if isinstance(fields, CommentedSeq) else []:
                _flow_field(item)
    fmt.canonicalize(node)
    return fmt.dump(node)


def _import_text(checked: Result, done: str) -> str:
    """Return the issues of the imported project, and `done` unless one of them is an error."""
    return _issues_text(checked.issues) + (done if checked.ok else "")


def import_icd(
    source: Path,
    destination: Path,
    options: importers.Project,
    messages: list[str] | None = None,
) -> Result:
    """Import an ICD table (.csv, .xlsx) or a C header (.h) as a new project in `destination`."""
    if destination.exists() and any(destination.iterdir()):
        message = f"{destination} is not empty"
        raise ServiceError(message)
    suffix = source.suffix.lower()
    notes: list[str] = []
    try:
        if suffix == ".csv":
            document = importers.from_csv(source.read_text(encoding="utf-8"), options, str(source))
        elif suffix in {".xlsx", ".xlsm"}:
            document = importers.from_xlsx(source, options)
        elif suffix in {".h", ".hpp", ".hh"}:
            text = source.read_text(encoding="utf-8")
            document = importers.from_c_header(text, options, messages, str(source))
            if not document.keys() & {"types", "messages"}:
                notes.append(f"no struct found in {source.name}, the project has no messages")
        else:
            message = f"{source.name}: import reads .csv, .xlsx or .h files"
            raise ServiceError(message)
    except importers.IcdImportError as error:
        return Result(ok=False, issues=error.issues, text=_issues_text(error.issues))
    destination.mkdir(parents=True, exist_ok=True)
    root = destination / schema.ROOT_FILE_NAME
    root.write_text(_document_text(document), encoding="utf-8")
    checked = validate(destination)
    checked.data["project"] = str(root)
    checked.data["notes"] = notes
    summary = _import_text(checked, f"imported {source.name} into {root}\n")
    checked.text = summary + "".join(f"note: {note}\n" for note in notes)
    return checked


def import_dbc(
    source: Path,
    destination: Path,
    options: importers.Project,
    node: str | None = None,
    *,
    skip_unsupported: bool = False,
) -> Result:
    """Import a CAN database (.dbc) as a new project in `destination`."""
    if destination.exists() and any(destination.iterdir()):
        message = f"{destination} is not empty"
        raise ServiceError(message)
    try:
        document, notes = dbc.from_dbc(
            source.read_text(encoding="utf-8-sig", errors="replace"),
            options,
            node,
            skip_unsupported=skip_unsupported,
            source=str(source),
        )
    except dbc.DbcImportError as error:
        return Result(ok=False, issues=error.issues, text=_issues_text(error.issues))
    destination.mkdir(parents=True, exist_ok=True)
    root = destination / schema.ROOT_FILE_NAME
    root.write_text(_document_text(document), encoding="utf-8")
    checked = validate(destination)
    checked.data["project"] = str(root)
    checked.data["notes"] = notes
    summary = _import_text(checked, f"imported {source.name} into {root}\n")
    checked.text = summary + "".join(f"note: {note}\n" for note in notes)
    return checked


def import_mavlink(
    source: Path,
    destination: Path,
    options: importers.Project,
    messages: list[str] | None = None,
) -> Result:
    """Import a MAVLink XML dialect (with the files it includes) as a project in `destination`."""
    if destination.exists() and any(destination.iterdir()):
        message = f"{destination} is not empty"
        raise ServiceError(message)
    try:
        document, files, notes = mavlink_xml.to_project(
            mavlink_xml.parse(source), options, messages
        )
    except mavlink_xml.MavlinkImportError as error:
        return Result(ok=False, issues=error.issues, text=_issues_text(error.issues))
    destination.mkdir(parents=True, exist_ok=True)
    root = destination / schema.ROOT_FILE_NAME
    root.write_text(_document_text(document), encoding="utf-8")
    for relative, text in files.items():
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    checked = validate(destination)
    checked.data["project"] = str(root)
    checked.data["messages"] = len(document["messages"])
    checked.data["notes"] = notes
    count = len(document["messages"])
    done = f"imported {count} messages of {source.name} into {root}\n"
    summary = _import_text(checked, done)
    checked.text = summary + "".join(f"note: {note}\n" for note in notes)
    return checked


# --- traceability -------------------------------------------------------------------------------


def trace_report(
    location: Path, export: str = "markdown", node: str | None = None, language: str = "cpp"
) -> Result:
    """Trace every model element to its source line, generated symbol and tests.

    With `node` the trace is that of the unit's view. `language` (`cpp` or `c`) is that of the
    generated code; the unit's own `language` wins, as for `generate_code`.
    """
    project, issues = _load_valid(location)
    if project is None:
        return Result(ok=False, issues=issues, text=_issues_text(issues))
    content_hash = bundle.build_bundle(location)["bundle"]["content_hash"]
    content_hash = _unit_hash(project, content_hash, node)
    language = _code_language(project, node, language)
    project = _unit(project, node)
    plugins = load_plugins(find_plugins(location))
    try:
        traced = trace.report(project, content_hash, plugins, language)
    except CGenerationError as error:
        return Result(ok=False, issues=issues, text=f"{error}\n")
    if export == "csv":
        text = trace.to_csv(traced.rows)
    else:
        text = trace.to_markdown(traced.rows, project, content_hash, traced.llrs, language)
    data = {
        "content_hash": content_hash,
        "rows": [asdict(row) for row in traced.rows],
        "llrs": [asdict(row) for row in traced.llrs],
    }
    return Result(ok=True, issues=issues, data=data, text=text)


# --- lifecycle documents ------------------------------------------------------------------------


def _directory(location: Path) -> Path:
    return location if location.is_dir() else location.parent


@dataclass(frozen=True)
class DocsOptions:
    """Choices of `lifecycle_docs` beyond strict mode and results.

    `export` lists extra formats (`reqif` writes `llr.reqifz`; the CSV files are always written).
    `source_url` is a permalink template with `{commit}`, `{path}` and `{line}`; it needs a clean
    working copy unless `allow_dirty` is set. `language` (`cpp` or `c`) is that of the generated
    code the documents describe; the own `language` of a unit (`node`) wins.
    """

    export: tuple[str, ...] = ()
    source_url: str | None = None
    allow_dirty: bool = False
    since: str | None = None
    rule_findings: tuple[Path, ...] = ()
    node: str | None = None
    language: str = "cpp"


def _baseline(
    project: Project, directory: Path, context: lifecycle.DocsContext, *, dirty: bool
) -> tuple[tuple[str, str], ...]:
    """Identify the baseline: commit, requirement snapshot, number lock, tool versions."""
    rows: list[tuple[str, str]] = []
    commit = vcs.commit(directory)
    if commit is not None:
        rows.append(("Git commit", commit + (" (uncommitted changes)" if dirty else "")))
    source = project.requirements_source
    if source:
        origin = f"{source.get('tool')} baseline {source.get('baseline')}"
        digest = source.get("sha256", "")[:16]
        detail = f"{origin} ({source.get('file')}, sha256 {digest})"
        rows.append(("High-level requirements", detail))
    lock = directory / llr_ids.LOCK_FILE
    if lock.exists():
        rows.append(("Requirement numbers", f"{lock.name} sha256 {_sha256(lock)[:16]}"))
    rows.append(("WireForge", versioning.TOOL_VERSION))
    if context.language == "c":
        rows.append(("Generated code", "C99"))
    rows.append(("Runtime", runtime_reqs.version(resources.runtime_include())))
    if context.results is not None:
        chain = context.results.toolchain
        rows.append(
            (
                "Compiler",
                f"{chain.get('cxx_compiler_id', '?')} {chain.get('cxx_compiler_version', '')}",
            )
        )
    return tuple(rows)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _links(directory: Path, options: DocsOptions) -> lifecycle.SourceLinks | None:
    if options.source_url is None:
        return None
    repository, commit = vcs.root(directory), vcs.commit(directory)
    if repository is None or commit is None:
        message = "permalinks need the project to be in a git repository"
        raise ServiceError(message)
    if vcs.dirty(directory) and not options.allow_dirty:
        message = "uncommitted changes; permalinks would not match (--allow-dirty to go on)"
        raise ServiceError(message)
    return lifecycle.SourceLinks(options.source_url, commit, repository)


def _lifecycle(
    location: Path,
    *,
    strict: bool,
    results_dir: Path | None = None,
    options: DocsOptions | None = None,
) -> tuple[Result, dict[str, str], lifecycle.DocsContext | None]:
    options = options or DocsOptions()
    project, issues = _load_valid(location)
    if project is None:
        return Result(ok=False, issues=issues, text=_issues_text(issues)), {}, None
    content_hash = bundle.build_bundle(location)["bundle"]["content_hash"]
    whole = project
    content_hash = _unit_hash(whole, content_hash, options.node)
    project = _unit(whole, options.node)
    if options.node is not None and options.since:
        message = "--since compares the whole project; leave out --node"
        raise ServiceError(message)
    language = _code_language(whole, options.node, options.language)
    if language == "c" and results_dir is not None:
        message = "the results of a test run can only be read for C++ code, not for C"
        raise ServiceError(message)
    plugins = load_plugins(find_plugins(location))
    try:
        context = lifecycle.context(project, content_hash, plugins, language)
    except CGenerationError as error:
        return Result(ok=False, issues=issues, text=f"{error}\n"), {}, None
    directory = _directory(location)
    try:
        context = dataclasses.replace(
            context,
            results=test_results.load(results_dir) if results_dir is not None else None,
            deviations=tuple(test_results.load_deviations(directory)),
        )
        if options.rule_findings:
            inside, outside = rule_checkers.load(list(options.rule_findings), language)
            context = dataclasses.replace(
                context,
                rule_findings=tuple(inside),
                rules_provided=True,
                outside_scope=outside,
            )
    except test_results.ResultsError as error:
        raise ServiceError(str(error)) from error
    links = _links(directory, options)
    baseline = _baseline(project, directory, context, dirty=vcs.dirty(directory))
    context = dataclasses.replace(context, links=links, baseline=baseline)
    files = lifecycle.render(context)
    if options.node is not None:
        files["unit_icd.md"] = system_docs.unit_icd(whole, options.node, content_hash)
    elif whole.nodes:
        files["system_icd.md"] = system_docs.system_icd(whole, content_hash)
    findings = lifecycle.strict_findings(context)
    found = [
        Issue(project.source.file, None, item.pointer, f"[{item.rule}] {item.message}")
        for item in findings
    ]
    data = {
        "files": sorted(files),
        "strict": [{"rule": item.rule, "message": item.message} for item in findings],
        "summary": lifecycle.summary(context),
    }
    ok = not (strict and findings)
    result = Result(ok=ok, issues=[*issues, *found] if strict else issues, data=data)
    return result, files, context


def lifecycle_docs(
    location: Path,
    output: Path,
    *,
    strict: bool = False,
    results: Path | None = None,
    options: DocsOptions | None = None,
) -> Result:
    """Write the requirements, design, test and traceability documents to `output`.

    Only files with the names of the documents are written; other files are left alone. With
    `strict` the result fails when a review would reject the model (rules DS-1 to DS-4). With
    `results` (the build directory of a test run) the documents include the test results,
    coverage, stack use and toolchain, and strict also applies rules DS-5 to DS-7. `options`
    adds export formats and permalinks.
    """
    result, files, context = _lifecycle(
        location, strict=strict, results_dir=results, options=options
    )
    if not files or context is None:
        return result
    output.mkdir(parents=True, exist_ok=True)
    for name, text in files.items():
        (output / name).write_text(text, encoding="utf-8", newline="\n")
    exported = _export(context, output, _directory(location), options or DocsOptions())
    if options and options.since:
        exported += _impact(location, output, context, options.since)
    lines = [f"wrote {len(files) + len(exported)} documents to {output}\n"]
    lines += [f"{item.message}\n" for item in result.issues if "[DS-" in item.message]
    result.text = "".join(lines)
    result.data["files"] = sorted([*result.data["files"], *exported])
    return result


def _impact(
    location: Path, output: Path, context: lifecycle.DocsContext, revision: str
) -> list[str]:
    """Write impact.md and impact.csv: what changed since the revision."""
    plugins = load_plugins(find_plugins(location))
    language = context.language
    new = impact.side(context.project, context.content_hash, plugins, language)
    with _checkout_revision(location, revision) as old_directory:
        old_project, issues = _load_valid(old_directory)
        if old_project is None:
            message = f"the project at {revision} is not valid:\n{_issues_text(issues)}"
            raise ServiceError(message)
        old_hash = bundle.build_bundle(old_directory)["bundle"]["content_hash"]
        old_plugins = load_plugins(find_plugins(old_directory))
        try:
            old = impact.side(old_project, old_hash, old_plugins, language)
        except CGenerationError as error:
            message = f"no C code of the project at {revision}: {error}"
            raise ServiceError(message) from error
        compared = compatibility(old_directory, _directory(location))
    report = impact.compare(
        old, new, labels=(revision, "working copy"), compatibility=compared.text
    )
    (output / "impact.md").write_text(impact.to_markdown(report), encoding="utf-8", newline="\n")
    (output / "impact.csv").write_text(impact.to_csv(report), encoding="utf-8", newline="\n")
    return ["impact.csv", "impact.md"]


def _export(
    context: lifecycle.DocsContext, output: Path, directory: Path, options: DocsOptions
) -> list[str]:
    """Write the extra export formats and return their file names."""
    names: list[str] = []
    for kind in options.export:
        if kind == "reqif":
            reqif.write_llrs(output / "llr.reqifz", context, directory)
            names.append("llr.reqifz")
        elif kind != "csv":
            message = f"unknown export format {kind!r}; choose csv or reqif"
            raise ServiceError(message)
    return names


def runtime_docs(output: Path, *, strict: bool = False, results: Path | None = None) -> Result:
    """Write the dossier of the runtime library (requirements, design, tests, traceability).

    `results` is the build directory of the repository's own coverage build.
    """
    try:
        context = lifecycle_runtime.context(build_dir=results)
    except ValueError as error:
        raise ServiceError(str(error)) from error
    files = lifecycle_runtime.render(context)
    findings = lifecycle_runtime.strict_findings(context)
    output.mkdir(parents=True, exist_ok=True)
    for name, text in files.items():
        (output / name).write_text(text, encoding="utf-8", newline="\n")
    data = {
        "files": sorted(files),
        "strict": [{"rule": item.rule, "message": item.message} for item in findings],
    }
    lines = [f"wrote {len(files)} documents to {output}\n"]
    lines += [f"[{item.rule}] {item.message}\n" for item in findings]
    return Result(ok=not (strict and findings), data=data, text="".join(lines))


def lifecycle_archive(
    location: Path, *, strict: bool = False, node: str | None = None, language: str = "cpp"
) -> tuple[Result, bytes]:
    """Return the documents of a project (or of one unit) as a zip; empty when it is invalid."""
    result, files, _ = _lifecycle(
        location, strict=strict, options=DocsOptions(node=node, language=language)
    )
    if not files:
        return result, b""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, text in sorted(files.items()):
            archive.writestr(zipfile.ZipInfo(name, (1980, 1, 1, 0, 0, 0)), text)
    return result, buffer.getvalue()


# --- requirements -------------------------------------------------------------------------------


def _write_lock(location: Path, ids: IdMap) -> Path:
    path = _directory(location) / llr_ids.LOCK_FILE
    path.write_text(llr_ids.dump(ids), encoding="utf-8", newline="\n")
    return path


def requirements_lock(location: Path, text: str | None = None) -> Result:
    """Write `llr_ids.lock`, which numbers the low-level requirements of a valid project.

    New requirements get the next numbers, requirements that are gone move to `retired`, and a
    number is never changed or given again. `text` sets the id format of a new lock file.
    """
    project, issues = _load_valid(location)
    if project is None:
        return Result(ok=False, issues=issues, text=_issues_text(issues))
    keys = [item.key for item in llr.derive(project)]
    current = project.llr_ids
    updated = llr_ids.assign(keys, current, text=text or llr_ids.DEFAULT_FORMAT)
    before = set(current.ids) if current else set()
    added = [key for key in updated.ids if key not in before]
    retired = [key for key in before if key not in updated.ids]
    path = _write_lock(location, updated)
    data = {"file": str(path), "added": len(added), "retired": len(retired), "total": len(keys)}
    text_out = f"{path}: {len(added)} numbered, {len(retired)} retired, {len(keys)} in total\n"
    return Result(ok=True, issues=issues, data=data, text=text_out)


def requirements_rename_key(location: Path, old: str, new: str) -> Result:
    """Keep the number of a requirement when its element is renamed (`old` key to `new` key)."""
    result = load_project(location)
    current = result.project.llr_ids if result.project is not None else None
    if current is None:
        message = "the project has no llr_ids.lock; run `wireforge reqs-lock` first"
        raise ServiceError(message)
    try:
        updated = llr_ids.rename(current, old, new)
    except llr_ids.LockError as error:
        raise ServiceError(str(error)) from error
    path = _write_lock(location, updated)
    return Result(ok=True, data={"file": str(path)}, text=f"{old} -> {new}: {updated.ids[new]}\n")


def requirements_list(location: Path) -> Result:
    """List the low-level requirements with their displayed ids, kinds and parents."""
    project, issues = _load_valid(location)
    if project is None:
        return Result(ok=False, issues=issues, text=_issues_text(issues))
    rows = [
        {
            "id": llr.display_id(item.key, project.llr_ids),
            "key": item.key,
            "kind": item.kind,
            "parents": list(item.parents),
            "text": item.text,
        }
        for item in llr.derive(project)
    ]
    text = "".join(f"{row['id']}\t{row['key']}\n" for row in rows)
    return Result(ok=True, issues=issues, data={"requirements": rows}, text=text)


def _ensure_include(root: Path, pattern: str) -> bool:
    """Add `pattern` to the `include` list of the root file; return whether it changed."""
    document = fmt.load(root.read_text(encoding="utf-8"))
    if not isinstance(document, CommentedMap):
        return False
    includes = document.get("include")
    if includes is None:
        document["include"] = [pattern]
    elif pattern in includes:
        return False
    else:
        includes.insert(0, pattern)
    fmt.canonicalize(document)
    root.write_text(fmt.dump(document), encoding="utf-8", newline="\n")
    return True


def requirements_import(location: Path, file: Path, options: hlr_import.ImportOptions) -> Result:
    """Import the high-level requirements of a ReqIF or CSV file as a baseline snapshot.

    The snapshot is `requirements/hlr_snapshot.yaml`; the root file includes it. A snapshot that
    was edited by hand is not overwritten unless `options.force` is set.
    """
    root = _root(location)
    if not root.exists():
        message = f"{root}: no such project file"
        raise ServiceError(message)
    target = root.parent / hlr_import.SNAPSHOT
    try:
        tool, requirements = hlr_import.read(file, options)
        hlr_import.check(requirements)
    except test_results.ResultsError as error:
        raise ServiceError(str(error)) from error
    if target.exists() and not options.force:
        existing = to_plain(schema.load_yaml(target))
        found = existing if isinstance(existing, dict) else {}
        source = found.get("requirements_source") or {}
        now = hlr_import.content_hash(found.get("requirements") or {})
        if source.get("content_sha256") != now:
            message = f"{target}: modified by hand or not a snapshot; import again with --force"
            raise ServiceError(message)
    document = hlr_import.snapshot(file, tool, requirements, options.baseline)
    yaml = YAML(typ="rt")
    yaml.default_flow_style = False
    buffer = io.StringIO()
    yaml.dump(document, buffer)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(fmt.format_text(buffer.getvalue()), encoding="utf-8", newline="\n")
    included = _ensure_include(root, hlr_import.INCLUDE)
    checked = validate(location)
    data = {"file": str(target), "requirements": len(requirements), "tool": tool}
    text = f"imported {len(requirements)} requirements of {options.baseline} into {target}\n"
    return Result(
        ok=checked.ok, issues=checked.issues, data={**data, "include": included}, text=text
    )
