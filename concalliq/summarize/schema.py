"""What the LLM must return in the map and reduce steps (sent as JSON schema, then validated).

The final, verified summary schema lives in concalliq/models.py (ConcallSummary): it is the
contract with the serve stage, and stages only share types through models.py. The shapes
here are the same items, as the model produces them:
  - map: candidate items for every section from one chunk (no ids, no TL;DR);
  - reduce: the merged items with ids, the TL;DR (pointing at those ids) and the tone.
Fields are plain strings with "" defaults (not optional/null) to keep the JSON schema simple
for structured output.
"""

from typing import Any, Self

from pydantic import BaseModel, Field, model_validator

from concalliq.models import (
    Evidence,
    KeyMetric,
    NotableQA,
    SegmentNote,
    SummaryPoint,
    TldrLine,
    Tone,
)


class MapOutput(BaseModel):
    """Candidate items found in one chunk. Ids are assigned in code afterwards."""

    management_commentary: list[SummaryPoint] = Field(default_factory=list)
    guidance: list[SummaryPoint] = Field(default_factory=list)
    segment_performance: list[SegmentNote] = Field(default_factory=list)
    key_metrics: list[KeyMetric] = Field(default_factory=list)
    notable_qa: list[NotableQA] = Field(default_factory=list)
    risks: list[SummaryPoint] = Field(default_factory=list)


class ReduceOutput(MapOutput):
    """The merged summary content: items with ids, TL;DR lines citing them, and the tone."""

    tldr: list[TldrLine] = Field(default_factory=list)
    tone: Tone

    @model_validator(mode="after")
    def _has_items(self) -> Self:
        """Every section defaults to [], so an answer with only the TL;DR and tone passes the
        schema. gemini-3.6-flash under load answered exactly that once (27 Nov 2026, Sun
        Pharma). Rejecting it sends this error back for the one retry, like invalid JSON."""
        if not any(getattr(self, section) for section in SECTIONS):
            raise ValueError(
                "every section is empty: return the merged items of all six sections "
                "(each with its id and evidence), not only the TL;DR and tone"
            )
        return self


SECTIONS = (
    "management_commentary",
    "guidance",
    "segment_performance",
    "key_metrics",
    "notable_qa",
    "risks",
)
# Id prefixes the reduce step uses (mc1, g1, seg1, km1, qa1, r1).
ID_PREFIX = {
    "management_commentary": "mc",
    "guidance": "g",
    "segment_performance": "seg",
    "key_metrics": "km",
    "notable_qa": "qa",
    "risks": "r",
}


# Fields only the code fills in (the grounding check's flags): not part of what the LLM sees.
_CODE_ONLY_FIELDS = frozenset({"flags"})


def llm_schema(model: type[BaseModel]) -> dict[str, Any]:
    """The model's JSON schema in the simple form structured output handles best: references
    ($ref/$defs) inlined, descriptive-only keys (title, default) and code-only fields removed."""
    schema = model.model_json_schema()
    definitions = schema.pop("$defs", {})

    def simplify(node: Any) -> Any:
        if isinstance(node, dict):
            if "$ref" in node:
                return simplify(definitions[node["$ref"].split("/")[-1]])
            if isinstance(node.get("properties"), dict):
                node = {
                    **node,
                    "properties": {
                        k: v for k, v in node["properties"].items() if k not in _CODE_ONLY_FIELDS
                    },
                    "required": [r for r in node.get("required", []) if r not in _CODE_ONLY_FIELDS],
                }
                if not node["required"]:
                    del node["required"]
            return {k: simplify(v) for k, v in node.items() if k not in ("title", "default")}
        if isinstance(node, list):
            return [simplify(item) for item in node]
        return node

    return simplify(schema)


__all__ = ["ID_PREFIX", "SECTIONS", "Evidence", "MapOutput", "ReduceOutput", "llm_schema"]
