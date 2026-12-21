"""First-stage SQL extraction with bounded proofs for values on UNKNOWN paths."""
from pathlib import Path
import sys

PROJECT = Path(__file__).resolve().parents[1]
if str(PROJECT) not in sys.path:
    sys.path.insert(0, str(PROJECT))

from content_extraction_v5.pipeline import EventCache, WitnessChecked
from content_extraction_v6.pipeline import ContentPipeline as PreviousPipeline
from content_extraction_v7.checker import ValueChecker


class ContentPipeline(PreviousPipeline):
    def __init__(self, schema, fixtures, *, properties=True, witnesses=True, cache_size=128,
                 reuse_within_event=True):
        if type(properties) is not bool:
            raise ValueError("properties must be Boolean")
        fixtures = list(fixtures)
        super().__init__(schema, fixtures, properties=False, witnesses=witnesses, cache_size=cache_size,
                         reuse_within_event=reuse_within_event)
        if properties:
            try:
                checker = ValueChecker(schema, fixtures)
            except Exception:
                self.close()
                raise
            self.checker._checker.close()
            self.checker._checker = WitnessChecked(checker) if witnesses else checker
            self.checker = EventCache(self.checker, checker)
            self.reuse_within_event = reuse_within_event and cache_size > 0
