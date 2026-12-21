"""Final CPU extractor combining conditional proofs, witnesses and bounded reuse."""
from pathlib import Path
import sys

PROJECT = Path(__file__).resolve().parents[1]
if str(PROJECT) not in sys.path:
    sys.path.insert(0, str(PROJECT))

from content_extraction_v7.pipeline import ContentPipeline as PreviousPipeline
from content_extraction_v8.checker import FinalChecker
from content_extraction_v8.runtime import CheckerRuntime, RuntimeCache, SplitCache
from content_extraction_v8.witness import FinalWitnessChecked


class RuntimeChecker(CheckerRuntime, FinalChecker):
    pass


class ContentPipeline(PreviousPipeline):
    def __init__(self, schema, fixtures, *, properties=True, witnesses=True, cache_size=256,
                 reuse_within_event=True):
        if type(properties) is not bool:
            raise ValueError("properties must be Boolean")
        fixtures = list(fixtures)
        super().__init__(schema, fixtures, properties=False, witnesses=witnesses, cache_size=cache_size,
                         reuse_within_event=reuse_within_event)
        if properties:
            try:
                runtime = RuntimeChecker(schema, fixtures)
            except Exception:
                self.close()
                raise
            self.checker._checker.close()
            self.checker._checker = FinalWitnessChecked(runtime) if witnesses else runtime
            self.reuse_within_event = reuse_within_event and cache_size > 0
            self.splitter = SplitCache(self.splitter, runtime, cache_size if self.reuse_within_event else 0)
            self.checker = RuntimeCache(self.checker, runtime, self.splitter)

    def analyze(self, event):
        if isinstance(self.checker, RuntimeCache):
            with self.checker.pairs._lock:
                return super().analyze(event)
        return super().analyze(event)

    def close(self):
        if isinstance(self.checker, RuntimeCache):
            with self.checker.pairs._lock:
                return super().close()
        return super().close()
