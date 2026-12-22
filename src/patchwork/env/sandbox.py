"""Docker sandbox for the env layer: build steps with PyPI-only egress, tests with no network.

Every container runs under gVisor (`runsc`) when Docker has it, with all capabilities dropped,
no-new-privileges, 256 pids, 4 GB, 2 CPUs and the unprivileged `pw` user (uid 1000). Only a
build step marked root (apt) runs as root, with the few capabilities apt and dpkg need.

Build phase: the container sits on `pw-egress`, an internal network whose only way out is the
`pw-squid` container (proxy/squid.conf allowlist). Each successful step is committed as an image
layer; a failed step leaves the last good image untouched, which is the rollback.
Test phase: `--network none`, PYTHONHASHSEED=0, /tmp on tmpfs; no secrets in any container.

Local development only: PW_UPSTREAM_PROXY=host:port makes squid forward through a parent proxy,
and PW_EXTRA_CA=path adds a CA bundle to the build containers (for TLS-intercepting proxies).
"""
from __future__ import annotations

import os
import subprocess
import tempfile
import uuid
from pathlib import Path

PROXY_CONF = Path(__file__).with_name("proxy") / "squid.conf"
NETWORK, PROXY = "pw-egress", "pw-squid"
SQUID_IMAGE = "ubuntu/squid:latest"
USER = "1000:1000"
LIMITS = ["--security-opt", "no-new-privileges", "--pids-limit", "256", "--memory", "4g", "--cpus", "2"]
ROOT_CAPS = ["CHOWN", "DAC_OVERRIDE", "FOWNER", "SETUID", "SETGID"]
CA_PATH = "/etc/pw-extra-ca.pem"


def docker(*args: str, timeout: float | None = None, input: bytes | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *args], capture_output=True, timeout=timeout, input=input)


def runtime() -> str:
    """runsc when Docker has gVisor registered, else runc (recorded with every result)."""
    out = docker("info", "--format", "{{json .Runtimes}}").stdout.decode()
    return "runsc" if '"runsc"' in out else "runc"


def ensure_proxy() -> None:
    if docker("network", "inspect", NETWORK).returncode:
        docker("network", "create", "--internal", NETWORK)
    if docker("container", "inspect", PROXY).returncode == 0:
        return
    conf = PROXY_CONF.read_text()
    upstream = os.environ.get("PW_UPSTREAM_PROXY")
    if upstream:
        host, port = upstream.rsplit(":", 1)
        conf += f"cache_peer {host} parent {port} 0 no-query default\nnever_direct allow all\n"
    path = Path(tempfile.mkdtemp(prefix="pw-squid-")) / "squid.conf"
    path.write_text(conf)
    path.chmod(0o644)
    r = docker("run", "-d", "--name", PROXY, "--restart", "unless-stopped", "--cap-drop", "ALL",
               "--cap-add", "SETUID", "--cap-add", "SETGID", "--cap-add", "CHOWN",
               "-v", f"{path}:/etc/squid/squid.conf:ro", SQUID_IMAGE)
    if r.returncode:
        raise RuntimeError(f"squid failed to start: {r.stderr.decode()[-300:]}")
    docker("network", "connect", NETWORK, PROXY)


def proxy_host() -> list[str]:
    """--add-host for the proxy: gVisor's netstack can't reach Docker's embedded DNS
    (127.0.0.11 is an iptables redirect on the host), so name the proxy in /etc/hosts."""
    ip = docker("inspect", "-f", f'{{{{(index .NetworkSettings.Networks "{NETWORK}").IPAddress}}}}',
                PROXY).stdout.decode().strip()
    return ["--add-host", f"{PROXY}:{ip}"] if ip else []


def _env(pairs: dict[str, str]) -> list[str]:
    return [f"{k}={v}" for k, v in pairs.items()]


BUILD_ENV = {
    "HTTP_PROXY": f"http://{PROXY}:3128", "HTTPS_PROXY": f"http://{PROXY}:3128",
    "http_proxy": f"http://{PROXY}:3128", "https_proxy": f"http://{PROXY}:3128",
    "VIRTUAL_ENV": "/venv", "UV_PROJECT_ENVIRONMENT": "/venv", "UV_CACHE_DIR": "/cache",
    "UV_PYTHON": "/venv/bin/python",  # beats an exact .python-version pin the base image lacks
    "PATH": "/venv/bin:/usr/local/bin:/usr/bin:/bin", "HOME": "/home/pw", "PIP_DISABLE_PIP_VERSION_CHECK": "1",
}


