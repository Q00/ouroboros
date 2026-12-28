"""Bounded deterministic discovery for standard-library unittest projects."""

from __future__ import annotations

import ast
from collections.abc import Callable
import fnmatch
from importlib.machinery import all_suffixes
import os
from pathlib import Path
import re
from typing import Any, Literal

import structlog

from ouroboros.evaluation.mechanical_toml_writer import persist_mechanical_toml

_log = structlog.get_logger(__name__)
_DISCOVER = "python3 -m unittest discover -s tests"
_MAX_EXPLICIT_COMMAND = 16_384

_MAX_UNITTEST_DISCOVERY_ENTRIES = 512
_MAX_UNITTEST_DISCOVERY_DEPTH = 12
_UNITTEST_BASE_MUTATION = "__unittest_base_mutation__"


def manifest_free_unittest_proposal(working_dir: Path) -> dict[str, str] | None:
    """Return the safe Stage 1 command for a discoverable stdlib test suite.

    This follows the same importable-package boundary as ``unittest discover``:
    it checks ``tests/test*.py`` and recurses into subdirectories containing
    ``__init__.py``. Test files under non-package directories cause the
    proposal to fail closed, rather than silently omitting them. Symlinks are
    never followed. Walking non-package directories also consumes the shared
    entry and depth budgets, even when they contain no tests; exhaustion fails
    closed. A package with a custom ``load_tests`` hook owns its descendants
    and is not inspected; a module hook cannot prove its own tests run. Other
    discoverable modules can still establish a proposal, so this does not
    guarantee that custom loaders include every test. A filename alone
    is not enough: unittest exits successfully when discovery finds zero
    tests, so the source is parsed to confirm a real TestCase test method.
    """
    command = _unittest_command(working_dir, mode="discover")
    return {"test": command} if command else None


def _decline(path: Path, reason: str) -> None:
    _log.warning("detector.unittest_incomplete", path=str(path), reason=reason)


def _unittest_command(
    working_dir: Path, *, mode: Literal["discover", "detect", "refresh"]
) -> str | None:
    """Use explicit targets only when the entire mixed suite can be enumerated."""
    omitted: list[Path] = []
    blocker: Path | None = None
    tests_dir = working_dir / "tests"
    if tests_dir.is_symlink() or not tests_dir.is_dir():
        if mode == "refresh":
            _decline(tests_dir, "missing or symlinked tests directory")
        return None

    test_files: list[Path] = []
    pending: list[tuple[Path, int, bool]] = [(tests_dir, 0, True)]
    examined_entries = 0
    while pending:
        directory, depth, discoverable = pending.pop()
        try:
            with os.scandir(directory) as entries:
                children = []
                for entry in entries:
                    examined_entries += 1
                    if examined_entries > _MAX_UNITTEST_DISCOVERY_ENTRIES:
                        _decline(directory, "entry budget exceeded")
                        return None
                    children.append(entry)
        except OSError:
            _decline(directory, "directory unreadable")
            return None

        for entry in sorted(children, key=lambda child: child.name):
            path = Path(entry.path)
            try:
                if entry.is_symlink():
                    blocker = blocker or path
                    continue
                # Import precedence can select an extension before a .py file.
                if entry.name in {"__init__.py", "__init__.pyc"} or entry.name.endswith(
                    (".so", ".pyd")
                ):
                    blocker = blocker or path
                if entry.is_dir(follow_symlinks=False):
                    init_file = path / "__init__.py"
                    package = discoverable and not init_file.is_symlink() and init_file.is_file()
                    if package:
                        blocker = blocker or init_file
                    if package and not _package_uses_default_discovery(init_file):
                        continue
                    next_depth = depth + 1
                    if next_depth > _MAX_UNITTEST_DISCOVERY_DEPTH:
                        _decline(path, "depth budget exceeded")
                        return None
                    importable = package and path.name.isidentifier()
                    pending.append((path, next_depth, importable))
                elif entry.is_file(follow_symlinks=False) and fnmatch.fnmatchcase(
                    entry.name, "test*.py"
                ):
                    if not discoverable:
                        if mode == "discover":
                            return None
                        omitted.append(path)
                    elif path.stem.isidentifier():
                        test_files.append(path)
                    else:
                        blocker = blocker or path
            except OSError:
                _decline(path, "entry unreadable")
                return None

    if not omitted and mode != "refresh":
        return _DISCOVER if any(_has_test_case(path) for path in test_files) else None
    if blocker:
        _decline(blocker, "package, symlink or ambiguous module in mixed suite")
        return None
    if not test_files:
        _decline(omitted[0] if omitted else tests_dir, "no discoverable top-level test")
        return None
    return _explicit_command(working_dir, test_files + omitted)


