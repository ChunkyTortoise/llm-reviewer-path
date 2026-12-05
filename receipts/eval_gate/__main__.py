"""CLI: python -m receipts.eval_gate score FILE | mock.

`score` exits 0 when the candidate clears the floor, 1 when it does not, 2 when the
file is invalid or incomplete. `mock` prints the mock classifier's outputs as a candidate.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from receipts.eval_gate.candidate import (
    CandidateFormatError,
    load_candidate,
    run_mock,
    score_candidate,
)
from receipts.eval_gate.gate import THRESHOLD, CoverageError


def main(argv: list[str]) -> int:
    if argv == ["mock"]:
        print(json.dumps(run_mock(), indent=2))
        return 0
    if len(argv) == 2 and argv[0] == "score":
        try:
            result = score_candidate(load_candidate(Path(argv[1])))
        except (CandidateFormatError, CoverageError, KeyError, OSError) as exc:
            print(f"invalid candidate: {exc}", file=sys.stderr)
            return 2
        print(f"score={result.score:.2f} n={result.n} floor={THRESHOLD:.2f} passed={result.passed}")
        for failure in result.failures:
            print(f"  FAIL {failure.case_id}: expected {failure.expected!r}, got {failure.got!r}")
        return 0 if result.passed else 1
    print("usage: python -m receipts.eval_gate score FILE | mock", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
