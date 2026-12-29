"""Load the C translation units and find code used by the executables."""

from __future__ import annotations

import json
import shlex
import shutil
import subprocess
from collections import defaultdict
from ctypes import c_longlong, c_void_p
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from clang import cindex
from clang.cindex import (
    Cursor,
    CursorKind,
    Diagnostic,
    Index,
    LinkageKind,
    TranslationUnit,
    TranslationUnitLoadError,
)

ALLOCATORS = {
    "malloc",
    "calloc",
    "aligned_alloc",
    "strdup",
    "strndup",
    "realloc",
    "reallocarray",
}


class AnalysisError(Exception):
    """The project could not be analyzed completely."""


@dataclass(frozen=True, order=True)
class Location:
    file: str
    line: int
    column: int
    function: str


@dataclass(frozen=True, order=True)
class Evidence:
    location: Location
    detail: str


@dataclass
class Project:
    root: Path
    units: int
    functions: list[Cursor]
    globals: list[Cursor]

    def location(self, node: Cursor, function: Cursor) -> Location:
        loc = node.location
        path = _source_path(loc.file).relative_to(self.root, walk_up=True)
        return Location(str(path), loc.line, loc.column, function.spelling)


def _source_path(file: cindex.File) -> Path:
    # Clang resolves relative include paths in the compilation command's
    # working directory, which can differ between translation units.
    real_path = cindex.conf.lib.clang_File_tryGetRealPathName
    real_path.restype = cindex._CXString
    real_path.errcheck = cindex._CXString.from_result
    path = real_path(file)
    return Path(path) if path else Path(file.name).resolve()


def symbol(node: Cursor) -> str:
    """Identify shared declarations while keeping private definitions separate."""
    usr = node.get_usr()
    if node.kind == CursorKind.FIELD_DECL:
        # Separate records can share a field USR. Match only declarations
        # from the same file, regardless of how each caller includes it.
        loc = node.location
        return f"{_source_path(loc.file)}:{loc.offset}:{usr}"
    if node.linkage == LinkageKind.INTERNAL:
        return f"{node.translation_unit.spelling}:{usr}"
    return usr


# The Python bindings lack these libclang 18 accessors. Reading operators from
# the syntax tree also handles operators produced by macro expansion.
def operator(node: Cursor) -> str:
    kind = "Unary" if node.kind == CursorKind.UNARY_OPERATOR else "Binary"
    lib = cindex.conf.lib
    opcode = getattr(lib, f"clang_getCursor{kind}OperatorKind")(node)
    spelling = getattr(lib, f"clang_get{kind}OperatorKindSpelling")
    spelling.restype = cindex._CXString
    spelling.errcheck = cindex._CXString.from_result
    return spelling(opcode)


def integer_constant(expr: Cursor) -> int | None:
    # The Python bindings omit clang's evaluator. Use it for integer
    # constants, including macro expansions without available tokens.
    lib = cindex.conf.lib
    lib.clang_Cursor_Evaluate.restype = c_void_p
    result = c_void_p(lib.clang_Cursor_Evaluate(expr))
    if not result:
        return None
    try:
        if lib.clang_EvalResult_getKind(result) == 1:  # CXEval_Int
            lib.clang_EvalResult_getAsLongLong.restype = c_longlong
            return lib.clang_EvalResult_getAsLongLong(result)
        return None
    finally:
        lib.clang_EvalResult_dispose.restype = None
        lib.clang_EvalResult_dispose(result)


def unwrap(node: Cursor) -> Cursor:
    while node.kind in (
        CursorKind.UNEXPOSED_EXPR,
        CursorKind.PAREN_EXPR,
        CursorKind.CSTYLE_CAST_EXPR,
    ):
        children = list(node.get_children())
        if not children:
            break
        node = children[-1]
    return node


