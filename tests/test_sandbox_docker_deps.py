import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import sandbox_service


class DockerDependencyInstallTests(unittest.TestCase):
    """Docker isn't available in CI, so we assert the command plan, not real execution."""

    def _run(self, files, result=(0, "ok", "", 0.1)):
        calls = []

        def fake_run_cmd(cmd, cwd, timeout=30, env_extra=None, runtime=None, network=False):
            calls.append({"cmd": cmd, "network": network})
            return result

        with tempfile.TemporaryDirectory() as d:
            sandbox = Path(d)
            for name, body in files.items():
                (sandbox / name).parent.mkdir(parents=True, exist_ok=True)
                (sandbox / name).write_text(body)
            with patch.object(sandbox_service, "_run_cmd", side_effect=fake_run_cmd):
                python_path, _, setup_error = sandbox_service._prepare_test_environment(sandbox, "docker")
        return python_path, setup_error, calls

    def test_requirements_install_only_plain_wheels_with_network(self):
        python_path, setup_error, calls = self._run({
            "requirements.txt": "requests>=2  # http\n-r requirements-dev.txt\n-e .\ngit+https://evil/x.git\n--index-url https://evil/simple\n",
            "requirements-dev.txt": "pywin32; sys_platform == 'win32'\nfoo @ https://evil/foo.whl\n",
        })
        self.assertIsNone(setup_error)
        self.assertEqual(python_path, sandbox_service.DOCKER_VENV_PYTHON)
        self.assertEqual(len(calls), 1)  # no local project -> no offline editable step
        install = calls[0]
        self.assertTrue(install["network"])
        self.assertIn("--only-binary=:all:", install["cmd"][2])
        specs = install["cmd"][4:]
        self.assertEqual(specs, ["pytest", "requests>=2", "pywin32; sys_platform == 'win32'"])

    def test_pyproject_deps_read_statically_and_project_installed_offline(self):
        _, setup_error, calls = self._run({"pyproject.toml": """
[build-system]
requires = ["hatchling"]
[project]
name = "My_Pkg"
dependencies = ["click>=8"]
[project.optional-dependencies]
dev = ["my-pkg[lint]", "pytest-cov"]
lint = ["ruff"]
"""})
        self.assertIsNone(setup_error)
        online, offline = calls
        self.assertTrue(online["network"])
        self.assertEqual(sorted(online["cmd"][4:]), ["click>=8", "hatchling", "pytest", "pytest-cov", "ruff"])
        self.assertFalse(offline["network"])
        self.assertIn("--no-index", offline["cmd"])
        self.assertEqual(offline["cmd"][-2:], ["-e", "/workspace/."])

    def test_pep735_dependency_groups_for_tests_are_installed(self):
        _, setup_error, calls = self._run({"pyproject.toml": """
[project]
name = "x"
dependencies = []
[dependency-groups]
dev = ["pytest-socket", {include-group = "lint"}, "foo @ https://evil/foo.whl"]
lint = ["ruff"]
docs = ["sphinx"]
"""})
        self.assertIsNone(setup_error)
        self.assertEqual(sorted(calls[0]["cmd"][4:]), ["pytest", "pytest-socket", "ruff", "setuptools>=40.8.0"])

    def test_allowlisted_plugins_imported_by_conftest_are_installed(self):
        _, setup_error, calls = self._run({
            "pyproject.toml": "[project]\nname='x'\ndependencies=[]\n",
            "test/units/conftest.py": "import pytest_mock\nfrom xdist import plugin\nimport evil_pkg\nfrom . import local\n",
        })
        self.assertIsNone(setup_error)
        self.assertEqual(sorted(calls[0]["cmd"][4:]), ["pytest", "pytest-mock", "pytest-xdist", "setuptools>=40.8.0"])

    def test_uv_workspace_members_install_offline_not_from_the_index(self):
        _, setup_error, calls = self._run({
            "pyproject.toml": "[project]\nname='app'\ndependencies=['harness','fastapi']\n"
                              "[tool.uv.workspace]\nmembers=['packages/*']\n",
            "packages/harness/pyproject.toml": "[project]\nname='harness'\ndependencies=['api==0.2','httpx']\n",
            "packages/api/pyproject.toml": "[project]\nname='api'\ndependencies=[]\n",
        })
        self.assertIsNone(setup_error)
        online, offline = calls
        self.assertEqual(sorted(set(online["cmd"][4:])), ["fastapi", "httpx", "pytest", "setuptools>=40.8.0"])
        self.assertEqual(offline["cmd"][-6:], ["-e", "/workspace/.", "-e", "/workspace/packages/api",
                                               "-e", "/workspace/packages/harness"])

    def test_project_root_with_requirements_file_is_still_installed_offline(self):
        _, setup_error, calls = self._run({
            "requirements.txt": "jinja2>=3\n",
            "pyproject.toml": "[build-system]\nrequires=['setuptools<=80']\n"
                              "[project]\nname='ansible-core'\ndynamic=['dependencies']\n",
        })
        self.assertIsNone(setup_error)
        online, offline = calls
        self.assertEqual(sorted(online["cmd"][4:]), ["jinja2>=3", "pytest", "setuptools<=80"])
        self.assertIn("--no-index", offline["cmd"])
        self.assertEqual(offline["cmd"][-2:], ["-e", "/workspace/."])

    def test_hash_pinned_requirements_keep_their_packages(self):
        _, _, calls = self._run({
            "requirements.txt": "requests==2.32.3 \\\n    --hash=sha256:abc\nclick==8.1.7 \\\n    --hash=sha256:def\n",
        })
        self.assertEqual(calls[0]["cmd"][4:], ["pytest", "requests==2.32.3", "click==8.1.7"])

    def test_editable_line_in_requirements_installs_project_deps_and_extras(self):
        _, setup_error, calls = self._run({
            "pyproject.toml": "[project]\nname='x'\ndependencies=['click']\n"
                              "[project.optional-dependencies]\nfast=['orjson']\n",
            "requirements-dev.txt": "-e .[fast]\npytest-cov\n",
        })
        self.assertIsNone(setup_error)
        online, offline = calls
        self.assertEqual(sorted(online["cmd"][4:]), ["click", "orjson", "pytest", "pytest-cov", "setuptools>=40.8.0"])
        self.assertEqual(offline["cmd"][-2:], ["-e", "/workspace/."])

    def test_symlinks_out_of_the_sandbox_are_never_read(self):
        with tempfile.TemporaryDirectory() as outside_dir:
            secret = Path(outside_dir) / "secret.txt"
            secret.write_text("hostsecret==1\n")
            (Path(outside_dir) / "pyproject.toml").write_text("[project]\nname='x'\ndependencies=['leaked']\n")
            with tempfile.TemporaryDirectory() as d:
                sandbox = Path(d)
                (sandbox / "requirements.txt").symlink_to(secret)
                (sandbox / "requirements-dev.txt").write_text("-r ../" + secret.name + "\n")
                self.assertEqual(sandbox_service._wheel_requirements(sandbox / "requirements.txt", sandbox, set(), {}), [])
                self.assertEqual(sandbox_service._wheel_requirements(sandbox / "requirements-dev.txt", sandbox, set(), {}), [])
                (sandbox / "pkg").mkdir()
                (sandbox / "pkg" / "pyproject.toml").symlink_to(Path(outside_dir) / "pyproject.toml")
                self.assertIsNone(sandbox_service._static_project_requirements(sandbox / "pkg", sandbox))

    def test_dynamic_dependencies_are_a_setup_error_without_running_anything(self):
        _, setup_error, calls = self._run({"pyproject.toml": "[project]\nname='x'\ndynamic=['dependencies']\n"})
        self.assertIn("does not declare its dependencies statically", setup_error)
        self.assertEqual(calls, [])

    def test_non_installable_repo_root_runs_from_source(self):
        # Wheels install fine, but the repo root isn't a package (flat collection of modules):
        # the offline editable install fails and the tests should still run from source.
        def fake(cmd, cwd, timeout=30, env_extra=None, runtime=None, network=False):
            return (0, "", "", 0.1) if network else (1, "", "Multiple top-level packages discovered", 0.1)

        with tempfile.TemporaryDirectory() as d:
            sandbox = Path(d)
            (sandbox / "pyproject.toml").write_text("[project]\nname='algos'\ndependencies=['numpy']\n")
            with patch.object(sandbox_service, "_run_cmd", side_effect=fake):
                _, manager, setup_error = sandbox_service._prepare_test_environment(sandbox, "docker")
        self.assertIsNone(setup_error)
        self.assertIn("run from source", manager)

    def test_install_failure_surfaces_as_setup_error(self):
        _, setup_error, _ = self._run({"requirements.txt": "nope\n"}, result=(1, "", "No matching distribution", 0.1))
        self.assertIn("No matching distribution", setup_error)


