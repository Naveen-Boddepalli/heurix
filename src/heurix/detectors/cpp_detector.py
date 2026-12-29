"""
C / C++ Ecosystem Detector.
"""

from __future__ import annotations

import posixpath
import re
from collections.abc import Sequence

from heurix.core.context import LanguageContext, MonorepoPackage, ProjectContext
from heurix.core.indexer import RepoIndexer
from heurix.core.monorepo import NON_PACKAGE_DIRS, discover_monorepo_topology
from heurix.detectors.base import BaseDetector

_PYTHON_EXTENSION_RE = re.compile(r"\bext_modules\b|\bExtension\s*\(")
_STRICT_ROOT_INDICATORS = ("CMakeLists.txt", "conanfile.txt", "conanfile.py", "vcpkg.json")
_CPP_SOURCE_PATTERNS = ("*.cpp", "*.cc", "*.cxx", "*.hpp", "*.hxx", "*.c", "*.h")


def _join(base_dir: str, fname: str) -> str:
    return fname if base_dir == "." else f"{base_dir}/{fname}"


def _has_root_sources(indexer: RepoIndexer, cpp_sub_dirs: Sequence[str]) -> bool:
    # C files beside Go files are cgo helpers, which `go build` compiles.
    go_dirs = {posixpath.dirname(path) for path in indexer.find_files("*.go")}
    for pat in _CPP_SOURCE_PATTERNS:
        for src_file in indexer.find_files(pat):
            if posixpath.dirname(src_file) in go_dirs:
                continue
            if any(src_file == d or src_file.startswith(f"{d}/") for d in cpp_sub_dirs):
                continue
            top = src_file.split("/", 1)[0].lower() if "/" in src_file else ""
            if cpp_sub_dirs and top and top in NON_PACKAGE_DIRS:
                continue
            return True
    return False


def _has_root_cpp(indexer: RepoIndexer, cpp_sub_dirs: Sequence[str]) -> bool:
    """
    A root C/C++ project needs a build system the generated job can run. Source files alone
    (a test fixture such as tests/ext.c in a Python package) would give `cmake -S .` with no
    CMakeLists.txt, which fails.
    """
    if any(indexer.has_file(f) for f in _STRICT_ROOT_INDICATORS):
        return True
    if _PYTHON_EXTENSION_RE.search(indexer.read_text("setup.py") or ""):
        # The C code is a Python extension that `pip install` builds, and the Makefile holds
        # shortcuts (python-pillow/Pillow's `make test` runs pytest).
        return False
    return indexer.has_file("Makefile") and _has_root_sources(indexer, cpp_sub_dirs)


