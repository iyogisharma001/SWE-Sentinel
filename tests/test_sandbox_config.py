from threading import Event

import pytest

from sentinel.config import Settings
from sentinel.sandbox import DockerSandbox, SandboxError


class FakeContainer:
    def __init__(self, delay: Event | None = None):
        self.delay = delay
        self.killed = False
        self.removed = False

    def start(self):
        pass

    def put_archive(self, path, data):
        return True

    def exec_run(self, *args, **kwargs):
        if self.delay:
            self.delay.wait(timeout=2)
        return 0, b"sandbox output"

    def kill(self):
        self.killed = True
        if self.delay:
            self.delay.set()

    def remove(self, force=False):
        self.removed = True


class FakeClient:
    def __init__(self, container):
        self.container = container
        self.options = None
        self.images = self
        self.containers = self

    def ping(self):
        return True

    def get(self, image):
        return type("Image", (), {"attrs": {"Id": "sha256:test"}})()

    def create(self, image, **options):
        self.options = options
        return self.container

    def close(self):
        pass


@pytest.mark.parametrize("source_mode,read_only", [("bind", True), ("archive", False)])
def test_container_has_isolation_and_resource_limits(tmp_path, monkeypatch, source_mode, read_only):
    source = tmp_path / "source"
    source.mkdir()
    (source / "app.py").write_text("value = 1")
    container = FakeContainer()
    client = FakeClient(container)
    monkeypatch.setattr("sentinel.sandbox.docker.from_env", lambda **kwargs: client)
    settings = Settings(sandbox_source_mode=source_mode, sandbox_timeout_seconds=90)

    DockerSandbox(settings).run(source, [])

    options = client.options
    assert options["network_disabled"] is True
    assert options["mem_limit"] == "1g"
    assert options["nano_cpus"] == 1_000_000_000
    assert options["pids_limit"] == 128
    assert options["user"] == "10001:10001"
    assert options["cap_drop"] == ["ALL"]
    assert "no-new-privileges:true" in options["security_opt"]
    assert options["read_only"] is read_only
    assert options["command"] == ["sleep", "120"]
    assert container.removed


def test_sandbox_timeout_kills_container(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.mkdir()
    (source / "app.py").write_text("value = 1")
    container = FakeContainer(delay=Event())
    client = FakeClient(container)
    monkeypatch.setattr("sentinel.sandbox.docker.from_env", lambda **kwargs: client)
    settings = Settings(sandbox_timeout_seconds=1)

    result = DockerSandbox(settings).run(source, [])

    assert result["exit_code"] == 124
    assert "timed out" in result["output"]
    assert container.killed


def test_operator_setup_command_runs_inside_network_disabled_container(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.mkdir()
    (source / "app.py").write_text("value = 1")
    container = FakeContainer()
    calls = []

    def run(*args, **kwargs):
        calls.append((args, kwargs))
        return 0, b""

    container.exec_run = run
    client = FakeClient(container)
    monkeypatch.setattr("sentinel.sandbox.docker.from_env", lambda **kwargs: client)
    settings = Settings(_env_file=None, sandbox_setup_command="python -m pip --version")

    result = DockerSandbox(settings).run(source, [])

    assert result["exit_code"] == 0
    assert len(calls) == 2
    assert calls[0][0][0] == ["python", "-m", "pip", "--version"]
    assert calls[0][1]["workdir"] == "/workspace"
    assert "/workspace/src" in calls[0][1]["environment"]["PYTHONPATH"]
    assert calls[1][0][0] == ["python", "-m", "pytest", "-q"]


def test_dependency_setup_failure_is_reported_without_running_tests(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.mkdir()
    (source / "app.py").write_text("value = 1")
    container = FakeContainer()
    calls = []

    def run(*args, **kwargs):
        calls.append(args)
        return (1, b"No matching distribution found") if len(calls) == 1 else (0, b"should not run")

    container.exec_run = run
    client = FakeClient(container)
    monkeypatch.setattr("sentinel.sandbox.docker.from_env", lambda **kwargs: client)
    settings = Settings(_env_file=None, sandbox_setup_command="python install_deps.py")

    result = DockerSandbox(settings).run(source, [])

    assert result["exit_code"] == 125
    assert "[DEPENDENCY_SETUP_ERROR]" in result["output"]
    assert "No matching distribution" in result["output"]
    assert len(calls) == 1


def test_hardened_runtime_can_be_required_before_docker_access(tmp_path, monkeypatch):
    settings = Settings(_env_file=None, sandbox_require_hardened_runtime=True)
    monkeypatch.setattr("sentinel.sandbox.docker.from_env", lambda **kwargs: pytest.fail("must fail closed before Docker access"))

    with pytest.raises(SandboxError, match="SANDBOX_RUNTIME"):
        DockerSandbox(settings).run(tmp_path, [])


def test_hardened_runtime_is_passed_to_docker(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.mkdir()
    (source / "app.py").write_text("value = 1")
    container = FakeContainer()
    client = FakeClient(container)
    monkeypatch.setattr("sentinel.sandbox.docker.from_env", lambda **kwargs: client)
    settings = Settings(_env_file=None, sandbox_runtime="runsc", sandbox_require_hardened_runtime=True)

    DockerSandbox(settings).run(source, [])

    assert client.options["runtime"] == "runsc"
