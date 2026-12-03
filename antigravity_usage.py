#!/usr/bin/env python3
"""Read-only Antigravity (Google) quota reader (`agy usage --json` primary, local language server fallback).

Primary source: short-lived `agy usage --json` subprocess (works without keeping Antigravity IDE open).
Secondary source: Antigravity IDE's `~/.gemini/antigravity/daemon/hub_<port>.json` loopback HTTP RPC
(`RetrieveUserQuotaSummary` and `GetUserStatus` on 127.0.0.1 only, system proxy disabled).
CSRF tokens, e-mail addresses, raw CLI response text, and user names are never logged,
cached to disk, or returned.
"""

import json
import math
import os
import re
import shutil
import subprocess
import threading
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_DAEMON_DIR = os.path.join(
    os.path.expanduser("~"), ".gemini", "antigravity", "daemon"
)
RPC_BASE = "/exa.language_server_pb.LanguageServerService"
DEFAULT_TIMEOUT = 6.0
DEFAULT_CLI_TIMEOUT = 20.0
MAX_HUB_CANDIDATES = 4
MAX_HUB_FILE_BYTES = 4096
TARGET_MODEL_HINTS = ("hydrogen", "flash")
_MODELS_RE = re.compile(r"Models within this group:\s*(.+)$", re.IGNORECASE)
_CLI_LOCK = threading.Lock()
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _parse_iso_utc(value):
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        if dt.tzinfo is None or dt.utcoffset() is None:
            return None
        utc_dt = dt.astimezone(timezone.utc)
        if utc_dt.year <= 1970 or utc_dt.timestamp() <= 0:
            return None
        return utc_dt.isoformat()
    except (TypeError, ValueError, OSError, OverflowError):
        return None


def _group_models(group):
    match = _MODELS_RE.search(str(group.get("description") or ""))
    if not match:
        return []
    return [m.strip().rstrip(".") for m in match.group(1).split(",") if m.strip()]


def _pick_group(groups):
    if not isinstance(groups, list):
        return None
    for group in groups:
        if not isinstance(group, dict):
            continue
        text = f"{group.get('name') or ''} {group.get('displayName') or ''} {group.get('description') or ''}".lower()
        if any(hint in text for hint in TARGET_MODEL_HINTS):
            return group
    return None


def _bucket_reset_raw(bucket):
    val = bucket.get("resetTime")
    return val if val is not None else bucket.get("reset_time")


def _remaining_fraction(bucket):
    frac = bucket.get("remainingFraction")
    if frac is None:
        frac = bucket.get("remaining_fraction")
    if frac is None and _bucket_reset_raw(bucket):
        # Proto JSON omits zero-valued scalar fields.
        frac = 0.0
    if isinstance(frac, bool) or not isinstance(frac, (int, float)):
        return None
    if not math.isfinite(frac):
        return None
    return max(0.0, min(1.0, float(frac)))


def _kill_process_tree(proc):
    if proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=2)
        return
    except Exception:
        pass
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                creationflags=_NO_WINDOW,
            )
            return
        except Exception:
            pass
    try:
        proc.kill()
        proc.wait(timeout=2)
    except Exception:
        pass


