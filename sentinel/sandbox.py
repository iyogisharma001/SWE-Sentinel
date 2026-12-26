import io
import json
import os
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
        if (
            posix_path.is_absolute()
            or windows_path.is_absolute()
            or windows_path.root
            or windows_path.drive
            or ".." in posix_path.parts
            or ".." in windows_path.parts
        ):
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


# Commands and environment used inside the container.
_PYTEST = ["python", "-m", "pytest", "-q"]
_JEST = ["jest", "--runInBand"]
_EXEC_ENV = {"PYTHONDONTWRITEBYTECODE": "1", "PYTEST_ADDOPTS": "-p no:cacheprovider"}
_SANDBOX_USER = "10001:10001"


def prepare_workspace(source_dir: Path, tests: list[dict[str, str]]) -> Path:
    """Copy the source to a disposable directory, add generated tests, and open permissions."""
    work = Path(tempfile.mkdtemp(prefix="sentinel-run-"))
    try:
        shutil.copytree(
            source_dir,
            work,
            dirs_exist_ok=True,
            ignore=shutil.ignore_patterns(".git", "node_modules", ".venv", "__pycache__"),
        )
        write_generated_tests(work, tests)
    except BaseException:
        shutil.rmtree(work, ignore_errors=True)
        raise
    # The container runs as an unprivileged UID that differs from the host UID.
    # This is a disposable copy, so grant that UID workspace access.
    for directory, _, files in os.walk(work):
        os.chmod(directory, 0o777)
        for name in files:
            os.chmod(Path(directory) / name, 0o666)
    return work


def test_command(root: Path, test_target: str = "") -> list[str]:
    """Pick pytest for Python projects, otherwise npm test / jest."""
    is_python = (root / "pyproject.toml").exists() or (root / "pytest.ini").exists() or any(root.glob("**/*.py"))
    if is_python:
        if not test_target:
            return list(_PYTEST)
        target = Path(test_target)
        if target.is_absolute() or ".." in target.parts:
            raise SandboxError("Test target must stay inside the workspace")
        return [*_PYTEST, target.as_posix()]
    try:
        package = json.loads((root / "package.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return list(_JEST)
    return ["npm", "test", "--", "--runInBand"] if package.get("scripts", {}).get("test") else list(_JEST)


test_command.__test__ = False  # not a pytest test despite the name


class DockerSandbox:
    def __init__(self, settings: Settings):
        self.settings = settings

    def run(self, source_dir: Path, tests: list[dict[str, str]], *, test_target: str = "") -> dict[str, Any]:
        """Run tests inside a network-disabled, resource-limited container."""
        try:
            client = docker.from_env(timeout=self.settings.sandbox_timeout_seconds + 15)
            client.ping()
        except DockerException as exc:
            raise SandboxError(f"Docker is unavailable: {exc}") from exc
        work: Path | None = None
        try:
            work = prepare_workspace(source_dir, tests)
            root = work.resolve()
            command = test_command(root, test_target)
            source_mode = self._source_mode()
            image_id = client.images.get(self.settings.sandbox_image).attrs.get("Id", self.settings.sandbox_image)
            options = self._container_options(root, source_mode)
            container = client.containers.create(self.settings.sandbox_image, **options)
            try:
                result = self._execute(container, root, source_mode, command)
            except Exception as exc:
                self._kill_quietly(container)
                result = {"exit_code": 124, "output": f"Sandbox timed out or failed: {exc}"}
            finally:
                container.remove(force=True)
            return {**result, "command": command, "image_id": image_id}
        except ImageNotFound as exc:
            raise SandboxError(
                f"Sandbox image {self.settings.sandbox_image!r} is missing; "
                f"build it with docker build -t {self.settings.sandbox_image} ."
            ) from exc
        except SandboxError:
            raise
        except Exception as exc:
            return {"exit_code": 124, "output": f"Sandbox execution failed: {exc}"}
        finally:
            if work is not None:
                shutil.rmtree(work, ignore_errors=True)
            client.close()

    def _source_mode(self) -> str:
        mode = self.settings.sandbox_source_mode.strip().lower()
        if mode not in {"bind", "archive"}:
            raise SandboxError("SANDBOX_SOURCE_MODE must be 'bind' or 'archive'")
        return mode

    def _container_options(self, root: Path, source_mode: str) -> dict[str, Any]:
        options: dict[str, Any] = {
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
            "user": _SANDBOX_USER,
            "mem_limit": "1g",
            "nano_cpus": 1_000_000_000,
            "pids_limit": 128,
            "cap_drop": ["ALL"],
            "security_opt": ["no-new-privileges:true"],
            "privileged": False,
        }
        if self.settings.sandbox_runtime:
            options["runtime"] = self.settings.sandbox_runtime
        if source_mode == "bind":
            options["volumes"] = {str(root): {"bind": "/workspace", "mode": "rw"}}
        return options

    def _execute(self, container: Any, root: Path, source_mode: str, command: list[str]) -> dict[str, Any]:
        """Start the container, copy source if needed, and run the command under a wall-clock timeout."""
        container.start()
        if source_mode == "archive":
            self._copy_into(container, root)
        executor = ThreadPoolExecutor(max_workers=1)
        execution = executor.submit(
            container.exec_run,
            command,
            stdout=True,
            stderr=True,
            user=_SANDBOX_USER,
            workdir="/workspace",
            environment=_EXEC_ENV,
        )
        try:
            code, output = execution.result(timeout=self.settings.sandbox_timeout_seconds)
        except FutureTimeoutError:
            container.kill()
            try:
                execution.result(timeout=5)
            except Exception:
                pass
            return {"exit_code": 124, "output": f"Sandbox timed out after {self.settings.sandbox_timeout_seconds}s"}
        finally:
            executor.shutdown(wait=False, cancel_futures=True)
        if isinstance(output, tuple):
            output = b"".join(part or b"" for part in output)
        return {"exit_code": code, "output": output.decode("utf-8", "replace")[-30_000:]}

    def _copy_into(self, container: Any, root: Path) -> None:
        archive = io.BytesIO()
        with tarfile.open(fileobj=archive, mode="w") as bundle:
            for item in root.iterdir():
                bundle.add(item, arcname=item.name, filter=self._archive_filter)
        if not container.put_archive("/workspace", archive.getvalue()):
            raise SandboxError("Could not transfer source into the isolated sandbox")

    @staticmethod
    def _kill_quietly(container: Any) -> None:
        try:
            container.kill()
        except Exception:
            pass

    @staticmethod
    def _archive_filter(info: tarfile.TarInfo) -> tarfile.TarInfo:
        info.uid = info.gid = 10001
        info.uname = info.gname = "sentinel"
        info.mode = 0o777 if info.isdir() else 0o666
        return info
