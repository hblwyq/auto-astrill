from __future__ import annotations

import argparse
import json
import platform
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from . import __version__
from .config import load_config
from .engine import AutoAstrillEngine
from .ipc_client import call_service, is_service_running
from .models import ActionType, ErrorKind, LocalControlStatus, ProbeRound, ProxyMode, RuntimeSnapshot
from .notifier import read_history
from .prober import check_local_control, probe_single_url, probe_via_runtime, run_probe_round
from .proxy_detect import detect_runtime
from .scorer import FailoverController
from .switcher import MacOSFavoriteSwitcher


def _app_bundle_path(cfg: Any) -> Path:
    p = Path(cfg.astrill.service_app_path)
    if not p.is_absolute():
        p = Path(__file__).resolve().parents[1] / p
    return p


def _require_service(sock_path: Path) -> dict[str, Any] | None:
    try:
        return call_service("ping", {}, socket_path=sock_path, timeout_sec=2.0)
    except Exception as exc:
        print(f"错误：{exc}", file=sys.stderr)
        print(
            "提示：运行 `./bin/auto-astrill start` 启动菜单栏常驻服务 AutoAstrill.app，"
            "只需给该 App 授一次「辅助功能」权限，之后任意终端均可免权限控制。",
            file=sys.stderr,
        )
        return None


