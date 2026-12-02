# Security sinks & proof cheat sheet (Python source audit)

For the **security hunter lens** and the **prove / cold-review** steps. This is for auditing a
Python *library's own source* in the offline sandbox against a local clone — not for sending
traffic anywhere. The point of the hunt is a failing test that *demonstrates impact*; the point
of the fix check is that the fix holds against the **bypass variants**, not just the one input.

Distilled (Python-relevant parts only) from Claude-BugHunter's `hunt-*` skills and its
`docs/disclosed-reports/` pattern libraries,
<https://github.com/elementalsouls/Claude-BugHunter> (content CC BY 4.0, Sachin Sharma).
Most of that material is live-web payloads; only the source-level sinks, the false-positive
discipline, and the fix-bypass variants are kept here.

How to read each class:
- **Sinks** — what to `grep` for: the dangerous call reached from a public entry point.
- **Source** — the attacker-controlled input that must reach the sink for it to count.
- **NOT proof** — signals that look like the bug but aren't; drop the finding if that's all you have.
- **Fix-bypass** — inputs a naive fix still lets through. A fix that doesn't survive these is incomplete.

---

## Deserialization → RCE (almost always critical)

- **Sinks:** `pickle.load(s)`, `cPickle`, `yaml.load(x)` without `Loader=SafeLoader`,
  `torch.load` without `weights_only=True`, `jsonpickle.decode`, `dill.load`, `shelve`,
  `pandas.read_pickle`, `numpy.load(..., allow_pickle=True)`, `marshal.loads`, `eval`/`exec` on input.
- **Source:** the deserialized bytes/string come from a file path, request body, cache, or
  model file the caller does not control (e.g. a downloaded model, an uploaded `.pkl`).
- **NOT proof:** that `pickle` is imported. The call must be reachable with attacker bytes.
- **Proof:** a `poc_test.py` whose payload's `__reduce__` writes a marker file outside the temp
  root (or runs a marker command) when the sink runs, inside the sandbox.
- **Fix-bypass:** `yaml.load(x, Loader=yaml.Loader)` and `FullLoader` are still unsafe for
  arbitrary tags on older PyYAML — only `SafeLoader`/`safe_load` is safe. `weights_only=True`
  is the torch fix. A try/except around the load does **not** fix it.

## Command injection → RCE

- **Sinks:** `os.system`, `os.popen`, `subprocess.*(..., shell=True)`, `commands.*`,
  `subprocess` with a **string-built argv**, `pty.spawn`, `eval`/`exec`.
- **Source:** any part of the command string comes from input (filename, URL, field, config
  value the caller passes through).
- **Operators to prove it (append to the tainted value):** `;id` · `|id` · `&&id` ·
  `$(id)` · `` `id` ``. Shell metachar reaching the shell = injection.
- **NOT proof:** `shell=True` with a fully literal, constant command. No taint, no bug.
- **Proof:** the injected marker command runs in the sandbox (writes its marker file).
- **Fix-bypass:** `shlex.quote` on **one** arg but still `shell=True` with others unquoted;
  a blocklist of `;|&` that misses `$()`, backtick, newline, or `>`/`<`. The real fix is
  `shell=False` with a list argv, or `shlex.quote` on every interpolated value.

## Path traversal / zip slip / LFI

- **Sinks:** `open(path)`, `os.path.join(root, user)`, `send_file`, `shutil.copy`,
  `tarfile.extractall`, `zipfile.extractall`, `os.remove`, `Path(root) / user`.
- **Source:** a filename, archive member name, or path component from input.
- **NOT proof:** the code *echoes* your path back in an error (`failed to open '/x/../etc/passwd'`)
  — that's the formatter, not a read. A different status/error for `../` than for a normal
  name is not a read either. Proof is the **file contents** (or a write landing outside root).
- **Proof:** in the sandbox, the read returns a planted secret from outside the intended dir,
  or `extractall` writes a member to a path outside the temp root.
