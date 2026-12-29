from __future__ import annotations

import json
import os
import subprocess
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any

from .config import AppConfig
from .models import SwitchResult


class Switcher(ABC):
    @abstractmethod
    def preview_target(self, target_node: str) -> dict[str, Any]:
        ...

    @abstractmethod
    def switch_to(
        self,
        target_node: str,
        reason: str,
        from_node: str | None = None,
        dry_run: bool = True,
    ) -> SwitchResult:
        ...


class DryRunSwitcher(Switcher):
    def preview_target(self, target_node: str) -> dict[str, Any]:
        return {"ok": True, "dry_run": True, "target": target_node, "path": f"Favorite servers / {target_node}"}

    def switch_to(
        self,
        target_node: str,
        reason: str,
        from_node: str | None = None,
        dry_run: bool = True,
    ) -> SwitchResult:
        return SwitchResult(
            attempted=False,
            control_succeeded=True,
            user_aborted=False,
            dry_run=True,
            from_node=from_node,
            to_node=target_node,
            reason=reason,
            detail=f"dry_run preview: Favorite servers / {target_node}",
        )


class MacOSFavoriteSwitcher(Switcher):
    """V2 exact-favorite macOS Accessibility switcher backed by `bin/press-favorite`.

    Strictly navigates `AXExtrasMenuBar -> AXMenu (verified by Toggle OFF) -> Favorite servers -> exact leaf`.
    Never performs fuzzy matching, global duplicate fallback, or blind coordinate clicking.
    """

    def __init__(self, cfg: AppConfig, root_dir: Path | None = None) -> None:
        self.cfg = cfg
        self.root_dir = root_dir or Path(__file__).resolve().parents[1]

    def helper_path(self) -> Path:
        p = Path(self.cfg.astrill.ax_helper_path)
        if not p.is_absolute():
            p = self.root_dir / p
        return p

    def menu_helper_path(self) -> Path:
        p = Path(self.cfg.astrill.menu_helper_path)
        if not p.is_absolute():
            p = self.root_dir / p
        return p

    def check_ax_permission(self) -> dict[str, Any]:
        helper = self.helper_path()
        if helper.exists() and os.access(helper, os.X_OK):
            proc = subprocess.run(
                [str(helper), "--check-permission"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            trusted = proc.returncode == 0 and "AX permission OK" in proc.stdout
            return {
                "ax_trusted": trusted,
                "helper_available": True,
                "helper_path": str(helper),
                "detail": (proc.stdout or proc.stderr).strip(),
            }
        return {
            "ax_trusted": False,
            "helper_available": False,
            "helper_path": str(helper),
            "detail": f"未找到 {helper}，请运行 `./scripts/build-tools.sh`",
        }

    def list_live_favorites(self) -> dict[str, Any]:
        menu_bin = self.menu_helper_path()
        if not (menu_bin.exists() and os.access(menu_bin, os.X_OK)):
            return {
                "ok": False,
                "error": f"未找到只读菜单工具 {menu_bin}，请运行 `./scripts/build-tools.sh`",
                "favorites": [],
                "unique_regional_names": 0,
            }
        proc = subprocess.run(
            [str(menu_bin), "--list"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if proc.returncode != 0:
            return {
                "ok": False,
                "error": (proc.stderr or proc.stdout).strip(),
                "favorites": [],
                "unique_regional_names": 0,
            }
        data = json.loads(proc.stdout)
        seen: set[str] = set()
        favs: list[str] = []
        for row in data.get("rows", []):
            if row.get("group") == "Favorite servers" and row.get("name") not in seen:
                seen.add(row["name"])
                favs.append(row["name"])
        return {
            "ok": True,
            "favorites": favs,
            "unique_regional_names": int(data.get("uniqueRegionalNames", 0)),
            "enabled_press_entries": int(data.get("enabledPressEntries", 0)),
            "marked_entries": data.get("markedEntries", []),
        }

    def preview_target(self, target_node: str) -> dict[str, Any]:
        helper = self.helper_path()
        if not (helper.exists() and os.access(helper, os.X_OK)):
            return {"ok": False, "target": target_node, "error": f"未找到 {helper}"}
        proc = subprocess.run(
            [str(helper), "--preview", target_node],
            capture_output=True,
            text=True,
            timeout=8,
            check=False,
        )
        return {
            "ok": proc.returncode == 0,
            "target": target_node,
            "path": f"Favorite servers / {target_node}",
            "detail": (proc.stdout or proc.stderr).strip(),
        }

    def switch_to(
        self,
        target_node: str,
        reason: str,
        from_node: str | None = None,
        dry_run: bool = True,
    ) -> SwitchResult:
        if dry_run:
            prev = self.preview_target(target_node)
            return SwitchResult(
                attempted=False,
                control_succeeded=bool(prev.get("ok")),
                user_aborted=False,
                dry_run=True,
                from_node=from_node,
                to_node=target_node,
                reason=reason,
                detail=str(prev.get("detail") or prev.get("error") or "dry_run preview failed"),
            )

        helper = self.helper_path()
        if not (helper.exists() and os.access(helper, os.X_OK)):
            return SwitchResult(
                attempted=False,
                control_succeeded=False,
                user_aborted=False,
                dry_run=False,
                from_node=from_node,
                to_node=target_node,
                reason=reason,
                detail=f"Control error: helper missing at {helper}; run ./scripts/build-tools.sh",
            )

        proc = subprocess.run(
            [str(helper), "--press", target_node],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        detail = (proc.stdout or proc.stderr).strip()
        if proc.returncode != 0:
            return SwitchResult(
                attempted=True,
                control_succeeded=False,
                user_aborted=False,
                dry_run=False,
                from_node=from_node,
                to_node=target_node,
                reason=reason,
                detail=f"Control error (exit {proc.returncode}): {detail}",
            )

        return SwitchResult(
            attempted=True,
            control_succeeded=True,
            user_aborted=False,
            dry_run=False,
            from_node=from_node,
            to_node=target_node,
            reason=reason,
            detail=detail,
        )
