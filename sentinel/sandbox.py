import io
import json
import os
import shutil
import tarfile
import tempfile
from pathlib import Path
from typing import Any

import docker
from docker.errors import DockerException, ImageNotFound

from sentinel.config import Settings


class SandboxError(RuntimeError):
    pass


class DockerSandbox:
    def __init__(self, settings: Settings):
        self.settings = settings

    def run(self, source_dir: Path, tests: list[dict[str, str]]) -> dict[str, Any]:
        """Run tests inside a network-disabled, resource-limited container."""
        try:
            client = docker.from_env(timeout=self.settings.sandbox_timeout_seconds + 15)
            client.ping()
        except DockerException as exc:
            raise SandboxError(f"Docker is unavailable: {exc}") from exc
        work = Path(tempfile.mkdtemp(prefix="sentinel-run-"))
        try:
            shutil.copytree(source_dir, work, dirs_exist_ok=True, ignore=shutil.ignore_patterns(".git", "node_modules", ".venv", "__pycache__"))
            for test in tests:
                relative = Path(test["path"])
                if relative.is_absolute() or ".." in relative.parts:
                    raise SandboxError("Generated test path escapes workspace")
                if not ("tests" in relative.parts or ".test." in relative.name or relative.name.startswith("test_")):
                    raise SandboxError("Generated tests must use a test directory or test filename")
                destination = work / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_text(test["content"], encoding="utf-8")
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
            else:
                try:
                    package = json.loads((root / "package.json").read_text(encoding="utf-8"))
                    command = ["npm", "test", "--", "--runInBand"] if package.get("scripts", {}).get("test") else ["jest", "--runInBand"]
                except (OSError, json.JSONDecodeError):
                    command = ["jest", "--runInBand"]
            # Send a tar archive through the Docker API instead of bind-mounting a
            # service-container path, which may not exist on the Docker host.
            archive = io.BytesIO()
            with tarfile.open(fileobj=archive, mode="w") as bundle:
                for item in root.iterdir():
                    bundle.add(item, arcname=item.name, filter=self._archive_filter)
            create_options: dict[str, Any] = {
                "command": ["sleep", str(self.settings.sandbox_timeout_seconds + 30)],
                "network_disabled": True,
                "read_only": True,
                "tmpfs": {"/tmp": "rw,noexec,nosuid,size=256m", "/workspace": "rw,exec,nosuid,size=1g"},
                "working_dir": "/workspace",
                "mem_limit": "1g",
                "nano_cpus": 1_000_000_000,
                "pids_limit": 128,
                "cap_drop": ["ALL"],
                "security_opt": ["no-new-privileges:true"],
                "privileged": False,
            }
            if self.settings.sandbox_runtime:
                create_options["runtime"] = self.settings.sandbox_runtime
            image_id = client.images.get(self.settings.sandbox_image).attrs.get("Id", self.settings.sandbox_image)
            container = client.containers.create(self.settings.sandbox_image, **create_options)
            try:
                container.start()
                if not container.put_archive("/workspace", archive.getvalue()):
                    raise SandboxError("Could not transfer source into the isolated sandbox")
                code, output = container.exec_run(command, stdout=True, stderr=True, user="10001:10001",
                                                  workdir="/workspace", environment={"PYTHONDONTWRITEBYTECODE": "1", "PYTEST_ADDOPTS": "-p no:cacheprovider"})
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

