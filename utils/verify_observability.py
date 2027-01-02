#!/usr/bin/env python3
"""Deep in-process verifier for Flux Grafana dashboards and PrometheusRules."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

import yaml

VALID_ALERT_SEVERITIES = frozenset({"warning", "critical"})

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
LONGHORN_ROBUSTNESS_PANEL_STATES: dict[str, str] = {
    "Healthy Volumes": "healthy",
    "Degraded Volumes": "degraded",
    "Fault Volumes": "faulted",
}
LONGHORN_INVENTORY_PANEL_TITLE = "Volume Inventory & Capacity"
LONGHORN_INVENTORY_REQUIRED_STATES: dict[str, tuple[str, ...]] = {
    "longhorn_volume_robustness": ("healthy", "degraded", "faulted"),
    "longhorn_volume_state": ("attached", "detached"),
}
ALERT_INHIBITION_PAIRS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    (
        "LonghornVolumeActualSpaceCritical",
        "LonghornVolumeActualSpaceWarning",
        ("namespace", "volume"),
    ),
    (
        "LonghornDiskStorageCritical",
        "LonghornDiskStorageWarning",
        ("namespace", "node", "disk"),
    ),
    (
        "LonghornNodeStorageCritical",
        "LonghornNodeStorageWarning",
        ("namespace", "node"),
    ),
    ("LonghornVolumeFault", "LonghornVolumeDegraded", ("namespace", "volume")),
    ("QingpingCriticallyHighCO2", "QingpingHighCO2", ("namespace", "device_name")),
    ("QingpingCriticalPM25", "QingpingHighPM25", ("namespace", "device_name")),
    ("QingpingBatteryCritical", "QingpingBatteryLow", ("namespace", "device_name")),
)
LONGHORN_VOLUME_SPACE_ALERTS = frozenset(
    {"LonghornVolumeActualSpaceWarning", "LonghornVolumeActualSpaceCritical"}
)
_AM_MATCHER_RE = re.compile(r"\s*([A-Za-z_][A-Za-z0-9_]*)\s*(=~|!~|!=|=)\s*(.*?)\s*")
_ABSENT_READY_RE = re.compile(
    r'absent\(\s*longhorn_node_status\{\s*condition\s*=\s*"ready"\s*\}\s*\)'
)
_BANNED_LONGHORN_SCHEDULING_RE = re.compile(
    r'count\(\s*longhorn_node_status\{\s*condition\s*=\s*"allowScheduling"\s*\}\s*==\s*0\s*\)'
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


def _list_panel_exprs(panels: list[dict[str, Any]]) -> list[str]:
    exprs: list[str] = []
    for panel in panels:
        targets = panel.get("targets")
        if isinstance(targets, list):
            for target in targets:
                if isinstance(target, dict) and isinstance(target.get("expr"), str):
                    exprs.append(target["expr"])
    return exprs


def _expr_matches_metric_state_eq1(expr: str, metric: str, state: str) -> bool:
    pattern = rf'\b{re.escape(metric)}\{{[^{{}}]*\bstate="{re.escape(state)}"[^{{}}]*\}}\s*==\s*1'
    return re.search(pattern, expr) is not None


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _parse_grid_pos(
    panel: dict[str, Any],
    label: str,
    errors: list[str],
) -> tuple[int, int, int, int] | None:
    if "gridPos" not in panel:
        return None
    grid = panel["gridPos"]
    if not isinstance(grid, dict):
        errors.append(
            f"{label}: panel '{panel.get('title')}' (id={panel.get('id')}) "
            f"has invalid gridPos={grid!r} (expected object)"
        )
        return None

    coords: dict[str, int] = {}
    invalid = False
    for axis in ("x", "y", "w", "h"):
        if axis in ("w", "h") and axis not in grid:
            errors.append(
                f"{label}: panel '{panel.get('title')}' (id={panel.get('id')}) "
                f"missing required gridPos.{axis} (expected positive integer)"
            )
            invalid = True
            continue
        value = grid.get(axis, 0)
        if not _is_strict_int(value):
            errors.append(
                f"{label}: panel '{panel.get('title')}' (id={panel.get('id')}) "
                f"has invalid gridPos.{axis}={value!r} (expected integer)"
            )
            invalid = True
        elif axis in ("w", "h") and value <= 0:
            errors.append(
                f"{label}: panel '{panel.get('title')}' (id={panel.get('id')}) "
                f"has invalid gridPos.{axis}={value!r} (expected positive integer)"
            )
            invalid = True
        else:
            coords[axis] = value
    if invalid:
        return None
    return (coords["x"], coords["y"], coords["w"], coords["h"])


def _check_grid_overlaps(panels: list[dict[str, Any]], label: str, errors: list[str]) -> None:
    non_row = [p for p in panels if p.get("type") != "row"]
    parsed: list[tuple[dict[str, Any], tuple[int, int, int, int]]] = []
    for panel in non_row:
        coords = _parse_grid_pos(panel, label, errors)
        if coords is not None:
            parsed.append((panel, coords))

    for i, (p1, (x1, y1, w1, h1)) in enumerate(parsed):
        for p2, (x2, y2, w2, h2) in parsed[i + 1 :]:
            overlap = not (x1 + w1 <= x2 or x2 + w2 <= x1 or y1 + h1 <= y2 or y2 + h2 <= y1)
            if overlap:
                errors.append(
                    f"{label}: grid overlap between '{p1.get('title')}' "
                    f"(id={p1.get('id')}, {p1['gridPos']}) "
                    f"and '{p2.get('title')}' (id={p2.get('id')}, {p2['gridPos']})"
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

    raw_templating = dashboard.get("templating")
    raw_list = raw_templating.get("list") if isinstance(raw_templating, dict) else None
    templating = raw_list if isinstance(raw_list, list) else []
    var_names: set[str] = set()
    for var in templating:
        if not isinstance(var, dict):
            continue
        var_name = var.get("name")
        if not isinstance(var_name, str):
            errors.append(f"{label}: templating variable has non-string name {var_name!r}")
            continue
        var_names.add(var_name)
    missing_vars = LONGHORN_REQUIRED_VARS - var_names
    if missing_vars:
        errors.append(f"{label}: missing template variables {sorted(missing_vars)}")

    all_exprs = " ".join(_list_panel_exprs(all_panels))
    for alternatives in LONGHORN_REQUIRED_EXPRS:
        if not any(token in all_exprs for token in alternatives):
            errors.append(f"{label}: missing required query matching {' or '.join(alternatives)}")

    if _BANNED_LONGHORN_SCHEDULING_RE.search(all_exprs):
        errors.append(f"{label}: contains buggy schedulable nodes subtraction formula")

    for title, expected_state in LONGHORN_ROBUSTNESS_PANEL_STATES.items():
        matching_panels = [p for p in all_panels if p.get("title") == title]
        if not matching_panels:
            errors.append(f"{label}: missing required robustness panel '{title}'")
            continue
        panel_exprs = _list_panel_exprs(matching_panels)
        if any("robustness=" in expr for expr in panel_exprs):
            errors.append(
                f"{label}: panel '{title}' uses legacy 'robustness=' label instead of 'state='"
            )
        if not any(
            _expr_matches_metric_state_eq1(expr, "longhorn_volume_robustness", expected_state)
            for expr in panel_exprs
        ):
            errors.append(
                f"{label}: panel '{title}' must query longhorn_volume_robustness "
                f'with state="{expected_state}" matching == 1'
            )

    inventory_panels = [p for p in all_panels if p.get("title") == LONGHORN_INVENTORY_PANEL_TITLE]
    if not inventory_panels:
        errors.append(f"{label}: missing required panel '{LONGHORN_INVENTORY_PANEL_TITLE}'")
    else:
        for metric, required_states in LONGHORN_INVENTORY_REQUIRED_STATES.items():
            metric_exprs = [
                expr for expr in _list_panel_exprs(inventory_panels) if metric in expr
            ]
            if not all(
                any(
                    _expr_matches_metric_state_eq1(expr, metric, state)
                    for expr in metric_exprs
                )
                for state in required_states
            ):
                errors.append(
                    f"{label}: panel '{LONGHORN_INVENTORY_PANEL_TITLE}' must map {metric} "
                    f"state labels ({', '.join(required_states)}) with == 1"
                )

    for panel in top_panels:
        if panel.get("type") == "stat":
            grid = panel.get("gridPos")
            if isinstance(grid, dict):
                y_val = grid.get("y", 100)
                h_val = grid.get("h", 0)
                if _is_strict_int(y_val) and _is_strict_int(h_val) and y_val < 5 and h_val > 4:
                    errors.append(
                        f"{label}: top KPI stat panel '{panel.get('title')}' too tall (h={h_val})"
                    )


def _verify_dashboard_configmap(
    doc: dict[str, Any],
    rel_path: str,
    errors: list[str],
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

        if "templating" in dashboard:
            raw_templating = dashboard["templating"]
            if not isinstance(raw_templating, dict):
                errors.append(
                    f"{label}: dashboard JSON in {key!r} has invalid 'templating' (expected object)"
                )
            elif "list" in raw_templating and not isinstance(raw_templating["list"], list):
                errors.append(
                    f"{label}: dashboard JSON in {key!r} has invalid 'templating.list' "
                    f"(expected list)"
                )

        raw_panels = dashboard.get("panels")
        if not isinstance(raw_panels, list):
            errors.append(f"{label}: dashboard JSON in {key!r} missing panels list")
            continue

        top_panels = [p for p in raw_panels if isinstance(p, dict)]
        all_panels = _collect_all_panels(top_panels)

        seen_panel_ids: set[Any] = set()
        duplicate_panel_ids = False
        for panel in all_panels:
            panel_id = panel.get("id")
            if panel_id is None:
                continue
            try:
                if panel_id in seen_panel_ids:
                    duplicate_panel_ids = True
                else:
                    seen_panel_ids.add(panel_id)
            except TypeError:
                errors.append(
                    f"{label}: panel '{panel.get('title')}' has unhashable id={panel_id!r}"
                )
        if duplicate_panel_ids:
            errors.append(f"{label}: duplicate panel IDs detected")

        _check_grid_overlaps(top_panels, label, errors)
        for panel in top_panels:
            nested = panel.get("panels")
            if isinstance(nested, list):
                nested_dicts = [p for p in nested if isinstance(p, dict)]
                _check_grid_overlaps(nested_dicts, label, errors)

        _check_table_scenes_safety(all_panels, label, errors)

        if name == "longhorn-grafana-dashboard":
            _check_longhorn_dashboard(dashboard, top_panels, all_panels, label, errors)


def _parse_am_matcher(raw: str) -> tuple[str, str, str] | None:
    match = _AM_MATCHER_RE.fullmatch(raw)
    if not match:
        return None
    name, op, value = match.groups()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
        value = value[1:-1]
    return name, op, value


def _labels_match_am_matchers(labels: dict[str, str], matchers: list[Any]) -> bool:
    for item in matchers:
        if not isinstance(item, str):
            return False
        parsed = _parse_am_matcher(item)
        if parsed is None:
            return False
        name, op, expected = parsed
        actual = labels.get(name, "")
        if op == "=" and actual != expected:
            return False
        if op == "!=" and actual == expected:
            return False
        if op in {"=~", "!~"}:
            try:
                matched = re.fullmatch(expected, actual) is not None
            except re.error:
                return False
            if op == "=~" and not matched:
                return False
            if op == "!~" and matched:
                return False
    return True


def _validate_inhibit_rule_regexes(
    inhibit_rules: list[dict[str, Any]],
    errors: list[str],
) -> None:
    for rule in inhibit_rules:
        for field in ("source_matchers", "target_matchers"):
            matchers = rule.get(field)
            if not isinstance(matchers, list):
                continue
            for item in matchers:
                if not isinstance(item, str):
                    continue
                parsed = _parse_am_matcher(item)
                if parsed is None:
                    continue
                _name, op, expected = parsed
                if op in {"=~", "!~"}:
                    try:
                        re.compile(expected)
                    except re.error as exc:
                        errors.append(
                            f"Alertmanager inhibit_rules has invalid matcher regex {item!r}: {exc}"
                        )


def _check_alert_inhibition_pairs(
    alerts_by_name: dict[str, str],
    inhibit_rules: list[dict[str, Any]],
    errors: list[str],
) -> None:
    _validate_inhibit_rule_regexes(inhibit_rules, errors)
    for crit_name, warn_name, required_equal in ALERT_INHIBITION_PAIRS:
        if crit_name not in alerts_by_name or warn_name not in alerts_by_name:
            continue
        source = {"alertname": crit_name, "severity": alerts_by_name[crit_name]}
        target = {"alertname": warn_name, "severity": alerts_by_name[warn_name]}
        matched_rule_missing_scope: list[str] | None = None
        covered = False
        for rule in inhibit_rules:
            src_matchers = rule.get("source_matchers")
            tgt_matchers = rule.get("target_matchers")
            equal = rule.get("equal")
            if not isinstance(src_matchers, list) or not isinstance(tgt_matchers, list):
                continue
            if not _labels_match_am_matchers(source, src_matchers):
                continue
            if not _labels_match_am_matchers(target, tgt_matchers):
                continue
            equal_set = {str(lbl) for lbl in equal} if isinstance(equal, list) else set()
            missing = [lbl for lbl in required_equal if lbl not in equal_set]
            if not missing:
                covered = True
                break
            if matched_rule_missing_scope is None:
                matched_rule_missing_scope = missing
        if not covered:
            if matched_rule_missing_scope is not None:
                errors.append(
                    f"Alertmanager inhibit_rules for {crit_name} -> {warn_name} missing "
                    f"equal label(s): {', '.join(matched_rule_missing_scope)}"
                )
            else:
                errors.append(
                    f"Alertmanager inhibit_rules do not inhibit {warn_name} when "
                    f"{crit_name} is firing (required equal: {', '.join(required_equal)})"
                )


def _verify_prometheus_rule(
    doc: dict[str, Any],
    rel_path: str,
    errors: list[str],
    alerts_by_name: dict[str, str],
) -> None:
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

            if isinstance(severity, str):
                alerts_by_name[alert_name] = severity
            expr = " ".join(str(rule.get("expr") or "").split())
            if alert_name == "LonghornNodeDown":
                if "absent(longhorn_node_count_total)" not in expr or not _ABSENT_READY_RE.search(
                    expr
                ):
                    errors.append(
                        f"{label}: alert LonghornNodeDown must include absent() coverage for "
                        'longhorn_node_count_total and longhorn_node_status{condition="ready"}'
                    )
            elif alert_name in LONGHORN_VOLUME_SPACE_ALERTS:
                if "longhorn_snapshot_actual_size_bytes" in expr:
                    errors.append(
                        f"{label}: alert {alert_name} must not subtract "
                        "longhorn_snapshot_actual_size_bytes (hides real filesystem usage "
                        "after snapshots)"
                    )
                if (
                    "kubelet_volume_stats_used_bytes" not in expr
                    or "kubelet_volume_stats_available_bytes" not in expr
                    or "longhorn_volume_capacity_bytes" not in expr
                    or "group_right" not in expr
                ):
                    errors.append(
                        f"{label}: alert {alert_name} must measure filesystem usage via "
                        "kubelet_volume_stats_used_bytes and kubelet_volume_stats_available_bytes "
                        "joined with longhorn_volume_capacity_bytes (group_right)"
                    )


def verify_observability(repo_root: Path) -> list[str]:
    """Verify all Grafana dashboard ConfigMaps and PrometheusRule manifests under clusters/."""
    errors: list[str] = []
    dashboards_found = 0
    rules_found = 0
    alerts_by_name: dict[str, str] = {}
    inhibit_rules: list[dict[str, Any]] = []
    has_alertmanager_hr = False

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
                _verify_dashboard_configmap(doc, rel_path, errors)
            elif kind == "PrometheusRule":
                rules_found += 1
                _verify_prometheus_rule(doc, rel_path, errors, alerts_by_name)
            elif (
                kind == "HelmRelease"
                and isinstance(metadata, dict)
                and metadata.get("name") == "kube-prometheus-stack"
                and metadata.get("namespace") == "monitoring"
            ):
                has_alertmanager_hr = True
                spec = doc.get("spec")
                values = spec.get("values") if isinstance(spec, dict) else None
                am = values.get("alertmanager") if isinstance(values, dict) else None
                am_cfg = am.get("config") if isinstance(am, dict) else None
                raw_inhibit = am_cfg.get("inhibit_rules") if isinstance(am_cfg, dict) else None
                if isinstance(raw_inhibit, list):
                    inhibit_rules.extend(r for r in raw_inhibit if isinstance(r, dict))

    if has_alertmanager_hr:
        _check_alert_inhibition_pairs(alerts_by_name, inhibit_rules, errors)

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
