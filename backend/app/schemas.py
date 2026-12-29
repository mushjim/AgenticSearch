"""Interfaces shared by the DeepSeek client, local checks and orchestration."""
import json
import os
from pathlib import Path
from typing import Annotated, Literal
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationInfo, model_validator

ROOT = Path(__file__).resolve().parents[2]
CORPUS = ROOT / "data/corpus"
CORPUS_V2 = ROOT / "data/corpus_v2"
DEFAULT_PROFILE = "v1"


def active_profile(profile=None):
    value = profile or os.getenv("AGENTIC_SEARCH_PROFILE", DEFAULT_PROFILE)
    if value not in ("v1", "v2"):
        raise ValueError("未知语料版本")
    return value


def load_taxonomy(path):
    tree = json.loads(Path(path).read_text("utf-8"))
    if "l3" in tree:
        for level, parent in (("l2", "l1"), ("l3", "l2")):
            if not tree[level] or any(n["parent"] not in tree[parent] for n in tree[level].values()):
                raise ValueError("标签树父节点无效")
    return tree


RUNS = ROOT / "runs/part2"
CONFIG = json.loads((ROOT / "config/agent.json").read_text(encoding="utf-8"))
TREE = load_taxonomy(ROOT / "config/taxonomy.json")
LEAVES = {key: [TREE["root"], branch, label]
          for branch, tags in TREE["branches"].items() for key, label in tags.items()}
if len(LEAVES) != sum(map(len, TREE["branches"].values())):
    raise ValueError("标签 ID 重复")

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
QueryText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]
SummaryText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)]
Tags = Annotated[list[Text], Field(max_length=3)]


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class ContextTurn(Record):
    question: QueryText
    summary: SummaryText


class SearchContext(Record):
    recent: list[ContextTurn] = Field(default_factory=list, max_length=3)
    pending_clarification: QueryText | None = None


class SearchRequest(Record):
    query: QueryText
    mode: Literal["community", "tag", "dual"] = "dual"
    context: SearchContext | None = None


class Labeled(Record):
    tag_ids: Tags

    @model_validator(mode="after")
    def known(self, info: ValidationInfo):
        leaves = (info.context or {}).get("leaves", LEAVES)
        if not set(self.tag_ids) <= leaves.keys() or len(set(self.tag_ids)) != len(self.tag_ids):
            raise ValueError("需要不重复的叶标签 ID")
        return self


class Review(Labeled):
    keep: bool
    evidence_spans: list[Text] = Field(max_length=3)
    reason: Text

    @model_validator(mode="after")
    def coherent(self):
        if self.keep and (not self.tag_ids or not self.evidence_spans):
            raise ValueError("入选记录必须有标签与证据")
        if not self.keep and (self.tag_ids or self.evidence_spans):
            raise ValueError("未入选记录不分配标签或片段")
        return self

    def verify(self, text):
        if any(len(s) < 4 or s not in text for s in self.evidence_spans):
            raise ValueError("片段须逐字存在于正文，且不少于 4 字符")


class Search(Labeled):
    query: Text


class Plan(Record):
    action: Literal["search", "clarify", "outside"]
    hard: list[Text]
    soft: list[Text]
    question: str = ""
    resolved_query: str = ""
    queries: list[Search] = Field(max_length=3)

    @model_validator(mode="after")
    def coherent(self):
        if (self.action == "search") != bool(self.queries):
            raise ValueError("仅 search 需要子问题")
        if self.action == "clarify" and not self.question.strip():
            raise ValueError("缺少澄清问题")
        return self


class Check(Record):
    action: Literal["answer", "follow_up", "clarify"]
    covered: list[Text]
    gap: str
    queries: list[Search] = Field(max_length=3)
    conflict: bool = False

    @model_validator(mode="after")
    def coherent(self):
        if (self.action == "follow_up") != bool(self.queries):
            raise ValueError("仅补查需要子问题")
        if self.action != "answer" and not self.gap.strip():
            raise ValueError("需要指明缺口")
        return self


ScenarioName = Literal["multi_constraint", "follow_up", "conflict", "insufficient", "clarify"]


class TestCase(Record):
    task_id: Text
    scenario: ScenarioName
    query: QueryText
    hard_constraints: list[Text]
    expected_behavior: QueryText
    rubric_notes: QueryText
    reference_ids: list[Text] = Field(default_factory=list)
    allow_no_search: bool = False
    allow_no_citation: bool = False


class JudgeScore(Record):
    p0_hard_constraints: Literal["pass", "fail", "needs_review"]
    p0_reason: str = ""
    query_relevance: int | float
    demand_coverage: int | float
    stop_timing: int | float
    need_satisfaction: int | float
    citation_support: int | float
    actionability: int | float
    clarity: int | float
    timeliness: int | float
    supported_citations: int = Field(ge=0)
    factual_without_citation: bool = False
    needs_review: bool = False
    rationale: Text

    @model_validator(mode="after")
    def discrete_scores(self):
        allowed = {
            "query_relevance": {0.0, 7.5, 15.0},
            "demand_coverage": {0.0, 5.0, 10.0},
            "stop_timing": {0.0, 2.5, 5.0},
            "need_satisfaction": {0.0, 10.0, 20.0},
            "citation_support": {0.0, 10.0, 20.0},
            "actionability": {0.0, 5.0, 10.0},
            "clarity": {0.0, 2.5, 5.0},
            "timeliness": {0.0, 2.5, 5.0},
        }
        errors = []
        for name, valid in allowed.items():
            val = getattr(self, name)
            if isinstance(val, bool) or float(val) not in valid:
                errors.append(f"{name}={val!r} 只能取 {sorted(valid)}")
        if errors:
            raise ValueError("；".join(errors))
        return self
