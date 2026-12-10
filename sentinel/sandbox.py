import io
import json
import os
import shlex
import shutil
import tarfile
import tempfile
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

import docker
from docker.errors import DockerException, ImageNotFound

from sentinel.config import Settings


class SandboxError(RuntimeError):
    pass


def merge_test_files(tests: list[dict[str, str]]) -> dict[Path, str]:
    """Combine generated test snippets that target the same test file."""
    grouped: dict[Path, list[str]] = {}
    for test in tests:
        raw_path = test["path"]
        posix_path = PurePosixPath(raw_path.replace("\\", "/"))
        windows_path = PureWindowsPath(raw_path)
        if (posix_path.is_absolute() or windows_path.is_absolute() or windows_path.root or windows_path.drive
                or ".." in posix_path.parts or ".." in windows_path.parts):
            raise SandboxError("Generated test path escapes workspace")
        relative = Path(*posix_path.parts)
        if not ("tests" in relative.parts or ".test." in relative.name or relative.name.startswith("test_")):
            raise SandboxError("Generated tests must use a test directory or test filename")
        grouped.setdefault(relative, []).append(test["content"])
    return {path: "\n\n".join(contents) for path, contents in grouped.items()}


def write_generated_tests(workspace: Path, tests: list[dict[str, str]]) -> list[Path]:
    """Write generated files to a disposable workspace without replacing repository files."""
    written = []
    for relative, content in merge_test_files(tests).items():
        destination = workspace / relative
        if destination.exists():
            raise SandboxError(f"Generated test path already exists in the repository: {relative}")
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(content, encoding="utf-8")
        written.append(relative)
    return written