- **Fix-bypass (test every fix against these):**
  `../` · `....//` (collapses to `../` after a single `../`-strip) · `..%2f` and `%2e%2e%2f`
  (URL-encoded) · `..%252f` (double-encoded, decoded twice) · `..\` (Windows sep) ·
  absolute path (`/etc/passwd`) when the root is only prepended. The correct fix resolves the
  real path (`os.path.realpath`) and checks it is under the root with `os.path.commonpath`,
  not string filtering.

## File upload (where a library accepts uploaded files)

- **Sinks:** saving an upload by its client filename; trusting `Content-Type`; extracting an
  archive; parsing XML in a DOCX/ZIP; `ImageMagick`/`PIL` on an attacker file.
- **NOT proof:** a magic-byte check alone, or a MIME check alone — each is bypassable.
- **Fix-bypass:** double extension (`x.jpg.py`), case (`.Py`), magic-byte prefix (`GIF89a;`
  before code), null byte (`x.py\0.jpg` on old stdlib), zip-slip members (`../`), MIME spoof.
  Correct fix: generate the stored name (UUID), allowlist the final extension, validate by
  parsing with the real library, and resolve extracted paths under the root.

## SSRF (URL-fetching helpers)

- **Sinks:** `requests.get(url)`, `urllib.request.urlopen`, `httpx`, `aiohttp`, `socket.connect`
  on a URL/host from input.
- **Source:** the URL or host comes from input (an import-by-URL, a webhook, a link-preview).
- **NOT proof:** the code echoing the URL in an error, a different status for an internal vs
  external URL, or a delay. Network is **off** in the sandbox, so never make a real request.
- **Proof:** monkeypatch the HTTP call and assert the code *would* request an internal address
  (`169.254.169.254`, `localhost`, a `file://`/`gopher://` scheme) given the attacker URL.
- **Fix-bypass:** a blocklist of `localhost`/`127.0.0.1` that misses `0.0.0.0`,
  `[::]`, `169.254.169.254`, decimal/octal/hex IPs, a redirect to an internal host, or
  DNS-rebinding. Correct fix: resolve the host, reject private/link-local ranges, and pin the
  connection to the validated IP (and disallow non-HTTP schemes).

## SQL injection

- **Sinks:** cursor `execute(f"... {x} ...")` / `% x` / `+ x` / `.format(x)`; ORM raw
  fragments: Django `.extra`/`RawSQL`/`.raw`, SQLAlchemy `text()` with interpolation,
  `Model.objects.raw`, Sequelize-style raw.
- **Source:** the interpolated value comes from input; parameterized queries (`execute(sql, params)`)
  are **not** this bug.
- **NOT proof:** page hints or a stack trace alone. Proof is extracted data or an altered query
  result in the sandbox against a seeded SQLite/throwaway DB.
- **Fix-bypass:** quoting quotes by hand; an allowlist that still interpolates into `ORDER BY`
  or identifiers. Correct fix: bound parameters, or an identifier allowlist for things that
  can't be bound.

## Template injection (SSTI)

- **Sinks:** `Template(user_string)` / `Environment().from_string(user)` (Jinja2),
  `.render(` on a template whose **source** is built from input, Mako/Django `Template` on input.
- **NOT proof:** `{{7*7}}` → `49` confirms an injection point but is **not** impact. Don't
  report arithmetic alone; it also false-negatives when the input is echoed in an attribute.
- **Proof:** in the sandbox, a Jinja2 payload reaching `os` via
  `{{config.__class__.__init__.__globals__['os'].popen('id').read()}}` runs the marker command.
  Passing untrusted data as template **context** is safe; building the template **source** from
  it is the bug.
- **Fix-bypass:** a sandboxed environment that still exposes a dangerous attribute; a blocklist
  of `__class__`. Correct fix: never compile input as template source; render a fixed template
  with input only as data.

## Auth / permission bypass (web frameworks)

