"""
Sandbox checks used by the patchwork-bot skill's sandbox.py: syntax, linters (flake8),
type checks (mypy) and pytest, run in an isolated Docker container.
"""

from __future__ import annotations

import ast
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

SANDBOX_RUNTIME = os.getenv("SANDBOX_RUNTIME", "docker").lower()
SANDBOX_DOCKER_IMAGE = os.getenv("SANDBOX_DOCKER_IMAGE", "patchwork-sandbox:latest")
PIP_CACHE_DIR = Path.home() / ".patchwork" / "pip-cache"
DOCKER_VENV_DIR = ".patchwork-venv"
DOCKER_VENV_PYTHON = f"/workspace/{DOCKER_VENV_DIR}/bin/python"
TEST_EXTRAS = ("dev", "test", "tests", "testing")
# Test plugins a conftest.py may import without the repo declaring them (e.g. ansible's runner
# injects pytest-mock). Allowlist only: a repo must never choose what we fetch from the index.
CONFTEST_PLUGINS = {
    "pytest_mock": "pytest-mock", "pytest_asyncio": "pytest-asyncio", "pytest_socket": "pytest-socket",
    "xdist": "pytest-xdist", "pytest_timeout": "pytest-timeout", "hypothesis": "hypothesis",
    "freezegun": "freezegun", "time_machine": "time-machine", "responses": "responses",
    "respx": "respx", "requests_mock": "requests-mock", "mock": "mock", "pytest_httpserver": "pytest-httpserver",
}

# Sandbox interpreter can target an older project-compatible Python without
# changing the interpreter running the Patchwork backend.
VENV_PYTHON = os.getenv("SANDBOX_PYTHON", sys.executable).strip() or sys.executable


SENSITIVE_ENV_KEYS = {
    "GITHUB_TOKEN", "GH_TOKEN", "GITHUB_PAT",
    "DATABASE_URL", "DB_URL", "DB_PASSWORD",
    "SECRET_KEY", "API_KEY", "AWS_SECRET_ACCESS_KEY",
    "AWS_ACCESS_KEY_ID", "OPENAI_API_KEY", "ANTHROPIC_API_KEY",
    "GEMINI_API_KEY",
}
SANDBOX_ENV_KEYS = {"VIRTUAL_ENV", "CONDA_PREFIX", "CONDA_DEFAULT_ENV"}

MAX_SANDBOX_MEMORY_MB = 512
MAX_SANDBOX_OUTPUT_BYTES = 1_000_000
SANDBOX_DEPENDENCY_TIMEOUT_SECONDS = 180
# Opt-in (client audits): build sdist-only packages in a separate code-free container.
SANDBOX_ALLOW_SOURCE_BUILDS = False




PACKAGE_SPEC_RE = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9_.-]*(?:\[[A-Za-z0-9_.-]+(?:,[A-Za-z0-9_.-]+)*\])?(?:[<>=!~]=?[A-Za-z0-9.*+!<>=~.-]+(?:,[<>=!~]=?[A-Za-z0-9.*+!<>=~.-]+)*)?$"
)


