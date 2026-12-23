"""Deterministic recipe resolution: read a checkout's own files and decide how to install it.

resolve(checkout) -> Recipe. Nothing here runs the repo's code or touches the network; the
recipe is plain shell steps that env.build() runs inside the build sandbox, in this order:

  1. apt packages named in the CI workflows (`apt-get install ...` lines)
  2. the project: `uv sync` when there is a uv.lock, else an editable install with the test
     extras (`[project.optional-dependencies]` keys like test/dev, and any extra holding a package
     the tests import), stepping down to plain `-e .`
  3. PEP 735 dependency groups like test/dev, then requirements*.txt files, tox `deps`,
     poetry dev groups, and the `pip install` lines of the CI workflows
  4. pytest itself, plus the plugins the repo's pytest config or tests plainly use

Each step is a list of alternatives: the first that exits 0 wins, and a step whose every
alternative fails is skipped (`optional`) or ends the deterministic build (required).
Python comes from .python-version, then requires-python, picking the version with the best
wheel coverage that the spec allows. The recipe hash covers every file read and every step,
so the env cache and EnvFailed's TTL key on it.
"""
from __future__ import annotations

import configparser
import hashlib
import json
import re
import tomllib
from dataclasses import asdict, dataclass, field
from pathlib import Path

from packaging.specifiers import InvalidSpecifier, SpecifierSet

PYTHONS = ("3.10", "3.11", "3.12", "3.13", "3.14")  # baked into images/base.Dockerfile
PREFERENCE = ("3.12", "3.11", "3.13", "3.10", "3.14")  # best wheel coverage first
TEST_KEYS = re.compile(r"^(tests?|testing|dev|develop|devel|ci)$", re.I)
FILES = ("pyproject.toml", "uv.lock", "setup.py", "setup.cfg", "tox.ini", ".python-version",
         "pytest.ini", "noxfile.py", "poetry.lock")
# import name -> PyPI name, for the plugins/modules whose names differ
DIST = {"yaml": "pyyaml", "ruamel": "ruamel.yaml", "PIL": "pillow", "sklearn": "scikit-learn", "cv2": "opencv-python-headless",
        "bs4": "beautifulsoup4", "dateutil": "python-dateutil", "dotenv": "python-dotenv",
        "jwt": "pyjwt", "magic": "python-magic", "docx": "python-docx", "pptx": "python-pptx",
        "attr": "attrs", "google.protobuf": "protobuf", "serial": "pyserial", "Crypto": "pycryptodome",
        "OpenSSL": "pyopenssl", "jose": "python-jose", "multipart": "python-multipart",
        "pytest_asyncio": "pytest-asyncio", "pytest_mock": "pytest-mock", "skimage": "scikit-image",
        "fitz": "pymupdf", "git": "gitpython", "zmq": "pyzmq", "usb": "pyusb", "Levenshtein": "levenshtein",
        "pkg_resources": "setuptools", "typing_extensions": "typing-extensions", "websocket": "websocket-client",
        "socks": "pysocks", "lxml.html": "lxml", "mpl_toolkits": "matplotlib", "nacl": "pynacl"}


@dataclass
class Step:
    name: str
    alternatives: list[str]
    optional: bool = True
    root: bool = False  # apt needs root; everything else runs as the sandbox user


@dataclass
class Recipe:
    python: str
    steps: list[Step] = field(default_factory=list)
    files: dict[str, str] = field(default_factory=dict)  # path -> sha256 of what was read
    subdir: str = ""  # the sampled test's own project inside a monorepo ("" = the repo root)

    @property
    def hash(self) -> str:
        body = json.dumps({"python": self.python, "steps": [asdict(s) for s in self.steps],
                           "files": self.files, "subdir": self.subdir}, sort_keys=True)
        return hashlib.sha256(body.encode()).hexdigest()


def _toml(path: Path) -> dict:
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return {}


