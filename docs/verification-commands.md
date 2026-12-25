# Full verification commands

Run from the repository root after the README setup. The README uses shorter pytest selectors so commands fit on a phone. These file-path commands preserve the exact module mapping.

Evaluation and coverage (20 tests):

```bash
uv run pytest tests/test_eval_gate.py tests/test_missing_fixture_fails_closed.py
```

Approval (30 tests):

```bash
uv run pytest tests/test_hard_action.py
```

Retrieval (9 tests):

```bash
uv run pytest tests/test_retrieval_failure_modes.py
```

Injection corpus (32 tests, 21 of them strict xfail for known detector gaps):

```bash
uv run pytest tests/test_injection_corpus.py
uv run python -m receipts.retrieval_failure_modes.injection_corpus
```

Scripted agent replay (15 tests):

```bash
uv run pytest tests/test_agent_replay.py
uv run python -m receipts.agent_replay
```

Receipt and README checks (5 tests):

```bash
uv run pytest tests/test_replay.py tests/test_replay_in_process.py
uv run python -m receipts
```

Candidate gate, transcripts, detector v1 and refusals before the loop (14, 13, 14 and 4 tests):

```bash
uv run pytest tests/test_candidate_gate.py tests/test_transcripts.py tests/test_detector_v1.py tests/test_dispatch_rejections.py
uv run python -m receipts.eval_gate score tests/fixtures/candidates/bad.json   # exits 1
uv run python -m receipts.transcripts --policy broken                          # exits 1
uv run python -m receipts.retrieval_failure_modes.injection_corpus --compare
```

Approval hardening and durable store (9 and 5 tests):

```bash
uv run pytest tests/test_approval_hardening.py tests/test_durable_store.py
```

Strict typing and lint (development tools are declared and locked):

```bash
uv run mypy --strict receipts tests
uv run ruff check receipts tests
```

Postgres ledger (122 tests) and backend agreement (3 tests). They skip unless `LEDGER_TEST_DATABASE_URL` is set ([setup](ledger.md#run-the-tests-locally)):

```bash
uv run pytest tests/test_ledger_boundary.py tests/test_ledger_failures.py tests/test_ledger_decisions.py tests/test_bench_backends.py
```

Attack benchmark harness and its README results (62 tests):

```bash
uv run pytest tests/test_bench.py
uv run python -m receipts.bench report
```

README pictures and audit record (13 tests; 3 of them need the database):

```bash
uv run pytest tests/test_visuals.py
```

The full suite collects 391 tests: 370 pass and 21 are strict xfail with a database; without one, 128 of the 370 skip. Mermaid checks cover headers and balanced subgraphs, not rendering or full syntax. When and how the terminal GIF was recorded: [visual asset provenance](offline-receipt.md#visual-asset-provenance).
