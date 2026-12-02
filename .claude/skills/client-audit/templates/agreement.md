# Audit agreement

Between the auditor and {CLIENT} (a pseudonym; no real name is recorded).

1. **Scope.** The auditor reviews the Python repository {REPO} at commit {COMMIT}, only that commit, and nothing else of the client's.
2. **Where the code goes.** The code is processed only on the auditor's own machine. Tests run in a network-isolated sandbox. It is sent to no one else, and to no service beyond the AI model used to read it.
3. **Pricing.** The client pays {PRICE_PER_BUG} for each finding delivered with a reproducing test. Findings that cannot be proven are not charged.
4. **Confidentiality and retention.** Findings go to the client only. The auditor keeps the code and findings for at most {RETENTION_DAYS} days after delivery, then deletes them. Only a pseudonymous ledger entry (id, date, amount) remains.
5. **No warranty.** The audit finds some bugs, not all. It is not a security guarantee, and the auditor is liable for nothing the audit missed. The client may disclose or fix findings as it sees fit.

This is a template, not legal advice.
