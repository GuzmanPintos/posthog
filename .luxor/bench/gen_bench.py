"""Build .luxor/workflows/backend-bench.yml from PostHog's .depot/workflows/ci-backend.yml.

Lifts the real prime-schema-cache, django and turbo-tests jobs, pins every upstream job
output to the value of the scheduled full run on master, and replaces the dynamic
matrices (refused by Luxor CI) with the static shard plan Depot ran.
"""

import json
import re
import sys

src_path, groups_path, out_path, runner = sys.argv[1:5]
SMOKE = len(sys.argv) > 5 and sys.argv[5] == "smoke"
src = open(src_path).read().splitlines(keepends=True)

CH_IMAGE = "ghcr.io/posthog/clickhouse-posthog:26.9.5.2-posthog-c73aad4ad67d"
BASE_SHA = "17c2bfbabf5c396a4bcac39a2c27407acd7e1b7c"


def section(start_marker: str, top_level: bool) -> list[str]:
    """Lines from `start_marker` up to the next sibling key at the same indent."""
    start = next(i for i, l in enumerate(src) if l.rstrip("\n") == start_marker)
    indent = len(start_marker) - len(start_marker.lstrip())
    end = start + 1
    while end < len(src):
        l = src[end]
        if l.strip() and not l.lstrip().startswith("#"):
            cur = len(l) - len(l.lstrip())
            if cur <= indent:
                break
        end += 1
    # Drop trailing comment lines that belong to the next block.
    while end > start and (not src[end - 1].strip() or src[end - 1].lstrip().startswith("#")):
        end -= 1
    return src[start:end]


CONSTANTS = {
    "needs.changes.outputs.backend": "'true'",
    "needs.changes.outputs.legacy": "'true'",
    "needs.changes.outputs.tasks_temporal": "'false'",
    "needs.changes.outputs.timing_scripts": "'false'",
    "needs.detect-snapshot-mode.outputs.mode": "'update'",
    "needs.get_clickhouse_versions.outputs.oldest_supported_image": f"'{CH_IMAGE}'",
    "needs.get_clickhouse_versions.outputs.local_image": f"'{CH_IMAGE}'",
    "needs.turbo-discover.outputs.mode": "'full'",
    "needs.turbo-discover.outputs.run_legacy": "'true'",
    "needs.turbo-discover.outputs.selection": "''",
    "needs.turbo-discover.outputs.schema_cache_key": "'posthog-schema-master-luxorbench'",
    "needs.turbo-discover.outputs.schema_migrations_key": "'posthog-schema-mig-luxorbench'",
    "needs.turbo-discover.outputs.schema_ancestor_keys": "''",
    "needs.turbo-discover.outputs.schema_base_sha": f"'{BASE_SHA}'",
    "needs.turbo-discover.result": "'success'",
    "needs.build-hogql-parser-rs.outputs.needed": "'false'",
    "needs.build-hogql-parser-rs.result": "'success'",
    "needs.build_django_matrix.result": "'success'",
    "needs.build_django_matrix.outputs.include": "'static'",
    "needs.build-product-test-matrix.result": "'success'",
    "needs.build-product-test-matrix.outputs.include": "'static'",
}


def pin(text: str) -> str:
    # A bare `if:` that starts with a quoted literal after pinning is invalid YAML.
    text = re.sub(
        r"^(\s*if: )(?!\$\{\{|>|\|)(.*needs\..*)$",
        lambda m: f"{m.group(1)}${{{{ {m.group(2)} }}}}",
        text,
        flags=re.M,
    )
    # Depot CI's step-level `retry:` is not GitHub Actions syntax.
    text = re.sub(r"^ {14}retry: \d+\n", "", text, flags=re.M)
    # The scheduled run restores the master schema dump; a push to the bench branch must too.
    text = text.replace(
        "github.event_name == 'pull_request' || github.event_name == 'schedule'", "true"
    )
    # .depot/actions mirror .github/actions with Depot-only step keys (timeout-minutes) that act's schema rejects.
    text = text.replace("uses: ./.depot/actions/", "uses: ./.github/actions/")
    for k in sorted(CONSTANTS, key=len, reverse=True):
        text = text.replace(k, CONSTANTS[k])
    left = re.findall(r"needs\.(?!prime-schema-cache)[A-Za-z0-9_-]+\.[A-Za-z0-9_.]+", text)
    if left:
        raise SystemExit(f"unpinned upstream refs: {sorted(set(left))}")
    return text


def drop_steps(lines: list[str], names: set[str]) -> list[str]:
    """Remove `- name: X` / `- uses:` step blocks whose name is in `names`."""
    out, i = [], 0
    while i < len(lines):
        m = re.match(r"^(\s*)- (?:name|uses|id): (.*)$", lines[i])
        if m and m.group(2).strip().strip("'\"") in names:
            ind = len(m.group(1))
            i += 1
            while i < len(lines):
                l = lines[i]
                if l.strip() and (len(l) - len(l.lstrip())) <= ind and not l.lstrip().startswith("#"):
                    break
                i += 1
            continue
        out.append(lines[i])
        i += 1
    return out