def _cmd_start(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    sock = cfg.storage.resolve_paths()[3]
    if is_service_running(sock):
        print(f"AutoAstrill 服务已在运行 ({sock})。")
        return 0
    app = _app_bundle_path(cfg)
    if not app.exists():
        print(f"未找到菜单栏应用 {app}，请先运行 `./scripts/build-app.sh` 编译。", file=sys.stderr)
        return 1
    base = cfg.storage.resolve_paths()[0].resolve()
    if sock.resolve() != base / "control.sock":
        raise ValueError("原生服务使用 runtime_dir 下的 control.sock")
    subprocess.run(["open", "-g", "--env", f"AUTO_ASTRILL_HOME={base}", str(app)], check=True)
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if is_service_running(sock):
            print(f"AutoAstrill.app 已启动并就绪 ({sock})。")
            return 0
        time.sleep(0.15)
    print(f"已发送启动指令，但 {sock} 尚未响应（请检查菜单栏图标与权限）。", file=sys.stderr)
    return 1


def _cmd_stop(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    sock = cfg.storage.resolve_paths()[3]
    if not is_service_running(sock):
        print("AutoAstrill 服务未运行。")
        return 0
    resp = call_service("shutdown", {}, socket_path=sock, timeout_sec=3.0)
    print("已请求 AutoAstrill 服务退出。" if resp.get("ok") else f"退出失败：{resp}")
    return 0 if resp.get("ok") else 1


def _cmd_status(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    sock = cfg.storage.resolve_paths()[3]
    if not args.local and is_service_running(sock):
        resp = call_service("status", {}, socket_path=sock, timeout_sec=5.0)
        if args.json:
            print(json.dumps(resp, indent=2, ensure_ascii=False))
            return 0 if resp.get("ok") else 1
        st = resp.get("data") or {}
        print("=== AutoAstrill 菜单栏服务状态 ===")
        print(f"服务状态    : 运行中 ({sock})")
        print(f"辅助功能权限: {'已授权' if st.get('ax_trusted') else '未授权（请在菜单栏点击授权）'}")
        print(f"自动恢复    : {'ON' if st.get('auto_enabled') else 'OFF'}" + (
            f"（暂停中，剩余 {st.get('paused_remaining_sec', 0):.0f}s）" if st.get("paused_remaining_sec", 0) > 0 else ""
        ))
        print(f"运行模式    : {st.get('mode', '-')}  端口: {st.get('proxy_port') or '-'}  歧义: {st.get('path_ambiguous')}")
        print(f"最近记录节点: {st.get('last_known_favorite') or '未确认'}")
        if st.get("last_round"):
            r = st["last_round"]
            targets_s = ", ".join(
                f"{t['alias']}={'OK ' + str(int(t['total_ms'])) + 'ms' if t['ok'] else t['error_kind']}"
                for t in r.get("targets", [])
            )
            print(f"最近探活    : {targets_s}  对照: {r.get('local_control')}")
        print(f"收藏数量    : {st.get('favorites_count', 0)}  精选池: {st.get('curated_count', 0)}  隔离中: {st.get('quarantined_count', 0)}")
        if st.get("nightly_scan_enabled") is not None:
            hh = int(st.get("nightly_scan_hour", 3))
            print(f"凌晨整理    : {'ON (每日 ' + f'{hh:02d}:00)' if st.get('nightly_scan_enabled') else 'OFF'}")
        if st.get("last_nightly_summary"):
            print(f"上次整理    : {st['last_nightly_summary']}")
        print(f"当前执行    : {st.get('busy_task') or '空闲'}")
        return 0

    # Fallback local read-only status when app is not running
    rt = detect_runtime()
    out = {"service_running": False, "runtime": rt.to_dict()}
    if args.json:
        print(json.dumps(out, indent=2, ensure_ascii=False))
    else:
        print("AutoAstrill 菜单栏服务: 未运行（本地只读快照）")
        print(f"运行模式    : {rt.mode.value}  端口: {rt.effective_proxy_port or '-'}  歧义: {rt.path_ambiguous}")
        for n in rt.notes:
            print(f"  - {n}")
    return 0


def _cmd_favorites(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    sock = cfg.storage.resolve_paths()[3]
    if is_service_running(sock):
        resp = call_service("favorites", {}, socket_path=sock, timeout_sec=8.0)
        if args.json:
            print(json.dumps(resp, indent=2, ensure_ascii=False))
            return 0 if resp.get("ok") else 1
        if not resp.get("ok"):
            print(f"读取收藏失败：{resp.get('error')}", file=sys.stderr)
            return 1
        data = resp.get("data") or {}
        rows = data.get("ranked") or []
        print(f"=== Astrill 收藏节点 V2 恢复优先排序（共 {len(rows)} 个，地区总计 {data.get('unique_regional_names', 0)} 个）===")
        for idx, r in enumerate(rows, 1):
            q = f" [隔离 {int(r['quarantined_remaining_sec'])}s]" if r.get("quarantined_remaining_sec", 0) > 0 else ""
            med = f"{r['median_recovery_ms']:.0f}ms" if r.get("median_recovery_ms") is not None else "-"
            rtt = f"{r['ewma_rtt_ms']:.0f}ms" if r.get("ewma_rtt_ms") is not None else "-"
            print(
                f"{idx:2d}. [T{r['tier']}] {r['name']:32s} 切入={r['recovery_successes']}/{r['recovery_attempts']} "
                f"平滑率={r['smooth_recovery_rate']*100:5.1f}% 恢复中位={med:>6s} 在线EWMA={rtt:>6s}{q}"
            )
        return 0

    sw = MacOSFavoriteSwitcher(cfg)
    live = sw.list_live_favorites()
    if args.json:
        print(json.dumps(live, indent=2, ensure_ascii=False))
        return 0 if live.get("ok") else 1
    if not live.get("ok"):
        print(f"读取收藏失败：{live.get('error')}", file=sys.stderr)
        return 1
    print(f"=== Astrill 实时收藏节点（共 {len(live['favorites'])} 个，未连接服务无历史排序）===")
    for idx, name in enumerate(live["favorites"], 1):
        print(f"{idx:2d}. {name}")
    return 0


def _cmd_recover(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    sock = cfg.storage.resolve_paths()[3]
    if not is_service_running(sock):
        _require_service(sock)
        return 1
    print("正在执行「一键恢复网络」：先复查当前连接，如故障则按排名尝试收藏节点...", file=sys.stderr, flush=True)
    resp = call_service(
        "recover",
        {
            "max_attempts": args.max_attempts,
            "budget_sec": args.budget,
            "dry_run": args.dry_run,
            "force": args.force,
        },
        socket_path=sock,
        timeout_sec=args.budget + 20.0,
    )
    if args.json:
        print(json.dumps(resp, indent=2, ensure_ascii=False))
    else:
        data = resp.get("data") or resp
        print(f"[{'OK' if resp.get('ok') else 'FAIL'}] {data.get('action')}: {data.get('message')}")
        for idx, att in enumerate(data.get("attempts") or [], 1):
            print(f"  尝试 {idx}: {att.get('to_node')} control={att.get('control_succeeded')} verified={att.get('dual_verify_ok')} ({att.get('detail')})")
    return 0 if resp.get("ok") else 1


def _cmd_switch(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    sock = cfg.storage.resolve_paths()[3]
    if is_service_running(sock):
        resp = call_service(
            "switch",
            {"target": args.target, "dry_run": args.dry_run},
            socket_path=sock,
            timeout_sec=30.0,
        )
        if args.json:
            print(json.dumps(resp, indent=2, ensure_ascii=False))
        else:
            data = resp.get("data") or resp
            print(f"[{'OK' if resp.get('ok') else 'FAIL'}] {data.get('action')}: {data.get('message')}")
        return 0 if resp.get("ok") else 1

    if args.dry_run:
        prev = MacOSFavoriteSwitcher(cfg).preview_target(args.target)
        if args.json:
            print(json.dumps(prev, indent=2, ensure_ascii=False))
        else:
            print(f"[{'OK' if prev.get('ok') else 'FAIL'}] {prev.get('detail') or prev.get('error')}")
        return 0 if prev.get("ok") else 1

    _require_service(sock)
    return 1


def _cmd_scan(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    sock = cfg.storage.resolve_paths()[3]
    if not is_service_running(sock):
        _require_service(sock)
        return 1
    print(f"正在整理收藏节点（前 {args.limit} 个，过程会逐个切换连接，可另开终端 `auto-astrill cancel` 停止）...", file=sys.stderr, flush=True)
    resp = call_service(
        "scan",
        {"limit": args.limit, "return_to": args.return_to},
        socket_path=sock,
        timeout_sec=30.0 + (args.limit + 1) * 30.0,
    )
    if args.json:
        print(json.dumps(resp, indent=2, ensure_ascii=False))
    else:
        data = resp.get("data") or resp
        if not resp.get("ok"):
            print(data.get("message") or resp.get("error") or "未确认任何切入或回切失败", file=sys.stderr)
        for idx, item in enumerate(data.get("tested") or [], 1):
            mark = "OK" if item.get("ok") else "FAIL"
            rtt = f"{item['rtt_ms']:.0f}ms" if item.get("rtt_ms") is not None else "-"
            print(f"  {idx:2d}. [{mark:4s}] {item['name']:32s} rtt={rtt:>6s}  {item.get('detail','')}")
        if data.get("returned_to"):
            print(f"回切 {data['returned_to']}: {'OK' if data.get('returned_ok') else 'FAIL'}")
    return 0 if resp.get("ok") else 1


def _cmd_discover(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    sock = cfg.storage.resolve_paths()[3]
    if not is_service_running(sock):
        _require_service(sock)
        return 1
    print(f"正在重新寻找可用节点（最多 {args.limit} 个，含精选地区服务器）...", file=sys.stderr, flush=True)
    resp = call_service(
        "discover",
        {"limit": args.limit, "regional_only": args.regional_only, "dry_run": args.dry_run},
        socket_path=sock,
        timeout_sec=max(90.0, args.limit * 20.0 + 30.0),
    )
    if args.json:
        print(json.dumps(resp, indent=2, ensure_ascii=False))
    else:
        data = resp.get("data") or resp
        print(f"[{'OK' if resp.get('ok') else 'FAIL'}] {data.get('message')}")
        for idx, item in enumerate(data.get("working") or [], 1):
            rtt = f"{item['rtt_ms']:.0f}ms" if item.get("rtt_ms") is not None else "-"
            grp = item.get("group") or "Favorite servers"
            print(f"  {idx:2d}. [{grp}] {item['name']:32s} rtt={rtt:>6s}")
        if data.get("outside_favorites"):
            print("以下发现的地区节点尚未加入 Astrill 收藏，如需长期置顶可在 Astrill 中手动点星：")
            print("  " + ", ".join(data["outside_favorites"][:8]))
    return 0 if resp.get("ok") else 1


def _cmd_curate(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    sock = cfg.storage.resolve_paths()[3]
    if not is_service_running(sock):
        _require_service(sock)
        return 1
    print("正在执行全量整理并重选最优节点（全部收藏 + 精选地区池，约 5~8 分钟，可运行 `cancel` 停止）...", file=sys.stderr, flush=True)
    resp = call_service(
        "curate",
        {"include_regional": not args.favorites_only, "switch_to_best": not args.no_switch},
        socket_path=sock,
        timeout_sec=900.0,
    )
    if args.json:
        print(json.dumps(resp, indent=2, ensure_ascii=False))
    else:
        data = resp.get("data") or resp
        print(f"[{'OK' if resp.get('ok') else 'FAIL'}] {data.get('message')}")
        for idx, item in enumerate((data.get("top_nodes") or [])[:10], 1):
            print(f"  {idx:2d}. [{item.get('group', '-')}] {item['name']:32s} {item['rtt_ms']:.0f}ms")
        if data.get("outside_favorites"):
            print("未在 Astrill 收藏中的精选地区节点：" + ", ".join(data["outside_favorites"]))
    return 0 if resp.get("ok") else 1


def _cmd_schedule(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    sock = cfg.storage.resolve_paths()[3]
    if not is_service_running(sock):
        _require_service(sock)
        return 1
    params: dict[str, Any] = {"subcommand": args.subcommand}
    if args.hour is not None:
        params["hour"] = args.hour
    resp = call_service("schedule", params, socket_path=sock, timeout_sec=5.0)
    if args.json:
        print(json.dumps(resp, indent=2, ensure_ascii=False))
        return 0 if resp.get("ok") else 1
    print(resp.get("message") or resp)
    data = resp.get("data") or {}
    if data.get("last_summary"):
        print(f"上次整理：{data['last_summary']}")
    for idx, item in enumerate((data.get("curated_nodes") or [])[:8], 1):
        print(f"  精选 {idx}: [{item.get('group', '-')}] {item['name']} ({item['rtt_ms']:.0f}ms)")
    return 0 if resp.get("ok") else 1


def _cmd_auto(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    sock = cfg.storage.resolve_paths()[3]
    if not is_service_running(sock):
        _require_service(sock)
        return 1
    params: dict[str, Any] = {"subcommand": args.subcommand}
    if args.subcommand == "pause":
        params["minutes"] = args.minutes
    resp = call_service("auto", params, socket_path=sock, timeout_sec=5.0)
    if args.json:
        print(json.dumps(resp, indent=2, ensure_ascii=False))
    else:
        print(resp.get("message") or resp)
    return 0 if resp.get("ok") else 1


def _cmd_cancel(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    sock = cfg.storage.resolve_paths()[3]
    if not is_service_running(sock):
        print("AutoAstrill 服务未运行。")
        return 0
    resp = call_service("cancel", {}, socket_path=sock, timeout_sec=3.0)
    print(resp.get("message") or "已发送停止信号。")
    return 0


def _cmd_doctor(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    rt = detect_runtime()
    sw = MacOSFavoriteSwitcher(cfg)
    ax = sw.check_ax_permission()
    sock = cfg.storage.resolve_paths()[3]
    svc_up = is_service_running(sock)
    app_ax = call_service("status", socket_path=sock, timeout_sec=5)["data"]["ax_trusted"] if svc_up else None
    local_status, local_detail = check_local_control(cfg.probe, rt.mode)
    app_path = _app_bundle_path(cfg)

    report = {
        "auto_astrill_version": __version__,
        "macos": platform.mac_ver()[0],
        "config_source": cfg.source_path,
        "dry_run_default": cfg.failover.dry_run,
        "runtime": rt.to_dict(),
        "local_control_status": local_status.value,
        "local_control_detail": local_detail,
        "service_running": svc_up,
        "service_socket": str(sock),
        "service_app_exists": app_path.exists(),
        "service_app_path": str(app_path),
        "accessibility": ax,
        "service_ax_trusted": app_ax,
        "astrill_app_exists": Path(cfg.astrill.app_path).exists(),
    }
    if args.redacted:
        summary = {
            "version": __version__, "macos_major": platform.mac_ver()[0].split(".")[0],
            "service_running": svc_up, "service_ax_trusted": app_ax,
            "app_built": app_path.exists(), "astrill_installed": report["astrill_app_exists"],
            "mode": rt.mode.value, "path_ambiguous": rt.path_ambiguous,
            "local_control": local_status.value,
        }
        print(json.dumps(summary, indent=2))
        return 0
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return 0

    print("=== auto-astrill V2 环境体检 (doctor) ===")
    print(f"macOS 版本        : {report['macos']}")
    print(f"菜单栏 App        : {'已构建' if report['service_app_exists'] else '未构建 (运行 ./scripts/build-app.sh)'} ({app_path})")
    print(f"后台 IPC 服务     : {'运行中' if svc_up else '未运行'} ({sock})")
    print(f"Astrill 安装      : {'已安装' if report['astrill_app_exists'] else '未找到'} ({cfg.astrill.app_path})")
    print(f"运行模式          : {rt.mode.value} (running={rt.astrill_running}, ambiguous={rt.path_ambiguous})")
    if rt.mode == ProxyMode.OPENWEB:
        print(
            f"OpenWeb 代理端口  : 127.0.0.1:{rt.effective_proxy_port} "
            f"(系统={rt.system_proxy_host}:{rt.system_proxy_port})"
        )
    print(f"本地对照网络      : {local_status.value} ({local_detail})")
    if svc_up:
        print("菜单栏 App AX 权限:", "已授权" if app_ax else "未授权，请在菜单栏点击授权")
    else:
        print("当前终端 AX 权限  :", "已授权" if ax.get("ax_trusted") else "未授权，建议使用菜单栏服务")
    if rt.notes:
        print("备注:")
        for n in rt.notes:
            print(f"  - {n}")
    return 0


def _cmd_probe(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    rt = detect_runtime()

    if args.port is not None and not 1 <= args.port <= 65535:
        raise ValueError("--port 范围为 1 到 65535")
    if args.url and not (args.port or args.direct):
        if args.full or rt.mode != ProxyMode.OPENWEB or rt.path_ambiguous or not rt.effective_proxy_port:
            raise ValueError("自定义网址需要明确的 OpenWeb 路径，或指定 --port / --direct，不能与 --full 同用")
        args.port = rt.effective_proxy_port
    if args.direct:
        expected = 204 if "generate_204" in (args.url or cfg.probe.direct_check_url) else 200
        res, _ = probe_single_url(
            args.url or cfg.probe.direct_check_url,
            timeout_sec=args.timeout or cfg.probe.timeout_sec,
            connect_timeout_sec=cfg.probe.connect_timeout_sec,
            proxy_url=None,
            alias="direct",
            expected_code=expected,
            expected_contains="" if args.url else cfg.probe.direct_check_expected_contains,
            capture_body=not args.url and bool(cfg.probe.direct_check_expected_contains),
        )
        payload: dict[str, Any] = {"runtime": rt.to_dict(), "probe": res.to_dict()}
        ok = res.ok
    elif args.port:
        url = args.url or cfg.probe.targets[0]
        res, _ = probe_single_url(
            url,
            timeout_sec=args.timeout or cfg.probe.timeout_sec,
            connect_timeout_sec=cfg.probe.connect_timeout_sec,
            proxy_url=f"http://127.0.0.1:{args.port}",
            alias="port-probe",
            expected_code=204 if "generate_204" in url else 200,
        )
        payload = {"runtime": rt.to_dict(), "probe": res.to_dict()}
        ok = res.ok
    else:
        if args.full:
            pr = run_probe_round(cfg.probe, rt, timeout_override_sec=args.timeout, check_trace=True)
            payload = {"runtime": rt.to_dict(), "probe_round": pr.to_dict()}
            ok = pr.all_targets_ok
        else:
            res = probe_via_runtime(cfg.probe, rt, override_timeout_sec=args.timeout)
            payload = {"runtime": rt.to_dict(), "probe": res.to_dict()}
            ok = res.ok

    if args.json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        if "probe_round" in payload:
            pr_d = payload["probe_round"]
            print(f"[{'OK' if ok else 'FAIL'}] mode={pr_d['mode']} port={pr_d['proxy_port']} local={pr_d['local_control']} elapsed={pr_d['elapsed_ms']:.0f}ms")
            for t in pr_d["targets"]:
                st_s = f"OK {t['total_ms']:.0f}ms" if t["ok"] else f"FAIL {t['error_kind']} ({t['error_detail']})"
                print(f"  - {t['alias']:14s} host={t['url_host']} connect={t['http_connect_code']} http={t['http_code']} -> {st_s}")
        else:
            r = payload["probe"]
            st_s = "OK" if r["ok"] else f"FAIL ({r['error_kind']})"
            print(f"[{st_s}] alias={r['alias']} host={r['url_host']} proxy={r['via_proxy'] or 'direct'}")
            print(f"  connect_code={r['http_connect_code']} http_code={r['http_code']} total={r['total_ms']:.1f}ms")
            if r["error_detail"]:
                print(f"  detail: {r['error_detail']}")
    return 0 if ok else 1


def _cmd_check(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    _, state_path, _, _ = cfg.storage.resolve_paths()
    controller = FailoverController(cfg)
    if not args.no_record and not (args.dry_run or (not args.live and cfg.failover.dry_run)):
        controller.load_state(state_path)

    dry_run_override = False if args.live else (True if args.dry_run else None)
    engine = AutoAstrillEngine(
        cfg,
        controller=controller,
        dry_run_override=dry_run_override,
        enable_notifications=not args.no_notify,
        record_telemetry=not args.no_record,
    )
    rep = engine.run_once()
    if args.json:
        print(json.dumps(rep.to_dict(), indent=2, ensure_ascii=False))
    else:
        pr = rep.probe_round
        summary = (
            ", ".join(
                f"{t.alias}={'OK ' + str(int(t.total_ms)) + 'ms' if t.ok else t.error_kind.value}"
                for t in (pr.targets if pr else [])
            )
            or "NO_PROBE"
        )
        print(f"mode={rep.runtime.mode.value} port={rep.runtime.effective_proxy_port} probe=[{summary}]")
        print(f"decision={rep.decision.action.value}: {rep.decision.reason}")
    return 0


def _cmd_daemon(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    _, state_path, _, _ = cfg.storage.resolve_paths()
    controller = FailoverController(cfg)
    if args.live or not (args.dry_run or cfg.failover.dry_run):
        controller.load_state(state_path)
    dry_run_override = False if args.live else (True if args.dry_run else None)
    engine = AutoAstrillEngine(
        cfg,
        controller=controller,
        dry_run_override=dry_run_override,
        enable_notifications=not args.no_notify,
        record_telemetry=True,
    )
    running = True

    def _stop(_s: int, _f: Any) -> None:
        nonlocal running
        running = False

    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)
    print(
        f"auto-astrill V2 daemon [{'DRY-RUN' if engine.is_dry_run else 'LIVE'}] "
        f"(interval={cfg.probe.interval_sec}s, trigger={cfg.failover.consecutive_failures_to_switch} dual-target fail rounds)",
        flush=True,
    )
    while running:
        rep = engine.run_once(cancel_check=lambda: not running)
        ts_str = time.strftime("%H:%M:%S", time.localtime(rep.timestamp))
        print(f"[{ts_str}] {rep.decision.action.value}: {rep.decision.reason}", flush=True)
        if args.once:
            break
        sleep_sec = rep.decision.next_interval_sec or cfg.probe.interval_sec
        end = time.monotonic() + max(1.0, sleep_sec)
        while running and time.monotonic() < end:
            time.sleep(min(0.5, max(0.0, end - time.monotonic())))
    return 0


def _cmd_history(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    _, _, hist_path, _ = cfg.storage.resolve_paths()
    sock = cfg.storage.resolve_paths()[3]
    if is_service_running(sock):
        resp = call_service("history", {"limit": args.limit}, socket_path=sock, timeout_sec=5.0)
        events = (resp.get("data") or {}).get("events", [])
    else:
        events = read_history(hist_path, limit=args.limit)

    if args.json:
        print(json.dumps(events, indent=2, ensure_ascii=False))
        return 0
    if not events:
        print(f"暂无历史记录（{hist_path}）。")
        return 0
    print(f"最近 {len(events)} 条事件 ({hist_path}):")
    for ev in events:
        ts = time.strftime("%m-%d %H:%M:%S", time.localtime(ev.get("timestamp", 0)))
        et = ev.get("event_type", "-")
        dec = ev.get("decision") or {}
        msg = ev.get("message") or dec.get("action") or ev.get("error_kind") or ""
        print(f"  {ts} | {et:24s} | {msg}")
    return 0


def _cmd_simulate(args: argparse.Namespace) -> int:
    """Offline V2 simulation: healthy -> port drift -> 3 dual-timeout rounds -> dead #1 quarantine -> #2 verified -> local offline pause."""
    cfg = load_config(args.config)
    cfg.failover.dry_run = False
    cfg.failover.post_switch_wait_sec = 0.0
    cfg.failover.post_switch_verify_timeout_sec = 2.0
    from .models import NodeSpec, ProbeTargetResult

    cfg.nodes.candidates = [
        NodeSpec("Example B", "Example", 95),
        NodeSpec("Example A", "Example", 90),
        NodeSpec("Example C", "Example", 85),
    ]

    clock = {"m": 100.0, "w": 1000.0}
    in_verify = {"active": False}
    try_count = {"n": 0}

    def make_target(alias: str, host: str, ok: bool, total_ms: float = 220.0) -> ProbeTargetResult:
        return ProbeTargetResult(
            alias=alias,
            url_host=host,
            ok=ok,
            expected_code=204,
            http_connect_code=200,
            http_code=204 if ok else 0,
            total_ms=total_ms,
            curl_exit_code=0 if ok else 28,
            error_kind=ErrorKind.NONE if ok else ErrorKind.TLS_HANDSHAKE_TIMEOUT,
            error_detail="" if ok else "SSL connection timeout",
            via_proxy="http://127.0.0.1:3213",
            timestamp=clock["w"],
        )

    steps = [
        ("正常 (3214)", RuntimeSnapshot(True, openweb_running=True, openweb_ports=[3214], effective_proxy_host="127.0.0.1", effective_proxy_port=3214, mode=ProxyMode.OPENWEB), LocalControlStatus.OK, True, False, "fp-A"),
        ("正常 (3213)", RuntimeSnapshot(True, openweb_running=True, openweb_ports=[3213], effective_proxy_host="127.0.0.1", effective_proxy_port=3213, mode=ProxyMode.OPENWEB), LocalControlStatus.OK, True, False, "fp-A"),
        ("证书错误 -> 不切", RuntimeSnapshot(True, openweb_running=True, openweb_ports=[3213], effective_proxy_host="127.0.0.1", effective_proxy_port=3213, mode=ProxyMode.OPENWEB), LocalControlStatus.OK, False, False, "fp-A"),
        ("双目标超时 1/3", RuntimeSnapshot(True, openweb_running=True, openweb_ports=[3213], effective_proxy_host="127.0.0.1", effective_proxy_port=3213, mode=ProxyMode.OPENWEB), LocalControlStatus.OK, False, True, "fp-A"),
        ("双目标超时 2/3", RuntimeSnapshot(True, openweb_running=True, openweb_ports=[3213], effective_proxy_host="127.0.0.1", effective_proxy_port=3213, mode=ProxyMode.OPENWEB), LocalControlStatus.OK, False, True, "fp-A"),
        ("双目标超时 3/3 -> 熔断级联", RuntimeSnapshot(True, openweb_running=True, openweb_ports=[3213], effective_proxy_host="127.0.0.1", effective_proxy_port=3213, mode=ProxyMode.OPENWEB), LocalControlStatus.OK, False, True, "fp-A"),
        ("本地断网 -> 暂停不误切", RuntimeSnapshot(True, openweb_running=True, openweb_ports=[3213], effective_proxy_host="127.0.0.1", effective_proxy_port=3213, mode=ProxyMode.OPENWEB), LocalControlStatus.OFFLINE_OR_CAPTIVE, False, True, "fp-B"),
        ("本地恢复后正常", RuntimeSnapshot(True, openweb_running=True, openweb_ports=[3213], effective_proxy_host="127.0.0.1", effective_proxy_port=3213, mode=ProxyMode.OPENWEB), LocalControlStatus.OK, True, False, "fp-B"),
    ]

    step_box = {"i": 0}

    def sim_prober(_cfg: Any, _rt: RuntimeSnapshot, _prev_fp: str | None, _to: float | None, tr: bool, _w: bool) -> ProbeRound:
        _, _, lc, ok, timed_out, fp = steps[step_box["i"]]
        if not in_verify["active"]:
            if ok:
                tgts = [make_target("google-204", "www.google.com", True), make_target("cloudflare-204", "cp.cloudflare.com", True)]
            elif timed_out:
                tgts = [make_target("google-204", "www.google.com", False), make_target("cloudflare-204", "cp.cloudflare.com", False)]
            else:
                tgts = [
                    ProbeTargetResult("google-204", "www.google.com", False, 204, 200, 0, curl_exit_code=60, error_kind=ErrorKind.TLS_CERT_ERROR, error_detail="SSL cert problem", via_proxy="http://127.0.0.1:3213", timestamp=clock["w"]),
                    make_target("cloudflare-204", "cp.cloudflare.com", False),
                ]
            return ProbeRound(_rt.mode, _rt.effective_proxy_port, False, lc, tgts, None, ok, timed_out, False, 120.0, fp, False, clock["w"])

        if try_count["n"] == 1:
            return ProbeRound(_rt.mode, 3213, False, LocalControlStatus.OK, [make_target("google-204", "www.google.com", False), make_target("cloudflare-204", "cp.cloudflare.com", False)], None, False, True, False, 4000.0, "fp-B", True, clock["w"])
        return ProbeRound(_rt.mode, 3213, False, LocalControlStatus.OK, [make_target("google-204", "www.google.com", True, 290.0), make_target("cloudflare-204", "cp.cloudflare.com", True, 310.0)], None, True, False, False, 310.0, "fp-C", True, clock["w"])

    class SimSwitcher:
        def preview_target(self, target_node: str) -> dict[str, Any]:
            return {"ok": True, "target": target_node}

        def switch_to(self, target_node: str, reason: str, from_node: str | None = None, dry_run: bool = True) -> Any:
            from .models import SwitchResult
            try_count["n"] += 1
            in_verify["active"] = True
            return SwitchResult(True, True, False, False, from_node, target_node, reason, detail=f"sim AXPress {target_node}")

    ctrl = FailoverController(cfg)
    ctrl.current_node = "Example A"
    engine = AutoAstrillEngine(
        cfg,
        controller=ctrl,
        switcher=SimSwitcher(),  # type: ignore[arg-type]
        runtime_detector=lambda: steps[step_box["i"]][1],
        round_prober=sim_prober,
        enable_notifications=False,
        record_telemetry=False,
        sleep_fn=lambda s: clock.__setitem__("m", clock["m"] + s),
        monotonic_fn=lambda: clock["m"],
        wall_clock_fn=lambda: clock["w"],
    )

    print("=== auto-astrill V2 离线仿真演示 ===")
    for i, (label, _, _, _, _, _) in enumerate(steps):
        step_box["i"] = i
        in_verify["active"] = False
        rep = engine.run_once(now=clock["w"])
        print(f"[{i+1}] {label:28s} -> {rep.decision.action.value}: {rep.decision.reason}")
        for sw in rep.switch_results:
            print(f"      尝试 {sw.to_node}: control={sw.control_succeeded} dual_ok={sw.dual_verify_ok} exit_changed={sw.exit_ip_changed}")
    print(f"最终锁定节点: {ctrl.current_node}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="auto-astrill",
        description="Astrill macOS V2 菜单栏服务客户端、智能探活与自动故障恢复工具",
    )
    parser.add_argument("-c", "--config", help="配置文件路径")
    parser.add_argument("--version", action="version", version=f"auto-astrill {__version__}")

    sub = parser.add_subparsers(dest="command", required=True)

    p_start = sub.add_parser("start", help="启动 macOS 菜单栏常驻服务 AutoAstrill.app")
    p_start.set_defaults(func=_cmd_start)

    p_stop = sub.add_parser("stop", help="优雅退出 AutoAstrill.app")
    p_stop.set_defaults(func=_cmd_stop)

    p_st = sub.add_parser("status", help="查看菜单栏服务状态、当前运行模式与最近探测结果")
    p_st.add_argument("--local", action="store_true", help="绕过服务直接查看本机只读状态")
    p_st.add_argument("--json", action="store_true")
    p_st.set_defaults(func=_cmd_status)

    p_fav = sub.add_parser("favorites", help="列出 Astrill 真实收藏节点及 V2 恢复优先排名")
    p_fav.add_argument("--json", action="store_true")
    p_fav.set_defaults(func=_cmd_favorites)

    p_sw = sub.add_parser("switch", help="精准切换到指定收藏节点并做双目标复验（经由服务免终端权限）")
    p_sw.add_argument("target", help="收藏夹中的精确节点名称（例如 'Example B'）")
    p_sw.add_argument("--dry-run", action="store_true", help="仅预检路径，不执行点击")
    p_sw.add_argument("--json", action="store_true")
    p_sw.set_defaults(func=_cmd_switch)

    p_rec = sub.add_parser("recover", help="一键恢复网络：先复查当前节点，异常/卡顿时按排名顺延切换收藏节点")
    p_rec.add_argument("--max-attempts", type=int, default=8, help="最多尝试节点数（默认 8）")
    p_rec.add_argument("--budget", type=float, default=90.0, help="恢复时间预算（秒，默认 90）")
    p_rec.add_argument("--force", action="store_true", help="即使当前节点可通也强制切换到更优候选")
    p_rec.add_argument("--dry-run", action="store_true", help="仅预演候选列表，不点击")
    p_rec.add_argument("--json", action="store_true")
    p_rec.set_defaults(func=_cmd_recover)

    p_scan = sub.add_parser("scan", help="空闲时主动整理收藏节点：逐个测试前 N 个收藏并更新真实排名")
    p_scan.add_argument("--limit", type=int, default=8, help="测试前 N 个收藏节点（默认 8）")
    p_scan.add_argument("--return-to", help="测速完成后回切到指定收藏节点名称")
    p_scan.add_argument("--json", action="store_true")
    p_scan.set_defaults(func=_cmd_scan)

    p_disc = sub.add_parser("discover", help="主动重新寻找可用节点（收藏 + 精选地区优先池），自动切到最快节点")
    p_disc.add_argument("--limit", type=int, default=16, help="最多搜寻节点数（默认 16）")
    p_disc.add_argument("--regional-only", action="store_true", help="跳过收藏，直接从地区优先池搜寻")
    p_disc.add_argument("--dry-run", action="store_true", help="仅预检路径，不点击")
    p_disc.add_argument("--json", action="store_true")
    p_disc.set_defaults(func=_cmd_discover)

    p_cur = sub.add_parser("curate", help="全量整理并重选最优节点池（全部收藏 + 精选地区池，适合空闲时段手动运行）")
    p_cur.add_argument("--favorites-only", action="store_true", help="只整理收藏夹，不额外探测地区节点")
    p_cur.add_argument("--no-switch", action="store_true", help="整理完成后不强制切到最快节点")
    p_cur.add_argument("--json", action="store_true")
    p_cur.set_defaults(func=_cmd_curate)

    p_sch = sub.add_parser("schedule", help="控制每日凌晨定时全量整理收藏与精选池（默认关闭，白天不补跑）")
    p_sch.add_argument("subcommand", choices=["on", "off", "status"])
    p_sch.add_argument("--hour", type=int, help="设置凌晨触发小时（0-23，默认 3 即 03:00）")
    p_sch.add_argument("--json", action="store_true")
    p_sch.set_defaults(func=_cmd_schedule)

    p_auto = sub.add_parser("auto", help="控制后台无人值守自动故障恢复开关与暂停")
    p_auto.add_argument("subcommand", choices=["on", "off", "pause", "resume", "clear-quarantine"])
    p_auto.add_argument("minutes", nargs="?", type=float, default=30.0, help="pause 暂停分钟数（默认 30）")
    p_auto.add_argument("--json", action="store_true")
    p_auto.set_defaults(func=_cmd_auto)

    p_can = sub.add_parser("cancel", help="立即取消正在执行的一键恢复或闲时测速")
    p_can.set_defaults(func=_cmd_cancel)

    p_doc = sub.add_parser("doctor", help="环境体检：Astrill 模式、动态端口、本地对照、App 与权限状态")
    p_doc.add_argument("--json", action="store_true")
    p_doc.add_argument("--redacted", action="store_true", help="仅输出可供排障的精简 JSON，隐藏路径、进程号、地址和端口")
    p_doc.set_defaults(func=_cmd_doctor)

    p_probe = sub.add_parser("probe", help="执行轻量严格 HTTPS 探活（204/内容校验 + 精细错误分类）")
    probe_mode = p_probe.add_mutually_exclusive_group()
    probe_mode.add_argument("--full", action="store_true", help="执行完整双目标独立探测轮次")
    probe_mode.add_argument("--direct", action="store_true", help="直连测试本地对照网络")
    probe_mode.add_argument("--port", type=int, help="手动指定本地代理端口")
    p_probe.add_argument("--url", help="覆盖探测 URL")
    p_probe.add_argument("--timeout", type=float, help="单次超时（秒）")
    p_probe.add_argument("--json", action="store_true")
    p_probe.set_defaults(func=_cmd_probe)

    p_chk = sub.add_parser("check", help="执行单轮本地 V2 决策引擎（默认 dry-run）")
    g_chk = p_chk.add_mutually_exclusive_group()
    g_chk.add_argument("--dry-run", action="store_true")
    g_chk.add_argument("--live", action="store_true")
    p_chk.add_argument("--no-notify", action="store_true")
    p_chk.add_argument("--no-record", action="store_true")
    p_chk.add_argument("--json", action="store_true")
    p_chk.set_defaults(func=_cmd_check)

    p_dae = sub.add_parser("daemon", help="独立终端守护模式（推荐使用 `start` 运行原生菜单栏服务）")
    g_dae = p_dae.add_mutually_exclusive_group()
    g_dae.add_argument("--dry-run", action="store_true")
    g_dae.add_argument("--live", action="store_true")
    g_dae.add_argument("--once", action="store_true")
    g_dae.add_argument("--no-notify", action="store_true")
    p_dae.set_defaults(func=_cmd_daemon)

    p_hist = sub.add_parser("history", help="查看本地脱敏事件日志（不保存原始 IP 与响应正文）")
    p_hist.add_argument("-n", "--limit", type=int, default=30)
    p_hist.add_argument("--json", action="store_true")
    p_hist.set_defaults(func=_cmd_history)

    p_sim = sub.add_parser("simulate", help="离线 V2 状态机仿真演示")
    p_sim.set_defaults(func=_cmd_simulate)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.func in (_cmd_scan, _cmd_history) and not 1 <= args.limit <= 1000:
            raise ValueError("--limit 必须在 1 到 1000 之间")
        if args.func == _cmd_discover and not 1 <= args.limit <= 200:
            raise ValueError("--limit 必须在 1 到 200 之间")
        if args.func == _cmd_schedule and args.hour is not None and not 0 <= args.hour <= 23:
            raise ValueError("--hour 必须在 0 到 23 之间")
        if args.func == _cmd_recover and not (1 <= args.max_attempts <= 1000 and 1 <= args.budget <= 86400):
            raise ValueError("恢复次数或时间预算无效")
        return int(args.func(args))
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        print(f"操作失败：{error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("已停止等待。若服务仍在操作，请执行 auto-astrill cancel", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