def _has_test_case(path: Path) -> bool:
    try:
        # Honor source encoding declarations and UTF-8 BOMs.
        return _module_has_unittest_test(ast.parse(path.read_bytes()))
    except (OSError, UnicodeError, SyntaxError, RecursionError):
        return False


def _explicit_command(root: Path, files: list[Path]) -> str | None:
    # Explicit unittest paths are converted to dotted imports. Keep the project
    # root on sys.path but exclude PYTHONPATH and installed 'tests' packages.
    command = "python3 -E -S -m unittest -v"
    for candidate in [root / "unittest", *(root / ("unittest" + ext) for ext in all_suffixes())]:
        if candidate.exists() or candidate.is_symlink():
            _decline(candidate, "local unittest import is ambiguous")
            return None
    checked: set[Path] = set()
    for path in files:
        relative = path.relative_to(root)
        if not re.fullmatch(r"test[A-Za-z0-9_-]*[.]py", path.name):
            _decline(path, "unsupported test filename")
            return None
        for parent in relative.parents:
            if not parent.parts or parent in checked:
                break
            checked.add(parent)
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*(?: [A-Za-z0-9_]+)*", parent.name):
                _decline(path, "unsupported directory name")
                return None
            # A sibling module wins over a namespace directory of the same name.
            for suffix in all_suffixes():
                sibling = (root / parent).with_suffix(suffix)
                if sibling.exists() or sibling.is_symlink():
                    _decline(sibling, "module shadows test directory")
                    return None
        if not _has_test_case(path):
            _decline(path, "cannot establish a unittest case without a loader hook")
            return None
        name = relative.as_posix()
        command += f' "{name}"' if " " in name else " " + name
        if len(command) > _MAX_EXPLICIT_COMMAND:
            _decline(path, "explicit test command too long")
            return None
    return command


def resolve_unittest_suite(working_dir: Path) -> str | None:
    """Refresh the file selection when reading a detector-authored suite."""
    from ouroboros.evaluation.detector import _collect_manifests

    if _collect_manifests(working_dir):
        _decline(working_dir, "project now has a manifest, re-run detection")
        return None
    return _unittest_command(working_dir, mode="refresh")


def _package_uses_default_discovery(init_file: Path) -> bool:
    """A package load_tests hook replaces discovery of its descendants."""
    try:
        tree = ast.parse(init_file.read_bytes())
    except (OSError, UnicodeError, SyntaxError):
        return False
    return not _module_binds_load_tests(tree)


def _module_binds_load_tests(tree: ast.Module) -> bool:
    """Find loader hooks without importing the project modules."""
    return any("load_tests" in _module_scope_writes(statement) for statement in tree.body)


