"""Run one tiny generated test in the configured Docker sandbox."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory

from sentinel.config import Settings
from sentinel.sandbox import DockerSandbox


def main() -> int:
    with TemporaryDirectory(prefix="sentinel-smoke-source-") as directory:
        source = Path(directory)
        (source / "mathutil.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        generated = {
            "path": "tests/test_sentinel_generated_smoke.py",
            "content": "from mathutil import add\n\ndef test_add():\n    assert add(2, 3) == 5\n",
            "rationale": "Confirms the configured sandbox can run one generated test.",
        }
        settings = Settings(
            _env_file=None,
            sandbox_image=os.environ.get("SANDBOX_IMAGE", "swe-sentinel-sandbox:latest"),
            sandbox_source_mode="archive",
            sandbox_timeout_seconds=30,
        )
        result = DockerSandbox(settings).run(source, [generated], test_target=generated["path"])
    print(f"Sandbox exit code: {result['exit_code']}")
    print(result["output"])
    if result.get("image_id"):
        print(f"Sandbox image ID: {result['image_id']}")
    return 0 if result["exit_code"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
