#!/usr/bin/env python3
"""Миграция PVC на longhorn (в т.ч. longhorn -> longhorn с изменением размера).

Интерактивная утилита для переноса данных одного PVC в новый PV с storageClassName
longhorn с последующим возвратом оригинального имени PVC. Поддерживает миграцию
с любого SC (включая сам longhorn) и изменение размера целевого PVC (shrink/grow).

Перед запуском:
  1. Задайте namespace:  export NAMESPACE=...  (или --namespace)
  2. Выполните:  flux suspend helmrelease -n <ns> <release>

После завершения:
  1. Обновите storageClassName (и size, если меняли) в HelmRelease в git
  2. Закоммитьте и:  flux resume helmrelease -n <ns> <release>
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from collections.abc import Callable
from typing import Any, Literal, Protocol

import yaml
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.prompt import Confirm, Prompt
from rich.syntax import Syntax
from rich.table import Table
from rich.text import Text

LONGHORN_SC = "longhorn-low"
MIGRATOR_POD = "data-migrator"
MIGRATOR_IMAGE = "alpine:3.25.1"
MIGRATOR_TIMEOUT_S = 1800  # 30 минут максимум на один PVC

# Валидация размера PVC: целое положительное число + двоичный суффикс k8s (Ki/Mi/Gi/Ti/Pi/Ei)
_SIZE_RE = re.compile(r"^\d+(Ki|Mi|Gi|Ti|Pi|Ei)\Z")
# Парсинг размеров k8s для сравнения (включая десятичные и дробные значения, например 10G, 1.5Gi)
_GIB_BYTES = 1024.0 ** 3
_SIZE_MULTIPLIERS: dict[str, float] = {
    "Ki": 1 / (1024 * 1024),
    "Mi": 1 / 1024,
    "Gi": 1.0,
    "Ti": 1024.0,
    "Pi": 1024.0 * 1024.0,
    "Ei": 1024.0 ** 3,
    "k": 1e3 / _GIB_BYTES,
    "M": 1e6 / _GIB_BYTES,
    "G": 1e9 / _GIB_BYTES,
    "T": 1e12 / _GIB_BYTES,
    "P": 1e15 / _GIB_BYTES,
    "E": 1e18 / _GIB_BYTES,
}
_PARSE_SIZE_RE = re.compile(
    rf"^(\d+(?:\.\d+)?)({'|'.join(sorted(_SIZE_MULTIPLIERS, key=len, reverse=True))})\Z"
)
_DRY_RUN_PVC_DATA: dict[str, Any] = {
    "spec": {
        "resources": {"requests": {"storage": "1Gi"}},
        "accessModes": ["ReadWriteOnce"],
    }
}

console = Console()


# --------------------------------------------------------------------------- #
#  Logging helpers (direct rich console output)
# --------------------------------------------------------------------------- #
LogLevel = Literal["DEBUG", "INFO", "SUCCESS", "WARNING"]

_LEVEL_STYLES: dict[LogLevel, str] = {
    "DEBUG": "dim cyan",
    "INFO": "bold cyan",
    "SUCCESS": "bold green",
    "WARNING": "bold yellow",
}


def log(level: LogLevel, message: str) -> None:
    """Выводит лог-сообщение напрямую через rich Console с экранированием markup."""
    style = _LEVEL_STYLES[level]
    time_str = time.strftime("%Y-%m-%d %H:%M:%S")
    console.print(
        f"[dim]{time_str}[/dim] [{style}]{level:<8}[/] {escape(message)}",
        markup=True,
        highlight=False,
    )


def log_cmd(args: list[str]) -> None:
    log("DEBUG", f"$ {' '.join(args)}")


def validate_size(size: str) -> bool:
    """Проверяет, что строка является положительным размером k8s (например, 15Gi)."""
    return bool(_SIZE_RE.fullmatch(size)) and int(size[:-2]) > 0


def _format_size_error(label: str, size: str) -> str:
    return (
        f"Некорректный {label}: '{size}'.\n"
        "Ожидается целое положительное число с двоичным суффиксом, "
        "например: 15Gi, 500Mi, 2Ti.\n"
        "Допустимые суффиксы: Ki, Mi, Gi, Ti, Pi, Ei "
        "(десятичные и дробные значения не поддерживаются)."
    )


def parse_size_gib(size: str) -> float | None:
    """Парсит размер k8s в GiB для сравнения. Возвращает None, если не удалось."""
    m = _PARSE_SIZE_RE.fullmatch(size)
    if not m:
        return None
    value = float(m.group(1))
    suffix = m.group(2)
    return value * _SIZE_MULTIPLIERS[suffix]


# --------------------------------------------------------------------------- #
#  Rich helpers
# --------------------------------------------------------------------------- #
def print_yaml(manifest: str, *, title: str = "Manifest") -> None:
    syntax = Syntax(manifest, "yaml", theme="monokai", line_numbers=False)
    console.print(Panel(syntax, title=title, border_style="cyan", expand=False))


def print_summary(
    namespace: str,
    workload: str,
    wtype: str,
    pvc: str,
    source_size: str,
    target_size: str,
    dry_run: bool,
    target_sc: str = LONGHORN_SC,
) -> None:
    table = Table(title="Сводка миграции", border_style="bold blue", show_header=True)
    table.add_column("Параметр", style="bold cyan", no_wrap=True)
    table.add_column("Значение", style="white")
    table.add_row("Namespace", namespace)
    table.add_row("Workload", f"{wtype}/{workload}")
    table.add_row("PVC", pvc)
    table.add_row("Source Size", source_size)
    if source_size != target_size:
        table.add_row("Target Size", f"[bold yellow]{target_size}[/bold yellow]")
    else:
        table.add_row("Target Size", target_size)
    table.add_row("Target SC", f"[bold green]{target_sc}[/bold green]")
    if dry_run:
        table.add_row("Режим", "[bold yellow]DRY-RUN[/bold yellow]")
    console.print(table)


def print_final_instructions(
    ns: str, wtype: str, source_size: str, target_size: str, target_sc: str = LONGHORN_SC
) -> None:
    lines = [
        "[bold green]Миграция PVC завершена.[/bold green]",
        "",
        "[bold]ДАЛЬНЕЙШИЕ ШАГИ (вручную):[/bold]",
        f"  1. Обновите [cyan]storageClassName[/cyan] в HelmRelease в git: "
        f"[bold]{target_sc}[/bold]",
    ]
    if source_size != target_size:
        lines.append(
            f"  [bold yellow]2. Измените [cyan]size[/cyan] в HelmRelease в git: "
            f"[bold]{target_size}[/bold] (было: {source_size})[/bold yellow]"
        )
        lines.append(
            f"  3. Закоммитьте и: [bold]flux resume helmrelease -n {ns} <release>[/bold]"
        )
        lines.append(f"  4. Проверьте: [dim]kubectl get pods -n {ns}[/dim]")
        lines.append(f"               [dim]kubectl get pvc -n {ns}[/dim]")
    else:
        lines.append(
            f"  2. Закоммитьте и: [bold]flux resume helmrelease -n {ns} <release>[/bold]"
        )
        lines.append(f"  3. Проверьте: [dim]kubectl get pods -n {ns}[/dim]")
        lines.append(f"               [dim]kubectl get pvc -n {ns}[/dim]")
    if wtype == "statefulset":
        lines.append(
            "  + Для StatefulSet: обновите [cyan]volumeClaimTemplates[/cyan] в HelmRelease"
        )
    console.print(Panel("\n".join(lines), border_style="bold green", title="Готово"))


def print_warning_panel(msg: str, *, title: str = "Внимание") -> None:
    console.print(Panel(msg, title=title, border_style="bold yellow"))


def print_error_panel(msg: str, *, title: str = "Ошибка") -> None:
    console.print(Panel(Text(msg), title=title, border_style="bold red"))


# --------------------------------------------------------------------------- #
#  Interactive menus (rich)
# --------------------------------------------------------------------------- #
def menu(title: str, options: list[str]) -> int:
    if not options:
        raise RuntimeError(f"Нет вариантов для выбора: {title}")
    console.print(f"\n[bold cyan]=== {title} ===[/bold cyan]")
    for i, opt in enumerate(options, 1):
        console.print(f"  [bold green]{i}.[/bold green] [white]{opt}[/white]")
    while True:
        raw = Prompt.ask(
            "[bold]Выберите[/bold]", default="1", console=console
        ).strip()
        if raw.isdigit() and 1 <= int(raw) <= len(options):
            return int(raw) - 1
        console.print("[red]Некорректный ввод, попробуйте снова.[/red]")


def choose_workload_type() -> str:
    idx = menu("Тип workload", ["Deployment", "StatefulSet"])
    return ["deployment", "statefulset"][idx]


_AUTO_CONFIRM = False


def confirm(prompt: str, default: bool = False) -> bool:
    if _AUTO_CONFIRM:
        console.print(f"[bold]{prompt}[/bold] [dim](--yes -> True)[/dim]")
        return True
    return Confirm.ask(f"[bold]{prompt}[/bold]", default=default, console=console)


def _resolve_target_size(
    target_size: str | None, source_size: str, auto_confirm: bool
) -> str:
    if target_size is not None:
        return target_size
    if auto_confirm:
        log("INFO", f"Размер целевого PVC: {source_size} (--yes -> исходный размер)")
        return source_size
    return Prompt.ask(
        "[bold]Размер целевого PVC[/bold]",
        default=source_size,
        console=console,
    ).strip()


# --------------------------------------------------------------------------- #
#  Cluster seam (Port & Production Adapter)
# --------------------------------------------------------------------------- #
class ClusterPort(Protocol):
    dry_run: bool
    namespace: str

    def kubectl(self, args: list[str], **kw: Any) -> subprocess.CompletedProcess[str]: ...

    def kubectl_json(self, args: list[str]) -> dict[str, Any]: ...

    def kubectl_jsonpath(
        self, args: list[str], jsonpath: str, *, timeout: float | None = None
    ) -> str: ...

    def apply_manifest(self, manifest: str, *, title: str = "Apply") -> None: ...


class SubprocessKubectlAdapter:
    def __init__(self, dry_run: bool, namespace: str) -> None:
        self.dry_run = dry_run
        self.namespace = namespace

    def run(
        self,
        args: list[str],
        *,
        capture: bool = False,
        check: bool = True,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        log_cmd(args)
        if self.dry_run:
            return subprocess.CompletedProcess(args, 0, "", "")
        result = subprocess.run(
            args,
            capture_output=capture,
            text=True,
            check=False,
            timeout=timeout,
        )
        if check and result.returncode != 0:
            stderr = result.stderr.strip() if capture else ""
            raise RuntimeError(
                f"Команда завершилась с кодом {result.returncode}: "
                f"{' '.join(args)}\n{stderr}"
            )
        return result

    def kubectl(self, args: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        return self.run(["kubectl", *args], **kw)

    def kubectl_json(self, args: list[str]) -> dict[str, Any]:
        cp = self.kubectl(args, capture=True, check=True)
        if self.dry_run:
            return {}
        result: dict[str, Any] = json.loads(cp.stdout)
        return result

    def kubectl_jsonpath(
        self, args: list[str], jsonpath: str, *, timeout: float | None = None
    ) -> str:
        full = [*args, "-o", f"jsonpath={jsonpath}"]
        cp = self.kubectl(full, capture=True, check=True, timeout=timeout)
        return cp.stdout.strip() if not self.dry_run else ""

    def apply_manifest(self, manifest: str, *, title: str = "Apply") -> None:
        print_yaml(manifest, title=title)
        if self.dry_run:
            return
        cp = subprocess.run(
            ["kubectl", "apply", "-f", "-"],
            input=manifest,
            capture_output=True,
            text=True,
            check=False,
        )
        if cp.stdout.strip():
            log("INFO", cp.stdout.strip())
        if cp.returncode != 0:
            raise RuntimeError(f"kubectl apply failed:\n{cp.stderr}")


Runner = SubprocessKubectlAdapter


# --------------------------------------------------------------------------- #
#  Resource listing
# --------------------------------------------------------------------------- #
def list_workloads(runner: ClusterPort, wtype: str) -> list[str]:
    if runner.dry_run:
        return ["dry-run-workload"]
    data = runner.kubectl_json(
        ["get", wtype, "-n", runner.namespace, "-o", "json"]
    )
    return [item["metadata"]["name"] for item in data.get("items", [])]


def list_pvc_for_deployment(runner: ClusterPort, deploy: str) -> list[str]:
    if runner.dry_run:
        return ["dry-run-pvc"]
    data = runner.kubectl_json(
        ["get", "deployment", deploy, "-n", runner.namespace, "-o", "json"]
    )
    pvcs: list[str] = []
    for vol in data["spec"]["template"]["spec"].get("volumes") or []:
        pvc = vol.get("persistentVolumeClaim")
        if pvc and "claimName" in pvc:
            pvcs.append(pvc["claimName"])
    return pvcs


def list_pvc_for_sts(runner: ClusterPort, sts: str) -> list[str]:
    if runner.dry_run:
        return ["dry-run-pvc"]
    # PVC для STS имеют имена <templateName>-<stsName>-<ordinal>
    sts_data = runner.kubectl_json(
        ["get", "statefulset", sts, "-n", runner.namespace, "-o", "json"]
    )
    templates = sts_data["spec"].get("volumeClaimTemplates") or []
    template_names = [t["metadata"]["name"] for t in templates]
    if not template_names:
        return []
    all_pvc = runner.kubectl_json(
        ["get", "pvc", "-n", runner.namespace, "-o", "json"]
    )
    existing = [item["metadata"]["name"] for item in all_pvc.get("items", [])]
    matched: list[tuple[int, int, str]] = []
    for tpl_idx, tpl in enumerate(template_names):
        pattern = re.compile(rf"^{re.escape(tpl)}-{re.escape(sts)}-(\d+)$")
        for name in existing:
            m = pattern.match(name)
            if m:
                matched.append((tpl_idx, int(m.group(1)), name))
    matched.sort()
    return [name for _, _, name in matched]


def get_pvc_spec(runner: ClusterPort, pvc_name: str) -> dict[str, Any]:
    return runner.kubectl_json(
        ["get", "pvc", pvc_name, "-n", runner.namespace, "-o", "json"]
    )


# --------------------------------------------------------------------------- #
#  Manifest builders
# --------------------------------------------------------------------------- #
_CONTROLLER_ANNOTATION_PREFIXES = (
    "kubectl.kubernetes.io/",
    "pv.kubernetes.io/",
    "volume.beta.kubernetes.io/",
    "volume.kubernetes.io/",
)


def _extract_preserved_pvc_metadata(
    pvc_data: dict[str, Any],
) -> tuple[dict[str, str], dict[str, str]]:
    metadata = pvc_data.get("metadata") or {}
    labels = dict(metadata.get("labels") or {})
    raw_annotations = metadata.get("annotations") or {}
    annotations = {
        k: v
        for k, v in raw_annotations.items()
        if not k.startswith(_CONTROLLER_ANNOTATION_PREFIXES)
    }
    return labels, annotations


def build_pvc_manifest(
    name: str,
    namespace: str,
    size: str,
    access_modes: list[str],
    sc: str,
    *,
    volume_name: str | None = None,
    labels: dict[str, str] | None = None,
    annotations: dict[str, str] | None = None,
) -> str:
    spec: dict[str, Any] = {
        "accessModes": list(access_modes),
        "storageClassName": sc,
        "resources": {"requests": {"storage": size}},
    }
    if volume_name:
        spec["volumeName"] = volume_name
    metadata: dict[str, Any] = {
        "name": name,
        "namespace": namespace,
    }
    if labels:
        metadata["labels"] = dict(labels)
    if annotations:
        metadata["annotations"] = dict(annotations)
    manifest: dict[str, Any] = {
        "apiVersion": "v1",
        "kind": "PersistentVolumeClaim",
        "metadata": metadata,
        "spec": spec,
    }
    return yaml.safe_dump(manifest, sort_keys=False)


_MIGRATOR_COPY_SCRIPT = """set -eu
for item in /source/* /source/.[!.]* /source/..?*; do
  [ -e "$item" ] || [ -L "$item" ] || continue
  name="${item#/source/}"
  [ "$name" = "lost+found" ] && continue
  cp -av -- "$item" /destination/
done
echo DONE
"""


def _extract_security_context(
    workload_data: dict[str, Any], pvc_name: str, *, workload: str | None = None
) -> tuple[int, int, int | None]:
    spec = workload_data.get("spec") or {}
    pod_spec = (spec.get("template") or {}).get("spec") or {}
    pod_sc = pod_spec.get("securityContext") or {}

    volume_names = {
        vol["name"]
        for vol in (pod_spec.get("volumes") or [])
        if (vol.get("persistentVolumeClaim") or {}).get("claimName") == pvc_name
    }
    for tpl in spec.get("volumeClaimTemplates") or []:
        tpl_name = (tpl.get("metadata") or {}).get("name")
        if not tpl_name:
            continue
        if workload is not None:
            if re.fullmatch(rf"{re.escape(tpl_name)}-{re.escape(workload)}-\d+", pvc_name):
                volume_names.add(tpl_name)
        elif re.fullmatch(rf"{re.escape(tpl_name)}-.+-\d+", pvc_name):
            volume_names.add(tpl_name)

    raw_uid: Any = None
    raw_gid: Any = None
    if volume_names:
        for container in pod_spec.get("containers") or []:
            mounts = container.get("volumeMounts") or []
            if any(m.get("name") in volume_names for m in mounts):
                c_sc = container.get("securityContext") or {}
                if raw_uid is None and c_sc.get("runAsUser") is not None:
                    raw_uid = c_sc["runAsUser"]
                if raw_gid is None and c_sc.get("runAsGroup") is not None:
                    raw_gid = c_sc["runAsGroup"]

    if raw_uid is None:
        raw_uid = pod_sc.get("runAsUser")
    if raw_gid is None:
        raw_gid = pod_sc.get("runAsGroup")
    raw_fs_group = pod_sc.get("fsGroup")

    run_as_user = int(raw_uid) if raw_uid is not None else 1000
    if raw_fs_group is not None:
        fs_group: int | None = int(raw_fs_group)
    elif raw_gid is not None:
        fs_group = int(raw_gid)
    elif run_as_user == 0:
        fs_group = None
    else:
        fs_group = run_as_user
    run_as_group = (
        int(raw_gid)
        if raw_gid is not None
        else (fs_group if fs_group is not None else run_as_user)
    )
    return run_as_user, run_as_group, fs_group


def build_migrator_pod_manifest(
    namespace: str,
    source_pvc: str,
    dest_pvc: str,
    *,
    run_as_user: int = 1000,
    run_as_group: int = 1000,
    fs_group: int | None = 1000,
) -> str:
    pod_security_context: dict[str, Any] = {
        "runAsNonRoot": run_as_user != 0,
        "runAsUser": run_as_user,
        "runAsGroup": run_as_group,
        "seccompProfile": {"type": "RuntimeDefault"},
    }
    if fs_group is not None:
        pod_security_context["fsGroup"] = fs_group
    capabilities: dict[str, Any] = {"drop": ["ALL"]}
    if run_as_user == 0:
        capabilities["add"] = ["CHOWN", "DAC_OVERRIDE", "DAC_READ_SEARCH", "FOWNER"]
    manifest: dict[str, Any] = {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {
            "name": MIGRATOR_POD,
            "namespace": namespace,
        },
        "spec": {
            "restartPolicy": "Never",
            "securityContext": pod_security_context,
            "containers": [
                {
                    "name": "migrator",
                    "image": MIGRATOR_IMAGE,
                    "command": ["sh", "-c", _MIGRATOR_COPY_SCRIPT],
                    "securityContext": {
                        "allowPrivilegeEscalation": False,
                        "readOnlyRootFilesystem": False,
                        "capabilities": capabilities,
                    },
                    "volumeMounts": [
                        {"name": "source", "mountPath": "/source"},
                        {"name": "destination", "mountPath": "/destination"},
                    ],
                }
            ],
            "volumes": [
                {
                    "name": "source",
                    "persistentVolumeClaim": {"claimName": source_pvc},
                },
                {
                    "name": "destination",
                    "persistentVolumeClaim": {"claimName": dest_pvc},
                },
            ],
        },
    }
    return yaml.safe_dump(manifest, sort_keys=False)


# --------------------------------------------------------------------------- #
#  Migration steps
# --------------------------------------------------------------------------- #
def step(n: int, total: int, title: str) -> None:
    console.rule(f"[bold blue]Шаг {n}/{total}: {title}[/bold blue]")


def wait_for_migrator(
    runner: ClusterPort,
    *,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> None:
    """Стримим логи migrator, затем проверяем статус. Если не Succeeded — повторяем."""
    if runner.dry_run:
        log("INFO", "dry-run: пропускаем ожидание migrator")
        return

    deadline = time.time() + MIGRATOR_TIMEOUT_S
    while (remaining := deadline - time.time()) > 0:
        log("INFO", "Стриминг логов migrator (kubectl logs -f)...")
        try:
            runner.kubectl(
                ["logs", "-n", runner.namespace, MIGRATOR_POD, "-f"],
                check=False,
                timeout=min(600.0, remaining),
            )
        except subprocess.TimeoutExpired:
            log("WARNING", "kubectl logs -f превысил таймаут, проверяем статус...")

        status_left = deadline - time.time()
        if status_left <= 0:
            break
        try:
            phase = runner.kubectl_jsonpath(
                ["get", "pod", "-n", runner.namespace, MIGRATOR_POD],
                "{.status.phase}",
                timeout=status_left,
            )
        except subprocess.TimeoutExpired:
            log("WARNING", "kubectl get pod превысил оставшийся таймаут migrator...")
            break
        if phase == "Succeeded":
            log("SUCCESS", f"Migrator завершён: {phase}")
            return
        if phase == "Failed":
            raise RuntimeError(
                "Migrator завершился с ошибкой. Проверьте: "
                f"kubectl logs -n {runner.namespace} {MIGRATOR_POD}"
            )
        log("WARNING", f"Фаза {phase}, продолжаем ожидание...")
        sleep_left = deadline - time.time()
        if sleep_left <= 0:
            break
        sleep_fn(min(5.0, sleep_left))

    raise RuntimeError(
        f"Migrator не завершился за {MIGRATOR_TIMEOUT_S}с. "
        "Проверьте вручную и удалите pod после."
    )


def _ensure_temp_pvc_absent(runner: ClusterPort, temp_pvc: str, ns: str) -> None:
    res = runner.kubectl(["get", "pvc", temp_pvc, "-n", ns], capture=True, check=False)
    if res.returncode == 0:
        raise RuntimeError(
            f"Временный PVC {temp_pvc} уже существует в namespace {ns}. "
            "Чтобы избежать повторного использования грязных данных после прерванной миграции, "
            f"удалите его вручную и повторите запуск: kubectl delete pvc {temp_pvc} -n {ns}"
        )
    stderr = (res.stderr or "").strip()
    if "notfound" not in stderr.lower() and "not found" not in stderr.lower():
        raise RuntimeError(
            f"Не удалось проверить наличие временного PVC {temp_pvc} в namespace {ns}: {stderr}"
        )


def migrate_pvc(
    runner: ClusterPort,
    pvc_name: str,
    wtype: str,
    workload: str,
    target_size: str | None = None,
    target_sc: str = LONGHORN_SC,
    *,
    run_as_user: int | None = None,
    run_as_group: int | None = None,
    fs_group: int | None = None,
    source_pvc_data: dict[str, Any] | None = None,
    confirm_fn: Callable[[str, bool], bool] = confirm,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> None:
    total_steps = 9
    ns = runner.namespace

    # Получаем параметры старого PVC
    if source_pvc_data is not None:
        pvc_data = source_pvc_data
    elif runner.dry_run:
        pvc_data = _DRY_RUN_PVC_DATA
    else:
        log("INFO", f"Чтение спецификации PVC {pvc_name}...")
        pvc_data = get_pvc_spec(runner, pvc_name)
    source_size = pvc_data["spec"]["resources"]["requests"]["storage"]
    access_modes = pvc_data["spec"].get("accessModes", ["ReadWriteOnce"])
    current_sc = pvc_data["spec"].get("storageClassName", "")

    # Запрос целевого размера (аргумент или интерактивно)
    target_size = _resolve_target_size(target_size, source_size, _AUTO_CONFIRM)
    if not validate_size(target_size):
        print_error_panel(_format_size_error("размер PVC", target_size))
        raise RuntimeError(f"Некорректный размер PVC: {target_size}")

    size_changed = source_size != target_size

    log(
        "INFO",
        f"storage: {source_size}"
        + (f" -> {target_size}" if size_changed else "")
        + f", accessModes: {access_modes}, "
        f"SC: {current_sc}"
        + (f" -> {target_sc}" if current_sc != target_sc else ""),
    )

    if current_sc == target_sc and not confirm_fn(
        f"PVC {pvc_name} уже использует storageClassName={target_sc}. "
        "Продолжить миграцию?",
        False,
    ):
        log("INFO", "Пропуск по запросу пользователя.")
        return

    temp_pvc = f"{pvc_name}-longhorn"
    if not runner.dry_run:
        _ensure_temp_pvc_absent(runner, temp_pvc, ns)
    wl_selector: str | None = None
    wl_uid, wl_gid = 1000, 1000
    wl_fs_group: int | None = 1000
    if not runner.dry_run:
        workload_data = runner.kubectl_json(["get", wtype, workload, "-n", ns, "-o", "json"])
        wl_selector = _build_label_selector(workload_data, wtype, workload)
        wl_uid, wl_gid, wl_fs_group = _extract_security_context(
            workload_data, pvc_name, workload=workload
        )
    effective_uid = wl_uid if run_as_user is None else run_as_user
    if run_as_user is not None:
        effective_gid = run_as_user if run_as_group is None else run_as_group
        effective_fs_group: int | None = (
            fs_group if fs_group is not None else (None if run_as_user == 0 else run_as_user)
        )
    else:
        effective_gid = wl_gid if run_as_group is None else run_as_group
        effective_fs_group = wl_fs_group if fs_group is None else fs_group

    # --- Шаг 1 ---
    step(1, total_steps, f"Остановка {wtype} {workload} (replicas=0)")
    runner.kubectl(
        ["scale", wtype, workload, "-n", ns, "--replicas=0"],
        check=True,
    )
    log("INFO", "Ожидание остановки подов...")
    if not runner.dry_run:
        _wait_pods_gone(runner, ns, workload, wtype, selector=wl_selector, sleep_fn=sleep_fn)

    # --- Шаг 2 ---
    step(2, total_steps, f"Создание временного PVC {temp_pvc} ({target_sc})")
    manifest = build_pvc_manifest(temp_pvc, ns, target_size, access_modes, target_sc)
    runner.apply_manifest(manifest, title=f"PVC {temp_pvc}")
    log("INFO", f"Ожидание PVC {temp_pvc} -> Bound...")
    if not runner.dry_run:
        _wait_pvc_bound(runner, ns, temp_pvc, sleep_fn=sleep_fn)

    # --- Шаг 3 ---
    step(3, total_steps, "Запуск pod-мигратора для копирования данных")
    runner.kubectl(
        ["delete", "pod", MIGRATOR_POD, "-n", ns, "--ignore-not-found", "--wait=true"],
        check=True,
    )
    pod_manifest = build_migrator_pod_manifest(
        ns,
        pvc_name,
        temp_pvc,
        run_as_user=effective_uid,
        run_as_group=effective_gid,
        fs_group=effective_fs_group,
    )
    runner.apply_manifest(pod_manifest, title="Migrator Pod")

    # --- Шаг 4 ---
    step(4, total_steps, "Ожидание завершения копирования данных")
    wait_for_migrator(runner, sleep_fn=sleep_fn)

    # --- Шаг 5 ---
    step(5, total_steps, "Удаление pod-мигратора")
    runner.kubectl(
        ["delete", "pod", MIGRATOR_POD, "-n", ns, "--ignore-not-found"],
        check=True,
    )

    # --- Шаг 6 ---
    step(6, total_steps, "PV -> Retain, удаление временного PVC")
    pv_name = runner.kubectl_jsonpath(
        ["get", "pvc", temp_pvc, "-n", ns], "{.spec.volumeName}"
    )
    if runner.dry_run:
        pv_name = pv_name or "dry-run-pv"
    elif not pv_name:
        raise RuntimeError(
            f"У временного PVC {temp_pvc} отсутствует spec.volumeName. "
            "Миграция прервана до удаления PVC."
        )
    log("INFO", f"PV: {pv_name}")
    runner.kubectl(
        [
            "patch",
            "pv",
            pv_name,
            "-p",
            '{"spec":{"persistentVolumeReclaimPolicy":"Retain"}}',
        ],
        check=True,
    )
    runner.kubectl(["delete", "pvc", temp_pvc, "-n", ns], check=True)

    # --- Шаг 7-8: привязка claimRef к ns/pvc_name и удаление старого PVC ---
    claim_ref_patch = json.dumps(
        [{"op": "add", "path": "/spec/claimRef", "value": {"namespace": ns, "name": pvc_name}}],
        separators=(",", ":"),
    )
    old_phase = (pvc_data.get("status") or {}).get("phase")
    old_pv = (pvc_data.get("spec") or {}).get("volumeName", "")
    old_bound_elsewhere = old_phase == "Bound" and bool(old_pv) and old_pv != pv_name
    if runner.dry_run or old_bound_elsewhere:
        step(7, total_steps, f"Привязка claimRef PV к {ns}/{pvc_name}")
        runner.kubectl(
            ["patch", "pv", pv_name, "--type=json", f"-p={claim_ref_patch}"],
            check=True,
        )
        step(8, total_steps, f"Удаление старого PVC {pvc_name} ({current_sc or 'unknown'})")
        runner.kubectl(["delete", "pvc", pvc_name, "-n", ns], check=True)
    else:
        step(7, total_steps, f"Удаление старого PVC {pvc_name} ({current_sc or 'unknown'})")
        runner.kubectl(["delete", "pvc", pvc_name, "-n", ns], check=True)
        step(8, total_steps, f"Привязка claimRef PV к {ns}/{pvc_name}")
        runner.kubectl(
            ["patch", "pv", pv_name, "--type=json", f"-p={claim_ref_patch}"],
            check=True,
        )

    # --- Шаг 9 ---
    step(9, total_steps, f"Создание PVC {pvc_name} ({target_sc})")
    source_labels, source_annotations = _extract_preserved_pvc_metadata(pvc_data)
    new_manifest = build_pvc_manifest(
        pvc_name,
        ns,
        target_size,
        access_modes,
        target_sc,
        volume_name=pv_name,
        labels=source_labels,
        annotations=source_annotations,
    )
    runner.apply_manifest(new_manifest, title=f"PVC {pvc_name}")
    log("INFO", f"Ожидание PVC {pvc_name} -> Bound...")
    if not runner.dry_run:
        _wait_pvc_bound(runner, ns, pvc_name, sleep_fn=sleep_fn)

    if runner.dry_run:
        final_pv = pv_name
        final_sc = target_sc
    else:
        final_pvc = get_pvc_spec(runner, pvc_name)
        final_pv = final_pvc["spec"].get("volumeName", "")
        final_sc = final_pvc["spec"].get("storageClassName", "")
        if final_pv != pv_name:
            raise RuntimeError(
                f"PVC {pvc_name} привязан к неожиданному PV '{final_pv}' "
                f"(ожидался '{pv_name}')."
            )
    log("SUCCESS", f"PVC {pvc_name} -> PV {final_pv}, SC={final_sc}")

    print_final_instructions(ns, wtype, source_size, target_size, target_sc=target_sc)


# --------------------------------------------------------------------------- #
#  Wait helpers
# --------------------------------------------------------------------------- #
def _wait_pvc_bound(
    runner: ClusterPort,
    ns: str,
    pvc_name: str,
    timeout: int = 120,
    *,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        phase = runner.kubectl_jsonpath(
            ["get", "pvc", pvc_name, "-n", ns], "{.status.phase}"
        )
        if phase == "Bound":
            log("SUCCESS", f"PVC {pvc_name} -> Bound")
            return
        sleep_fn(3)
    raise RuntimeError(
        f"PVC {pvc_name} не стал Bound за {timeout}с. "
        f"Проверьте: kubectl get pvc -n {ns} {pvc_name}"
    )


def _build_label_selector(workload_data: dict[str, Any], wtype: str, workload: str) -> str:
    selector = workload_data.get("spec", {}).get("selector") or {}
    parts = [f"{k}={v}" for k, v in sorted((selector.get("matchLabels") or {}).items())]
    for expr in selector.get("matchExpressions") or []:
        key = expr["key"]
        op = expr["operator"]
        vals = expr.get("values") or []
        if op == "In":
            parts.append(f"{key} in ({','.join(vals)})")
        elif op == "NotIn":
            parts.append(f"{key} notin ({','.join(vals)})")
        elif op == "Exists":
            parts.append(key)
        elif op == "DoesNotExist":
            parts.append(f"!{key}")
        else:
            raise RuntimeError(f"Неподдерживаемый оператор selector '{op}' у {wtype}/{workload}")
    if not parts:
        raise RuntimeError(
            f"У {wtype}/{workload} отсутствует spec.selector; "
            "невозможно безопасно проверить остановку подов."
        )
    return ",".join(parts)


def _wait_pods_gone(
    runner: ClusterPort,
    ns: str,
    workload: str,
    wtype: str,
    timeout: int = 120,
    *,
    selector: str | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> None:
    if selector is None:
        workload_data = runner.kubectl_json(["get", wtype, workload, "-n", ns, "-o", "json"])
        selector = _build_label_selector(workload_data, wtype, workload)
    deadline = time.time() + timeout
    while time.time() < deadline:
        cp = runner.kubectl(
            ["get", "pods", "-n", ns, "-l", selector, "-o", "name"],
            capture=True,
            check=False,
        )
        if cp.returncode != 0:
            stderr = cp.stderr.strip() if cp.stderr else ""
            raise RuntimeError(
                f"Не удалось проверить поды {wtype}/{workload} (exit {cp.returncode}): {stderr}"
            )
        pods = [line.strip() for line in (cp.stdout or "").splitlines() if line.strip()]
        if not pods:
            log("SUCCESS", f"{wtype} {workload}: все поды остановлены")
            return
        log("DEBUG", f"Ожидание завершения подов: {', '.join(pods)}")
        sleep_fn(2)
    raise RuntimeError(
        f"Поды {wtype}/{workload} не остановились за {timeout}с. "
        f"Проверьте: kubectl get pods -n {ns} -l {selector}"
    )


# --------------------------------------------------------------------------- #
#  Main
# --------------------------------------------------------------------------- #
def _non_negative_int(value: str) -> int:
    parsed = int(value)
    if parsed < 0:
        raise argparse.ArgumentTypeError("значение должно быть >= 0")
    return parsed


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Миграция PVC на longhorn (интерактивный режим)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument(
        "--namespace", "-n", required=True, help="Namespace (обязательно)"
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="Показывать команды без выполнения"
    )
    parser.add_argument(
        "--workload-type",
        choices=["deployment", "statefulset"],
        help="Тип workload (иначе выбор через меню)",
    )
    parser.add_argument("--workload", help="Имя workload (иначе выбор через меню)")
    parser.add_argument("--pvc", help="Имя PVC (иначе выбор через меню)")
    parser.add_argument(
        "--target-size",
        help="Размер целевого PVC (например, 15Gi). Иначе — запрос интерактивно.",
    )
    parser.add_argument(
        "--target-sc",
        default="longhorn-low",
        help="StorageClassName целевого PVC (по умолчанию: longhorn-low)",
    )
    parser.add_argument(
        "--run-as-user",
        type=_non_negative_int,
        help="UID для pod-мигратора (иначе берётся из workload или 1000)",
    )
    parser.add_argument(
        "--run-as-group",
        type=_non_negative_int,
        help="GID для pod-мигратора (иначе берётся из workload или fsGroup/UID)",
    )
    parser.add_argument(
        "--fs-group",
        type=_non_negative_int,
        help="fsGroup для pod-мигратора (иначе берётся из workload или UID)",
    )
    parser.add_argument(
        "--yes", "-y", action="store_true", help="Автоматически подтверждать запросы"
    )
    args = parser.parse_args()

    if args.yes:
        missing = [
            flag
            for flag, value in (
                ("--workload-type", args.workload_type),
                ("--workload", args.workload),
                ("--pvc", args.pvc),
            )
            if not (value and value.strip())
        ]
        if missing:
            print_error_panel(
                "В режиме --yes необходимо явно указать флаги: " + ", ".join(missing)
            )
            return 1

    if args.dry_run:
        log("WARNING", "DRY-RUN режим: команды не выполняются")
    global _AUTO_CONFIRM
    _AUTO_CONFIRM = args.yes
    runner = Runner(dry_run=args.dry_run, namespace=args.namespace)

    log("INFO", f"Namespace: {args.namespace}")

    # Проверка доступности kubectl
    if not args.dry_run:
        try:
            runner.kubectl(["cluster-info"], capture=True, check=True)
        except Exception as e:
            print_error_panel(f"Не удалось подключиться к кластеру:\n{e}")
            return 1

    # Напоминание о flux suspend
    print_warning_panel(
        f"Перед миграцией необходимо приостановить HelmRelease:\n"
        f"[bold]flux suspend helmrelease -n {args.namespace} <release-name>[/bold]",
        title="Flux Suspend",
    )
    if not confirm("Вы уже выполнили flux suspend helmrelease?", default=False):
        log("INFO", "Сначала приостановьте HelmRelease, затем запустите скрипт снова.")
        return 1

    # Выбор типа workload
    wtype = args.workload_type or choose_workload_type()

    # Выбор workload
    if args.workload:
        workload = args.workload
    else:
        workloads = list_workloads(runner, wtype)
        if not workloads:
            print_error_panel(
                f"Не найдено {wtype} в namespace {args.namespace}"
            )
            return 1
        idx = menu(f"Выберите {wtype}", workloads)
        workload = workloads[idx]

    log("INFO", f"Workload: {wtype}/{workload}")

    # Выбор PVC
    if args.pvc:
        pvc_name = args.pvc
    else:
        if wtype == "deployment":
            pvcs = list_pvc_for_deployment(runner, workload)
        else:
            pvcs = list_pvc_for_sts(runner, workload)
        if not pvcs:
            print_error_panel(
                f"Не найдено PVC для {wtype}/{workload}.\n"
                "Возможно, workload не использует persistentVolumeClaim."
            )
            return 1
        if len(pvcs) == 1:
            pvc_name = pvcs[0]
            log("INFO", f"Найден один PVC: {pvc_name}")
        else:
            idx = menu("Выберите PVC для миграции", pvcs)
            pvc_name = pvcs[idx]

    log("INFO", f"PVC для миграции: {pvc_name}")

    # Чтение размера исходного PVC для сводки
    pvc_data = _DRY_RUN_PVC_DATA if args.dry_run else get_pvc_spec(runner, pvc_name)
    source_size = pvc_data["spec"]["resources"]["requests"]["storage"]

    # Запрос целевого размера
    target_size = _resolve_target_size(args.target_size, source_size, args.yes)
    if not validate_size(target_size):
        label = "--target-size" if args.target_size is not None else "размер PVC"
        print_error_panel(_format_size_error(label, target_size))
        return 1

    # Предупреждение при уменьшении
    src_gib = parse_size_gib(source_size)
    dst_gib = parse_size_gib(target_size)
    if src_gib is None or dst_gib is None:
        print_warning_panel(
            f"Не удалось сравнить размеры PVC ({source_size} -> {target_size}).\n"
            "Проверка уменьшения PVC пропущена — убедитесь вручную, что данные помещаются!",
            title="Проверка размера",
        )
    elif dst_gib < src_gib:
        print_warning_panel(
            f"Уменьшение PVC: {source_size} -> {target_size}\n"
            "[bold]Убедитесь, что данные помещаются в новый размер![/bold]\n"
            "Проверьте занятое место перед миграцией, например:\n"
            f"  kubectl exec -n {args.namespace} <pod> -- du -sh /<mount-path>\n"
            f"  kubectl exec -n {args.namespace} <pod> -- df -h /<mount-path>",
            title="Уменьшение PVC",
        )


    # Финальное подтверждение
    console.print()
    print_summary(
        args.namespace,
        workload,
        wtype,
        pvc_name,
        source_size,
        target_size,
        args.dry_run,
        target_sc=args.target_sc,
    )
    console.print()
    if not confirm("Начать миграцию?", default=False):
        log("INFO", "Отменено пользователем.")
        return 0

    try:
        migrate_pvc(
            runner,
            pvc_name,
            wtype,
            workload,
            target_size=target_size,
            target_sc=args.target_sc,
            run_as_user=args.run_as_user,
            run_as_group=args.run_as_group,
            fs_group=args.fs_group,
            source_pvc_data=pvc_data,
        )
    except KeyboardInterrupt:
        log("WARNING", "Прервано пользователем (Ctrl+C).")
        print_error_panel(
            "Миграция может быть в незавершённом состоянии.\n"
            f"Проверьте: kubectl get pvc,pod,pv -n {args.namespace}",
            title="Прервано",
        )
        return 130
    except Exception as e:
        print_error_panel(
            f"Ошибка: {e}\n\n"
            f"Проверьте состояние ресурсов:\n"
            f"kubectl get pvc,pod,pv -n {args.namespace}",
        )
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