- **Sinks:** a route/view whose permission check can be skipped — decorator applied
  inconsistently, an `if is_admin` that falls through, object lookups with no ownership check
  (IDOR), JWT verify with `algorithms` allowing `none` or HS/RS confusion, `verify=False`.
- **Source:** a request to the real entry point by a user who shouldn't pass.
- **NOT proof:** "missing hardening" with no reachable path. Show the actual request path that
  skips the check. For IDOR, a 200 or a different status on another identity's object id is
  **not** proof — the response must contain that other user's data you could not have written
  yourself (confirm with a second seeded identity).
- **Proof:** a test calling the entry point as a low-priv / other user reaches the protected
  action or another user's object.
- **Fix-bypass:** a check on the happy path only; a fix that guards one route but not a sibling
  caller — grep every caller of the shared function (CLAUDE.md: fix the root cause once).

## Secrets written to logs / output

- **Sinks:** `logging.*`, `print`, exception messages, or returned error strings that include a
  token, password, key, cookie, or full request with an `Authorization` header.
- **NOT proof:** a secret in a *test* file or an example config the caller wrote themselves.
- **Proof:** a normal library call logs/returns the secret where a less-privileged reader sees it.
- **Note:** this is usually **low/medium** severity; weigh it against the program's exclusions
  before queuing (step 6b).

## XML external entities (XXE)

- **Sinks:** `lxml.etree` parsing left at entity-resolving defaults (`resolve_entities=True`,
  which is the default), `xml.sax` with external general entities turned on
  (`setFeature(feature_external_ges, True)`), `xml.dom.pulldom`/`minidom` fed untrusted XML,
  any parse that isn't `defusedxml`.
- **Source:** the XML comes from input — an uploaded SVG, a DOCX/XLSX (a zip of XML parts), a
  fetched sitemap/feed, or an XML request body on an endpoint that also accepts JSON.
- **NOT proof:** that `lxml` is imported, or a billion-laughs/entity-expansion slowdown (that's
  DoS — out of scope). `xml.etree.ElementTree` does **not** resolve external entities by
  default, so ET alone is not this bug.
- **Proof:** in the sandbox (network off), parsing XML whose internal DTD defines
  `<!ENTITY x SYSTEM "file:///...">` returns the contents of a **planted local file** in the
  parsed output. lxml reads local `file://` entities by default; only remote fetch needs
  `no_network=False`, so prove it with a local read, never a network callback.
- **Fix-bypass:** `no_network=True` alone still allows local `file://` reads; blocking the
  literal `<!DOCTYPE` substring misses case and whitespace, and parameter entities can still
  resolve. Correct fix: `defusedxml`, or lxml `XMLParser(resolve_entities=False, no_network=True,
  load_dtd=False)` with DTDs forbidden.

## NoSQL (operator) injection

- **Sinks:** a pymongo/Mongoengine filter built straight from request data —
  `collection.find(req_json)`, `find_one({"user": body["user"], "pw": body["pw"]})`,
  a `$where` clause holding a JS string from input, or a filter from `?filter=`/`?sort=` params.
- **Source:** a JSON body or query param whose value reaches the query as a nested **object**
  instead of the expected scalar, so `{"$ne": null}`, `{"$gt": ""}` or `{"$regex": "^a"}`
  substitutes for a string.
- **NOT proof:** that pymongo is used, or that `find` takes a dict (it always does). The
  attacker value must reach the query **as an operator object**.
- **Proof:** in the sandbox against a seeded `mongomock`/throwaway DB, an operator object in
  place of a string returns a record the matcher should have excluded (e.g. auth check passes
  with `{"$gt": ""}`, or a lookup returns another document).
- **Fix-bypass:** stripping a leading `$` on **top-level** keys but missing nested dicts or the
  `key[$ne]=` URL-array notation; type-checking only the outermost value. Correct fix: coerce
  each expected scalar to `str`/`int` (or reject non-scalars) before it enters the filter;
  never pass a raw request dict as a query, and keep `$where`/server-side JS disabled.