def build_step(image: str, command: str, cache_volume: str, root: bool = False,
               timeout: float = 900) -> tuple[bool, str, str]:
    """Run one build command on `image`; on success commit it. Returns (ok, output, image)."""
    name = f"pw-b-{uuid.uuid4().hex[:12]}"
    env = dict(BUILD_ENV)
    mounts = ["-v", f"{cache_volume}:/cache"]
    extra_ca = os.environ.get("PW_EXTRA_CA")
    if extra_ca:
        mounts += ["-v", f"{extra_ca}:{CA_PATH}:ro"]
        env.update(SSL_CERT_FILE=CA_PATH, REQUESTS_CA_BUNDLE=CA_PATH, PIP_CERT=CA_PATH,
                   GIT_SSL_CAINFO=CA_PATH, UV_SYSTEM_CERTS="1")
    who = ["--user", "0:0", "--cap-drop", "ALL", *[a for c in ROOT_CAPS for a in ("--cap-add", c)]] if root \
        else ["--user", USER, "--cap-drop", "ALL"]
    # env goes on the command line, not `-e`, so `docker commit` never bakes the proxy into the image
    cmd = ["run", "--name", name, f"--runtime={runtime_name()}", *LIMITS, *who, "--network", NETWORK, *proxy_host(),
           "--tmpfs", "/tmp:exec,size=4g", *mounts, "-w", "/work", image,
           "env", *_env(env), "bash", "-c", command]
    try:
        r = docker(*cmd, timeout=timeout)
        out = (r.stdout + r.stderr).decode(errors="replace")
        ok = r.returncode == 0
    except subprocess.TimeoutExpired:
        docker("kill", name)
        ok, out = False, f"timed out after {timeout:.0f}s"
    try:
        if not ok:
            return False, out, image
        tag = f"pw-env-wip:{name[5:]}"
        c = docker("commit", "--change", 'CMD ["bash"]', name, tag)
        if c.returncode:
            return False, out + c.stderr.decode(), image
        return True, out, tag
    finally:
        docker("rm", "-f", name)


def run_test(image: str, script: str, timeout: float = 600, input: bytes | None = None) -> tuple[int, str]:
    """Run `script` with no network as the sandbox user, `input` on its stdin. Returns (exit code, output)."""
    name = f"pw-t-{uuid.uuid4().hex[:12]}"
    cmd = ["run", "--rm", *(["-i"] if input is not None else []), "--name", name, f"--runtime={runtime_name()}", *LIMITS, "--user", USER,
           "--cap-drop", "ALL", "--network", "none", "--tmpfs", "/tmp:exec,size=2g", "-w", "/work",
           "-e", "PYTHONHASHSEED=0", "-e", "PYTHONDONTWRITEBYTECODE=1", "-e", "HOME=/tmp",
           "-e", "VIRTUAL_ENV=/venv", "-e", "PATH=/venv/bin:/usr/local/bin:/usr/bin:/bin",
           image, "bash", "-c", script]
    try:
        r = docker(*cmd, timeout=timeout, input=input)
        return r.returncode, (r.stdout + r.stderr).decode(errors="replace")
    except subprocess.TimeoutExpired:
        docker("kill", name)
        return 124, f"timed out after {timeout:.0f}s"


def checkout_image(base: str, checkout: Path) -> str:
    """`base` plus the checkout at /work, owned by the sandbox user, as a new image."""
    name = f"pw-c-{uuid.uuid4().hex[:12]}"
    try:
        # COPYFILE_DISABLE: macOS tar otherwise adds a binary ._name file next to each one with xattrs
        tar = subprocess.run(["tar", "-C", str(checkout), "-cf", "-", "."], capture_output=True, check=True,
                             env={**os.environ, "COPYFILE_DISABLE": "1"}).stdout
        # untar inside the container: `docker cp` rejects repos whose symlinks point outside them
        r = docker("run", "-i", "--name", name, "--network", "none", "--user", USER, "--cap-drop", "ALL",
                   base, "tar", "-C", "/work", "--no-same-owner", "-xf", "-", input=tar)
        if r.returncode:
            raise RuntimeError(f"checkout copy failed: {r.stderr.decode()[-300:]}")
        tag = f"pw-env-wip:{name[5:]}"
        r = docker("commit", "--change", 'CMD ["bash"]', name, tag)
        if r.returncode:
            raise RuntimeError(f"docker commit failed: {r.stderr.decode()[-300:]}")
        return tag
    finally:
        docker("rm", "-f", name)


_RUNTIME: str | None = None


def runtime_name() -> str:
    global _RUNTIME
    if _RUNTIME is None:
        _RUNTIME = os.environ.get("PW_RUNTIME") or runtime()
    return _RUNTIME


CANARY = r"""
import socket, urllib.request
hits = []
for host in ("pypi.org", "github.com", "example.com"):
    try:
        socket.getaddrinfo(host, 443)
        hits.append(f"dns:{host}")
    except OSError:
        pass
for url in ("http://1.1.1.1/", "https://pypi.org/simple/", "http://pw-squid:3128/"):
    try:
        urllib.request.urlopen(url, timeout=5)
        hits.append(f"http:{url}")
    except Exception as e:
        if "HTTP Error" in str(e):  # a status code means a server answered
            hits.append(f"http:{url}")
for addr in (("1.1.1.1", 53), ("8.8.8.8", 443)):
    s = socket.socket()
    s.settimeout(5)
    try:
        s.connect(addr)
        hits.append(f"tcp:{addr[0]}")
    except OSError:
        pass
    finally:
        s.close()
print("CANARY", ",".join(hits) or "none")
"""


def canary(image: str) -> list[str]:
    """Attempt DNS, HTTP and raw TCP from the test phase. Returns what got out (want: [])."""
    _, out = run_test(image, f"python - <<'EOF'\n{CANARY}\nEOF", timeout=120)
    line = next((l for l in out.splitlines() if l.startswith("CANARY ")), "CANARY error")
    got = line.split(" ", 1)[1]
    return [] if got == "none" else got.split(",")
