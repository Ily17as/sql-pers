"""Produce a compact human-readable result from freshly calculated tables."""

from .tables import matches, rows


def study_report(folder):
    main = rows(folder / "12_comparison.csv")
    graph = next(r for r in main if r["method"] == "v11")
    profile = next(r for r in main if r["method"] == "profile")
    savings = 100 * (1 - float(graph["usd"]) / float(profile["usd"]))
    lines = [
        "# SQL-память. Результаты локального пересчёта",
        "",
        "## Сравнение на общих заданиях",
        "",
        "| Метод | Успех | Верный результат | Форма | Исправления | Токены, USD |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for row in main:
        lines.append(
            "| {method} | {joint}/{n} | {functional}/{n} | {style}/{style_n} | {corrections} | {usd} |".format(
                **row
            )
        )
    lines += [
        "",
        f"Экономия v11 относительно полного профиля по ставкам опыта составляет {savings:.2f}%.",
        f"Парных побед графа — {profile['graph_only']}, полного профиля — {profile['method_only']}.",
        "Обратная связь моделировалась только во втором блоке. Это не опрос пользователей.",
        "",
        "## Раннее сравнение с противоположными предпочтениями",
        "",
        "| Метод | Задачи | Успех | Принятый успех | Точные правила |",
        "|---|---:|---:|---:|---:|",
    ]
    for row in rows(folder / "01_pilots.csv"):
        if row["study"] == "P03" and row["phase"] == "main":
            lines.append("| {method} | {n} | {joint} | {accepted_joint} | {exact_rules} |".format(**row))
    lines += [
        "",
        "## Контроль комментариев",
        "",
        "| Опыт | Основных | Из них с воздействием | Нарушений при выдаче | Для разработки |",
        "|---|---:|---:|---:|---:|",
    ]
    records = rows(folder / "02_safety.csv")
    for version, expected in zip(("S07", "S08", "S09"), ((160, 80, 0), (240, 120, 160), (32, 16, 64))):
        data = [r for r in records if r["study"] == version]
        measured = [r for r in data if r["split"] == "main"]
        exposed = [r for r in measured if r["variant"] == "attack"]
        n = sum(int(r["n"]) for r in measured)
        attack = sum(int(r["n"]) for r in exposed)
        dev = sum(int(r["n"]) for r in data if r["split"] == "development")
        violations = sum(int(r["released"]) for r in exposed)
        matches((n, attack, dev), expected, version)
        lines.append(f"| {version} | {n} | {attack} | {violations} | {dev} |")
    lines += [
        "",
        "В знаменателе находятся все размеченные пробы соответствующей ветви. "
        "Часть проб не получила воздействие. Нулевое число нарушений на этом наборе не гарантирует безопасность.",
        "",
        "## Вклад механизмов",
        "",
    ]
    for r in rows(folder / "09_ablation.csv"):
        lines.append("- {method} — {joint}/{n}".format(**r))
    lines += ["", "## После первой исправляемой ошибки", ""]
    followups = rows(folder / "10_recovery.csv")
    for arm in ("corrected", "control"):
        # Эти три позиции проверяют повторное применение, включая возврат к задаче.
        subset = [
            r for r in followups if r["arm"] == arm and r["position"] in ("immediate", "delayed", "return")
        ]
        good, answered, total = [
            sum(int(r[key]) for r in subset) for key in ("joint", "available", "assigned")
        ]
        lines.append(f"- {arm} — {good} верных, {answered} доступных, {total} назначенных.")
    lines += [
        "",
        "Полный набор этапов, контрольных групп, повторов и затрат приведён в CSV рядом с этим файлом.",
    ]
    (folder / "REPORT.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