class SourceBuildTests(unittest.TestCase):
    def _run(self, allow=True, build_result=None, setup=None, plant=None):
        calls = []
        seen = {}

        def fake(cmd, cwd, timeout=30, env_extra=None, runtime=None, network=False, **kw):
            calls.append({"cmd": cmd, "cwd": cwd, "network": network, "pip_cache": kw.get("pip_cache")})
            if network and build_result:
                return build_result
            if network:
                (cwd / "x-1.0-py3-none-any.whl").write_text("")
                if plant:
                    plant(cwd)
            else:
                seen["wheel"] = (sandbox / ".patchwork-wheels" / "x-1.0-py3-none-any.whl").is_file()
                seen["wheel_text"] = "".join(
                    f.read_text() for f in (sandbox / ".patchwork-wheels").rglob("*") if f.is_file())
                seen["wheels_is_symlink"] = (sandbox / ".patchwork-wheels").is_symlink()
            return 0, "", "", 0.1

        with tempfile.TemporaryDirectory() as d:
            sandbox = Path(d)
            (sandbox / "requirements.txt").write_text("langdetect==1.0.9\n")
            if setup:
                setup(sandbox)
            with patch.object(sandbox_service, "_run_cmd", side_effect=fake), \
                    patch.object(sandbox_service, "SANDBOX_ALLOW_SOURCE_BUILDS", allow):
                _, _, setup_error = sandbox_service._prepare_test_environment(sandbox, "docker")
        return sandbox, setup_error, calls, seen

    def test_build_step_sees_no_client_code_and_no_shared_cache(self):
        sandbox, _, calls, _ = self._run()
        build = calls[0]
        self.assertTrue(build["network"])
        self.assertNotEqual(build["cwd"], sandbox.resolve())
        self.assertNotIn(sandbox.resolve(), build["cwd"].parents)
        self.assertIn("pip wheel", build["cmd"][2])
        self.assertNotIn("--only-binary", build["cmd"][2])
        self.assertIsNotNone(build["pip_cache"])
        self.assertNotEqual(build["pip_cache"], sandbox_service.PIP_CACHE_DIR)

    def test_install_step_is_offline_from_the_wheelhouse(self):
        sandbox, _, calls, seen = self._run()
        install = calls[1]
        self.assertFalse(install["network"])
        self.assertEqual(install["cwd"], sandbox.resolve())
        self.assertIn("--no-index", install["cmd"][2])
        self.assertIn("--find-links /workspace/.patchwork-wheels", install["cmd"][2])
        self.assertTrue(seen["wheel"])

    def test_failed_build_is_a_setup_error_and_cleans_up(self):
        _, setup_error, calls, _ = self._run(build_result=(1, "", "Failed to build foo", 0.1))
        self.assertIn("Failed to build foo", setup_error)
        self.assertEqual(len(calls), 1)
        self.assertFalse(calls[0]["cwd"].exists())
        self.assertFalse(calls[0]["pip_cache"].exists())

    def test_repo_symlinked_wheels_dir_cannot_redirect_writes_outside(self):
        with tempfile.TemporaryDirectory() as outside:
            _, setup_error, _, seen = self._run(
                setup=lambda sb: (sb / ".patchwork-wheels").symlink_to(outside, target_is_directory=True))
            self.assertIsNone(setup_error)
            self.assertEqual(os.listdir(outside), [])
            self.assertFalse(seen["wheels_is_symlink"])
            self.assertTrue(seen["wheel"])

    def test_repo_dangling_symlink_or_dir_of_links_at_wheels_is_replaced(self):
        with tempfile.TemporaryDirectory() as outside:
            def dangling(sb):
                (sb / ".patchwork-wheels").symlink_to(Path(outside) / "missing", target_is_directory=True)

            def dir_of_links(sb):
                (sb / ".patchwork-wheels").mkdir()
                (sb / ".patchwork-wheels" / "x-1.0-py3-none-any.whl").symlink_to(Path(outside) / "victim.whl")

            (Path(outside) / "victim.whl").write_text("VICTIM")
            for setup in (dangling, dir_of_links):
                _, setup_error, calls, seen = self._run(setup=setup)
                self.assertIsNone(setup_error, setup.__name__)
                self.assertEqual(len(calls), 2, setup.__name__)
                self.assertTrue(seen["wheel"] and not seen["wheels_is_symlink"], setup.__name__)
                self.assertNotIn("VICTIM", seen["wheel_text"], setup.__name__)
            self.assertEqual((Path(outside) / "victim.whl").read_text(), "VICTIM")
            self.assertFalse((Path(outside) / "missing").exists())

    def test_repo_file_named_wheels_dir_is_replaced_not_a_crash(self):
        sandbox, setup_error, calls, seen = self._run(
            setup=lambda sb: (sb / ".patchwork-wheels").write_text("junk"))
        self.assertIsNone(setup_error)
        self.assertEqual(len(calls), 2)
        self.assertTrue(seen["wheel"])

    def test_symlinked_wheel_from_the_build_container_is_not_followed(self):
        with tempfile.TemporaryDirectory() as host:
            secret = Path(host) / "id_ed25519"
            secret.write_text("TOPSECRET")

            def plant(cwd, **kw):
                (cwd / "evil.whl").symlink_to(secret)

            _, setup_error, _, seen = self._run(plant=plant)
            self.assertIsNone(setup_error)
            self.assertNotIn("TOPSECRET", seen["wheel_text"])

    def test_default_stays_wheel_only(self):
        _, _, calls, _ = self._run(allow=False)
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0]["network"])
        self.assertIn("--only-binary=:all:", calls[0]["cmd"][2])


