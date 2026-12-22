"""Readable SQL memory v11. Earlier graph layers come from the frozen release."""

import sys
from importlib import import_module
from pathlib import Path

# Версии зависимостей совпадают с поставкой скилла и не требуют сети.
RUNTIME = Path(__file__).resolve().parents[1] / "evidence/v11/final_v11/sql-memory-v11/scripts/runtime"
sys.path.insert(0, str(RUNTIME))

GraphMemory = import_module(".graph", __name__).GraphMemory
memory_payload = import_module("end_to_end_v1.model").memory_payload

__all__ = ["GraphMemory", "memory_payload"]