def _module_has_unittest_test(tree: ast.Module) -> bool:
    """Find a unittest test class while honoring statically visible module writes."""
    if _module_binds_load_tests(tree):
        # unittest hands the entire discovered suite to this arbitrary hook.
        # Visible TestCase methods do not prove the returned suite contains them.
        return False

    imported_testcase_names: set[str] = set()
    unittest_aliases: set[str] = set()
    local_testcase_classes: set[str] = set()
    local_test_methods: dict[str, set[str]] = {}

    for statement in tree.body:
        if isinstance(statement, ast.Import):
            writes = {alias.asname or alias.name.split(".")[0] for alias in statement.names}
            imported_testcase_names.difference_update(writes)
            unittest_aliases.difference_update(writes)
            local_testcase_classes.difference_update(writes)
            for name in writes:
                local_test_methods.pop(name, None)
            unittest_aliases.update(
                alias.asname or "unittest" for alias in statement.names if alias.name == "unittest"
            )
            continue

        if isinstance(statement, ast.ImportFrom):
            writes = {alias.asname or alias.name for alias in statement.names}
            imported_testcase_names.difference_update(writes)
            unittest_aliases.difference_update(writes)
            local_testcase_classes.difference_update(writes)
            for name in writes:
                local_test_methods.pop(name, None)
            if statement.module == "unittest" and statement.level == 0:
                imported_testcase_names.update(
                    alias.asname or alias.name
                    for alias in statement.names
                    if alias.name in {"TestCase", "IsolatedAsyncioTestCase"}
                )
            continue

        if isinstance(statement, ast.ClassDef):
            known_testcase = any(
                (isinstance(base, ast.Name) and base.id in imported_testcase_names)
                or (
                    isinstance(base, ast.Attribute)
                    and base.attr in {"TestCase", "IsolatedAsyncioTestCase"}
                    and isinstance(base.value, ast.Name)
                    and base.value.id in unittest_aliases
                )
                or (isinstance(base, ast.Name) and base.id in local_testcase_classes)
                for base in statement.bases
            )
            # Single local inheritance has a known namespace. For multiple or
            # opaque bases, count only methods defined by this class rather than
            # guessing Python's MRO or names supplied by external code.
            inherited_methods: set[str] = set()
            if len(statement.bases) == 1 and isinstance(statement.bases[0], ast.Name):
                inherited_methods = local_test_methods.get(statement.bases[0].id, set())
            method_names = _class_test_methods(statement, inherited_methods)
            imported_testcase_names.discard(statement.name)
            unittest_aliases.discard(statement.name)
            local_testcase_classes.discard(statement.name)
            local_test_methods.pop(statement.name, None)
            if known_testcase:
                local_testcase_classes.add(statement.name)
                local_test_methods[statement.name] = method_names
            continue

        if _module_scope_test_method_mutation(statement, local_testcase_classes):
            # The class still exists, but a module-level attribute write/delete
            # can remove its only discoverable method. Do not infer runtime
            # unittest discovery from a class namespace we have seen mutated.
            return False

        writes = _module_scope_writes(statement)
        if _UNITTEST_BASE_MUTATION in writes:
            unittest_aliases.clear()
        imported_testcase_names.difference_update(writes)
        unittest_aliases.difference_update(writes)
        local_testcase_classes.difference_update(writes)
        for name in writes:
            local_test_methods.pop(name, None)

    return any(local_test_methods.values())


def _module_scope_test_method_mutation(statement: ast.stmt, testcase_classes: set[str]) -> bool:
    """Detect direct module-scope writes/deletes to known test-class methods."""
    if not testcase_classes:
        return False

    class MutationCollector(ast.NodeVisitor):
        found = False

        def visit_Attribute(self, node: ast.Attribute) -> None:
            if (
                isinstance(node.ctx, (ast.Store, ast.Del))
                and node.attr.startswith("test")
                and isinstance(node.value, ast.Name)
                and node.value.id in testcase_classes
            ):
                self.found = True
            self.generic_visit(node)

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            return

        def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
            return

        def visit_ClassDef(self, node: ast.ClassDef) -> None:
            return

        def visit_Lambda(self, node: ast.Lambda) -> None:
            return

    collector = MutationCollector()
    collector.visit(statement)
    return collector.found


