import json
import pathlib
import re
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
LOCAL_PATH_RE = re.compile(r"(?:/Users/[A-Za-z0-9._-]+|C:\\Users\\[A-Za-z0-9._-]+)")
SECRET_RE = re.compile(
    r"(?:gh" + r"p_[A-Za-z0-9]{20,}|github" + r"_pat_[A-Za-z0-9_]{20,}|"
    r"sk-[A-Za-z0-9_-]{24,}|AKIA[0-9A-Z]{16}|-----BEGIN [A-Z ]*PRIVATE KEY-----)"
)
SKIP_DIRS = {".git", "__pycache__", ".venv", "build", "dist", ".pytest_cache"}


def _iter_text_files():
    for path in ROOT.rglob("*"):
        if not path.is_file():
            continue
        if any(part in SKIP_DIRS or part.endswith(".egg-info") for part in path.parts):
            continue
        if path.suffix in {".pyc", ".pyo", ".so", ".dylib", ".whl"}:
            continue
        if path.name == "test_hygiene.py":
            continue
        yield path


class HygieneTests(unittest.TestCase):
    def test_required_files_exist(self):
        for relative in (
            "LICENSE", "README.md", "SECURITY.md", "CONTRIBUTING.md",
            "CITATION.cff", "llms.txt", "pyproject.toml", "setup.py",
            "examples/guardian_config.example.json", ".github/workflows/ci.yml",
        ):
            self.assertTrue((ROOT / relative).is_file(), relative)

    def test_no_local_user_paths(self):
        hits = [
            str(p.relative_to(ROOT))
            for p in _iter_text_files()
            if LOCAL_PATH_RE.search(p.read_text(encoding="utf-8", errors="ignore"))
        ]
        self.assertEqual(hits, [])

    def test_no_secret_tokens(self):
        hits = [
            str(p.relative_to(ROOT))
            for p in _iter_text_files()
            if p.name != "test_retry.py" and SECRET_RE.search(p.read_text(encoding="utf-8", errors="ignore"))
        ]
        self.assertEqual(hits, [])

    def test_citation_has_required_fields(self):
        text = (ROOT / "CITATION.cff").read_text(encoding="utf-8")
        for field in ("cff-version: 1.2.0", "title:", "version: 0.2.0", "license: MIT", "authors:"):
            self.assertIn(field, text)

    def test_example_is_valid_json(self):
        data = json.loads((ROOT / "examples/guardian_config.example.json").read_text(encoding="utf-8"))
        self.assertEqual(data["consecutive_online"], 2)


if __name__ == "__main__":
    unittest.main()