def _make_sandbox_env(cwd: Path, env_extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {}
    for k, v in os.environ.items():
        if k.upper() in SENSITIVE_ENV_KEYS or k.upper() in SANDBOX_ENV_KEYS:
            continue
        if any(pat in k.upper() for pat in ("TOKEN", "SECRET", "PASSWORD", "CREDENTIAL", "KEY")):
            continue
        env[k] = v
    env["PYTHONPATH"] = str(cwd)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if env_extra:
        env.update(env_extra)
    return env








def _run_cmd(
    cmd: list[str],
    cwd: Path,
    timeout: int = 30,
    env_extra: dict[str, str] | None = None,
    runtime: str | None = None,
    network: bool = False,
    pip_cache: Path | None = None,
) -> tuple[int, str, str, float]:
    """Execute command with timeout and return (exit_code, stdout, stderr, duration).

    In Docker mode `network=True` enables outbound network for that one run. It is only
    used for dependency installs, which run outside the repo: no repo paths on sys.path,
    no repo pip config. The wheel-only install uses a shared pip download cache that no
    repo code ever runs next to; the opt-in source-build step gets its own throwaway
    cache instead. Tests always run with the network off.
    """
    runtime = (runtime or SANDBOX_RUNTIME).lower()
    env = _make_sandbox_env(cwd, env_extra)

    if runtime not in {"process", "docker"}:
        return 1, "", f"Unsupported sandbox runtime: {runtime}", 0.0

    if runtime == "docker":
        # The host interpreter doesn't exist in the image; use the image's `python`.
        if cmd[0] == VENV_PYTHON:
            cmd = ["python", *cmd[1:]]
        if network:
            # pip's download/unpack temp files go on the host-backed cache volume: the
            # in-memory /tmp counts against the container's memory cap and is far too
            # small for projects with large wheels.
            pip_cache = pip_cache or PIP_CACHE_DIR
            (pip_cache / ".tmp").mkdir(parents=True, exist_ok=True)
            run_args = [
                "--network=bridge",
                "--tmpfs", "/tmp:rw,nosuid,size=256m",
                "-v", f"{pip_cache}:/pip-cache:rw",
                "-w", "/tmp",
                "-e", "HOME=/tmp",
                "-e", "PIP_CACHE_DIR=/pip-cache",
                "-e", "TMPDIR=/pip-cache/.tmp",
                "-e", "PIP_CONFIG_FILE=/dev/null",
            ]
        else:
            run_args = [
                "--network=none",
                "--tmpfs", "/tmp:rw,noexec,nosuid,size=64m",
                "-w", "/workspace",
                "-e", "HOME=/workspace",
                "-e", "PYTHONPATH=/workspace",
                # Like activating the venv: tests that shell out to `python3`/`python` must
                # get the interpreter with the project's deps, not the image's bare one.
                "-e", f"PATH=/workspace/{DOCKER_VENV_DIR}/bin:/usr/local/bin:/usr/local/sbin:/usr/sbin:/usr/bin:/sbin:/bin",
            ]
        full_cmd = [
            "docker", "run", "--rm",
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt", "no-new-privileges",
            "--pids-limit", "128",
            "--memory", f"{MAX_SANDBOX_MEMORY_MB}m",
            "--cpus", "1",
            "-v", f"{cwd.resolve()}:/workspace:rw",
            # Run as the host user who owns the mounted copy. Root with --cap-drop=ALL can't
            # bypass file permissions, so on Linux it couldn't write a mode-700 temp copy.
            *(["--user", f"{os.getuid()}:{os.getgid()}"] if hasattr(os, "getuid") else []),
            "-e", "PYTHONDONTWRITEBYTECODE=1",
            *run_args,
            SANDBOX_DOCKER_IMAGE,
            *cmd,
        ]
    else:
        full_cmd = cmd

    resource_prefix: list[str] = []
    if runtime == "process" and (sys.platform == "darwin" or sys.platform.startswith("linux")):
        mem_kb = MAX_SANDBOX_MEMORY_MB * 1024
        resource_prefix = ["bash", "-c",
            f"ulimit -v {mem_kb} 2>/dev/null; exec \"$@\"", "--"] if shutil.which("bash") else []

    full_cmd = resource_prefix + full_cmd if resource_prefix else full_cmd

    t0 = time.time()
    try:
        proc = subprocess.run(
            full_cmd,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
        )
        stdout = proc.stdout[:MAX_SANDBOX_OUTPUT_BYTES] if proc.stdout else ""
        stderr = proc.stderr[:MAX_SANDBOX_OUTPUT_BYTES] if proc.stderr else ""
        duration = round(time.time() - t0, 3)
        return proc.returncode, stdout, stderr, duration
    except subprocess.TimeoutExpired as e:
        duration = round(time.time() - t0, 3)
        return -1, "", f"Execution timed out after {timeout} seconds", duration
    except Exception as e:
        duration = round(time.time() - t0, 3)
        return 1, "", str(e), duration


def _check_syntax(sandbox_dir: Path, target_files: list[str], runtime: str) -> dict[str, Any]:
    """Compile changed python files with py_compile to detect syntax errors."""
    errors = []
    checked = []

    for rel_path in target_files:
        if not rel_path.endswith(".py"):
            continue
        file_path = sandbox_dir / rel_path
        if not file_path.exists():
            continue

        checked.append(rel_path)
        compile_path = rel_path if runtime == "docker" else str(file_path)
        code, out, err, _ = _run_cmd(
            [VENV_PYTHON, "-m", "py_compile", compile_path],
            cwd=sandbox_dir,
            timeout=10,
            runtime=runtime,
        )
        if code != 0:
            errors.append({
                "file": rel_path,
                "message": (err or out).strip(),
            })

    passed = len(errors) == 0
    return {
        "passed": passed,
        "checked_files": checked,
        "errors": errors,
        "summary": "All syntax checks passed" if passed else f"{len(errors)} syntax error(s) found",
    }


def _check_linters(sandbox_dir: Path, target_files: list[str], runtime: str) -> dict[str, Any]:
    """Run flake8 and ruff on modified files."""
    py_files = [f for f in target_files if f.endswith(".py") and (sandbox_dir / f).exists()]
    if not py_files:
        return {
            "passed": True,
            "tool": "flake8",
            "warnings_count": 0,
            "warnings": [],
            "summary": "No Python files to lint",
        }

    warnings = []
    # Run flake8 with standard relaxed parameters
    cmd = [
        VENV_PYTHON, "-m", "flake8",
        "--max-line-length=120",
        "--ignore=E501,W503,E203",
        *py_files
    ]
    code, out, err, _ = _run_cmd(cmd, cwd=sandbox_dir, timeout=15, runtime=runtime)

    if out.strip():
        for line in out.strip().split("\n"):
            line = line.strip()
            if not line:
                continue
            # Format: filename:line:col: code message
            parts = line.split(":", 3)
            if len(parts) >= 4:
                warnings.append({
                    "file": Path(parts[0].strip()).name,
                    "line": parts[1].strip(),
                    "col": parts[2].strip(),
                    "message": parts[3].strip(),
                })
            else:
                warnings.append({
                    "file": "general",
                    "line": "-",
                    "col": "-",
                    "message": line,
                })

    passed = len(warnings) == 0
    return {
        "passed": passed,
        "tool": "flake8",
        "warnings_count": len(warnings),
        "warnings": warnings[:20],  # cap at 20 warnings
        "summary": "0 lint violations" if passed else f"{len(warnings)} lint warning(s)",
    }


def _check_types(sandbox_dir: Path, target_files: list[str], runtime: str) -> dict[str, Any]:
    """Run mypy on modified files."""
    py_files = [f for f in target_files if f.endswith(".py") and (sandbox_dir / f).exists()]
    if not py_files:
        return {
            "passed": True,
            "tool": "mypy",
            "errors": [],
            "summary": "No Python files for type checking",
        }

    cmd = [
        VENV_PYTHON, "-m", "mypy",
        "--ignore-missing-imports",
        "--no-error-summary",
        "--hide-error-codes",
        *py_files
    ]
    code, out, err, _ = _run_cmd(cmd, cwd=sandbox_dir, timeout=20, runtime=runtime)

    type_errors = []
    if out.strip():
        for line in out.strip().split("\n"):
            line = line.strip()
            if "error:" in line.lower():
                type_errors.append(line)

    passed = len(type_errors) == 0
    return {
        "passed": passed,
        "tool": "mypy",
        "errors_count": len(type_errors),
        "errors": type_errors[:15],
        "summary": "Strict type check passed" if passed else f"{len(type_errors)} type issue(s) detected",
    }














def _install_with_source_builds(sandbox_dir: Path, specs: list[str]) -> tuple[int, str, str]:
    """Build wheels (sdists included) with network in a container that never sees the repo,
    then install them offline into the repo's venv. Only an empty wheelhouse and a throwaway
    pip cache are mounted for the build; the shared cache is never used."""
    with tempfile.TemporaryDirectory() as wheelhouse, tempfile.TemporaryDirectory() as build_cache:
        code, out, err, _ = _run_cmd(
            ["sh", "-c", 'exec python -I -m pip wheel --disable-pip-version-check -w /workspace "$@"', "sh", *specs],
            cwd=Path(wheelhouse),
            network=True,
            pip_cache=Path(build_cache),
            runtime="docker",
            timeout=SANDBOX_DEPENDENCY_TIMEOUT_SECONDS,
        )
        if code != 0:
            return code, out, err
        # The checkout is repo-controlled: a symlink here would redirect the copies to host paths.
        wheels = sandbox_dir / ".patchwork-wheels"
        if wheels.is_symlink() or wheels.is_file():
            wheels.unlink()
        elif wheels.exists():
            shutil.rmtree(wheels)
        wheels.mkdir()
        for wheel in Path(wheelhouse).glob("*.whl"):
            if wheel.is_file() and not wheel.is_symlink():  # the build container controls this dir
                shutil.copy2(wheel, wheels)
    script = (
        f'python -I -m venv /workspace/{DOCKER_VENV_DIR} && exec "$0" -I -m pip install '
        '--disable-pip-version-check --no-index --find-links /workspace/.patchwork-wheels "$@"'
    )
    code, out, err, _ = _run_cmd(
        ["sh", "-c", script, DOCKER_VENV_PYTHON, *specs],
        cwd=sandbox_dir,
        runtime="docker",
        timeout=SANDBOX_DEPENDENCY_TIMEOUT_SECONDS,
    )
    return code, out, err


def _prepare_docker_test_environment(
    sandbox_dir: Path,
    pyproject: Path,
    requirement_files: list[Path],
    editable_projects: list[Path],
) -> tuple[str, str, str | None]:
    """Build the /workspace venv for the offline test run without running repo code online.

    The network run creates the venv and installs only prebuilt wheels (installing a
    wheel runs no package code), from requirement specs parsed here on the host. Local
    projects are then installed in a separate offline run with --no-deps --no-index, so
    their build scripts never get network access.

    ponytail: dependencies must be declared statically (requirements files or a PEP 621
    [project] table); setup.py-only, dynamic or Poetry-table deps are reported as a setup
    error, and packages that only ship sdists fail the wheel-only install unless SANDBOX_ALLOW_SOURCE_BUILDS
    is on (then they build in a separate repo-free container). Heavy installs
    can still hit the 512MB cap. Upgrade path: bake common deps into the image.
    """
    manager = "pip (docker, wheels only)"
    # Resolved paths throughout, so projects found via requirements lines compare equal.
    sandbox_dir = sandbox_dir.resolve()
    # Local projects to install offline, with the extras requested for each.
    projects: dict[Path, set[str]] = {
        project_dir.resolve(): set()
        for project_dir in editable_projects or (
            [sandbox_dir] if pyproject.is_file() and not requirement_files else []
        )
    }
    specs = ["pytest", *_conftest_plugin_specs(sandbox_dir)]
    seen: set[Path] = set()
    for requirement_file in requirement_files:
        specs += _wheel_requirements(requirement_file, sandbox_dir, seen, projects)
    for project_dir in list(projects):
        for member in _uv_workspace_members(project_dir, sandbox_dir):
            projects.setdefault(member, set())
    local_names = {_project_name(project_dir, sandbox_dir) for project_dir in projects} - {""}
    for project_dir, requested_extras in projects.items():
        project_specs = _static_project_requirements(project_dir, sandbox_dir, requested_extras, local_names)
        if project_specs is None:
            return DOCKER_VENV_PYTHON, manager, (
                f"{project_dir.relative_to(sandbox_dir).as_posix()}/pyproject.toml does not declare "
                "its dependencies statically; Docker mode installs only declared wheels and never "
                "runs a project's build scripts with network access."
            )
        specs += project_specs
    # A [project] root next to requirements files (deps often dynamic, read from those files, as in
    # ansible) is still a package the tests import: install it offline too, after its build backend.
    install_only: list[Path] = []
    root_data = _read_pyproject(sandbox_dir, sandbox_dir) if pyproject.is_file() else None
    if requirement_files and sandbox_dir not in projects and isinstance((root_data or {}).get("project"), dict):
        install_only.append(sandbox_dir)
        build_requires = root_data.get("build-system", {}).get("requires", ["setuptools>=40.8.0"])
        specs += [spec for spec in map(_wheel_spec, map(str, build_requires)) if spec]
    offline = [*projects, *install_only]

    # Repo code (linters, terminal check) already ran in this tree; never reuse a venv it planted.
    venv_dir = sandbox_dir / DOCKER_VENV_DIR
    if venv_dir.is_symlink() or venv_dir.is_file():
        venv_dir.unlink()
    elif venv_dir.exists():
        shutil.rmtree(venv_dir)

    if SANDBOX_ALLOW_SOURCE_BUILDS:
        manager = "pip (docker, source builds in a separate container)"
        code, out, err = _install_with_source_builds(sandbox_dir, list(dict.fromkeys(specs)))
    else:
        script = (
            f"python -I -m venv /workspace/{DOCKER_VENV_DIR} && exec \"$0\" -I -m pip install "
            "--disable-pip-version-check --only-binary=:all: \"$@\""
        )
        code, out, err, _ = _run_cmd(
            ["sh", "-c", script, DOCKER_VENV_PYTHON, *dict.fromkeys(specs)],
            cwd=sandbox_dir,
            timeout=SANDBOX_DEPENDENCY_TIMEOUT_SECONDS,
            runtime="docker",
            network=True,
        )
    if code == 0 and offline:
        editables = [
            arg
            for project_dir in offline
            for arg in ("-e", f"/workspace/{project_dir.relative_to(sandbox_dir).as_posix()}")
        ]
        code, out, err, _ = _run_cmd(
            [DOCKER_VENV_PYTHON, "-m", "pip", "install", "--disable-pip-version-check",
             "--no-deps", "--no-build-isolation", "--no-index", *editables],
            cwd=sandbox_dir,
            timeout=SANDBOX_DEPENDENCY_TIMEOUT_SECONDS,
            runtime="docker",
        )
        if code != 0 and set(offline) == {sandbox_dir}:
            # The repo root isn't an installable package (e.g. a flat collection of modules).
            # Its declared deps are already in the venv and the offline run puts /workspace on
            # PYTHONPATH, so the tests can still import it from source.
            logger.info("Repo root is not installable; running tests from source")
            return DOCKER_VENV_PYTHON, f"{manager}, run from source", None
    if code != 0:
        detail = (err or out or f"installer exited with status {code}").strip()
        logger.warning("Docker sandbox dependency installation failed")
        return DOCKER_VENV_PYTHON, manager, f"Dependency installation failed in the Docker sandbox:\n{detail[-3000:]}"
    logger.info("Docker sandbox dependencies installed")
    return DOCKER_VENV_PYTHON, manager, None


def _wheel_spec(requirement: str) -> str | None:
    """Return `name[extras]<specs>[; marker]` if the line is a plain index requirement.

    Editable, URL, path and option lines return None: they would make pip build repo
    code or talk to another index while the network is on.
    """
    spec, _, marker = requirement.partition(";")
    spec = spec.replace(" ", "")
    if not PACKAGE_SPEC_RE.fullmatch(spec):
        return None
    return f"{spec}; {marker.strip()}" if marker.strip() else spec


def _inside(path: Path, root: Path) -> Path | None:
    """Resolve `path` (following symlinks) and return it only if it stays inside `root`.

    Repo code has already run in the sandbox, so any file there may be a symlink to a
    host file; the host must never read through one.
    """
    resolved = path.resolve()
    return resolved if resolved.is_relative_to(root.resolve()) else None


def _wheel_requirements(
    requirement_file: Path,
    root: Path,
    seen: set[Path],
    projects: dict[Path, set[str]],
) -> list[str]:
    """Plain requirement specs from a requirements file, following `-r` includes inside the repo.

    Local project lines (`-e .[test]`, `./pkg`) are added to `projects` with their extras,
    to be installed offline; other non-index lines are dropped.
    """
    requirement_file = _inside(requirement_file, root)
    if requirement_file is None or requirement_file in seen or not requirement_file.is_file():
        return []
    seen.add(requirement_file)
    specs: list[str] = []
    text = requirement_file.read_text(encoding="utf-8", errors="replace").replace("\\\n", " ")
    for raw in text.splitlines():
        line = raw.split(" #")[0].split(" --hash")[0].strip()
        if not line or line.startswith("#"):
            continue
        include = re.fullmatch(r"(?:-r|--requirement)[=\s]*(\S+)", line)
        if include:
            specs += _wheel_requirements(requirement_file.parent / include.group(1), root, seen, projects)
            continue
        # pip resolves local paths in requirements files against its working dir, the repo root.
        local = re.fullmatch(r"(?:(?:-e|--editable)[=\s]*)?(\.[^\s\[]*)(?:\[([^\]]*)\])?", line)
        if local:
            project_dir = _inside(root / local.group(1), root)
            if project_dir and (project_dir / "pyproject.toml").is_file():
                extras = {extra.strip() for extra in (local.group(2) or "").split(",") if extra.strip()}
                projects[project_dir] = projects.get(project_dir, set()) | extras
            continue
        spec = _wheel_spec(line)
        if spec:
            specs.append(spec)
    return specs


def _canonical(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _read_pyproject(project_dir: Path, root: Path) -> dict | None:
    pyproject = _inside(project_dir / "pyproject.toml", root)
    if pyproject is None:
        return None
    try:
        return tomllib.loads(pyproject.read_text(encoding="utf-8", errors="replace"))
    except (OSError, tomllib.TOMLDecodeError):
        return None


def _project_name(project_dir: Path, root: Path) -> str:
    project = (_read_pyproject(project_dir, root) or {}).get("project")
    return _canonical(str(project.get("name", ""))) if isinstance(project, dict) else ""


def _uv_workspace_members(project_dir: Path, root: Path) -> list[Path]:
    """Local packages of a uv workspace ([tool.uv.workspace] members, globs allowed), inside root.

    They live in the checkout, not on the index, so they're installed offline like the project.
    """
    workspace = (_read_pyproject(project_dir, root) or {}).get("tool", {}).get("uv", {}).get("workspace", {})
    members: list[Path] = []
    for pattern in workspace.get("members", []) if isinstance(workspace, dict) else []:
        for candidate in sorted(project_dir.glob(str(pattern))):
            member = _inside(candidate, root)
            if member and member != project_dir.resolve() and (member / "pyproject.toml").is_file():
                members.append(member)
    return members


def _conftest_plugin_specs(root: Path) -> list[str]:
    """Allowlisted test plugins imported by any conftest.py, found by parsing (never running) them."""
    found: set[str] = set()
    for conftest in root.rglob("conftest.py"):
        conftest = _inside(conftest, root)
        if conftest is None or DOCKER_VENV_DIR in conftest.parts:
            continue
        try:
            tree = ast.parse(conftest.read_text(encoding="utf-8", errors="replace"))
        except (OSError, SyntaxError, ValueError):
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                found.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                found.add(node.module.split(".")[0])
    return sorted(CONFTEST_PLUGINS[name] for name in found if name in CONFTEST_PLUGINS)


def _static_project_requirements(
    project_dir: Path,
    root: Path,
    requested_extras: set[str] = frozenset(),
    local_names: set[str] = frozenset(),
) -> list[str] | None:
    """Build requirements plus runtime, test-extra and requested-extra deps from pyproject.toml, read as data.

    Returns None when the deps are not declared statically (no [project] table, or
    dependencies marked dynamic), since finding them would mean running project code.
    Specs naming another local project (`local_names`) are skipped: it's installed offline.
    """
    data = _read_pyproject(project_dir, root)
    if data is None:
        return None
    project = data.get("project")
    if not isinstance(project, dict) or "dependencies" in project.get("dynamic", []):
        return None

    canonical = _canonical
    own_name = canonical(str(project.get("name", "")))
    extras = project.get("optional-dependencies", {})
    pending = list(data.get("build-system", {}).get("requires", ["setuptools>=40.8.0"]))
    pending += project.get("dependencies", [])
    used_extras = set(TEST_EXTRAS) | requested_extras
    for extra in used_extras:
        pending += extras.get(extra, [])
    # PEP 735 dependency groups (uv/pdm put test deps here); {include-group = ...} entries nest.
    groups = data.get("dependency-groups", {})
    names, seen = list(TEST_EXTRAS), set(TEST_EXTRAS)
    while names:
        for entry in groups.get(names.pop(), []):
            if isinstance(entry, dict):
                inc = entry.get("include-group")
                if isinstance(inc, str) and inc not in seen:
                    seen.add(inc)
                    names.append(inc)
            else:
                pending.append(entry)

    specs: list[str] = []
    while pending:
        spec = _wheel_spec(str(pending.pop()))
        if spec is None:
            continue
        match = re.match(r"([A-Za-z0-9_.-]+)(?:\[([^\]]*)\])?", spec)
        if canonical(match.group(1)) == own_name:
            # Self-reference like "mypkg[test]": inline those extras instead of fetching mypkg.
            for extra in (match.group(2) or "").split(","):
                if extra and extra not in used_extras:
                    used_extras.add(extra)
                    pending += extras.get(extra, [])
            continue
        if canonical(match.group(1)) in local_names:
            continue
        specs.append(spec)
    return specs


def _prepare_test_environment(
    sandbox_dir: Path,
    runtime: str,
) -> tuple[str, str, str | None]:
    """Install declared test dependencies into an isolated per-run environment."""
    pyproject = sandbox_dir / "pyproject.toml"
    uv_lock = sandbox_dir / "uv.lock"
    poetry_lock = sandbox_dir / "poetry.lock"
    poetry_project = pyproject.is_file() and re.search(
        r"(?m)^\s*\[tool\.poetry\]\s*$",
        pyproject.read_text(encoding="utf-8", errors="replace"),
    ) is not None
    requirement_files = [
        sandbox_dir / name
        for name in (
            "requirements.txt",
            "requirements-dev.txt",
            "requirements-test.txt",
            "test-requirements.txt",
        )
        if (sandbox_dir / name).is_file()
    ]
    requirement_files.extend(
        path
        for path in (sandbox_dir / "test" / "requirements.txt", sandbox_dir / "tests" / "requirements.txt")
        if path.is_file()
    )

    editable_projects: list[Path] = []
    if not pyproject.is_file() and not requirement_files:
        for nested_pyproject in sandbox_dir.glob("**/pyproject.toml"):
            package_dir = nested_pyproject.parent
            if len(package_dir.relative_to(sandbox_dir).parts) > 3:
                continue
            if any((package_dir / name).is_dir() for name in ("test", "tests", "testing")):
                editable_projects.append(package_dir)
        for nested_requirements in sandbox_dir.glob("**/requirements*.txt"):
            if len(nested_requirements.relative_to(sandbox_dir).parts) > 3:
                continue
            if nested_requirements not in requirement_files:
                requirement_files.append(nested_requirements)

        if editable_projects:
            requirement_files = []

    if not pyproject.is_file() and not requirement_files and not editable_projects:
        return VENV_PYTHON, "Patchwork environment", None

    if runtime == "docker":
        return _prepare_docker_test_environment(sandbox_dir, pyproject, requirement_files, editable_projects)

    uv = shutil.which("uv")
    poetry = shutil.which("poetry")
    poetry_project_config = poetry_lock.is_file() or poetry_project
    if pyproject.is_file() and uv_lock.is_file() and uv:
        manager = "uv"
        environment_dir = sandbox_dir / ".patchwork-venv"
        command = [uv, "sync", "--all-groups", "--no-install-project"]
        command.append("--locked")
        env_extra = {"UV_PROJECT_ENVIRONMENT": str(environment_dir)}
        python_path = environment_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    elif pyproject.is_file() and poetry_project_config and poetry:
        manager = "Poetry"
        command = [poetry, "install", "--no-interaction", "--no-root", "--all-groups"]
        env_extra = {"POETRY_VIRTUALENVS_IN_PROJECT": "true"}
        python_path = sandbox_dir / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    elif pyproject.is_file() and poetry_project_config and not requirement_files:
        return VENV_PYTHON, "Poetry", "Poetry project detected but the poetry executable is unavailable."
    elif requirement_files or editable_projects:
        manager = "pip requirements"
        environment_dir = sandbox_dir / ".patchwork-venv"
        python_path = environment_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        code, out, err, _ = _run_cmd(
            [VENV_PYTHON, "-m", "venv", str(environment_dir)],
            cwd=sandbox_dir,
            timeout=60,
            runtime=runtime,
        )
        if code != 0:
            return VENV_PYTHON, manager, f"Could not create test environment:\n{(out + err)[-3000:]}"
        command = [str(python_path), "-m", "pip", "install", "--disable-pip-version-check", "pytest"]
        for project_dir in editable_projects:
            command.extend(["-e", f"{project_dir.relative_to(sandbox_dir)}[dev]"])
        if not editable_projects:
            for requirement_file in requirement_files:
                command.extend(["-r", str(requirement_file.relative_to(sandbox_dir))])
        env_extra = {}
    elif pyproject.is_file() and uv and not poetry_project_config:
        manager = "uv"
        environment_dir = sandbox_dir / ".patchwork-venv"
        command = [uv, "sync", "--all-groups", "--no-install-project"]
        env_extra = {"UV_PROJECT_ENVIRONMENT": str(environment_dir)}
        python_path = environment_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    elif pyproject.is_file() and not poetry_project_config:
        manager = "pip pyproject"
        environment_dir = sandbox_dir / ".patchwork-venv"
        python_path = environment_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        code, out, err, _ = _run_cmd(
            [VENV_PYTHON, "-m", "venv", str(environment_dir)],
            cwd=sandbox_dir,
            timeout=60,
            runtime=runtime,
        )
        if code != 0:
            return VENV_PYTHON, manager, f"Could not create test environment:\n{(out + err)[-3000:]}"
        command = [str(python_path), "-m", "pip", "install", "--disable-pip-version-check", "-e", ".[dev]"]
        env_extra = {}
    else:
        return VENV_PYTHON, "project manifest", "A pyproject.toml was found, but no supported uv or Poetry setup is available."

    logger.info("Installing sandbox test dependencies manager=%s", manager)
    code, out, err, duration = _run_cmd(
        command,
        cwd=sandbox_dir,
        timeout=SANDBOX_DEPENDENCY_TIMEOUT_SECONDS,
        env_extra=env_extra,
        runtime=runtime,
    )
    if code != 0:
        detail = (err or out or f"installer exited with status {code}").strip()
        logger.warning("Sandbox dependency installation failed manager=%s duration_seconds=%.2f", manager, duration)
        return str(python_path), manager, f"Dependency installation with {manager} failed:\n{detail[-3000:]}"

    if manager == "uv":
        pytest_command = [uv, "pip", "install", "--python", str(python_path), "pytest"]
    elif manager != "pip requirements":
        pytest_command = [str(python_path), "-m", "pip", "install", "--disable-pip-version-check", "pytest"]
    else:
        pytest_command = None

    if pytest_command:
        code, out, err, pytest_duration = _run_cmd(
            pytest_command,
            cwd=sandbox_dir,
            timeout=SANDBOX_DEPENDENCY_TIMEOUT_SECONDS,
            runtime=runtime,
        )
        duration += pytest_duration
        if code != 0:
            detail = (err or out or f"installer exited with status {code}").strip()
            logger.warning("Sandbox pytest installation failed manager=%s", manager)
            return str(python_path), manager, f"Could not install pytest in the {manager} environment:\n{detail[-3000:]}"

    logger.info("Sandbox dependencies installed manager=%s duration_seconds=%.2f", manager, duration)
    return str(python_path), manager, None








def _run_pytest_suite(
    sandbox_dir: Path,
    target_files: list[str],
    timeout: int = 30,
    runtime: str = SANDBOX_RUNTIME,
    python_path_override: str | None = None,
) -> dict[str, Any]:
    """Run pytest suite in the sandbox directory."""
    if python_path_override:
        python_path, dependency_manager, setup_error = python_path_override, "LLM dependency recovery", None
    else:
        python_path, dependency_manager, setup_error = _prepare_test_environment(sandbox_dir, runtime)
    if setup_error:
        return {
            "passed": False,
            "tests_run": 0,
            "passed_count": 0,
            "failed_count": 0,
            "error_count": 1,
            "duration_seconds": 0,
            "dependency_manager": dependency_manager,
            "output": setup_error,
            "summary": f"Dependency setup failed ({dependency_manager})",
            "setup_error": True,
            "python_path": python_path,
        }

    test_dirs = [d for d in ["tests", "test", "testing"] if (sandbox_dir / d).is_dir()]
    if not test_dirs:
        test_dirs = [
            str(path.relative_to(sandbox_dir))
            for path in sandbox_dir.glob("**/tests")
            if path.is_dir()
            and len(path.relative_to(sandbox_dir).parts) <= 3
        ]

    # If specific test files are in target_files, target them directly
    # Test files *or* test directories may be targeted. Dropping a directory silently would
    # fall back to some other test dir and report green on tests nobody asked for.
    targeted_tests = [
        f for f in target_files
        if ((f.endswith(".py") and (sandbox_dir / f).is_file()
             and (Path(f).name.startswith("test_") or Path(f).name.endswith("_test.py")))  # pytest's names, not "latest.py"
            or ("test" in f.lower() and (sandbox_dir / f).is_dir()))
    ]

    cmd = [
        python_path, "-m", "pytest",
        "-q",
        "-o", "addopts=",
        "--import-mode=importlib",
        "--tb=short",
        "--maxfail=5",
        "--disable-warnings",
    ]

    if targeted_tests:
        cmd.extend(targeted_tests)
    elif test_dirs:
        cmd.extend(test_dirs)
    else:
        # Fallback to current directory discovery
        cmd.append(".")

    code, out, err, duration = _run_cmd(cmd, cwd=sandbox_dir, timeout=timeout, runtime=runtime)
    combined_output = (out + "\n" + err).strip()

    # Parse pytest summary line (e.g. "3 passed, 1 failed in 0.45s" or "1 passed in 0.12s")
    passed_count = 0
    failed_count = 0
    error_count = 0

    p_match = re.search(r"(\d+)\s+passed", combined_output)
    if p_match:
        passed_count = int(p_match.group(1))

    f_match = re.search(r"(\d+)\s+failed", combined_output)
    if f_match:
        failed_count = int(f_match.group(1))

    e_match = re.search(r"(\d+)\s+error", combined_output)
    if e_match:
        error_count = int(e_match.group(1))

    total_run = passed_count + failed_count + error_count
    passed = (code in (0, 5)) and (failed_count == 0) and (error_count == 0)

    no_tests_collected = (
        code == 5
        or "no tests ran" in combined_output.lower()
        or "collected 0 items" in combined_output.lower()
    )
    if no_tests_collected:
        return {
            "passed": True,
            "tests_run": 0,
            "passed_count": 0,
            "failed_count": 0,
            "duration_seconds": duration,
            "dependency_manager": dependency_manager,
            "output": combined_output or "No automated test suite discovered in target paths.",
            "summary": "No test regressions (0 tests collected)",
        }

    if total_run == 0:
        return {
            "passed": False,
            "tests_run": 0,
            "passed_count": 0,
            "failed_count": 0,
            "error_count": 1,
            "duration_seconds": duration,
            "dependency_manager": dependency_manager,
            "output": combined_output[-3000:] or f"pytest exited with status {code} before collecting tests",
            "summary": f"Pytest failed before collecting tests (exit code {code})",
        }

    summary = f"{passed_count} passed, {failed_count} failed, {error_count} errors ({duration}s)"
    return {
        "passed": passed,
        "tests_run": total_run,
        "passed_count": passed_count,
        "failed_count": failed_count,
        "error_count": error_count,
        "duration_seconds": duration,
        "dependency_manager": dependency_manager,
        "output": combined_output[-3000:],  # keep last 3000 chars of pytest log
        "summary": summary,
    }