def _text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def pick_python(checkout: Path, pyproject: dict) -> str:
    pinned = _text(checkout / ".python-version").strip().splitlines()[:1]
    m = re.match(r"(?:cpython-)?(3\.\d+)", pinned[0].strip()) if pinned else None
    if m and m.group(1) in PYTHONS:
        return m.group(1)
    spec = pyproject.get("project", {}).get("requires-python")
    if not isinstance(spec, str):
        m = re.search(r"python_requires\s*=\s*['\"]([^'\"]+)", _text(checkout / "setup.py")) \
            or re.search(r"python_requires\s*=\s*(\S.*)", _text(checkout / "setup.cfg"))
        spec = m.group(1).strip() if m else None
    try:
        allowed = SpecifierSet(spec) if spec else SpecifierSet()
    except InvalidSpecifier:
        allowed = SpecifierSet()
    for v in PREFERENCE:
        if allowed.contains(f"{v}.0", prereleases=True) or allowed.contains(f"{v}.99", prereleases=True):
            return v
    return PREFERENCE[0]


def workflows(checkout: Path) -> list[str]:
    """The `run:` text of the CI workflows (good enough to grep, no YAML parser needed)."""
    return [_text(p) for p in sorted((checkout / ".github" / "workflows").glob("*.y*ml"))]


def ci_apt(texts: list[str]) -> list[str]:
    pkgs: list[str] = []
    for t in texts:
        for m in re.finditer(r"apt(?:-get)?\s+(?:-\S+\s+)*install\s+([^\n&|;\\]+)", t):
            for p in m.group(1).split():
                if re.fullmatch(r"[a-z0-9][a-z0-9.+-]+", p) and p not in pkgs:
                    pkgs.append(p)
    return pkgs[:30]


PIP_VALUE_FLAGS = {"-i", "--index-url", "--extra-index-url", "-f", "--find-links", "--progress-bar",
                   "--cache-dir", "--target", "-t", "--prefix", "--root", "--platform", "--python-version",
                   "--trusted-host", "--timeout", "--retries", "--log", "--src"}
KEEP_FLAGS = {"--pre", "--no-build-isolation", "--no-deps"}
SPEC = re.compile(r"^[A-Za-z0-9][\w.\-]*(\[[\w,.\-]+\])?([<>=!~]=?[\w.*+,<>=!~-]+)?$|^\.(\[[\w,.\-]+\])?$")


def ci_pip(texts: list[str], checkout: Path) -> list[str]:
    """`pip install` lines from CI, cut down to what uv takes: package specs, -r/-e/-c files that
    exist in the checkout, and a few flags. Lines with ${{ }}, $VAR or prose are skipped."""
    cmds: list[str] = []
    for t in texts:
        for m in re.finditer(r"^[ \t-]*(?:run:\s*)?(?:sudo\s+)?(?:python3?\s+-m\s+|uv\s+)?pip3?\s+install\s+([^\n&|;#]+)",
                             t, re.M):
            raw = m.group(1).strip().rstrip("\\").split()
            if re.search(r"[$`{}]|__[A-Z]+__", m.group(1)):
                continue
            args, ok, i = [], True, 0
            while i < len(raw):
                a = raw[i].strip("'\"")
                if a in PIP_VALUE_FLAGS:
                    i += 2
                    continue
                if a in ("-r", "--requirement", "-e", "--editable", "-c", "--constraint"):
                    path = raw[i + 1].strip("'\"") if i + 1 < len(raw) else ""
                    if not (checkout / path.split("[")[0]).exists():
                        ok = False
                        break
                    args += [a, path]
                    i += 2
                    continue
                if a.startswith("-"):
                    if a in KEEP_FLAGS:
                        args.append(a)
                elif SPEC.match(a) or (a.startswith(("./", ".[")) and (checkout / a.split("[")[0]).exists()):
                    args.append(f"'{a}'" if re.search(r"[<>\[]", a) else a)
                else:
                    ok = False  # prose, a URL or a path outside the checkout
                    break
                i += 1
            if ok and any(not a.startswith("-") for a in args):
                cmd = "uv pip install " + " ".join(args)
                if cmd not in cmds:
                    cmds.append(cmd)
    return cmds[:8]


