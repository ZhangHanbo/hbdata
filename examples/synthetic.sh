#!/usr/bin/env bash
# Exercise the CLI in a dedicated test service. Invoke with bash, not source.
set +x
set -euo pipefail
: "${HBDATA_TOKEN:?Set HBDATA_TOKEN for the isolated test service.}"

hbdata_json_field() {
    python3 -c 'import json, sys; print(json.load(sys.stdin)[sys.argv[1]])' "$1"
}

project="shell-$(python3 -c 'import uuid; print(uuid.uuid4().hex[:12])')"
registration=$(hbdata --json projects register --project-id "$project" --name 'Shell 合成数据')
inbox=$(printf '%s' "$registration" | hbdata_json_field inbox)
HBDATA_TOKEN=$(printf '%s' "$registration" | hbdata_json_field token)
export HBDATA_TOKEN
unset registration

mkdir "$inbox/sample"
printf '%s\n' 'sample,score' '1,17' '2,31' > "$inbox/sample/values.csv"
version=$(hbdata --json assets import-tree --project-id "$project" --source sample \
    --name values --request-id import-1 | hbdata_json_field version_id)
hbdata --json assets verify --project-id "$project" --version-id "$version"
hbdata --json budget status --project-id "$project"
