from app.study_assets import discover_tasks, discover_behaviour_profiles, extract_task_stages, database_task_records

def test_twelve_controlled_tasks_and_two_profiles():
    tasks=discover_tasks(); profiles=discover_behaviour_profiles()
    assert len(tasks)==12
    assert len(profiles)==2
    assert all(t["rubric"] for t in tasks)
    assert all(abs(sum(float(c["weight"]) for c in t["rubric"])-100)<0.001 for t in tasks)
    assert {p["id"] for p in profiles}=={"high_extraversion","low_extraversion"}

def test_staged_task_prompts_have_stage_boundaries():
    staged=[t for t in discover_tasks() if extract_task_stages(t["prompt"])]
    assert len(staged)==4
    assert all(len(extract_task_stages(t["prompt"]))>=7 for t in staged)

def test_stage_prompt_excludes_future_stage_content():
    from app.study_assets import build_stage_system_prompt
    staged=[t for t in discover_tasks() if extract_task_stages(t["prompt"])]
    for task in staged:
        stages=extract_task_stages(task["prompt"])
        for index, stage in enumerate(stages):
            prompt=build_stage_system_prompt(task["prompt"],index)
            for future in stages[index+1:]:
                assert future["text"] not in prompt
            assert stage["title"] in prompt


def test_database_records_use_the_discovered_asset_set():
    records = database_task_records()
    assert len(records) == 12
    assert all(record["asset_sha256"] and record["asset_filename"] for record in records)
    assert {record["task_code"] for record in records} == {task["task_code"] for task in discover_tasks()}
    assert all(abs(sum(float(c["weight"]) for c in record["rubric"]) - 100) < 0.001
               for record in records)
