# Methodology and limits

Moved out of the README. What each number in [offline-controls.md](offline-controls.md) covers, what is local to this repo, and what is not implemented.


**Scope**
- Scope: a compact, offline code sample; the full systems are linked under [Where the patterns come from](offline-controls.md#where-the-patterns-come-from). Retrieval is mocked, so there is no RAG pipeline here. [DocExtract](https://github.com/ChunkyTortoise/docextract) is the production system for the eval and retrieval patterns listed there; this repo does not claim unlisted production behavior, client details, metrics or features, and no DocExtract number is a result reproduced here.
- The local eval gate is a boolean over fixed fixtures. It is not branch protection on DocExtract, and it is a different demonstration from DocExtract's recorded failing regression run (PR #32, closed unmerged; see Provenance dates below).
- What is copied from the parent vs. added here: the parent contributes offline replay as a CI check, a recorded failing regression run, and the indirect prompt-injection threat model. Added here: the floor with exact fixture coverage, the asserted mutation, the local mock classifier and its fixtures, and the whole approval-token boundary.

**Eval gate and fixtures**
- The classification cases are fixed local fixtures and `classify()` is a deterministic mock using string checks and stdlib JSON object validation. The mutation changes the expected injection label. This is not a model-quality benchmark or a live RAG run.
- The local `retriever.py` is a mock, not DocExtract's injection guard.
- Supplying a complete report to `gate()` does not prove an external evaluation was honest; the gate checks only the case IDs, count and score it is given.

**Approval boundary**
- Single-process teaching example, not a production or distributed authorization service. By default the contact and execution history live in an in-memory dict.
- Tokens are HMAC-SHA256 signed over (preview id, target, patch hash, expiry) with a per-loop random key held in process memory, and expire after 900 s by default. `issue_approval` is callable by any caller in the same Python process; the proposer and approver are caller-supplied labels that must differ, not authenticated identities.
- `SQLiteStore` (optional) makes contacts, execution ids and audit rows durable and commits them in one transaction opened with `BEGIN IMMEDIATE` (a precaution: the first statement is already a write, so plain `BEGIN` also passes the tests, and no test isolates the difference); previews and tokens stay in memory, so a restart drops pending approvals. The competing-workers test uses 8 threads with separate connections to one database file, not 8 processes.
- The changed-proposal rejection is checked by an internal-state test in `tests/test_hard_action.py` that edits private state (`_previews`) after approval. The replay does not run it, and it is a separate scenario, not something that happens after the successful execution in the replay.

**Hero figure**
- `assets/reviewer-receipt.svg` is a hand-authored editorial diagram summarizing actual replay output, plus one panel labeled `Internal-state test` that comes from pytest only. It is not a terminal capture or a product screenshot. `assets/terminal-demo.gif` is a real terminal capture of the quickstart commands, recorded with [`demo.tape`](demo.tape). `assets/social-preview.svg` is an editorial social card and `social-preview.png` is its rasterization ([provenance](offline-receipt.md#visual-asset-provenance)).
- The replay prints scores and the approval sequence without tokens or random preview IDs, so its output is stable; runtime varies.

**Environment**
- The commands match `pyproject.toml` (`requires-python`, dev group with pytest, mypy and Ruff, `addopts = "-q"`, which hides the platform banner) and CI. `uv.lock` pins development tools; the pip route installs the latest pytest and runs tests only. There is no Makefile.
- The Quickstart `uv run pytest` was run on 2026-12-04 in a fresh `git clone` of the audit branch with uv 0.13.9 on macOS: `uv run` installed 12 packages and the suite passed; [verification-commands.md](verification-commands.md) states the current count. Linux and Python 3.10 run in CI only (3.10 also passed locally with `UV_PYTHON=3.10`).
- The 2026-10-01 verification recorded in [history.md](history.md#earlier-verification-2026-10-01) reused an existing environment rather than a fresh `uv sync`; CI exercises the fresh-environment route.

**Provenance dates**
- Rechecked on 2026-10-15. DocExtract PR #32 was closed without merge on 2026-10-02 at 6:48 PM PT (`2026-10-03T01:48:24Z`). DocExtract's README says that since 2026-10-03, branch protection on `main` has required the CI `test` check. The same README says the weighted replay is not a universal required merge check, and it records an earlier 2026-09-19 audit that found the default branch unprotected. This repo did not change DocExtract's branch protection. All parent links in the section [Where the patterns come from](offline-controls.md#where-the-patterns-come-from) were re-verified HTTP 200 on 2026-10-15.
