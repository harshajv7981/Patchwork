"""Self-check for references/security-sinks.md: python test_security_sinks.py

Guards two things the cheat sheet claims:
1. Sync — every vuln class the security lens hunts has a section in the reference file.
   If the lens and the reference drift apart, the "read it first" line points at nothing.
2. The headline fix-bypass variants are genuinely real Python, not plausible-looking fiction.
   If these asserts ever fail, the doc is lying and the bot would trust a broken fix.
"""
from pathlib import Path
from urllib.parse import unquote

REF = (Path(__file__).parent.parent / "references" / "security-sinks.md").read_text()

# 1. Sync: each class named in the security lens appears as a section heading.
for heading in (
    "Deserialization",
    "Command injection",
    "Path traversal",
    "File upload",
    "SSRF",
    "SQL injection",
    "Template injection",
    "Auth / permission bypass",
    "Secrets written to logs",
):
    assert f"## {heading}" in REF, f"missing section: {heading}"

# 2. The bypass variants are real.
# Path traversal: a single-pass "../" strip leaves a working "../" (that's why ....// is listed).
assert "....//".replace("../", "") == "../"
# URL-encoded traversal decodes to a real separator.
assert unquote("..%2f") == "../"
assert unquote("%2e%2e%2f") == "../"
# Double-encoding survives one decode and yields traversal on the second.
assert unquote("..%252f") == "..%2f"
assert unquote(unquote("..%252f")) == "../"
# Command-injection operators the cheat sheet tells the fix to survive are all present.
for op in (";id", "|id", "&&id", "$(id)"):
    assert op in REF, f"missing injection operator in doc: {op}"

print("ok")
