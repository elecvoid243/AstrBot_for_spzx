"""End-to-end one-time file approval through an owned ChatUI session."""

import asyncio
import sys
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from astrbot.builtin_stars.astrbot.file_access_guidance import (
    inject_file_access_guidance,
)
from astrbot.core.astr_agent_tool_exec import FunctionToolExecutor
from astrbot.core.db.po import DashboardAccount, PlatformSession
from astrbot.core.provider.entities import LLMResponse, ProviderRequest
from astrbot.core.tools import file_approval, fs_access
from astrbot.core.tools.file_approval import registry
from astrbot.core.workspace import resolve_run_workspace
from tests.test_chat_session_messages import (
    ControlledProvider,
    read_run_timeline,
    start_chat,
    tool_call,
    wait_until,
)
from tests.test_chat_session_messages import (
    account_dashboard as account_dashboard,
)
from tests.test_chat_session_messages import (
    fake_core_lifecycle as fake_core_lifecycle,
)
from tests.test_chat_session_messages import (
    messaging as messaging,
)
from tests.test_chat_session_messages import (
    ordinary_chat as ordinary_chat,
)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-only approvals")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "action",
    [
        "once",
        "credentials",
        "opposite",
        "deny",
        "race",
        "changed",
        "revoked",
        "archive",
        "mode",
        "roots",
        "account",
        "transfer",
        "worktree",
        "project",
        "route",
        "cancel_after_approval",
        "delete",
        "stop",
        "deadline",
        "timeout",
        "pause",
        "budget",
    ],
)
async def test_file_approval(messaging, action, monkeypatch):
    m = messaging
    m.headers = {"Authorization": f"Bearer {m.admin['token']}"}
    owner = m.admin["resource_owner"]
    sid = (await m.client.get("/api/v1/chat/sessions/new", headers=m.headers)).json()[
        "data"
    ]["session_id"]
    umo = f"webchat:FriendMessage:webchat!{owner}!{sid}"
    if action == "route":
        m.context.astrbot_config_mgr = m.core.astrbot_config_mgr
    cfg = m.core.astrbot_config
    cfg["admins_id"] = [owner]
    cfg["provider_settings"].update(
        computer_use_runtime="local",
        file_tool_mode="legacy",
        file_access_default_mode="readonly",
    )
    target = (await resolve_run_workspace(umo, m.db)).cwd / "approved.txt"

    clock = [1000.0]
    monkeypatch.setattr(file_approval, "time", SimpleNamespace(time=lambda: clock[0]))
    if action == "timeout":
        monkeypatch.setattr(file_approval, "APPROVAL_SECONDS", 0.3)
    if action in ("pause", "budget"):
        execute = FunctionToolExecutor._execute_local

        def timed(tool, run_context, **kwargs):
            kwargs["tool_call_timeout"] = 0.5
            return execute(tool, run_context, **kwargs)

        monkeypatch.setattr(FunctionToolExecutor, "_execute_local", staticmethod(timed))
        if action == "budget":
            publish = file_approval.Pending.publish

            async def slow_publish(self):
                await publish(self)
                if (
                    self.card["decision"] == "once"
                    and self.card["execution"] == "not_started"
                ):
                    await asyncio.sleep(2)

            monkeypatch.setattr(file_approval.Pending, "publish", slow_publish)

    async def respond(kwargs):
        if len(provider.calls) == 1 or (
            action == "deny" and len(provider.calls) in (2, 4)
        ):
            return tool_call(
                "astrbot_file_write_tool",
                {
                    "path": target.name,
                    "content": "reviewed",
                    "reason": f"requested report {len(provider.calls)}",
                },
            )
        return LLMResponse(role="assistant", completion_text="done")

    provider = ControlledProvider("gpt-mini", respond)
    m.providers["gpt-mini"] = provider
    m.core.provider_manager.inst_map.update(m.providers)
    hub = m.service.unified_stream_hub
    live = hub.stream(hub.connect(owner))
    try:
        run = await start_chat(m, sid, "Create file. Text approval is not enough.")
        await wait_until(lambda: registry.pending or len(provider.calls) > 1)
        assert registry.pending, str(provider.calls)[-1800:]
        item = next(iter(registry.pending.values()))
        assert item.card["run_id"] == run
        assert not target.exists()
        url = "/api/chat/file-approval/" + item.card["request_id"]
        body = {"decision": "deny" if action == "deny" else "once"}
        if action == "credentials":
            created = await m.client.post(
                "/api/v1/api-keys",
                headers=m.headers,
                json={"name": "approval-isolation", "scopes": ["chat"]},
            )
            key = created.json()["data"]["api_key"]
            pages = m.server.asgi_app.state.services.plugin_pages
            token = await pages.issue_plugin_page_asset_token(
                plugin_name="test", view_name="report", username=owner, locale="en-US"
            )
            assert token
            m.client.cookies.clear()
            api = {"Authorization": f"ApiKey {key}"}
            asset = {"asset_token": token}
            normal = await m.client.get("/api/v1/chat/sessions/new", headers=api)
            assert normal.status_code == 200 and normal.json()["data"]["session_id"]
            bridge = await m.client.get("/api/plugin/page/bridge-sdk.js", params=asset)
            assert bridge.status_code == 200 and "AstrBotPlugin" in bridge.text
            credentials = [
                (api, {}),
                ({"Authorization": f"Bearer {key}"}, {}),
                ({}, asset),
                ({"Authorization": f"Bearer {token}"}, {}),
            ]
            for headers, params in credentials:
                lookup = await m.client.get(
                    "/api/chat/file-approval", headers=headers, params=params
                )
                decision = await m.client.post(
                    url, headers=headers, params=params, json=body
                )
                assert lookup.status_code in (401, 403)
                assert decision.status_code in (401, 403)
            assert not item.answer.done() and not target.exists()
            approved = await m.client.post(
                url, headers=m.headers, json={"decision": "session"}
            )
            assert approved.status_code == 200
            await read_run_timeline(live, sid, run)
            grants = "/api/chat/file-grants"
            query = {"umo": umo}
            owned = await m.client.get(grants, headers=m.headers, params=query)
            revoke = grants + "/" + owned.json()["data"][0]["grant_id"]
            for headers, params in credentials:
                lookup = await m.client.get(
                    grants, headers=headers, params={**query, **params}
                )
                removal = await m.client.delete(
                    revoke, headers=headers, params={**query, **params}
                )
                assert lookup.status_code in (401, 403)
                assert removal.status_code in (401, 403)
            assert (
                await m.client.delete(revoke, headers=m.headers, params=query)
            ).status_code == 200
            return
        unauthorized = await m.client.post(
            url, headers={"Authorization": f"Bearer {m.user['token']}"}, json=body
        )
        assert unauthorized.status_code in (401, 403)
        if action == "once":
            second = hub.stream(hub.connect(owner))
            detail_url = "/api/chat/file-approval"
            for _ in range(2):
                page = await m.client.get(detail_url, headers=m.headers)
                assert page.status_code == 200, page.text
                assert page.json()["data"]["cards"] == [item.card]
            denied_lookup = await m.client.get(
                detail_url, headers={"Authorization": f"Bearer {m.user['token']}"}
            )
            assert denied_lookup.status_code == 403
            event = m.events[0]
            req = ProviderRequest()
            await inject_file_access_guidance(m.context, event, req)
            assert "astrbot_file_write_tool" not in (req.denied_tools or ())
            assert "one-time approval" in str(req.extra_user_content_parts)
            denied = ProviderRequest(denied_tools={"astrbot_file_write_tool"})
            await inject_file_access_guidance(m.context, event, denied)
            assert "astrbot_file_write_tool" in denied.denied_tools
            async with m.db.get_db() as db, db.begin():
                other = await db.get(DashboardAccount, m.foreign["account_id"])
                other.role = "admin"
            for credentials in [
                {"Authorization": f"Bearer {m.foreign['token']}"},
                {"Authorization": "ApiKey invalid"},
                {},
            ]:
                refused = await m.client.post(url, headers=credentials, json=body)
                assert refused.status_code in (401, 403), refused.text
                lookup = await m.client.get(detail_url, headers=credentials)
                assert (
                    lookup.status_code in (401, 403)
                    or lookup.json()["data"]["cards"] == []
                )
            forged = await m.client.post(
                url, headers=m.headers, json={**body, "content": "replacement"}
            )
            assert forged.status_code == 400
        assert not item.answer.done()
        if action != "timeout":
            assert item.card["expires_at"] == clock[0] + 1800
        if action == "archive":
            await m.db.update_platform_session(sid, archived=1)
            await m.db.update_platform_session(sid, archived=0)
        if action == "delete":
            await m.db.delete_platform_session(sid)
        if action == "account":
            for role in ("user", "admin"):
                async with m.db.get_db() as db, db.begin():
                    user = await db.get(DashboardAccount, m.admin["account_id"])
                    user.role = role
        if action == "transfer":
            for creator in (m.foreign["resource_owner"], owner):
                async with m.db.get_db() as db, db.begin():
                    session = (
                        await db.execute(
                            select(PlatformSession).where(
                                PlatformSession.session_id == sid
                            )
                        )
                    ).scalar_one()
                    session.creator = creator
        if action == "route":
            router = m.core.umop_config_router
            await router.update_route(umo, "replacement")
            await router.delete_route(umo)
        if action == "project":
            project = await m.db.create_chatui_project(owner, "temporary")
            await m.db.add_session_to_project(sid, project.project_id)
            await m.db.remove_session_from_project(sid)
        if action == "cancel_after_approval":
            publish = file_approval.Pending.publish

            async def cancel_at_approval(self):
                await publish(self)
                if (
                    self.card["decision"] == "once"
                    and self.card["execution"] == "not_started"
                ):
                    await m.service.stop_session(owner, sid)

            monkeypatch.setattr(file_approval.Pending, "publish", cancel_at_approval)
        if action == "worktree":
            await m.db.insert_preference_or_update(
                "chat_workspace", sid, "active_worktree", {"path": "changed"}
            )
            await m.db.remove_preference("chat_workspace", sid, "active_worktree")
        if action == "mode":
            fs_access.set_mode_for_umo(umo, fs_access.FileAccessMode.WORKSPACE)
            fs_access.clear_mode_for_umo(umo)
        if action == "roots":
            await fs_access.set_custom_roots(umo, [target.parent])
            await fs_access.set_custom_roots(umo, [])
        if action == "pause":
            async with m.db.get_db() as db, db.begin():
                user = await db.get(DashboardAccount, m.foreign["account_id"])
                user.username = "renamed"
            await asyncio.sleep(0.65)
            clock[0] += 1799
        if action == "stop":
            await m.service.stop_session(owner, sid)
            await wait_until(lambda: not registry.pending)
        if action == "deadline":
            clock[0] += 1800
        if action == "timeout":
            await wait_until(lambda: not registry.pending)
        if action == "changed":
            item.card["details"]["content"] = "changed after review"
        if action == "revoked":
            cfg["admins_id"] = []
        if action == "race":
            target.write_text("other", encoding="utf8")
        replies = await asyncio.gather(
            m.client.post(url, headers=m.headers, json=body),
            m.client.post(
                url,
                headers=m.headers,
                json={"decision": "deny"} if action == "opposite" else body,
            ),
        )
        assert sorted(r.status_code for r in replies) == (
            [200, 409]
            if action
            in {"once", "opposite", "deny", "pause", "budget", "cancel_after_approval"}
            else [409, 409]
        ), [r.text for r in replies]
        frames = await read_run_timeline(live, sid, run)
        cards = [frame["data"] for frame in frames if frame["type"] == "file_approval"]
        assert cards[0]["decision"] == "pending"
        if action == "opposite":
            approved = replies[0].status_code == 200
            assert cards[-1]["decision"] == ("once" if approved else "deny")
            assert target.exists() == approved
            assert not registry.pending
            return
        if action == "once":
            frames = await read_run_timeline(second, sid, run)
            await second.aclose()
            assert [f["data"] for f in frames if f["type"] == "file_approval"] == cards[
                1:
            ]
            nonce = item.card["request_id"]
            restored = await m.client.get(
                detail_url, headers=m.headers, params={"outstanding": nonce}
            )
            assert restored.json()["data"] == {
                "cards": [],
                "results": {nonce: {"decision": "once", "execution": "succeeded"}},
            }
            assert all(
                frame.payload["type"] != "file_approval"
                for frame in hub.rings[sid].frames
            )
        if action == "deny":
            assert len(provider.calls) == 3
            assert sum(c["decision"] == "pending" for c in cards) == 1
            assert "switch tools" in str(provider.calls[-1])
            assert not target.exists()
            run = await start_chat(m, sid, "Try again in this turn.")
            await wait_until(lambda: registry.pending)
            next_item = next(iter(registry.pending.values()))
            assert next_item.card["run_id"] == run
            approved = await m.client.post(
                "/api/chat/file-approval/" + next_item.card["request_id"],
                headers=m.headers,
                json={"decision": "once"},
            )
            assert approved.status_code == 200
            await read_run_timeline(live, sid, run)
            assert target.read_bytes() == b"reviewed"
            return
        if action not in ("stop", "delete", "cancel_after_approval"):
            assert len(provider.calls) == 2
        if action in ("deadline", "timeout"):
            assert cards[-1]["decision"] == "expired"
        if action == "budget":
            assert "execution timeout" in str(provider.calls[-1])
        if action in ("once", "pause"):
            assert target.read_bytes() == b"reviewed"
            assert cards[-1]["execution"] == "succeeded"
            assert "File written successfully" in str(provider.calls[-1])
        elif action == "race":
            assert target.read_bytes() == b"other"
        else:
            assert not target.exists()
        assert not registry.pending
    finally:
        await live.aclose()
