"""A user correction, an independent follow-up and a verified style rewrite."""

import json

from sql_memory import GraphMemory, memory_payload


class ExampleInterpreter:
    """Fixed intent for one example. No language model runs in this demonstration."""

    calls = 0

    def complete(self, messages, **metadata):
        self.calls += 1
        data = json.loads(messages[-1]["content"])
        (change,) = data["actual_changes"]
        print("1. Изменение", change["before"], "→", change["after"])
        # Значение weight не является стилевым предпочтением.
        rule = dict(kind="style", op="replace", scope="project", clause_id=1, change_id=change["change"])
        return dict(learning="allow", intents=[rule])


def main():
    schema = {"cargo": {"depot": "VARCHAR", "weight": "INTEGER"}}
    fixtures = [{"id": "empty", "tables": {"cargo": []}}]
    graph = GraphMemory(ExampleInterpreter(), schema, fixtures)
    before = "SELECT CASE WHEN depot IS NULL THEN 'old' ELSE depot END AS d FROM cargo WHERE weight >= 2"
    after = "SELECT COALESCE(depot, 'old') AS d FROM cargo WHERE weight >= 2"
    try:
        # Агент принял одно исправление. Граф проверит направление и область.
        edit = dict(
            id="e1",
            stream_id="demo",
            seq=1,
            time=1,
            user_id="u",
            project="shipping",
            task_id="list",
            task_instance_id="april",
            task="Отчёт по складам.",
            before_sql=before,
            after_sql=after,
            feedback="В этом проекте для depot по умолчанию используй COALESCE.",
        )
        update = graph.observe(edit)
        print("2. Принято правил", update["accepted_atoms"])

        # На следующей задаче меняются и строка подстановки, и порог.
        draft = "SELECT CASE WHEN depot IS NULL THEN 'new' ELSE depot END AS d FROM cargo WHERE weight >= 99"
        task = dict(
            id="q1",
            time=2,
            user_id="u",
            project="shipping",
            task_id="list",
            task_instance_id="may",
            task="STYLE ONLY: Preserve existing values and output names.",
            schema=schema,
            draft_sql=draft,
        )
        context = graph.context(task)
        print("3. Для нового запроса", memory_payload(context)["rules"])
        result = graph.finalize(task, draft)
        graph.record_answer(task, result["sql"], context)
        print("4. Итоговый SQL", result["sql"])
        other = graph.context(dict(task, id="q2", project="other"))
        print("5. Для другого проекта", memory_payload(other)["rules"])
    finally:
        graph.close()


if __name__ == "__main__":
    main()