def set_header(lines: list[str], needs: list[str], cond: str, matrix: list[dict] | None) -> str:
    text = "".join(lines)
    # needs: either flow list on one line or a multi-line flow list.
    text = re.sub(r"\n        needs:\s*\[[^\]]*\]", f"\n        needs: {json.dumps(needs)}", text, count=1, flags=re.S)
    if not needs:
        text = text.replace("\n        needs: []", "", 1)
    # Replace the job-level if (block scalar or single line) up to the next job-level key.
    text = re.sub(
        r"\n        if: (?:>-|\|)?.*?(?=\n        [a-z#])",
        f"\n        if: {cond}",
        text,
        count=1,
        flags=re.S,
    )
    text = re.sub(r"\n        runs-on: depot-ubuntu-24\.04[^\n]*", f"\n        runs-on: {runner}", text, count=1)
    if matrix is not None:
        text = re.sub(
            r"include: \$\{\{ fromJson\([^)]*\) \}\}",
            "include:\n" + "".join(f"                    - {json.dumps(m)}\n" for m in matrix).rstrip("\n"),
            text,
            count=1,
        )
    return text


def django_matrix() -> list[dict]:
    rows = []

    def seg(segment, n, poe, json_targets, key):
        for g in range(1, n + 1):
            row = {
                "segment": segment,
                "person-on-events": poe,
                "new-events-schema": json_targets,
                "python-version": "3.14.10",
                "clickhouse-server-image": CH_IMAGE,
                "concurrency": n,
                "group": g,
                "artifact_key": f"{key}-{g}",
                "compat": False,
            }
            if json_targets:
                row["json-targets"] = True
            rows.append(row)

    # The shard plan of Depot's scheduled full run on 17c2bfb (2026-12-02 15:23 UTC).
    seg("Core", 10, False, False, "core")
    seg("Core", 3, True, False, "core-poe")
    seg("Core", 12, False, True, "json-targets")
    seg("Temporal", 3, False, False, "temporal")
    return rows[:1] if SMOKE else rows


def product_matrix() -> list[dict]:
    def flt(names):
        return " ".join(f"--filter=@posthog/products-{n}" for n in names)

    rows = []
    for group in [g.strip() for g in open(groups_path) if g.strip()]:
        parts = [p.strip() for p in group.split(", ")]
        legs, whole = [], []
        for p in parts:
            m = re.match(r"^(.+) \((\d+)/(\d+)\)$", p)
            if m:
                name, i, n = m.group(1), m.group(2), m.group(3)
                legs.append(
                    {
                        "filters": flt([name]),
                        "pytest_args": f"-- --splits {n} --group {i} --splitting-algorithm optimal_chunks --split-granularity file",
                    }
                )
            else:
                whole.append(p)
        if whole:
            legs.append({"filters": flt(whole), "pytest_args": ""})
        row = {"group": group, "legs_json": json.dumps(legs), "new-events-schema": False}
        if len(legs) == 1:
            row["filters"] = legs[0]["filters"]
            row["pytest_args"] = legs[0]["pytest_args"]
        rows.append(row)
    return rows[:1] if SMOKE else rows


DEPOT_ONLY = {"Mint setup-action GitHub token", "Log in to Docker Hub"}

env_block = pin("".join(section("env:", True)))
env_block = re.sub(r"\n    IS_MASTER: [^\n]*", "\n    IS_MASTER: 'true'", env_block)

prime = drop_steps(section("    prime-schema-cache:", False), DEPOT_ONLY)
prime = pin(set_header(prime, [], "${{ !cancelled() }}", None))

django = drop_steps(section("    django:", False), DEPOT_ONLY)
django = pin(set_header(django, ["prime-schema-cache"], "${{ !cancelled() }}", django_matrix()))

turbo = drop_steps(section("    turbo-tests:", False), DEPOT_ONLY)
turbo = set_header(turbo, ["prime-schema-cache"], "${{ !cancelled() }}", product_matrix())
turbo = turbo.replace("${{ toJSON(matrix.legs) }}", "${{ matrix.legs_json }}")
turbo = pin(turbo)

header = f"""# Luxor CI benchmark of PostHog's backend test matrices.
# Generated from .depot/workflows/ci-backend.yml at {BASE_SHA[:9]} by gen_bench.py: the
# prime-schema-cache, django and turbo-tests jobs are PostHog's own, with upstream job outputs
# pinned to the scheduled full run and the dynamic matrices replaced by that run's shard plan.
name: Backend CI bench (Luxor)

on:
    push:
        branches: [luxor-bench]
    workflow_dispatch:

permissions:
    contents: read

"""

bench_env = """    # Diagnostics only; read by the bench-probe step.
    LUXOR_BENCH_RUNNER: {runner}
    # The Luxor runner exports VIRTUAL_ENV=/opt/venv without that venv existing; GitHub runners set none.
    VIRTUAL_ENV: ''
""".format(runner=runner)

probe = """            - name: Bench probe (runner shape)
              shell: bash
              run: |
                  echo "runner: $LUXOR_BENCH_RUNNER"; nproc; free -g; df -h / | tail -1
                  docker info 2>/dev/null | grep -iA3 'registry mirrors' || echo "no registry mirrors"
            - name: Restore published test durations
              shell: bash
              run: tar -xzf .luxor/bench/test-durations.tar.gz && ls -la .test_durations*
"""


def add_probe(job: str) -> str:
    # Insert right after the first checkout step.
    m = re.search(r"\n(            - uses: actions/checkout@[^\n]*\n(?:              [^\n]*\n)*)", job)
    assert m, "no checkout step"
    return job[: m.end()] + probe + job[m.end():]


out = (
    header
    + env_block.rstrip("\n") + "\n" + bench_env + "\n"
    + "jobs:\n"
    + prime.rstrip("\n") + "\n\n"
    + add_probe(django).rstrip("\n") + "\n\n"
    + add_probe(turbo).rstrip("\n") + "\n"
)
open(out_path, "w").write(out)
print(f"django rows={len(django_matrix())} product rows={len(product_matrix())}")