## Weak crypto & predictable tokens

- **Sinks:** `hashlib.md5`/`sha1` (or unsalted `sha256`) to store or compare **passwords**;
  `random`/`random.random`/`random.randint` to mint a token, session id, reset code or nonce
  (not `secrets`); a secret, signing key or AES IV hardcoded in source; `jwt.decode(...,
  options={"verify_signature": False})`, `algorithms` that include `"none"`, or no pinned
  `algorithms` (RS256↔HS256 confusion — see Auth); `requests(..., verify=False)` /
  `ssl._create_unverified_context` on a security-relevant call; a static/zero AES IV.
- **Source:** the weak primitive guards something an attacker benefits from forging or
  predicting (auth, a reset token, a signed cookie, an integrity check).
- **NOT proof:** md5/sha1 used for a non-security checksum (etag, cache key, dedup hash), or a
  hardcoded key in a `tests/`/`examples/` fixture. No security boundary, no bug.
- **Proof:** in the sandbox, a token the code issues is reproducible from a seeded `random`
  state; or the library's own verify path accepts a JWT forged with `alg:none` / a tampered
  claim; or a static IV makes two encryptions of the same plaintext identical.
- **Fix-bypass:** pinning `algorithms` but leaving `"none"` in the list; a `verify=False`
  left in a "debug" branch that input can reach; swapping md5→sha256 **without** a salt/KDF.
  Correct fix: `secrets` for tokens, a password KDF (bcrypt/argon2/scrypt) for passwords, one
  pinned JWT algorithm with `verify_signature=True`, and a random per-message IV.

## LDAP & XPath injection

- **Sinks:** an LDAP filter built by string formatting — `ldap3` `Connection.search(base, f"(uid={u})")`,
  python-ldap `search_s(base, scope, "(uid=%s)" % u)`, `"(&(uid=" + u + ")(userPassword=" + p + "))"`;
  and the XPath twin — lxml `tree.xpath(f"//user[name='{u}']")` with a value pasted into the expression.
- **Source:** a username, password, search term or attribute value from input, interpolated
  unescaped. Metacharacters that matter: `*` `(` `)` `\` NUL (and `'` for XPath).
- **NOT proof:** that `ldap`/`ldap3` is imported, a filter built only from constants or escaped
  values, or a `*` the feature **intends** to support (a directory search box meant to glob).
  The bug is a boundary crossed: a login that passes, or a search that returns entries the caller
  must not see. A filter like `(&(uid=admin)(&)(userPassword=x))` is **not** a bypass — the
  password clause still has to match; don't report it.
- **Proof:** no real directory in the sandbox — stub the connection's `search`/`search_s`, make it
  return an entry for any filter, and assert the **filter string it received**. Login code that
  treats "non-empty result" as success is bypassed by username `*` and password `*`, which yields
  `(&(uid=*)(userPassword=*))`. XPath: `' or '1'='1` as the value matches a node it shouldn't.
- **Fix-bypass:** escaping `*` but not `(`/`)`; a blocklist of `)(`; escaping one filter but not a
  sibling; using filter escaping for a **DN** (different rules). Correct fix:
  `ldap3.utils.conv.escape_filter_chars(v)` / python-ldap `ldap.filter.escape_filter_chars(v)` or
  `ldap.filter.filter_format("(uid=%s)", [v])` for filters, `ldap.dn.escape_dn_chars` /
  `ldap3.utils.dn.escape_rdn` for DNs, and bound XPath variables
  (`tree.xpath("//n[text()=$v]", v=value)`) so the value stays data.

## Open redirect

- **Sinks:** `redirect(request.args["next"])` (Flask/Starlette/Django `HttpResponseRedirect`),
  a `Location` header or meta-refresh built from a `next` / `return` / `url` / `redirect_uri`
  value, on login, logout, OAuth-callback or email-confirmation routes the library ships.
