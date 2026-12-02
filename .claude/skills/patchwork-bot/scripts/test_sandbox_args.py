"""Self-check for sandbox.py --python: python test_sandbox_args.py"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import sandbox  # noqa: E402

avail = ["3.12", "3.13", "3.14", "3.15"]
assert sandbox.pythons_to_try("3.13", ">=3.14", avail) == ["3.13"]  # forced beats requires-python
assert sandbox.pythons_to_try("3.11", None, avail) == []             # not built -> nothing to try
assert sandbox.pythons_to_try(None, ">=3.13", avail) == ["3.15", "3.14", "3.13"]
assert sandbox.pythons_to_try(None, None, avail) == ["3.15", "3.14", "3.13", "3.12"]
print("ok")
