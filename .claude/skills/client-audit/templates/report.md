# Code audit report: <client id>

- Commit: `<sha or zip sha256>`
- Python used by the sandbox: `<X.Y>`
- Tests run: `<command and counts>`
- Scope: source only, no testing of deployed systems. No guarantee of completeness.

## Summary

| # | Title | Severity | Confidence | Location |
|---|-------|----------|------------|----------|
| 1 | <title> | <low/medium/high> | <low/medium/high> | `<file:line>` |

## Findings

### 1. <title>

- Severity / confidence: <...>
- Location: `<file:line>`
- Trigger: <input or state that causes it>
- Demonstrated impact: <only what the proof shows>
- Failing test: `findings/1/poc_test.py`
- Fix: `findings/1/fix.patch` (applies to the audited commit on its own)
- Cold-review verdict: <...>

## Found but not proven / dropped

- <candidate>: <why it was dropped>