class DockerSandbox:
    def __init__(self, settings: Settings):
        self.settings = settings

    def run(self, source_dir: Path, tests: list[dict[str, str]], *, test_target: str = "") -> dict[str, Any]:
        """Run tests inside a network-disabled, resource-limited container."""
        runtime = self.settings.sandbox_runtime.strip()
        hardened_runtimes = {"runsc", "kata", "kata-qemu", "kata-clh"}
        if self.settings.sandbox_require_hardened_runtime and runtime not in hardened_runtimes:
            raise SandboxError(
                "SANDBOX_REQUIRE_HARDENED_RUNTIME is enabled; configure SANDBOX_RUNTIME "
                "to an installed hardened runtime such as runsc or kata"
            )
        try:
            setup_command = shlex.split(self.settings.sandbox_setup_command, posix=os.name != "nt")
        except ValueError as exc:
            raise SandboxError(f"Invalid SANDBOX_SETUP_COMMAND: {exc}") from exc
        if self.settings.sandbox_setup_command.strip() and not setup_command:
            raise SandboxError("SANDBOX_SETUP_COMMAND must contain an executable")
        try:
            client = docker.from_env(timeout=self.settings.sandbox_timeout_seconds + 15)
            client.ping()
        except DockerException as exc:
            raise SandboxError(f"Docker is unavailable: {exc}") from exc
        work = Path(tempfile.mkdtemp(prefix="sentinel-run-"))
        try:
            shutil.copytree(source_dir, work, dirs_exist_ok=True, ignore=shutil.ignore_patterns(".git", "node_modules", ".venv", "__pycache__"))
            write_generated_tests(work, tests)
            root = work.resolve()
            # The container runs as an unprivileged UID that differs from the host UID.
            # This is a disposable copy, so grant that UID workspace access.
            for directory, subdirs, files in os.walk(root):
                os.chmod(directory, 0o777)
                for name in files:
                    os.chmod(Path(directory) / name, 0o666)
            is_python = (root / "pyproject.toml").exists() or (root / "pytest.ini").exists() or bool(list(root.glob("**/*.py")))
            if is_python:
                command = ["python", "-m", "pytest", "-q"]
                if test_target:
                    target = Path(test_target)
                    if target.is_absolute() or ".." in target.parts:
                        raise SandboxError("Test target must stay inside the workspace")
                    command.append(target.as_posix())
            else:
                try:
                    package = json.loads((root / "package.json").read_text(encoding="utf-8"))
                    command = ["npm", "test", "--", "--runInBand"] if package.get("scripts", {}).get("test") else ["jest", "--runInBand"]
                except (OSError, json.JSONDecodeError):
                    command = ["jest", "--runInBand"]
            source_mode = self.settings.sandbox_source_mode.strip().lower()
            if source_mode not in {"bind", "archive"}:
                raise SandboxError("SANDBOX_SOURCE_MODE must be 'bind' or 'archive'")
            create_options: dict[str, Any] = {
                "command": ["sleep", str(self.settings.sandbox_timeout_seconds + 30)],
                "network_disabled": True,
                # Docker's archive-copy API cannot write into a read-only container,
                # including when the target is tmpfs. Local Docker uses a disposable
                # bind mount to keep the rest of the root filesystem read-only. For
                # a remote daemon (such as Compose with a shared Docker socket), use
                # archive transfer into the disposable container overlay instead.
                "read_only": source_mode == "bind",
                "tmpfs": {"/tmp": "rw,noexec,nosuid,size=256m"},
                "working_dir": "/workspace",
                "user": "10001:10001",
                "mem_limit": "1g",
                "nano_cpus": 1_000_000_000,
                "pids_limit": 128,
                "cap_drop": ["ALL"],
                "security_opt": ["no-new-privileges:true"],
                "privileged": False,
            }
            if runtime:
                create_options["runtime"] = runtime
            if source_mode == "bind":
                create_options["volumes"] = {str(root): {"bind": "/workspace", "mode": "rw"}}
            image_id = client.images.get(self.settings.sandbox_image).attrs.get("Id", self.settings.sandbox_image)
            container = client.containers.create(self.settings.sandbox_image, **create_options)
            try:
                container.start()
                if source_mode == "archive":
                    archive = io.BytesIO()
                    with tarfile.open(fileobj=archive, mode="w") as bundle:
                        for item in root.iterdir():
                            bundle.add(item, arcname=item.name, filter=self._archive_filter)
                    if not container.put_archive("/workspace", archive.getvalue()):
                        raise SandboxError("Could not transfer source into the isolated sandbox")
                environment = {
                    "PYTHONDONTWRITEBYTECODE": "1",
                    "PYTEST_ADDOPTS": "-p no:cacheprovider",
                    "PYTHONPATH": "/workspace/.sentinel-deps:/workspace:/workspace/src:/workspace/lib",
                }
                if setup_command:
                    setup_executor = ThreadPoolExecutor(max_workers=1)
                    setup_execution = setup_executor.submit(
                        container.exec_run, setup_command, stdout=True, stderr=True, user="10001:10001",
                        workdir="/workspace", environment=environment,
                    )
                    try:
                        setup_code, setup_output = setup_execution.result(timeout=self.settings.sandbox_timeout_seconds)
                    except FutureTimeoutError:
                        container.kill()
                        return {
                            "exit_code": 124,
                            "output": f"[DEPENDENCY_SETUP_ERROR] Sandboxed dependency setup timed out after {self.settings.sandbox_timeout_seconds}s",
                            "command": setup_command,
                            "image_id": image_id,
                        }
                    finally:
                        setup_executor.shutdown(wait=False, cancel_futures=True)
                    if isinstance(setup_output, tuple):
                        setup_output = b"".join(part or b"" for part in setup_output)
                    setup_text = setup_output.decode("utf-8", "replace")[-30_000:]
                    if setup_code != 0:
                        return {
                            "exit_code": 125,
                            "output": "[DEPENDENCY_SETUP_ERROR] Sandboxed dependency setup failed.\n" + setup_text,
                            "command": setup_command,
                            "image_id": image_id,
                        }
                executor = ThreadPoolExecutor(max_workers=1)
                execution = executor.submit(
                    container.exec_run, command, stdout=True, stderr=True, user="10001:10001",
                    workdir="/workspace", environment=environment,
                )
                try:
                    code, output = execution.result(timeout=self.settings.sandbox_timeout_seconds)
                except FutureTimeoutError:
                    container.kill()
                    try:
                        execution.result(timeout=5)
                    except Exception:
                        pass
                    return {"exit_code": 124, "output": f"Sandbox timed out after {self.settings.sandbox_timeout_seconds}s",
                            "command": command, "image_id": image_id}
                finally:
                    executor.shutdown(wait=False, cancel_futures=True)
                if isinstance(output, tuple):
                    output = b"".join(part or b"" for part in output)
                return {"exit_code": code, "output": output.decode("utf-8", "replace")[-30_000:], "command": command, "image_id": image_id}
            except Exception as exc:
                try:
                    container.kill()
                except Exception:
                    pass
                return {"exit_code": 124, "output": f"Sandbox timed out or failed: {exc}", "command": command, "image_id": image_id}
            finally:
                container.remove(force=True)
        except ImageNotFound as exc:
            raise SandboxError(f"Sandbox image {self.settings.sandbox_image!r} is missing; build it with docker build -t {self.settings.sandbox_image} .") from exc
        except Exception as exc:
            if isinstance(exc, SandboxError):
                raise
            return {"exit_code": 124, "output": f"Sandbox execution failed: {exc}"}
        finally:
            shutil.rmtree(work, ignore_errors=True)
            client.close()

    @staticmethod
    def _archive_filter(info: tarfile.TarInfo) -> tarfile.TarInfo:
        info.uid = info.gid = 10001
        info.uname = info.gname = "sentinel"
        info.mode = 0o777 if info.isdir() else 0o666
        return info

