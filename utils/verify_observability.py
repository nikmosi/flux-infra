#!/usr/bin/env python3
"""Deep in-process verifier for Flux Grafana dashboards, PrometheusRules, and generator parity."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import yaml

VALID_ALERT_SEVERITIES = frozenset({"warning", "critical"})

private-workload = frozenset({"instance", "interface", "container", "log_search"})
private-workload = (
    ("node_uname_info", "up{"),
    ("private-workload.service",),
    ("docker.service",),
    ("prometheus.scrape.cadvisor", "container_last_seen"),
    ("container_cpu_usage_seconds_total",),
    ("container_memory_working_set_bytes",),
    ("container_memory_usage_bytes",),
    ("container_network_receive_bytes_total",),
    ('interface!="lo"',),
    ("node_load1",),
    ("Tcp_RetransSegs",),
    ("node_network_receive_bytes_total",),
    ("node_network_transmit_bytes_total",),
    ("node_nf_conntrack_entries",),
    ("systemd-journal", "instance="),
    ('job="docker"',),
    ("container=~",),
    ('container!="cadvisor"',),
    ("line_format",),
)

LONGHORN_REQUIRED_VARS = frozenset(
    {"datasource", "namespace", "pvc", "pv_name", "recurring_job", "stale_after"}
)
LONGHORN_REQUIRED_EXPRS = (
    ("longhorn_node_storage_capacity_bytes",),
    ("longhorn_node_storage_usage_bytes",),
    ("longhorn_volume_read_throughput", "longhorn_volume_write_throughput"),
    ("longhorn_volume_read_iops", "longhorn_volume_write_iops"),
    ("longhorn_volume_read_latency", "longhorn_volume_write_latency"),
    ("longhorn_volume_robustness",),
    ("longhorn_volume_actual_size_bytes",),
    ("longhorn_volume_capacity_bytes",),
)

private-workload = frozenset(
    {
        "private-workload",
        "private-workload",
        "private-workload",
        "private-workload",
        "private-workload",
        "private-workload",
        "private-workload",
        "private-workload",
        "private-workload",
        "private-workload",
    }
)


def _iter_manifest_files(repo_root: Path) -> list[Path]:
    clusters_dir = repo_root / "clusters"
    if not clusters_dir.is_dir():
        return []
    files: list[Path] = []
    for path in sorted(clusters_dir.rglob("*")):
        if not path.is_file():
            continue
        if path.suffix not in {".yaml", ".yml"}:
            continue
        if path.name.endswith((".enc.yaml", ".enc.yml")):
            continue
        if "templates" in path.parts:
            continue
        files.append(path)
    return files


def _collect_all_panels(panels: list[dict[str, Any]]) -> list[dict[str, Any]]:
    collected: list[dict[str, Any]] = []
    for panel in panels:
        collected.append(panel)
        nested = panel.get("panels")
        if isinstance(nested, list):
            collected.extend(p for p in nested if isinstance(p, dict))
    return collected


def _collect_all_exprs(panels: list[dict[str, Any]]) -> str:
    exprs: list[str] = []
    for panel in panels:
        targets = panel.get("targets")
        if isinstance(targets, list):
            for target in targets:
                if isinstance(target, dict) and isinstance(target.get("expr"), str):
                    exprs.append(target["expr"])
    return " ".join(exprs)


def _check_grid_overlaps(panels: list[dict[str, Any]], label: str, errors: list[str]) -> None:
    non_row = [p for p in panels if p.get("type") != "row"]
    for i, p1 in enumerate(non_row):
        g1 = p1.get("gridPos")
        if not isinstance(g1, dict):
            continue
        x1, y1 = int(g1.get("x", 0)), int(g1.get("y", 0))
        w1, h1 = int(g1.get("w", 0)), int(g1.get("h", 0))
        for p2 in non_row[i + 1 :]:
            g2 = p2.get("gridPos")
            if not isinstance(g2, dict):
                continue
            x2, y2 = int(g2.get("x", 0)), int(g2.get("y", 0))
            w2, h2 = int(g2.get("w", 0)), int(g2.get("h", 0))
            overlap = not (x1 + w1 <= x2 or x2 + w2 <= x1 or y1 + h1 <= y2 or y2 + h2 <= y1)
            if overlap:
                errors.append(
                    f"{label}: grid overlap between '{p1.get('title')}' (id={p1.get('id')}, {g1}) "
                    f"and '{p2.get('title')}' (id={p2.get('id')}, {g2})"
                )


def _check_table_scenes_safety(panels: list[dict[str, Any]], label: str, errors: list[str]) -> None:
    for panel in panels:
        if panel.get("type") != "table":
            continue
        options = panel.get("options")
        if isinstance(options, dict):
            footer = options.get("footer")
            if isinstance(footer, dict) and footer.get("show"):
                reducer = footer.get("reducer")
                if not isinstance(reducer, list) or len(reducer) == 0:
                    errors.append(
                        f"{label}: table panel '{panel.get('title')}' has footer.show=true "
                        f"without non-empty reducer list"
                    )
        field_cfg = panel.get("fieldConfig")
        if isinstance(field_cfg, dict):
            overrides = field_cfg.get("overrides")
            if isinstance(overrides, list):
                for ov in overrides:
                    if not isinstance(ov, dict):
                        continue
                    props = ov.get("properties")
                    if not isinstance(props, list):
                        continue
                    for prop in props:
                        if not isinstance(prop, dict):
                            continue
                        if prop.get("id") != "custom.cellOptions":
                            continue
                        val = prop.get("value")
                        if (
                            isinstance(val, dict)
                            and val.get("type") == "color-background"
                            and "mode" not in val
                        ):
                            errors.append(
                                f"{label}: table panel '{panel.get('title')}' color-background "
                                f"cellOptions missing 'mode' (causes Grafana Scenes crash)"
                            )


def private-workload(
    dashboard: dict[str, Any],
    top_panels: list[dict[str, Any]],
    all_panels: list[dict[str, Any]],
    label: str,
    errors: list[str],
    *,
    check_parity: bool,
) -> None:
    title = str(dashboard.get("title", ""))
    if "VPS" not in title:
        errors.append(f"{label}: title should mention VPS, got {title!r}")

    templating = dashboard.get("templating", {}).get("list", [])
    var_names = {v.get("name") for v in templating if isinstance(v, dict)}
    missing_vars = private-workload - var_names
    if missing_vars:
        errors.append(f"{label}: missing template variables {sorted(missing_vars)}")

    interface_var = next(
        (v for v in templating if isinstance(v, dict) and v.get("name") == "interface"),
        None,
    )
    if interface_var is not None:
        regex = str(interface_var.get("regex", ""))
        if "enp" not in regex or "eth" not in regex:
            errors.append(f"{label}: interface variable regex must filter enp/eth, got {regex!r}")

    if len(top_panels) < 20:
        errors.append(f"{label}: expected at least 20 panels, got {len(top_panels)}")

    all_exprs = _collect_all_exprs(all_panels)
    for alternatives in private-workload:
        if not any(token in all_exprs for token in alternatives):
            errors.append(f"{label}: missing required query matching {' or '.join(alternatives)}")

    if check_parity:
        utils_dir = str(Path(__file__).resolve().parent)
        if utils_dir not in sys.path:
            sys.path.insert(0, utils_dir)
        import private-workload

        generated = private-workload.build_dashboard()
        if dashboard != generated:
            errors.append(
                f"{label}: committed dashboard JSON diverges from "
                f"utils/private-workload.py output"
            )


def _check_longhorn_dashboard(
    dashboard: dict[str, Any],
    top_panels: list[dict[str, Any]],
    all_panels: list[dict[str, Any]],
    label: str,
    errors: list[str],
) -> None:
    if dashboard.get("graphTooltip") != 1:
        errors.append(f"{label}: expected graphTooltip=1, got {dashboard.get('graphTooltip')!r}")
    if dashboard.get("refresh") not in {"30s", "1m"}:
        errors.append(f"{label}: expected refresh in 30s/1m, got {dashboard.get('refresh')!r}")

    templating = dashboard.get("templating", {}).get("list", [])
    var_names = {v.get("name") for v in templating if isinstance(v, dict)}
    missing_vars = LONGHORN_REQUIRED_VARS - var_names
    if missing_vars:
        errors.append(f"{label}: missing template variables {sorted(missing_vars)}")

    all_exprs = _collect_all_exprs(all_panels)
    for alternatives in LONGHORN_REQUIRED_EXPRS:
        if not any(token in all_exprs for token in alternatives):
            errors.append(f"{label}: missing required query matching {' or '.join(alternatives)}")

    if 'count(longhorn_node_status{condition="allowScheduling"}==0)' in all_exprs:
        errors.append(f"{label}: contains buggy schedulable nodes subtraction formula")

    for panel in top_panels:
        if panel.get("type") == "stat":
            grid = panel.get("gridPos")
            if isinstance(grid, dict) and int(grid.get("y", 100)) < 5:
                height = int(grid.get("h", 0))
                if height > 4:
                    errors.append(
                        f"{label}: top KPI stat panel '{panel.get('title')}' too tall (h={height})"
                    )


def _verify_dashboard_configmap(
    doc: dict[str, Any],
    rel_path: str,
    errors: list[str],
    *,
    private-workload: bool,
) -> None:
    metadata = doc.get("metadata")
    if not isinstance(metadata, dict):
        errors.append(f"{rel_path}: ConfigMap missing metadata")
        return

    name = str(metadata.get("name", "<unnamed>"))
    label = f"{rel_path} ({name})"

    annotations = metadata.get("annotations")
    if (
        not isinstance(annotations, dict)
        or annotations.get("kustomize.toolkit.fluxcd.io/substitute") != "disabled"
    ):
        errors.append(
            f"{label}: missing annotation kustomize.toolkit.fluxcd.io/substitute: disabled"
        )

    data = doc.get("data")
    if not isinstance(data, dict) or not data:
        errors.append(f"{label}: ConfigMap data is empty")
        return

    json_keys = [k for k in data if k.endswith(".json")]
    if not json_keys:
        errors.append(f"{label}: ConfigMap data has no .json dashboard entry")
        return

    for key in json_keys:
        raw = data[key]
        if not isinstance(raw, str):
            errors.append(f"{label}: data[{key!r}] must be a JSON string")
            continue
        try:
            dashboard = json.loads(raw)
        except json.JSONDecodeError as exc:
            errors.append(f"{label}: invalid JSON in {key!r}: {exc}")
            continue
        if not isinstance(dashboard, dict):
            errors.append(f"{label}: dashboard JSON in {key!r} must be an object")
            continue
        if not dashboard.get("title"):
            errors.append(f"{label}: dashboard JSON in {key!r} missing title")

        raw_panels = dashboard.get("panels")
        if not isinstance(raw_panels, list):
            errors.append(f"{label}: dashboard JSON in {key!r} missing panels list")
            continue

        top_panels = [p for p in raw_panels if isinstance(p, dict)]
        all_panels = _collect_all_panels(top_panels)

        panel_ids = [p.get("id") for p in all_panels if "id" in p]
        if len(panel_ids) != len(set(panel_ids)):
            errors.append(f"{label}: duplicate panel IDs detected")

        _check_grid_overlaps(top_panels, label, errors)
        for panel in top_panels:
            nested = panel.get("panels")
            if isinstance(nested, list):
                nested_dicts = [p for p in nested if isinstance(p, dict)]
                _check_grid_overlaps(nested_dicts, label, errors)

        _check_table_scenes_safety(all_panels, label, errors)

        if name == "private-workload-dashboard":
            private-workload(
                dashboard, top_panels, all_panels, label, errors, check_parity=private-workload
            )
        elif name == "longhorn-grafana-dashboard":
            _check_longhorn_dashboard(dashboard, top_panels, all_panels, label, errors)


def private-workload(groups: list[dict[str, Any]], label: str, errors: list[str]) -> None:
    vps_group = next((g for g in groups if g.get("name") == "private-workload"), None)
    if vps_group is None:
        errors.append(f"{label}: rule group 'private-workload' not found")
        return

    rules = [r for r in vps_group.get("rules", []) if isinstance(r, dict)]
    rules_by_name = {str(r.get("alert")): r for r in rules if "alert" in r}
    missing = private-workload - set(rules_by_name)
    if missing:
        errors.append(f"{label}: missing expected VPS alerts {sorted(missing)}")

    cadvisor = rules_by_name.get("private-workload")
    if cadvisor is not None:
        expr = str(cadvisor.get("expr", ""))
        if 'id="/"' not in expr:
            errors.append(f'{label}: private-workload must filter root cgroup id="/"')
        if "[24h:1m]" in expr:
            errors.append(f"{label}: private-workload must not use [24h:1m]")
        if "timestamp(" not in expr or "[24h:5m]" not in expr:
            errors.append(f"{label}: private-workload must use timestamp() with [24h:5m]")

    node_down = rules_by_name.get("private-workload")
    if node_down is not None:
        expr = str(node_down.get("expr", ""))
        if "[24h:1m]" in expr:
            errors.append(f"{label}: private-workload must not use [24h:1m]")
        if "timestamp(" not in expr or "[24h:5m]" not in expr:
            errors.append(f"{label}: private-workload must use timestamp() with [24h:5m]")


def _verify_prometheus_rule(doc: dict[str, Any], rel_path: str, errors: list[str]) -> None:
    metadata = doc.get("metadata")
    if not isinstance(metadata, dict):
        errors.append(f"{rel_path}: PrometheusRule missing metadata")
        return

    name = str(metadata.get("name", "<unnamed>"))
    label = f"{rel_path} ({name})"

    if doc.get("apiVersion") != "monitoring.coreos.com/v1":
        errors.append(f"{label}: expected apiVersion monitoring.coreos.com/v1")

    labels = metadata.get("labels")
    if not isinstance(labels, dict) or labels.get("role") != "alert-rules":
        errors.append(f"{label}: metadata.labels.role must be 'alert-rules'")

    spec = doc.get("spec")
    raw_groups = spec.get("groups") if isinstance(spec, dict) else None
    if not isinstance(raw_groups, list) or not raw_groups:
        errors.append(f"{label}: spec.groups must be a non-empty list")
        return

    groups = [g for g in raw_groups if isinstance(g, dict)]
    for group in groups:
        rules = group.get("rules")
        if not isinstance(rules, list) or not rules:
            errors.append(f"{label}: group {group.get('name')!r} has no rules")
            continue
        for rule in rules:
            if not isinstance(rule, dict) or "alert" not in rule:
                continue
            alert_name = str(rule["alert"])
            if not rule.get("expr"):
                errors.append(f"{label}: alert {alert_name} has empty expr")
            if not rule.get("for"):
                errors.append(f"{label}: alert {alert_name} missing 'for' duration")
            rule_labels = rule.get("labels")
            severity = rule_labels.get("severity") if isinstance(rule_labels, dict) else None
            if severity not in VALID_ALERT_SEVERITIES:
                errors.append(
                    f"{label}: alert {alert_name} has invalid severity {severity!r} "
                    f"(expected one of {sorted(VALID_ALERT_SEVERITIES)})"
                )
            annotations = rule.get("annotations")
            if not isinstance(annotations, dict) or not annotations.get("summary"):
                errors.append(f"{label}: alert {alert_name} missing annotations.summary")

    if name == "private-workload":
        private-workload(groups, label, errors)


def verify_observability(repo_root: Path, *, private-workload: bool = True) -> list[str]:
    """Verify all Grafana dashboard ConfigMaps and PrometheusRule manifests under clusters/."""
    errors: list[str] = []
    dashboards_found = 0
    rules_found = 0

    for path in _iter_manifest_files(repo_root):
        rel_path = str(path.relative_to(repo_root))
        try:
            docs = list(yaml.safe_load_all(path.read_text(encoding="utf-8")))
        except yaml.YAMLError as exc:
            errors.append(f"{rel_path}: YAML parse error: {exc}")
            continue

        for doc in docs:
            if not isinstance(doc, dict):
                continue
            kind = doc.get("kind")
            metadata = doc.get("metadata")
            labels = metadata.get("labels") if isinstance(metadata, dict) else None
            if (
                kind == "ConfigMap"
                and isinstance(labels, dict)
                and labels.get("grafana_dashboard") == "1"
            ):
                dashboards_found += 1
                _verify_dashboard_configmap(
                    doc, rel_path, errors, private-workload=private-workload
                )
            elif kind == "PrometheusRule":
                rules_found += 1
                _verify_prometheus_rule(doc, rel_path, errors)

    if dashboards_found == 0:
        errors.append("no grafana_dashboard ConfigMaps discovered under clusters/")
    if rules_found == 0:
        errors.append("no PrometheusRule manifests discovered under clusters/")

    return errors


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    repo_root = Path(args[0]).resolve() if args else Path(__file__).resolve().parent.parent
    errors = verify_observability(repo_root)
    if errors:
        for err in errors:
            print(f"ERROR: {err}", file=sys.stderr)
        return 1
    print("Observability verification passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
