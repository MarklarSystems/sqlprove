"""Reproducibly clone a diverse corpus of public dbt repositories and TPC-DS queries.

All repos are shallow-cloned (--depth 1) into corpus/repos/ (gitignored).
Large monorepos use sparse-checkout to keep disk usage small and fast.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import subprocess
import sys


@dataclass(frozen=True)
class RepoSpec:
    name: str
    url: str
    category: str
    dialect_hint: str
    sparse_paths: tuple[str, ...] = ()


REPOS: list[RepoSpec] = [
    # Category A: Classic / Reference dbt
    RepoSpec("jaffle-shop", "https://github.com/dbt-labs/jaffle-shop.git", "reference", "duckdb"),
    RepoSpec("jaffle-shop-classic", "https://github.com/dbt-labs/jaffle-shop-classic.git", "reference", "duckdb"),
    # Category B: Fivetran SaaS dbt packages
    RepoSpec("fivetran_dbt_stripe", "https://github.com/fivetran/dbt_stripe.git", "fivetran_saas", "bigquery"),
    RepoSpec("fivetran_dbt_shopify", "https://github.com/fivetran/dbt_shopify.git", "fivetran_saas", "bigquery"),
    RepoSpec("fivetran_dbt_salesforce", "https://github.com/fivetran/dbt_salesforce.git", "fivetran_saas", "bigquery"),
    RepoSpec("fivetran_dbt_github", "https://github.com/fivetran/dbt_github.git", "fivetran_saas", "bigquery"),
    RepoSpec("fivetran_dbt_hubspot", "https://github.com/fivetran/dbt_hubspot.git", "fivetran_saas", "bigquery"),
    RepoSpec("fivetran_dbt_ad_reporting", "https://github.com/fivetran/dbt_ad_reporting.git", "fivetran_saas", "bigquery"),
    RepoSpec("fivetran_dbt_zendesk", "https://github.com/fivetran/dbt_zendesk.git", "fivetran_saas", "bigquery"),
    RepoSpec("fivetran_dbt_jira", "https://github.com/fivetran/dbt_jira.git", "fivetran_saas", "bigquery"),
    RepoSpec("fivetran_dbt_netsuite", "https://github.com/fivetran/dbt_netsuite.git", "fivetran_saas", "bigquery"),
    RepoSpec("fivetran_dbt_quickbooks", "https://github.com/fivetran/dbt_quickbooks.git", "fivetran_saas", "bigquery"),
    # Category C: Event / Web / Product Analytics
    RepoSpec("snowplow_dbt_web", "https://github.com/snowplow/dbt-snowplow-web.git", "event_analytics", "bigquery"),
    RepoSpec("snowplow_dbt_ecommerce", "https://github.com/snowplow/dbt-snowplow-ecommerce.git", "event_analytics", "bigquery"),
    RepoSpec("snowplow_dbt_unified", "https://github.com/snowplow/dbt-snowplow-unified.git", "event_analytics", "bigquery"),
    RepoSpec("velir_dbt_ga4", "https://github.com/Velir/dbt-ga4.git", "event_analytics", "bigquery"),
    # Category D: Warehouse Monitoring & Governance
    RepoSpec("select_dbt_snowflake_monitoring", "https://github.com/get-select/dbt-snowflake-monitoring.git", "warehouse_ops", "snowflake"),
    RepoSpec("bqbooster_dbt_bigquery_monitoring", "https://github.com/bqbooster/dbt-bigquery-monitoring.git", "warehouse_ops", "bigquery"),
    RepoSpec("elementary_dbt_data_reliability", "https://github.com/elementary-data/dbt-data-reliability.git", "warehouse_ops", "snowflake"),
    RepoSpec("brooklyn_dbt_artifacts", "https://github.com/brooklyn-data/dbt_artifacts.git", "warehouse_ops", "snowflake"),
    # Category E: Real-World Production / Enterprise dbt Warehouses
    RepoSpec(
        "dagster_open_platform",
        "https://github.com/dagster-io/dagster-open-platform.git",
        "enterprise_prod",
        "snowflake",
        sparse_paths=("dagster_open_platform_dbt",),
    ),
    RepoSpec(
        "tuva_core",
        "https://github.com/tuva-health/tuva-core.git",
        "enterprise_prod",
        "snowflake",
    ),
    RepoSpec(
        "cal_itp_data_infra",
        "https://github.com/cal-itp/data-infra.git",
        "enterprise_prod",
        "bigquery",
        sparse_paths=("warehouse",),
    ),
    RepoSpec(
        "mozilla_mozdbt",
        "https://github.com/mozilla/mozdbt.git",
        "enterprise_prod",
        "bigquery",
    ),
    # Category F: Standard TPC-DS Analytical Queries
    RepoSpec(
        "tpcds_duckdb_queries",
        "https://github.com/duckdb/duckdb.git",
        "tpcds_benchmark",
        "duckdb",
        sparse_paths=("extension/tpcds/dsdgen/queries",),
    ),
    RepoSpec(
        "tpcds_dbt_duckdb",
        "https://github.com/datamindedbe/blog-tpcds-dbt-duckdb.git",
        "tpcds_benchmark",
        "duckdb",
    ),
]


def _run(cmd: list[str], cwd: Path | None = None, timeout: int = 120) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        text=True,
        capture_output=True,
        timeout=timeout,
        env={"GIT_TERMINAL_PROMPT": "0", "PATH": "/usr/local/bin:/usr/bin:/bin"},
    )


def clone_repo(spec: RepoSpec, dest_root: Path) -> dict[str, object]:
    dest = dest_root / spec.name
    if dest.exists() and (dest / ".git").exists():
        rev = _run(["git", "rev-parse", "HEAD"], cwd=dest)
        sql_count = len(list(dest.rglob("*.sql")))
        yml_count = len(list(dest.rglob("*.yml"))) + len(list(dest.rglob("*.yaml")))
        return {
            "name": spec.name,
            "url": spec.url,
            "category": spec.category,
            "dialect_hint": spec.dialect_hint,
            "status": "cached",
            "commit": rev.stdout.strip() if rev.returncode == 0 else None,
            "sql_files": sql_count,
            "yml_files": yml_count,
        }

    if spec.sparse_paths:
        res = _run(
            [
                "git",
                "clone",
                "--depth",
                "1",
                "--filter=blob:none",
                "--sparse",
                spec.url,
                str(dest),
            ],
            timeout=180,
        )
        if res.returncode != 0:
            return {
                "name": spec.name,
                "url": spec.url,
                "category": spec.category,
                "dialect_hint": spec.dialect_hint,
                "status": "failed",
                "error": (res.stderr or res.stdout).strip()[:240],
            }
        sp = _run(["git", "sparse-checkout", "set", *spec.sparse_paths], cwd=dest, timeout=180)
        if sp.returncode != 0:
            return {
                "name": spec.name,
                "url": spec.url,
                "category": spec.category,
                "dialect_hint": spec.dialect_hint,
                "status": "failed_sparse",
                "error": (sp.stderr or sp.stdout).strip()[:240],
            }
    else:
        res = _run(["git", "clone", "--depth", "1", spec.url, str(dest)], timeout=120)
        if res.returncode != 0:
            return {
                "name": spec.name,
                "url": spec.url,
                "category": spec.category,
                "dialect_hint": spec.dialect_hint,
                "status": "failed",
                "error": (res.stderr or res.stdout).strip()[:240],
            }

    rev = _run(["git", "rev-parse", "HEAD"], cwd=dest)
    sql_count = len(list(dest.rglob("*.sql")))
    yml_count = len(list(dest.rglob("*.yml"))) + len(list(dest.rglob("*.yaml")))
    return {
        "name": spec.name,
        "url": spec.url,
        "category": spec.category,
        "dialect_hint": spec.dialect_hint,
        "status": "cloned",
        "commit": rev.stdout.strip() if rev.returncode == 0 else None,
        "sql_files": sql_count,
        "yml_files": yml_count,
    }


def main() -> int:
    root = Path(__file__).resolve().parent.parent / "corpus" / "repos"
    root.mkdir(parents=True, exist_ok=True)
    results: list[dict[str, object]] = []
    for spec in REPOS:
        print(f"Cloning {spec.name} ({spec.url})...", flush=True)
        info = clone_repo(spec, root)
        results.append(info)
        print(f"  -> {info['status']} (sql={info.get('sql_files', 0)}, yml={info.get('yml_files', 0)})", flush=True)
        if info["status"].startswith("failed"):
            print(f"     error: {info.get('error')}", flush=True)

    manifest_path = root / "MANIFEST.json"
    manifest_path.write_text(json.dumps(results, indent=2))
    ok = [r for r in results if r["status"] in ("cloned", "cached")]
    total_sql = sum(int(r.get("sql_files", 0)) for r in ok)
    print(f"\nDone: {len(ok)}/{len(results)} repos ready, {total_sql} total .sql files.")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
