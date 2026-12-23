"""protocol_adapter 验收脚本（退出码 0 才算交付）。

默认只读验收：所有 REST/WS 断言都打在真实 Redis/SQLite/Postgres 上，但不写任何
业务数据；网页发送只验证空消息被 400 拒绝，不产生真实飞书消息；WS send 帧仍被忽略。

运行：python scripts/check_adapter.py
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from fastapi.testclient import TestClient  # noqa: E402

import protocol_adapter as pa  # noqa: E402

PASS = 0
FAIL = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"  PASS {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name} {detail}")


def test_readonly_api() -> None:
    print("[只读 REST / WS（真实数据）]")
    app = pa.create_app()
    with TestClient(app) as client:
        r = client.get("/api/status")
        status = r.json()
        check("status_200", r.status_code == 200)
        check("status_redis_ok", status.get("redis_ok") is True)
        check("status_shape", all(k in status for k in ("gateway", "router", "outbox", "counts")))
        check("status_router_stream_metrics", "lag" in status["router"]["stream"])
        print(f"       router.alive={status['router']['alive']} "
              f"gateway.alive={status['gateway']['alive']} "
              f"postgres_ok={status['postgres_ok']}")

        r = client.get("/api/sessions?limit=5")
        sessions = r.json()
        check("sessions_ok", sessions.get("ok") is True and sessions.get("total", 0) > 0)
        first = sessions["items"][0] if sessions.get("items") else None
        check("sessions_pid_alive_field", first is not None and "pid_alive" in first)

        if first:
            r = client.get(f"/api/sessions/{first['id']}?limit=5")
            detail = r.json()
            check("session_detail_ok", detail.get("ok") is True)
            check("session_detail_context", "context" in detail and "messages" in detail["context"])
            r = client.get(f"/api/sessions/{first['id']}/log?bytes=4096")
            check("session_log_endpoint", r.status_code == 200)

        r = client.get("/api/router/context?limit=10")
        ctx = r.json()
        check("router_context_ok", ctx.get("ok") is True)
        if ctx.get("source") == "checkpoint":
            check("router_context_messages", ctx.get("total", 0) > 0)
            check("router_context_view_shape",
                  all("role" in m and "content" in m for m in ctx["messages"]))
            check("router_context_pagination", "next_cursor" in ctx)
        else:
            print(f"       SKIP(router checkpoint): {ctx.get('note')}")

        r = client.get("/api/turns?limit=5")
        turns = r.json()
        check("turns_ok", turns.get("ok") is True)
        check("turns_shape", all("digest" in t for t in turns.get("items", [])))

        r = client.get("/api/inbox?limit=5")
        check("inbox_ok", r.json().get("ok") is True)

        r = client.get("/api/schedules")
        schedules = r.json()
        check("schedules_ok", schedules.get("ok") is True)
        check("schedules_fields",
              all("next_run_utc" in s and "status" in s for s in schedules.get("items", [])))

        r = client.get("/api/events?stream=router&count=5")
        events = r.json()
        check("events_ok", events.get("ok") is True)
        check("events_envelope",
              all("type" in e["event"] and "payload" in e["event"] for e in events.get("items", [])))

        r = client.get("/api/watches")
        check("watches_ok", r.json().get("ok") is True)

        # 产物可能在 workspace 之外（可写根内）：/api/files 必须放行
        r = client.get("/api/files", params={"path": str(REPO_ROOT / "README.md")})
        check("files_write_root_allowed", r.status_code == 200, f"got {r.status_code}")

        # 文件浏览器：缺省列 workspace；传文件返回所在目录并带 focus；越界拒绝
        r = client.get("/api/fs/list")
        listing = r.json()
        check("fs_list_default_ok", r.status_code == 200 and listing.get("ok") is True)
        check(
            "fs_list_default_workspace",
            Path(str(listing.get("path", ""))).resolve() == Path(pa.settings.workspace_root).resolve(),
        )
        check(
            "fs_list_entries_shape",
            isinstance(listing.get("entries"), list)
            and all(all(k in e for k in ("name", "path", "is_dir")) for e in listing["entries"][:5]),
        )
        target_file = (REPO_ROOT / "README.md").resolve()
        r = client.get("/api/fs/list", params={"path": str(target_file)})
        file_listing = r.json()
        check(
            "fs_list_file_focus",
            file_listing.get("ok") is True
            and Path(str(file_listing.get("focus", ""))) == target_file
            and Path(str(file_listing.get("path", ""))) == target_file.parent,
        )
        r = client.get("/api/fs/list", params={"path": r"C:\Windows\win.ini"})
        check("fs_list_outside_roots", r.status_code == 403, f"got {r.status_code}")
        r = client.get("/api/fs/list", params={"path": str(REPO_ROOT / "no_such_file_xyz")})
        check("fs_list_not_found", r.status_code == 404, f"got {r.status_code}")

        # 在资源管理器中显示：只校验参数/范围；实际启动 Explorer 用桩替换，测试不弹窗口
        called: list[Path] = []
        original_reveal = pa.reveal_in_explorer
        pa.reveal_in_explorer = lambda target: called.append(target)
        try:
            r = client.post("/api/reveal", json={"path": str(target_file)})
            reveal = r.json()
            check(
                "reveal_file_ok",
                r.status_code == 200 and reveal.get("ok") is True and reveal.get("kind") == "file",
                f"got {r.status_code} {reveal}",
            )
            r = client.post("/api/reveal", json={"path": str(REPO_ROOT)})
            check(
                "reveal_directory_ok",
                r.status_code == 200 and r.json().get("kind") == "directory",
            )
            check("reveal_passed_target", called == [target_file, REPO_ROOT.resolve()], str(called))
            r = client.post("/api/reveal", json={})
            check("reveal_missing_path", r.status_code == 400, f"got {r.status_code}")
            r = client.post("/api/reveal", json={"path": r"C:\Windows\win.ini"})
            check("reveal_outside_roots", r.status_code == 403, f"got {r.status_code}")
            r = client.post("/api/reveal", json={"path": str(REPO_ROOT / "no_such_file_xyz")})
            check("reveal_not_found", r.status_code == 404, f"got {r.status_code}")
        finally:
            pa.reveal_in_explorer = original_reveal

        # 文件来源对话：用当前 outbox 里最新的带 products 事件做动态样例
        r = client.get("/api/events", params={"stream": "outbox", "count": 200})
        outbox_items = r.json().get("items", [])
        sample_product = ""
        for item in outbox_items:
            products = item["event"]["payload"].get("products") or []
            if products:
                sample_product = products[0]
                break
        if sample_product:
            r = client.get("/api/files/context", params={"path": sample_product})
            found = r.json()
            check(
                "file_context_outbox_found",
                found.get("ok") is True and found.get("found") is True
                and found.get("stream") == "outbox" and found.get("entry_id"),
                str(found)[:200],
            )
            check(
                "file_context_event_shape",
                isinstance(found.get("event"), dict) and found["event"].get("type") == "router_message",
            )
        else:
            print("       SKIP(file_context_outbox): outbox 最近 200 条没有 products")
        r = client.get("/api/files/context", params={"path": r"D:\__no_such_file_for_context__.md"})
        check("file_context_not_found", r.status_code == 200 and r.json().get("found") is False)
        r = client.get("/api/files/context")
        check("file_context_requires_path", r.status_code == 422, f"got {r.status_code}")

        # 用户消息附件：router stream 尾部若有带附件消息，也应能定位
        r = client.get("/api/events", params={"stream": "router", "count": 300})
        sample_attachment = ""
        for item in r.json().get("items", []):
            event = item["event"]
            attachments = event.get("payload", {}).get("attachments") or []
            if event.get("type") == "user_message" and attachments:
                sample_attachment = attachments[0]
                break
        if sample_attachment:
            r = client.get("/api/files/context", params={"path": sample_attachment})
            ua = r.json()
            check(
                "file_context_user_attachment",
                ua.get("ok") is True and ua.get("found") is True and ua.get("stream") == "router",
                str(ua)[:200],
            )
        else:
            print("       SKIP(file_context_attachment): router 最近 300 条没有带附件用户消息")

        # 网页发送端点存在；空消息必须在入队前被 400 拒绝，不能产生真实飞书消息
        r = client.post("/api/messages", json={"text": ""})
        check("messages_route_validates_empty", r.status_code == 400, f"got {r.status_code}")

        with client.websocket_connect("/ws") as ws:
            hello = ws.receive_json()
            check("ws_hello", hello.get("type") == "hello" and "status" in hello)
            check("ws_hello_replay", isinstance(hello.get("events"), list))
            # 旧版 send 帧现在必须被忽略（不产生任何写入），ping 仍正常回应
            ws.send_json({"type": "send", "text": "只读验收，不应入队"})
            ws.send_json({"type": "ping"})
            pong = None
            for _ in range(10):
                frame = ws.receive_json()
                if frame.get("type") == "pong":
                    pong = frame
                    break
                check("ws_no_send_result", frame.get("type") != "send_result", str(frame))
            check("ws_ping_pong", pong is not None)


def main() -> int:
    test_readonly_api()
    print(f"\n{PASS} 通过 / {FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())