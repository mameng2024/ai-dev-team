from ai_dev_team.agents.planning import PlannedTask, TaskGraph, to_task_specs


def _g():
    return TaskGraph(tasks=[
        PlannedTask(key="T001", title="a", description="d", acceptance_criteria=["x"]),
        PlannedTask(key="T002", title="b", description="d", acceptance_criteria=["x"]),
        PlannedTask(key="T003", title="c", description="d", acceptance_criteria=["x"],
                    dependencies=["T001", "T002"]),
    ])


def test_ids_unchanged_for_fresh_project():
    assert [s.id for s in to_task_specs(_g(), "p")] == ["p:T001", "p:T002", "p:T003"]


def test_second_plan_is_renumbered_after_existing_tasks():
    taken = {f"p:T00{i}" for i in range(1, 6)}
    specs = to_task_specs(_g(), "p", taken=taken)
    assert [s.id for s in specs] == ["p:T006", "p:T007", "p:T008"]
    assert specs[2].dependencies == ["p:T006", "p:T007"]
