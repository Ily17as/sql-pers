"""Validate the readable version independently of the original journal replay."""

import ast
import runpy
import sys
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def main():
    from sql_memory import GraphMemory

    reference = ROOT / "evidence/v11"
    for filename in ("graph.py", "coverage.py", "semantic.py"):
        current = ROOT / "sql_memory" / filename
        original = reference / "end_to_end_v11" / filename
        # Комментарии и форматирование не меняют синтаксическое дерево.
        if ast.dump(ast.parse(current.read_bytes())) != ast.dump(ast.parse(original.read_bytes())):
            raise ValueError(f"{filename} differs from the measured algorithm")
    # Пропускаем запись и выдачу через отформатированный код, сохраняя исходные входы.
    runner = runpy.run_path(str(reference / "final_v11/replay.py"))
    with patch.object(runner["adapter"], "GraphMemory", GraphMemory):
        runner["replay"]()


if __name__ == "__main__":
    main()