class DockerRunFlagsTests(unittest.TestCase):
    def _docker_cmd(self, cmd, network):
        with tempfile.TemporaryDirectory() as cache, patch.object(sandbox_service, "PIP_CACHE_DIR", Path(cache)), \
                patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")) as run:
            sandbox_service._run_cmd(cmd, cwd=Path("."), runtime="docker", network=network)
        return run.call_args.args[0]

    def test_offline_runs_have_no_network_and_see_the_workspace(self):
        cmd = self._docker_cmd([sandbox_service.VENV_PYTHON, "-m", "pytest"], network=False)
        self.assertIn("--network=none", cmd)
        self.assertNotIn("--network=bridge", cmd)
        self.assertIn("PYTHONPATH=/workspace", cmd)
        # subprocess calls to `python3` inside tests must resolve to the venv interpreter
        self.assertTrue(any(a.startswith("PATH=/workspace/.patchwork-venv/bin:") for a in cmd))
        self.assertNotIn("PIP_CACHE_DIR=/pip-cache", cmd)
        self.assertEqual(cmd[-3:], ["python", "-m", "pytest"])  # host interpreter -> image python

    def test_container_runs_as_the_host_user_who_owns_the_workspace(self):
        # Root with --cap-drop=ALL can't write a mode-700 copy owned by someone else (Linux CI).
        for network in (False, True):
            cmd = self._docker_cmd(["sh", "-c", "true"], network=network)
            self.assertIn("--cap-drop=ALL", cmd)
            self.assertEqual(cmd[cmd.index("--user") + 1], f"{os.getuid()}:{os.getgid()}")

    def test_network_run_mounts_the_given_pip_cache(self):
        with tempfile.TemporaryDirectory() as d, patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")) as run:
            sandbox_service._run_cmd(["sh", "-c", "true"], cwd=Path("."), runtime="docker", network=True, pip_cache=Path(d))
        cmd = run.call_args.args[0]
        self.assertIn(f"{d}:/pip-cache:rw", cmd)
        self.assertNotIn(f"{sandbox_service.PIP_CACHE_DIR}:/pip-cache:rw", cmd)

    def test_network_runs_keep_the_repo_off_sys_path_and_pip_config(self):
        cmd = self._docker_cmd(["sh", "-c", "true"], network=True)
        self.assertIn("--network=bridge", cmd)
        self.assertNotIn("--network=none", cmd)
        self.assertNotIn("PYTHONPATH=/workspace", cmd)
        self.assertIn("PIP_CONFIG_FILE=/dev/null", cmd)
        self.assertEqual(cmd[cmd.index("-w") + 1], "/tmp")


class TargetedTestsTests(unittest.TestCase):
    def test_targeted_test_directory_is_run_not_dropped(self):
        # A targeted directory must reach pytest; it used to be dropped silently, falling
        # back to the repo's root tests/ and reporting on tests nobody asked for.
        with tempfile.TemporaryDirectory() as d:
            sandbox = Path(d)
            (sandbox / "tests").mkdir()
            (sandbox / "pkg" / "tests").mkdir(parents=True)
            with patch.object(sandbox_service, "_prepare_test_environment", return_value=("python", "pip", None)), \
                    patch.object(sandbox_service, "_run_cmd", return_value=(0, "1 passed in 0.1s", "", 0.1)) as run:
                sandbox_service._run_pytest_suite(sandbox, ["pkg/tests"], runtime="docker")
        cmd = run.call_args.args[0]
        self.assertIn("pkg/tests", cmd)
        self.assertNotIn("tests", cmd)


if __name__ == "__main__":
    unittest.main()
