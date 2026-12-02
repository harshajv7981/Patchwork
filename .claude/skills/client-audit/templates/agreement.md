# Audit agreement

Between the auditor and {CLIENT} (a pseudonym; no real name is recorded).

1. **Scope.** The auditor reviews the Python repository {REPO} at commit {COMMIT}, only that commit, and nothing else of the client's.
2. **Where the code goes.** The code is analysed on the auditor's own machine and sent to Anthropic's API for analysis; it goes to no one else. Tests run offline in a sandbox. Dependency installation downloads packages from PyPI (pure-Python source packages are built in a separate container that never sees your code), so the names of your dependencies leave the machine.
3. **Pricing.** The client pays {PRICE_PER_BUG} for each finding delivered with a reproducing test. Findings that cannot be proven are not charged.
4. **Confidentiality and retention.** Findings go to the client only. The auditor keeps the code and findings for at most {RETENTION_DAYS} days after delivery, then deletes them. Only a pseudonymous ledger entry (id, date, amount) remains.
5. **No warranty.** The audit finds some bugs, not all. It is not a security guarantee, and the auditor is liable for nothing the audit missed. The client may disclose or fix findings as it sees fit.

This is a template, not legal advice.