def _class_test_methods(node: ast.ClassDef, inherited_methods: set[str]) -> set[str]:
    """Known callable test names after inherited names and local shadowing."""
    if node.decorator_list:
        return set()

    method_names = inherited_methods.copy()
    for statement in node.body:
        if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)):
            method_names.discard(statement.name)
            if statement.name.startswith("test") and not any(
                isinstance(decorator, ast.Name)
                and decorator.id == "property"
                or isinstance(decorator, ast.Attribute)
                and decorator.attr == "property"
                for decorator in statement.decorator_list
            ):
                method_names.add(statement.name)
            continue
        writes = _module_scope_writes(statement)
        method_names.difference_update(name for name in writes if name.startswith("test"))
    return method_names


def _module_scope_writes(statement: ast.stmt) -> set[str]:
    """Find names written by a module statement without entering class/function bodies."""
    if isinstance(statement, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
        return {statement.name}

    class WriteCollector(ast.NodeVisitor):
        def __init__(self) -> None:
            self.names: set[str] = set()

        def visit_Name(self, node: ast.Name) -> None:
            if isinstance(node.ctx, (ast.Store, ast.Del)):
                self.names.add(node.id)

        def visit_Attribute(self, node: ast.Attribute) -> None:
            if isinstance(node.ctx, (ast.Store, ast.Del)) and node.attr in {
                "TestCase",
                "IsolatedAsyncioTestCase",
            }:
                self.names.add(_UNITTEST_BASE_MUTATION)
            self.generic_visit(node)

        def visit_Import(self, node: ast.Import) -> None:
            self.names.update(alias.asname or alias.name.split(".")[0] for alias in node.names)

        def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
            self.names.update(alias.asname or alias.name for alias in node.names)

        def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
            if node.name:
                self.names.add(node.name)
            self.generic_visit(node)

        def visit_MatchAs(self, node: ast.MatchAs) -> None:
            if node.name:
                self.names.add(node.name)
            self.generic_visit(node)

        def visit_MatchStar(self, node: ast.MatchStar) -> None:
            if node.name:
                self.names.add(node.name)
            self.generic_visit(node)

        def visit_MatchMapping(self, node: ast.MatchMapping) -> None:
            if node.rest:
                self.names.add(node.rest)
            self.generic_visit(node)

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            self.names.add(node.name)

        def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
            self.names.add(node.name)

        def visit_ClassDef(self, node: ast.ClassDef) -> None:
            self.names.add(node.name)

        def visit_Lambda(self, node: ast.Lambda) -> None:
            return

        def visit_comprehension(self, node: ast.comprehension) -> None:
            # Comprehension targets live in their own scope in supported Python.
            for expression in (node.iter, *node.ifs):
                self.visit(expression)

    collector = WriteCollector()
    collector.visit(statement)
    return collector.names


def persist_manifest_free_unittest(
    working_dir: Path,
    target: Path,
    validate_proposal: Callable[[Path, dict[str, str]], Any],
    persist_toml: Callable[[Path, Any], bool],
    log: Any,
) -> bool:
    """Discover, validate, and persist a manifest-free unittest command."""
    command = _unittest_command(working_dir, mode="detect")
    if command is None:
        log.info(
            "detector.skipped", reason="no_manifests_or_unittest", working_dir=str(working_dir)
        )
        return False
    validated = validate_proposal(working_dir, {"test": command})
    if validated.test is None:
        log.info(
            "detector.skipped", reason="unittest_command_invalid", working_dir=str(working_dir)
        )
        return False
    if command == _DISCOVER:
        return persist_toml(target, validated)
    # Persist the selection rule rather than freezing today's file list.
    return persist_mechanical_toml(
        target,
        validated,
        lambda _: "# auto-generated by ouroboros evaluate detector\nunittest_discovery = true\n",
        ("test",),
        log,
    )
