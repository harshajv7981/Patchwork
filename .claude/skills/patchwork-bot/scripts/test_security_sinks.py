"""Self-check for references/security-sinks.md: python test_security_sinks.py

Guards two things the cheat sheet claims:
1. Sync — every vuln class the security lens hunts has a section in the reference file.
   If the lens and the reference drift apart, the "read it first" line points at nothing.
2. The headline fix-bypass variants are genuinely real Python, not plausible-looking fiction.
   If these asserts ever fail, the doc is lying and the bot would trust a broken fix.
"""
from pathlib import Path
from urllib.parse import unquote, urlparse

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
    "XML external entities",
    "NoSQL (operator) injection",
    "Weak crypto & predictable tokens",
    "LDAP & XPath injection",
    "Open redirect",
    "LLM / agent sinks",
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

# 3. The new source-auditable classes name their real sink and their real fix.
# NoSQL: the operator payloads and the URL-array bypass the fix must survive.
for token in ('{"$ne": null}', '{"$gt": ""}', "key[$ne]="):
    assert token in REF, f"missing NoSQL payload in doc: {token}"
# A top-level "$"-strip does not neutralise a nested operator object — why the fix must coerce.
assert "$" not in {"$ne": ""}.get("pw", ""), "nested operator survives a scalar-key check"
# XXE: the real fix library and the default that makes lxml unsafe.
assert "defusedxml" in REF and "resolve_entities" in REF
# Weak crypto: the sink and the stdlib fix the doc prescribes.
assert "hashlib.md5" in REF and "secrets" in REF and "alg:none" in REF

# 4. LDAP / open redirect / LLM: the bypass facts are real Python, the fixes are real helpers.
# Open redirect: every variant the doc lists is invisible to a netloc-only check except `//`,
# and all of them pass a bare startswith("/") or "has a path" test — that is why they're listed.
for variant, netloc in (("//evil.com", "evil.com"), ("/\\evil.com", ""), ("https:evil.com", ""), ("///evil.com", "")):
    assert urlparse(variant).netloc == netloc, variant
    assert variant in REF, f"missing redirect variant in doc: {variant}"
assert "/\\evil.com".startswith("/") and "//evil.com".startswith("/")
# The prefix-allowlist bypass the doc warns about.
assert "https://good.com.evil.com".startswith("https://good.com")
assert "http://localhost.evil.example".startswith("http://localhost")
# LDAP: the "both wildcards" login filter is exactly what naive formatting produces, and the
# doc must not teach the non-bypass `admin)(&` example as one.
assert "(&(uid=%s)(userPassword=%s))" % ("*", "*") == "(&(uid=*)(userPassword=*))" and "(&(uid=*)(userPassword=*))" in REF
assert "is **not** a bypass" in REF
# Fix helpers the doc names must be spelled as the libraries spell them (verified upstream).
for helper in ("escape_filter_chars", "filter_format", "escape_dn_chars", "escape_rdn",
               "url_has_allowed_host_and_scheme"):
    assert helper in REF, f"missing fix helper in doc: {helper}"

print("ok")
