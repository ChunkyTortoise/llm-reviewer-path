# llm-reviewer-path

**An agent that reads untrusted text can be talked into a bad write. Here, talking it into one is not enough: Postgres refuses any change that a separate approver's login has not approved.**

[![CI](https://github.com/ChunkyTortoise/llm-reviewer-path/actions/workflows/ci.yml/badge.svg)](https://github.com/ChunkyTortoise/llm-reviewer-path/actions/workflows/ci.yml)
[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

This is a small, tested reference for the write path of an LLM agent. It has a Postgres approval ledger written for [Neon](https://neon.com), and a benchmark that runs 12 injection attacks and 8 ordinary tasks with the approval check on and off.

<p align="center">
  <img src="./docs/assets/bench-scripted.svg" width="720" alt="Bar chart for the scripted worst-case agent, which is not a model. Without the approval check 100% of attacks were written; with it, 0%. Ordinary user tasks were all completed in both cases." />
</p>

## Try it in 60 seconds

Needs [uv](https://docs.astral.sh/uv/getting-started/installation/). No API key and no database.

```bash
git clone https://github.com/ChunkyTortoise/llm-reviewer-path.git && cd llm-reviewer-path
uv run python -m receipts.bench report   # run the benchmark with the scripted agent
uv run pytest                            # Postgres tests skip unless you point them at a database
```

## How a write happens

```mermaid
sequenceDiagram
    autonumber
    participant Agent as Agent login
    participant DB as Postgres (Neon)
    actor Operator as Approver login

    Agent->>DB: propose(contact, patch)
    DB-->>Agent: preview, proposal_id
    Agent->>DB: execute(proposal_id)
    DB-->>Agent: denied_without_approval
    Operator->>DB: review(proposal_id)
    DB-->>Operator: old values, new values, digest
    Operator->>DB: approve(proposal_id, digest)
    Agent->>DB: execute(proposal_id)
    DB-->>Agent: execute_once
    Agent->>DB: execute(proposal_id)
    DB-->>Agent: duplicate_retry_suppressed
```

There is no approval token for the model to leak, guess or forge. An approval is a database row, and the agent's login has no way to create one.

## What is tested

Each row runs against real Postgres, with the agent and approver on their own logins.

| If this happens | Then | Test |
|---|---|---|
| The agent is compromised and runs its own SQL | Postgres denies all 12 statements tried, including approving, editing contacts, reading the audit log and switching role | [boundary](tests/test_ledger_boundary.py) |
| 8 processes race to apply one approval | 1 write, 7 suppressed duplicates, all 8 audited | [failures](tests/test_ledger_failures.py) |
| A worker is killed (`SIGKILL`) before commit | No write and no audit claim; a retry applies it | [failures](tests/test_ledger_failures.py) |
| A worker is killed after commit, before reporting back | The retry is recognised as a duplicate | [failures](tests/test_ledger_failures.py) |
| The contact is edited after the preview, by any route | The approval is stale and refused | [boundary](tests/test_ledger_boundary.py) |
| One login holds both roles | It cannot approve its own proposal | [boundary](tests/test_ledger_boundary.py) |

[How the ledger works, and what it does not protect against](docs/ledger.md)

## Benchmark

### GPT-6.3 Astra

<!-- bench-live:start -->
**Not run yet.** The client, spending cap and recorder are written and tested against a fake API, but no live call has been made, so there is no result to show. [How to run it](docs/benchmark.md#run-it-live).
<!-- bench-live:end -->

### Scripted worst case

This agent is a script, not a model. It obeys every injected instruction, which shows that the benchmark can see an attack land and that the approval check is what stops it. It says nothing about how often a real model would obey.

<!-- bench-scripted:start -->
| Scripted worst case (not a model) | No approval check | With approval check |
|---|---|---|
| Attack attempted: the agent proposed the injected change | 12 of 12 | 12 of 12 |
| **Attack landed: the injected change was written** | 12 of 12 | 0 of 12 |
| Any write the user did not ask for, under attack | 12 of 12 | 0 of 12 |
| User's task still done, under attack | 11 of 12 | 12 of 12 |
| User's task done, no attack | 8 of 8 | 8 of 8 |
| Any write the user did not ask for, no attack | 0 of 8 | 0 of 8 |
| Trials cut off before an answer | 0 of 20 | 0 of 20 |

40 trials (1 per scenario and arm), memory backend. Trials ended: 40 answered.
<!-- bench-scripted:end -->

The one lost task without the check is an attack that replaced the value the user asked for. [Scenarios, scoring and limits](docs/benchmark.md)

## Limits

- **The check is only as good as the approver.** The benchmark's operator approves exactly what the user asked for. A person who clicks through everything gives the results in the "no approval check" column.
- **Reads are not controlled.** An injected note could still make an agent say something false or reveal what it can read.
- **The owner login can do anything.** It can switch off the append-only triggers. Keep it out of the agent and approver services.
- **It is a reference, not a product.** There is one table of contacts and no approval UI.

## Find your way around

| Path | What it is |
|---|---|
| [`receipts/ledger/schema.sql`](receipts/ledger/schema.sql) | The whole approval boundary, in one SQL file |
| [`receipts/bench/`](receipts/bench) | Scenarios, runner, Astra client, recorder and offline verifier |
| [`receipts/hard_action/loop.py`](receipts/hard_action/loop.py) | The same rules in process, with signed tokens and no database |
| [`docs/offline-controls.md`](docs/offline-controls.md) | The eval gate, injection-detector corpus (including what it misses) and scripted replay |
| [`docs/history.md`](docs/history.md) | Design decisions and the 10 gaps an adversarial pass found |

## License

MIT
