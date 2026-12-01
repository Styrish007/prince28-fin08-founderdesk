"""Your questions, each with the place where its answer is: the yardstick for retrieval.

eval/retrieval_set.jsonl has one JSON object per line. "doc" identifies the document by
part of its title, URL or file path; "page" is optional. An empty "expect" means no
document answers the question.
"""

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class Case:
    q: str
    expect: list[dict[str, Any]] = field(default_factory=list)

    @property
    def answerable(self) -> bool:
        return bool(self.expect)


def load_cases(path: str | Path) -> list[Case]:
    cases = []
    for number, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
            if not isinstance(row, dict):
                raise TypeError("expected an object")
            question = row["q"].strip()
            if not isinstance(question, str):
                raise AttributeError("question is not text")
        except (json.JSONDecodeError, KeyError, AttributeError, TypeError) as exc:
            raise ValueError(f"{path} line {number}: not a JSON object with a 'q'") from exc
        if "TODO" in json.dumps(row, ensure_ascii=False):
            continue
        expected = row.get("expect") or []
        if not isinstance(expected, list) or any(not isinstance(item, dict) for item in expected):
            raise ValueError(f"{path} line {number}: 'expect' must be a list of objects")
        cases.append(Case(question, expected))
    return cases


def matches(expect: dict[str, Any], row: dict[str, Any]) -> bool:
    """Does this search result come from the expected document and, optionally, page?"""
    wanted = str(expect.get("doc", "")).lower()
    place = " ".join(str(row.get(key) or "") for key in ("document", "url", "path")).lower()
    if not wanted or wanted not in place:
        return False
    page = expect.get("page")
    return page is None or row["page_no"] <= int(page) <= row["page_end"]


def first_hit(case: Case, rows: list[dict[str, Any]]) -> int | None:
    """The rank (1 = top) of the first result in an expected place, or None."""
    for rank, row in enumerate(rows, start=1):
        if any(matches(expectation, row) for expectation in case.expect):
            return rank
    return None


def summarise(ranks: list[int | None], k: int = 5) -> dict[str, float]:
    """hit@k is the share of questions found in the top k; MRR averages 1 / rank."""
    if not ranks:
        return {"hit": 0.0, "mrr": 0.0}
    hit = sum(rank is not None and rank <= k for rank in ranks) / len(ranks)
    mrr = sum(1 / rank for rank in ranks if rank) / len(ranks)
    return {"hit": round(hit, 3), "mrr": round(mrr, 3)}