def _reachable(units: list[TranslationUnit]) -> tuple[list[Cursor], list[Cursor]]:
    # Follow references rather than just calls so callbacks, including
    # callbacks stored in global tables, are visited before their users.
    definitions: dict[str, list[Cursor]] = defaultdict(list)
    roots = []
    for unit in units:
        for node in unit.cursor.get_children():
            if node.kind not in (CursorKind.FUNCTION_DECL, CursorKind.VAR_DECL):
                continue
            if node.location.is_in_system_header or not node.is_definition():
                continue
            definitions[symbol(node)].append(node)
            if node.kind == CursorKind.FUNCTION_DECL and node.spelling == "main":
                roots.append(node)
    if not roots:
        raise AnalysisError("No C executable entry point found")

    seen: set[Cursor] = set()
    functions: list[Cursor] = []
    globals_: list[Cursor] = []

    def visit(node: Cursor) -> None:
        if node in seen:
            return
        seen.add(node)
        for sub in node.walk_preorder():
            if sub.kind != CursorKind.DECL_REF_EXPR:
                continue
            ref = sub.referenced
            if ref and ref.linkage != LinkageKind.NO_LINKAGE:
                for definition in definitions.get(symbol(ref), ()):
                    visit(definition)
        if node.kind == CursorKind.FUNCTION_DECL:
            functions.append(node)
        else:
            globals_.append(node)

    for root in roots:
        visit(root)
    return functions, globals_


def _parse(
    index: Index, entry: dict, directory: Path, resource: str
) -> TranslationUnit:
    cwd = (directory / entry["directory"]).resolve()
    source = (cwd / entry["file"]).resolve()
    if not cwd.is_dir() or not source.is_file():
        raise AnalysisError(f"Missing compilation directory or C source for {source}")
    argv = entry.get("arguments")
    if argv is None:
        argv = shlex.split(entry["command"])
    if (
        not isinstance(argv, list)
        or not argv
        or not all(isinstance(a, str) for a in argv)
    ):
        raise AnalysisError(f"Invalid compiler arguments for {source}")

    # Preserve each command's defines, includes, dialect and target. libclang
    # takes the input filename separately and must not emit compiler outputs.
    args = [f"-working-directory={cwd}"]
    it = iter(argv[1:])
    for arg in it:
        if arg in ("-o", "-MF", "-MT", "-MQ"):
            next(it, None)
        elif arg not in ("-c", "-MMD", "-MD") and (
            arg.startswith("-") or (cwd / arg).resolve() != source
        ):
            args.append(arg)
    if resource and not any(a.startswith("-resource-dir") for a in args):
        args.append(f"-resource-dir={resource}")

    unit = index.parse(str(source), args=args)
    errors = [d for d in unit.diagnostics if d.severity >= Diagnostic.Error]
    if errors and all("parameter of 'main'" in d.spelling for d in errors):
        # Some C compilers accept non-standard signatures for main. Keep all
        # other diagnostics fatal rather than analyzing a partial syntax tree.
        unit = index.parse(str(source), args=[*args, "-ffreestanding"])
        errors = [d for d in unit.diagnostics if d.severity >= Diagnostic.Error]
    if errors:
        raise AnalysisError(f"{source}: " + "\n".join(map(str, errors)))
    return unit


def _load(root: Path, database: Path) -> Project:
    entries = json.loads(database.read_bytes())
    if not isinstance(entries, list) or not entries:
        raise AnalysisError(f"Expected a nonempty compilation database in {database}")
    # The bundled libclang does not ship builtin headers such as stddef.h.
    resource = ""
    if clang := shutil.which("clang"):
        resource = subprocess.check_output(
            [clang, "-print-resource-dir"], text=True
        ).strip()
    index = Index.create()
    units = [_parse(index, entry, database.parent, resource) for entry in entries]
    return Project(root, len(units), *_reachable(units))


def load_project(project: Path, compile_commands: Path | None = None) -> Project:
    root = project.resolve()
    if not root.is_dir():
        raise AnalysisError(f"Expected a project directory at {root}")
    try:
        if compile_commands is not None:
            return _load(root, compile_commands.resolve())
        with TemporaryDirectory(prefix="nontype-") as build:
            result = subprocess.run(
                [
                    "cmake",
                    "-S",
                    str(root),
                    "-B",
                    build,
                    "-DCMAKE_EXPORT_COMPILE_COMMANDS=ON",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            if result.returncode:
                raise AnalysisError(f"CMake configuration failed\n{result.stdout}")
            return _load(root, Path(build) / "compile_commands.json")
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        TranslationUnitLoadError,
        subprocess.CalledProcessError,
    ) as exc:
        raise AnalysisError(f"Cannot load {root}: {exc}") from exc