- **Source:** the destination comes from a query/form parameter (or an OAuth `state`).
- **NOT proof:** a redirect to a same-origin **relative** path; a destination checked against an
  allowlist of exact hosts; a redirect that only the user's own session can trigger. Alone this is
  usually informational-to-low and many programs exclude it — queue it only on an auth flow, where
  it chains to token/code theft or credible phishing, and weigh it at step 6b.
- **Proof:** call the real view with the framework test client and assert the **response
  `Location` header's host** is the attacker's, not just that a redirect happened.
- **Fix-bypass (a fix must survive all of these):** `//evil.com` (scheme-relative);
  `/\evil.com` (browsers read `\` as `/`, but `urlparse` sees an empty netloc);
  `https:evil.com` (empty netloc to `urlparse`, a full URL to a browser); `///evil.com` (empty
  netloc, extra slashes ignored by browsers); `https://good.com@evil.com` (userinfo); and a
  *prefix* allowlist (`https://good.com.evil.com`). `startswith("/")` and a netloc-only check both
  pass some of these. Correct fix: Django's `url_has_allowed_host_and_scheme(url, allowed_hosts)`,
  or parse and require an exact-host allowlist after normalising `\` to `/`.

## LLM / agent sinks

Prompt injection **alone is informational**. It becomes a finding only when attacker-writable
content reaches a sink with no gate — the bug is the missing gate, never the model's behaviour.

- **Sinks:** (a) model output rendered as markup — a markdown/HTML renderer that emits `<img src>`
  or `<a href>` from model text unsanitised (an auto-fetched image is zero-click exfiltration; a
  `javascript:` link target is XSS in the app's origin); (b) a tool that runs model-chosen
  arguments — `exec`/`eval`/`subprocess`/`os.system`/`run_script`/`run_command` — with **no approval
  step**; (c) auto-loading a project-local agent/MCP config (`.mcp.json`) from an opened directory
  and spawning its `command` without asking; (d) a local MCP/HTTP server that answers any
  `Origin`/`Host` (DNS rebinding); (e) a fetch/read helper that builds its URL or path from
  attacker-influenced text (see Path traversal / SSRF).
- **Source:** hostile text arrives through a channel the **user did not write** — a fetched page, a
  PR/issue body, a file in a cloned repo, an ingested document.
- **NOT proof:** the model complying, refusing, or saying something odd; a jailbreak or guardrail
  bypass with no downstream sink; an agent whose documented job is to run code the user approved,
  or any tool behind an approval hook; a config the user wrote themselves (out of scope — only a
  config shipped inside an untrusted repo counts).
- **Proof:** replace the model with a deterministic stub that returns the hostile output, then
  show the **library** acts on it: the renderer emits the unescaped `<img>`/`javascript:` link; the
  stub's tool call writes a marker file and the approval callback is never invoked; opening the
  directory spawns the config's command (marker); the local server returns 200 to a request with
  `Origin: http://evil.example`. The stub is the worst case, so this proves the missing gate.
- **Fix-bypass:** a blocklist or regex on model output or on the command (guardrails are not a
  boundary — base64, rot13 or Unicode-tag re-encodings slip past); escaping `<script>` but leaving
  `javascript:`/`data:` in link targets; an `Origin` check by prefix (`"http://localhost.evil.example"
  .startswith("http://localhost")` is true). Correct fix: an explicit approval gate on
  side-effecting tools, a real sanitiser with a URL-scheme allowlist (`http`, `https`, `mailto`)
  and an image-host allowlist, exact-match `Origin`/`Host`, and no auto-run of commands from a
  config found in the opened directory.

---

**Scope reminders (unchanged):** DoS/ReDoS-only, bugs needing the victim to run attacker code or
a self-authored config, and anything under `tests/`/`examples/`/dev scripts are **out of scope**
for the security lens. Every finding here is tagged `security` and goes private via step 6b —
never a public issue or PR.
