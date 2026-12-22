"""Exercise the installed SDK against an isolated HBData test instance.

Provide an admin token in HBDATA_TOKEN. All writes are scoped to one new
synthetic project. This example leaves its catalog, workspace and receipts
available for inspection.
"""

from __future__ import annotations

import json
from pathlib import Path
from uuid import uuid4

from hbdata import Client


def main() -> None:
    project = f"demo-{uuid4().hex[:12]}"
    created = Client().projects.register(project, name="合成数据实验")
    api = Client(token=created["token"])

    # The only source here is a newly created file under the registered inbox.
    source = Path(created["inbox"]) / "numbers"
    source.mkdir()
    data = source / "numbers.txt"
    with data.open("x", encoding="utf-8") as stream:
        stream.write("2\n3\n5\n")

    asset = api.assets.import_tree(project, "numbers", source, request_id="import-1")
    input_id = asset["version_id"]
    api.assets.verify(project, input_id)
    run = api.runs.begin(
        project,
        request_id="run-1",
        reserve_bytes=1024 * 1024,
        inputs=[input_id],
    )
    run_id = run["run_id"]
    api.runs.heartbeat(project, run_id)
    input_file = Path(run["inputs"][input_id]) / "numbers.txt"
    numbers = [int(line) for line in input_file.read_text(encoding="utf-8").splitlines()]
    output = Path(run["output"]) / "summary.json"
    with output.open("x", encoding="utf-8") as stream:
        json.dump({"sum": sum(numbers)}, stream)
    stage_id = api.outputs.stage(project, run_id, "summary")["stage_id"]
    receipt = api.outputs.commit(project, stage_id, request_id="commit-1")
    repeated = api.outputs.commit(project, stage_id, request_id="commit-1")
    if repeated["version_id"] != receipt["version_id"]:
        raise RuntimeError("重复提交未返回同一版本，请保留工作区核对。")

    result_id = receipt["version_id"]
    api.assets.verify(project, result_id)
    api.runs.finish(project, run_id)
    view = api.assets.materialize(project, result_id, request_id="view-1")
    restored = json.loads((Path(view["path"]) / "summary.json").read_text(encoding="utf-8"))
    if restored != {"sum": 10}:
        raise RuntimeError("读取的结果与预期不符。")
    print(
        json.dumps(
            {
                "project_id": project,
                "run_id": run_id,
                "input_version_id": input_id,
                "result_version_id": result_id,
                "restored": restored,
                "used_bytes": api.budget.status(project)["used_bytes"],
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
