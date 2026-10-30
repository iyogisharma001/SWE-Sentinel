from pathlib import Path

import pytest

from sentinel.sandbox import SandboxError, merge_test_files, write_generated_tests


def test_generated_tests_with_same_path_are_combined():
    tests = [
        {"path": "tests/test_auth.py", "content": "def test_missing_subject():\n    assert True"},
        {"path": "tests/test_auth.py", "content": "def test_empty_subject():\n    assert True"},
    ]

    merged = merge_test_files(tests)

    file_path = Path("tests/test_auth.py")
    assert list(merged) == [file_path]
    assert "def test_missing_subject" in merged[file_path]
    assert "def test_empty_subject" in merged[file_path]


@pytest.mark.parametrize("path", ["../outside.py", "/absolute/test_auth.py", "src/not_a_test.py"])
def test_generated_test_path_must_stay_in_test_directory(path):
    with pytest.raises(SandboxError):
        merge_test_files([{"path": path, "content": "def test_ok(): pass"}])


def test_generated_test_is_written_to_its_own_file(tmp_path):
    write_generated_tests(tmp_path, [{"path": "tests/test_sentinel_generated_42.py",
                                      "content": "def test_generated():\n    assert True"}])
    assert (tmp_path / "tests/test_sentinel_generated_42.py").read_text().startswith("def test_generated")


def test_generated_test_does_not_overwrite_an_existing_repo_file(tmp_path):
    destination = tmp_path / "tests/test_sentinel_generated_42.py"
    destination.parent.mkdir()
    destination.write_text("keep this")
    with pytest.raises(SandboxError, match="already exists"):
        write_generated_tests(tmp_path, [{"path": "tests/test_sentinel_generated_42.py", "content": "replace"}])
    assert destination.read_text() == "keep this"