class CppDetector(BaseDetector):
    @property
    def name(self) -> str:
        return "C++"

    def detect(self, indexer: RepoIndexer) -> bool:
        if any(indexer.has_file(f) for f in _STRICT_ROOT_INDICATORS):
            return True
        if discover_monorepo_topology(indexer).packages_by_lang.get("cpp"):
            return True
        return any(bool(indexer.find_files(pat)) for pat in ("*.cpp", "*.cc", "*.hpp", "*.c", "*.h"))

    def _analyze_cpp_dir(
        self,
        indexer: RepoIndexer,
        context: ProjectContext,
        base_dir: str,
        *,
        add_language_ctx: bool = True,
        add_monorepo_pkg: bool = False,
        is_workspace_root: bool | None = None,
    ) -> LanguageContext:
        scope_label = f" in {base_dir}" if base_dir != "." else ""
        package_manager = "cmake"
        install_cmd = ""
        build_cmd = "cmake -B build -S . && cmake --build build"
        test_cmd = "ctest --test-dir build --output-on-failure"
        runtime_version = "latest"
        version_source = "system"

        cmake_path = _join(base_dir, "CMakeLists.txt")
        if indexer.has_file(_join(base_dir, "conanfile.txt")) or indexer.has_file(_join(base_dir, "conanfile.py")):
            package_manager = "conan"
            install_cmd = "conan install . --output-folder=build --build=missing"
            context.add_explain(f"Detected Package Manager{scope_label}: Conan")
        elif indexer.has_file(_join(base_dir, "vcpkg.json")):
            package_manager = "vcpkg"
            install_cmd = "vcpkg install"
            context.add_explain(f"Detected Package Manager{scope_label}: vcpkg")
        elif indexer.has_file(cmake_path):
            package_manager = "cmake"
            install_cmd = "cmake -B build -S . -DCMAKE_EXPORT_COMPILE_COMMANDS=ON"
            build_cmd = "cmake -B build -S . -DCMAKE_EXPORT_COMPILE_COMMANDS=ON && cmake --build build"
            context.add_explain(f"Detected Build Tool{scope_label}: CMake (via {cmake_path})")
        elif indexer.has_file(_join(base_dir, "Makefile")):
            package_manager = "make"
            install_cmd = ""
            build_cmd = "make"
            test_cmd = "make test"
            context.add_explain(f"Detected Build Tool{scope_label}: Make (via {_join(base_dir, 'Makefile')})")

        if indexer.has_file(cmake_path):
            content = indexer.read_text(cmake_path) or ""
            std_match = re.search(r"set\s*\(\s*CMAKE_CXX_STANDARD\s+(\d+)\s*\)", content, re.IGNORECASE)
            if std_match:
                runtime_version = f"c++{std_match.group(1)}"
                version_source = "CMakeLists.txt"

        lint_cmd: str | None = None
        clang_tidy_path = _join(base_dir, ".clang-tidy")
        if indexer.has_file(clang_tidy_path):
            if indexer.has_file(cmake_path):
                # run-clang-tidy lints every file in build/compile_commands.json; plain
                # `clang-tidy -p build` exits with "no input files specified".
                lint_cmd = "run-clang-tidy -p build"
                export_flag = "-DCMAKE_EXPORT_COMPILE_COMMANDS=ON"
                if export_flag not in build_cmd:
                    build_cmd = build_cmd.replace("cmake -B build -S .", f"cmake -B build -S . {export_flag}", 1)
                context.add_explain(f"Detected Linter{scope_label}: clang-tidy (via {clang_tidy_path})")
            else:
                context.add_explain(
                    f"Skipping clang-tidy{scope_label}: {clang_tidy_path} found, but without CMakeLists.txt "
                    "there is no compile_commands.json for it to read"
                )

        final_install = install_cmd or "echo 'No package manager'"
        lang_ctx = LanguageContext(
            language="cpp",
            runtime_version=runtime_version,
            version_source=version_source,
            package_manager=package_manager,
            install_cmd=final_install,
            build_cmd=build_cmd,
            test_cmd=test_cmd,
            lint_cmd=lint_cmd,
            working_dir=base_dir,
            confidence=0.90,
            is_workspace_root=is_workspace_root,
        )

        if add_language_ctx:
            context.languages.append(lang_ctx)

        if add_monorepo_pkg:
            context.monorepo_packages.append(
                MonorepoPackage(
                    name=base_dir,
                    path=base_dir,
                    language="cpp",
                    package_manager=package_manager,
                    runtime_version=runtime_version,
                    version_source=version_source,
                    install_cmd=final_install,
                    build_cmd=build_cmd,
                    test_cmd=test_cmd,
                    lint_cmd=lint_cmd,
                )
            )

        return lang_ctx

    def analyze(self, indexer: RepoIndexer, context: ProjectContext) -> None:
        context.add_explain("Analyzing C / C++ ecosystem...")

        topo = discover_monorepo_topology(indexer)
        cpp_sub_dirs = topo.packages_by_lang.get("cpp", [])
        if topo.is_monorepo:
            context.is_monorepo = True

        if _has_root_cpp(indexer, cpp_sub_dirs):
            self._analyze_cpp_dir(
                indexer,
                context,
                ".",
                add_language_ctx=True,
                add_monorepo_pkg=False,
                is_workspace_root=False,
            )
            for sub_dir in cpp_sub_dirs:
                self._analyze_cpp_dir(
                    indexer,
                    context,
                    sub_dir,
                    add_language_ctx=False,
                    add_monorepo_pkg=True,
                )
        else:
            if not cpp_sub_dirs and _has_root_sources(indexer, cpp_sub_dirs):
                context.add_explain(
                    "Found C/C++ source files but no CMakeLists.txt, Makefile, Conan or vcpkg manifest at the "
                    "repository root; skipping the C/C++ job"
                )
            for idx, sub_dir in enumerate(cpp_sub_dirs):
                self._analyze_cpp_dir(
                    indexer,
                    context,
                    sub_dir,
                    add_language_ctx=(idx == 0),
                    add_monorepo_pkg=True,
                    is_workspace_root=None,
                )
