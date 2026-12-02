"""Attachment retrieval bridge for a WeChat desktop session.

The collector owns the queue and verification. This companion process only
runs on a desktop that can see the logged-in WeChat window, leases one task at
a time, asks the WeChat connector to stage the downloaded file, and reports the
result back to the collector.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import socket
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from app.wechat_connector import WeChatConnector

LOG = logging.getLogger("attachment_bridge")


class CollectorClient:
    def __init__(self, base_url: str, token: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token

    def request(self, method: str, path: str, payload: Any = None) -> Any | None:
        data = None
        headers = {"X-Desktop-Bridge-Token": self.token}
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(
            f"{self.base_url}{path}", data=data, headers=headers, method=method
        )
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                body = response.read()
                if response.status == 204 or not body:
                    return None
                return json.loads(body.decode("utf-8"))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"{method} {path} failed: HTTP {exc.code}: {body}") from exc


def _client_id(value: str | None) -> str:
    return value or os.getenv("DESKTOP_BRIDGE_CLIENT_ID") or socket.gethostname()


def main() -> int:
    parser = argparse.ArgumentParser(description="WeChat attachment desktop bridge")
    parser.add_argument(
        "--url",
        default=os.getenv("COLLECTOR_URL", "http://127.0.0.1:8000"),
        help="collector base URL",
    )
    parser.add_argument("--client-id", default=None)
    parser.add_argument("--poll", type=float, default=2.0, help="idle heartbeat/poll seconds")
    parser.add_argument("--diagnose", action="store_true", help="check the WeChat window and exit")
    parser.add_argument(
        "--force",
        action="store_true",
        help="start even on a non-Windows desktop (useful only for custom drivers)",
    )
    args = parser.parse_args()

    connector = WeChatConnector()
    if args.diagnose:
        available, error = connector._ui_window_status()
        print({"available": available, "error": error, "platform": sys.platform})
        return 0 if available else 2

    if sys.platform != "win32" and not args.force:
        print(
            "附件桌面桥接需要运行在已登录个人微信的 Windows 桌面会话；"
            "macOS 当前没有可用的 WeChatUIA/OCR 驱动。请在 Windows 项目目录执行："
            "powershell -ExecutionPolicy Bypass -File scripts/start_desktop_bridge.ps1",
            file=sys.stderr,
        )
        return 2

    token = os.getenv("DESKTOP_BRIDGE_TOKEN", "").strip()
    if not token:
        print("缺少 DESKTOP_BRIDGE_TOKEN", file=sys.stderr)
        return 2

    client = CollectorClient(args.url, token)
    client_id = _client_id(args.client_id)
    LOG.info("attachment bridge started: url=%s client=%s", args.url, client_id)
    while True:
        try:
            client.request(
                "POST",
                "/api/desktop-bridge/heartbeat",
                {"client_id": client_id, "version": "0.2.0", "status": "online", "last_error": ""},
            )
            job = client.request("GET", "/api/desktop-bridge/jobs/next")
            if job:
                LOG.info("leased job=%s attachment=%s", job.get("job_id"), job.get("attachment_id"))
                inbox = Path(os.getenv("DESKTOP_BRIDGE_INBOX_DIR", "./storage/bridge_inbox"))
                inbox.mkdir(parents=True, exist_ok=True)
                try:
                    staged = connector.retrieve_task_to_staging(job, str(inbox))
                    result = client.request(
                        "POST",
                        f"/api/desktop-bridge/jobs/{job['job_id']}/complete",
                        {
                            "lease_token": job["lease_token"],
                            "staged_name": Path(staged).name,
                        },
                    )
                    LOG.info("completed job=%s result=%s", job.get("job_id"), result)
                except Exception as exc:
                    detail = str(exc)
                    LOG.warning("failed job=%s: %s", job.get("job_id"), detail)
                    client.request(
                        "POST",
                        f"/api/desktop-bridge/jobs/{job['job_id']}/fail",
                        {"lease_token": job["lease_token"], "error_message": detail[:2000]},
                    )
                # Retrieval can take tens of seconds; report busy promptly and
                # continue to the next job without another full idle wait.
                continue
        except KeyboardInterrupt:
            LOG.info("attachment bridge stopping")
            break
        except Exception as exc:
            LOG.warning("bridge loop error: %s", exc)
        time.sleep(max(0.5, args.poll))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