def requirement_files(checkout: Path) -> list[str]:
    found = [p for p in checkout.glob("*requirements*.txt")] + list((checkout / "requirements").glob("*.txt"))
    def rank(p: Path) -> tuple:
        n = p.name.lower()
        return (0 if n == "requirements.txt" else 1 if re.search(r"test|dev", n) else 2, str(p))
    return [str(p.relative_to(checkout)) for p in sorted(found, key=rank)
            if not re.search(r"doc|lint|gpu|cuda|rocm|tpu|win|mac", p.name, re.I)][:6]


def tox_deps(checkout: Path) -> list[str]:
    cp = configparser.ConfigParser(interpolation=None, strict=False)
    try:
        cp.read_string(_text(checkout / "tox.ini"))
    except configparser.Error:
        return []
    raw = cp.get("testenv", "deps", fallback="")
    return [d.strip() for d in raw.splitlines()
            if d.strip() and not re.search(r"[{}$]", d) and not d.strip().startswith(("-c", "#"))][:20]


def pytest_plugins(checkout: Path, pyproject: dict) -> list[str]:
    cfg = " ".join([_text(checkout / "pytest.ini"), _text(checkout / "setup.cfg"), _text(checkout / "tox.ini"),
                    json.dumps(pyproject.get("tool", {}).get("pytest", {}))])
    tests = " ".join(_text(p)[:20_000] for p in list(checkout.glob("**/conftest.py"))[:10])
    plugins = ["pytest"]
    if "asyncio_mode" in cfg or "pytest_asyncio" in tests or "pytest.mark.asyncio" in tests:
        plugins.append("pytest-asyncio")
    if "--cov" in cfg:
        plugins.append("pytest-cov")
    if re.search(r"(?<![\w-])-n\s*(auto|\d)", cfg):
        plugins.append("pytest-xdist")
    if re.search(r"^\s*timeout\s*=", cfg, re.M):
        plugins.append("pytest-timeout")
    if "mocker" in tests:
        plugins.append("pytest-mock")
    return plugins


def poetry_dev(pyproject: dict) -> list[str]:
    poetry = pyproject.get("tool", {}).get("poetry", {})
    deps = dict(poetry.get("dev-dependencies", {}))
    for name, group in poetry.get("group", {}).items():
        if TEST_KEYS.match(name):
            deps.update(group.get("dependencies", {}))
    return [n for n in deps if n.lower() != "python"][:30]


def imported_extras(root: Path, optional: dict) -> list[str]:
    """Extras that install something the project's tests import (also inside a code string: a
    generator's tests exec what it wrote). Without them those test files don't even load."""
    text = "\n".join(_text(p) for d in ("tests", "test") for p in sorted((root / d).rglob("*.py")))
    mods = set(re.findall(r"^\s*(?:from|import)\s+([A-Za-z_]\w*)", text, re.M))
    dists = {re.sub(r"[-_.]+", "-", DIST.get(m, m)).lower() for m in mods}

    def name(req: str) -> str:
        return re.sub(r"[-_.]+", "-", re.split(r"[\s\[<>=!~;@(]", str(req).strip(), maxsplit=1)[0]).lower()
    return [k for k, reqs in optional.items() if any(name(r) in dists for r in reqs)]


def project_dir(checkout: Path, test_file: str | None) -> str:
    """The nearest directory above the test file, below the root, that is its own project."""
    if not test_file:
        return ""
    d = (checkout / test_file).parent
    while d != checkout and checkout in d.parents:
        if any((d / f).is_file() for f in ("pyproject.toml", "setup.py", "setup.cfg", "requirements.txt")):
            return str(d.relative_to(checkout))
        d = d.parent
    return ""