class AntigravityUsage:
    def __init__(
        self,
        daemon_dir=None,
        log=None,
        timeout=DEFAULT_TIMEOUT,
        poster=None,
        cli_timeout=DEFAULT_CLI_TIMEOUT,
        executable=None,
    ):
        self.daemon_dir = daemon_dir or DEFAULT_DAEMON_DIR
        self._log = log or (lambda message: None)
        self.timeout = float(timeout)
        self.cli_timeout = float(cli_timeout)
        self._poster = poster
        self._executable = executable

    def _read_hub_candidates(self):
        """Return newest-first hub entries with valid loopback port and CSRF token."""
        target = Path(self.daemon_dir)
        try:
            files = sorted(
                target.glob("hub_*.json"),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
        except OSError:
            return []
        candidates = []
        for path in files:
            try:
                if path.stat().st_size > MAX_HUB_FILE_BYTES:
                    continue
                data = json.loads(path.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict):
                continue
            port = data.get("httpPort")
            token = data.get("csrfToken")
            if isinstance(port, bool) or not isinstance(port, int) or not (0 < port < 65536):
                continue
            if not isinstance(token, str) or not token.strip():
                continue
            candidates.append({"port": port, "csrf": token})
            if len(candidates) >= MAX_HUB_CANDIDATES:
                break
        return candidates

    @staticmethod
    def _rpc(opener, port, csrf, method, timeout):
        body = json.dumps(
            {
                "metadata": {
                    "ideName": "antigravity",
                    "extensionName": "antigravity",
                    "locale": "tr",
                }
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}{RPC_BASE}/{method}",
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Connect-Protocol-Version": "1",
                "X-Codeium-Csrf-Token": csrf,
            },
        )
        with opener.open(req, timeout=timeout) as resp:
            return json.loads(resp.read(1048576).decode("utf-8"))

    @classmethod
    def _post_status(cls, port, csrf, timeout):
        # Never route loopback traffic through a system proxy.
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        summary = cls._rpc(opener, port, csrf, "RetrieveUserQuotaSummary", timeout)
        try:
            status = cls._rpc(opener, port, csrf, "GetUserStatus", timeout)
        except (OSError, ValueError):
            status = None
        return {"summary": summary, "status": status}

    @staticmethod
    def _probe_cli(timeout, executable=None):
        exe = executable or shutil.which("agy")
        if not exe:
            raise FileNotFoundError("agy_cli_not_found")

        with _CLI_LOCK:
            proc = subprocess.Popen(
                [exe, "usage", "--json"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=_NO_WINDOW,
            )
            try:
                try:
                    stdout, stderr = proc.communicate(timeout=timeout)
                except subprocess.TimeoutExpired as exc:
                    raise TimeoutError("agy_usage_timeout") from exc

                combined = f"{stdout}\n{stderr}".lower()
                if "sign in" in combined or "not logged into" in combined:
                    raise PermissionError("unauthenticated")
                if proc.returncode != 0:
                    raise RuntimeError(f"exit_{proc.returncode}")

                raw = stdout.strip()
                if not raw:
                    raise ValueError("empty_cli_output")
                payload = json.loads(raw)
                if not isinstance(payload, dict):
                    raise ValueError("invalid_response")
                status = payload.get("status")
                if status is not None and status != "SUCCESS":
                    raise RuntimeError("agy_cli_status_error")
                return payload
            finally:
                _kill_process_tree(proc)

    def fetch(self):
        """Query `agy usage --json` first, then fall back to local IDE language server."""
        cli_error = None
        try:
            cli_data = self._probe_cli(self.cli_timeout, self._executable)
            if isinstance(cli_data, dict) and self.parse(cli_data) is not None:
                self._log("Antigravity kota agy CLI uzerinden alindi")
                return cli_data
            if isinstance(cli_data, dict):
                cli_error = "invalid_response"
        except FileNotFoundError:
            cli_error = None
        except PermissionError:
            cli_error = "unauthenticated"
        except TimeoutError:
            cli_error = "timeout"
            self._log("Antigravity agy CLI zaman asimi; yerel sunucu deneniyor")
        except (OSError, ValueError, RuntimeError):
            cli_error = "invalid_response"

        candidates = self._read_hub_candidates()
        if not candidates:
            return {"_error": cli_error or "ide_closed"}
        poster = self._poster or self._post_status
        saw_http_error = False
        saw_invalid_json = False
        for hub in candidates:
            try:
                data = poster(hub["port"], hub["csrf"], self.timeout)
                if not isinstance(data, dict):
                    saw_invalid_json = True
                    continue
                self._log("Antigravity yerel kota alindi")
                return data
            except urllib.error.HTTPError as exc:
                saw_http_error = True
                self._log(f"Antigravity yerel sunucu HTTP {exc.code}")
            except ValueError:
                saw_invalid_json = True
                self._log("Antigravity yerel sunucu gecersiz JSON dondu")
            except OSError:
                # Stale hub file or closed IDE instance; try next candidate.
                continue
        if saw_invalid_json:
            return {"_error": "invalid_response"}
        if saw_http_error:
            return {"_error": "no_response"}
        return {"_error": cli_error or "ide_closed"}

    @staticmethod
    def parse(data):
        """Normalize `agy usage --json` or hub RPC {'summary': ..., 'status': ...} into monitor quota fields."""
        if not isinstance(data, dict) or data.get("_error"):
            return None

        cmd = data.get("command")
        if isinstance(cmd, dict):
            cmd_data = cmd.get("data")
            groups = cmd_data.get("groups") if isinstance(cmd_data, dict) else None
            source_label = "agy CLI"
        else:
            summary = data.get("summary")
            response = summary.get("response") if isinstance(summary, dict) else None
            groups = response.get("groups") if isinstance(response, dict) else None
            source_label = "Antigravity yerel dil sunucusu"

        group = _pick_group(groups)
        if group is None:
            return None

        buckets = group.get("buckets") if isinstance(group.get("buckets"), list) else []
        five_hour_pct = None
        five_hour_reset = None
        seven_day_pct = None
        seven_day_reset = None
        seen_count = 0
        full_no_reset_count = 0

        for window_key in ("5h", "weekly"):
            bucket = next(
                (b for b in buckets if isinstance(b, dict) and b.get("window") == window_key),
                None,
            )
            if bucket is None:
                continue
            frac = _remaining_fraction(bucket)
            if frac is None:
                continue
            seen_count += 1
            used_pct = round((1.0 - frac) * 100.0, 1)
            reset_iso = _parse_iso_utc(_bucket_reset_raw(bucket))
            if frac == 1.0 and reset_iso is None:
                full_no_reset_count += 1
            if window_key == "5h":
                five_hour_pct = used_pct
                five_hour_reset = reset_iso
            else:
                seven_day_pct = used_pct
                seven_day_reset = reset_iso

        if seen_count == 0 or full_no_reset_count == seen_count:
            return None

        plan_type = ""
        credits_text = ""
        status = (
            (data.get("status") or {}).get("userStatus")
            if isinstance(data.get("status"), dict)
            else None
        )
        if isinstance(status, dict):
            plan_status = status.get("planStatus") if isinstance(status.get("planStatus"), dict) else {}
            plan_info = plan_status.get("planInfo") if isinstance(plan_status.get("planInfo"), dict) else {}
            tier = status.get("userTier") if isinstance(status.get("userTier"), dict) else {}
            plan = tier.get("name") or plan_info.get("planName")
            if isinstance(plan, str) and plan.strip():
                plan_type = plan.strip()[:40]
            prompt = plan_status.get("availablePromptCredits")
            flow = plan_status.get("availableFlowCredits")
            parts = []
            if isinstance(prompt, (int, float)) and not isinstance(prompt, bool) and math.isfinite(prompt):
                parts.append(f"{int(prompt)} prompt")
            if isinstance(flow, (int, float)) and not isinstance(flow, bool) and math.isfinite(flow):
                parts.append(f"{int(flow)} flow")
            if parts:
                credits_text = " · ".join(parts)

        primary_pct = five_hour_pct if five_hour_pct is not None else seven_day_pct
        limit_reached = bool(
            (five_hour_pct is not None and five_hour_pct >= 100)
            or (seven_day_pct is not None and seven_day_pct >= 100)
        )

        return {
            "percent": primary_pct,
            "five_hour_pct": five_hour_pct,
            "seven_day_pct": seven_day_pct,
            "five_hour_reset": five_hour_reset,
            "seven_day_reset": seven_day_reset,
            "plan_type": plan_type,
            "credits_text": credits_text,
            "models": _group_models(group),
            "limit_reached": limit_reached,
            "source": source_label,
        }


if __name__ == "__main__":
    ag = AntigravityUsage(log=print)
    raw = ag.fetch()
    if raw.get("_error"):
        print(json.dumps(raw, indent=2, ensure_ascii=False))
    else:
        print(json.dumps(AntigravityUsage.parse(raw), indent=2, ensure_ascii=False))
