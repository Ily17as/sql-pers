"""SQL content pipeline with selectable structural proof and concrete witness search."""
from pathlib import Path
import sys

PROJECT = Path(__file__).resolve().parents[1]
if str(PROJECT) not in sys.path:
    sys.path.insert(0, str(PROJECT))

from content_extraction_v3.case_swap import CaseSemanticChecker
from content_extraction_v3.pipeline import ContentPipeline as PreviousPipeline
from content_extraction_v4.properties import PropertyChecker
from content_extraction_v4.witness import find_witness


class WitnessChecked:
    def __init__(self, checker):
        self.checker = checker

    def compare(self, before_sql, after_sql, ordered=False):
        result = self.checker.compare(before_sql, after_sql, ordered)
        if result["reason"] == "no_supported_equivalence_certificate":
            return find_witness(self.checker, before_sql, after_sql, ordered, result)
        return result

    def close(self):
        self.checker.close()


class ContentPipeline(PreviousPipeline):
    """Retain v3 grouping, provenance, admission boundary and cache semantics."""

    def __init__(self, schema, fixtures, *, properties=True, witnesses=True, cache_size=128):
        if type(properties) is not bool or type(witnesses) is not bool:
            raise ValueError("Both feature switches must be Boolean")
        # Both checker constructors validate the inputs, including one-shot iterables.
        fixtures = list(fixtures)
        super().__init__(schema, fixtures, case_swap=False, cache_size=cache_size)
        # v2's frozen LRU has no delegate factory. Install before first use;
        # every pipeline owns its cache and semantic environment.
        try:
            checker = (PropertyChecker if properties else CaseSemanticChecker)(schema, fixtures)
        except Exception:
            self.close()
            raise
        self.checker._checker.close()
        self.checker._checker = WitnessChecked(checker) if witnesses else checker