def project_steps(root: Path, prefix: str = "") -> list[Step]:
    """Install steps for one project directory (`prefix` is its path from the checkout root)."""
    cd = f"cd '{prefix}' && " if prefix else ""
    pyproject = _toml(root / "pyproject.toml")
    project = pyproject.get("project", {})
    workspace = "workspace" in pyproject.get("tool", {}).get("uv", {})
    optional = project.get("optional-dependencies", {})
    extras = [k for k in optional if TEST_KEYS.match(k)]
    wanted = extras + [k for k in imported_extras(root, optional) if k not in extras]
    groups = [k for k in pyproject.get("dependency-groups", {}) if TEST_KEYS.match(k)]
    installable = bool(project) or "build-system" in pyproject or any(
        (root / f).is_file() for f in ("setup.py", "setup.cfg"))
    editable = [f"uv pip install -e '.[{','.join(e)}]'" for e in ([wanted, extras] if wanted != extras else [extras]) if e] \
        + (["uv pip install -e .", "uv pip install .",
            # last resort (an unresolvable or platform-only dependency): the project alone, so its
            # own modules import; fixups then add what the sampled test actually needs
            "uv pip install --no-deps -e ."] if installable else [])
    steps = []
    if (root / "uv.lock").is_file() and (project or workspace):
        every = " --all-packages" if workspace else ""
        steps.append(Step(f"uv sync {prefix}".strip(), [
            cd + f"uv sync --frozen{every} --all-extras --all-groups", cd + f"uv sync --frozen{every} --all-groups",
            cd + f"uv sync --frozen{every}", cd + f"uv sync{every} --all-groups",
            *[cd + e for e in editable]], optional=False))
    elif editable:
        steps.append(Step(f"project {prefix}".strip(), [cd + e for e in editable],
                          optional=not project and not (root / "setup.py").is_file()))
    for g in groups:
        steps.append(Step(f"group {g} {prefix}".strip(), [cd + f"uv pip install --group {g}"]))
    for req in requirement_files(root):
        steps.append(Step(f"requirements {Path(prefix) / req}", [cd + f"uv pip install -r '{req}'"]))
    deps = tox_deps(root)
    if deps:
        steps.append(Step(f"tox deps {prefix}".strip(), [cd + "uv pip install " + " ".join(f"'{d}'" for d in deps)]))
    dev = poetry_dev(pyproject)
    if dev:
        steps.append(Step(f"poetry dev {prefix}".strip(), [cd + "uv pip install " + " ".join(dev)]))
    return steps


def resolve(checkout: Path, test_file: str | None = None) -> Recipe:
    checkout = Path(checkout)
    sub = project_dir(checkout, test_file)
    pyproject = _toml(checkout / sub / "pyproject.toml") if sub else {}
    pyproject = pyproject if pyproject.get("project") else _toml(checkout / "pyproject.toml")
    recipe = Recipe(python=pick_python(checkout / sub if sub and (checkout / sub / ".python-version").is_file()
                                       else checkout, pyproject), subdir=sub)
    texts = workflows(checkout)
    read = [f for d in ("", sub) for f in [str(Path(d) / n) for n in FILES]
            + [str(Path(d) / r) for r in requirement_files(checkout / d)] if (checkout / f).is_file()] \
        + [str(p.relative_to(checkout)) for p in sorted((checkout / ".github" / "workflows").glob("*.y*ml"))]
    recipe.files = {f: hashlib.sha256((checkout / f).read_bytes()).hexdigest() for f in dict.fromkeys(read)}
    add = recipe.steps.append

    apt = ci_apt(texts)
    if apt:
        add(Step("apt", ["apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "
                         "--no-install-recommends " + " ".join(apt)], root=True))
    root_steps = project_steps(checkout)
    if sub:  # the monorepo root is often only tooling; its install must not stop the subproject's
        for st in root_steps:
            st.optional = True
    recipe.steps += root_steps
    if sub:
        recipe.steps += project_steps(checkout / sub, sub)
    for cmd in ci_pip(texts, checkout):
        add(Step("ci pip", [cmd]))
    add(Step("pytest", ["uv pip install " + " ".join(pytest_plugins(checkout, pyproject))], optional=False))
    return recipe
