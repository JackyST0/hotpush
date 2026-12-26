"""WxPusher 的 HTTP 请求、配置读写、推送及失败路径均在本地模拟。"""
import json
from unittest.mock import patch

import httpx
import pytest

from app.config import settings
from app.models.schemas import HotItem, PushChannel, PushMessage
from app.services.config_service import config_service
from app.services.database import Database
from app.services.push_service import PushService, WxPusher, push_service


@pytest.fixture
def pusher():
    pusher = WxPusher()
    pusher.set_config({"spt": "SPT_example"})
    return pusher


@pytest.fixture
def message():
    return PushMessage(
        title="private title", source="combined", content="private content", ai_summary="private summary",
        items=[
            HotItem(id=str(i), title=f"Item {i}\n" + "字" * 90, url="https://example.org/", source="local")
            for i in range(6)
        ],
    )


async def test_broadcast_skips_unconfigured_and_disabled_channels(message, monkeypatch):
    monkeypatch.setattr(settings, "wxpusher_spt", "SPT_env")
    service = PushService()
    registered = service.pushers[PushChannel.WXPUSHER]
    assert isinstance(registered, WxPusher)
    # 只运行本渠道的模拟测试，绝不触发其他已配置的推送。
    service.pushers = {PushChannel.WXPUSHER: registered}
    with patch("httpx.AsyncClient.post") as post:
        for config in ({}, {"spt": "invalid"}, {"use_env": False}):
            registered.set_config(config)
            assert await service.push_to_all(message) == {}
            assert not await registered.push(message)
        post.assert_not_called()

        registered.set_config({"use_env": True})
        post.return_value = httpx.Response(200, json={"code": 1000, "data": [{"code": 1000}]})
        assert await service.push_to_all(message) == {"wxpusher": True}
        post.assert_awaited_once()


async def test_update_payload_is_bounded_and_opt_in(pusher, message):
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json={"code": 1000, "data": [{"code": 1000}]})

    factory = httpx.AsyncClient
    with patch("app.services.push_service.httpx.AsyncClient") as client:
        client.side_effect = lambda **kwargs: factory(transport=httpx.MockTransport(respond), **kwargs)
        assert await pusher.push(message)
        client.assert_called_once_with(timeout=10, follow_redirects=False)
        assert len(requests) == 1
        assert requests[0].method == "POST"
        assert str(requests[0].url) == "https://wxpusher.zjiecode.com/api/send/message/simple-push"
        assert json.loads(requests[0].content) == {
            "spt": "SPT_example", "contentType": 1, "content": "HotPush 热榜更新 · 本次 6 条"
        }

        pusher.set_config({"spt": "SPT_example", "include_titles": True})
        message.source = "digest"
        assert await pusher.push(message)
        text = json.loads(requests[1].content)["content"]
        heading, *titles = text.splitlines()
        assert heading == "HotPush 热榜摘要 · 本次 6 条"
        assert len(titles) == 5 and all(len(line) == 80 and line.endswith("…") for line in titles)
        assert "private" not in text and "example.org" not in text

        message.items = []
        message.source = "ai_digest"
        assert await pusher.push(message)
        assert json.loads(requests[2].content)["content"] == "HotPush 热榜摘要已生成"


@pytest.mark.parametrize("response", [
    httpx.Response(307, headers={"Location": "https://example.org/"}),
    httpx.Response(503),
    httpx.Response(200, text="SPT_example"),
    httpx.Response(200, json=[]),
    httpx.Response(200, json={"code": 1001, "msg": "SPT_example", "data": [{"code": 1000}]}),
    httpx.Response(200, json={"code": 1000, "success": False, "data": [{"code": 1000}]}),
    httpx.Response(200, json={"code": 1000}),
    httpx.Response(200, json={"code": 1000, "data": []}),
    httpx.Response(200, json={"code": 1000, "data": [{"code": 1000}] * 2}),
    httpx.Response(200, json={"code": 1000, "data": [{"code": 1001}]}),
    httpx.Response(200, json={"code": 1000, "data": [{"code": 1000, "success": False}]}),
    httpx.ReadTimeout("SPT_example"),
])
async def test_failure_does_not_log_sensitive_data(pusher, message, response):
    with patch("httpx.AsyncClient.post", side_effect=[response]) as post, \
            patch("app.services.push_service.logger") as logger:
        assert not await pusher.push(message)
        post.assert_awaited_once()
        assert "SPT_example" not in str(logger.mock_calls)


async def test_config_api(client, admin_token, user_token, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "wxpusher_spt", "SPT_environment")
    monkeypatch.setattr("app.services.config_service.db", Database(f"sqlite:///{tmp_path}/config.db"))
    monkeypatch.setattr(push_service, "pushers", {PushChannel.WXPUSHER: WxPusher()})
    push_service.refresh_config()
    admin = {"Authorization": f"Bearer {admin_token}"}
    user = {"Authorization": f"Bearer {user_token}"}
    url = "/api/config/push/wxpusher"

    async def save(values, enabled=True, headers=admin):
        return await client.put(url, headers=headers, json={"enabled": enabled, "config": values})

    result = await client.get(url, headers=user)
    assert result.json()["config"] == {"spt_configured": True, "include_titles": False}
    assert (await save({"spt": "SPT_other"}, headers=user)).status_code == 403
    for invalid in ("", "SPT_", "wrong", "SPT_invalid suffix", ["SPT_test"], 5, None):
        assert (await save({"spt": invalid})).status_code == 400

    # 禁用后不能绕过数据库回退到环境变量；重新启用时应使用轮换后的值。
    assert (await save(result.json()["config"], enabled=False)).status_code == 200
    assert PushChannel.WXPUSHER not in push_service.get_configured_channels()
    monkeypatch.setattr(settings, "wxpusher_spt", "SPT_rotated")

    async def check_test(expected):
        success = httpx.Response(200, json={"code": 1000, "data": [{"code": 1000}]})
        with patch("httpx.AsyncClient.post", return_value=success) as post:
            result = await client.request("POST", url + "/test", headers=admin)
            assert result.json()["success"] is True
            assert post.await_args.kwargs["json"] == {
                "spt": expected, "contentType": 1, "content": "HotPush 测试推送"
            }

    assert (await save(result.json()["config"])).status_code == 200
    channels = (await client.get("/api/push/channels", headers=admin)).json()["channels"]
    assert {"id": "wxpusher", "name": "WxPusher", "configured": True} in channels
    await check_test("SPT_rotated")
    assert (await save({"spt": "SPT_x", "include_titles": True})).status_code == 200
    result = await client.get("/api/config/push", headers=user)
    row = next(c for c in result.json()["channels"] if c["id"] == "wxpusher")
    assert row["config"] == {"spt_configured": True, "include_titles": True}
    detail = await client.get(url, headers=user)
    assert detail.json()["config"] == row["config"]
    assert "SPT_x" not in detail.text and "SPT_x" not in result.text
    assert (await save({**row["config"], "spt": ""})).status_code == 200
    await check_test("SPT_x")


async def test_channel_detail_requires_canonical_id(client, user_token):
    headers = {"Authorization": f"Bearer {user_token}"}
    with patch.object(config_service, "get_push_channel_config") as read:
        response = await client.get("/api/config/push/WxPusher", headers=headers)
        assert response.status_code == 404
        read.assert_not_called()


async def test_channel_detail_requires_matching_record(client, user_token):
    headers = {"Authorization": f"Bearer {user_token}"}
    row = {"id": "wxpusher", "config": {"spt": "SPT_example"}}
    with patch.object(config_service, "get_push_channel_config", return_value=row):
        response = await client.get("/api/config/push/telegram", headers=headers)
        assert response.status_code == 404
        assert "SPT_example" not in response.text


async def test_channel_detail_preserves_existing_channels(client, user_token):
    headers = {"Authorization": f"Bearer {user_token}"}
    row = {"id": "telegram", "config": {"bot_token": "example_api_token", "chat_id": "123"}}
    with patch.object(config_service, "get_push_channel_config", return_value=row):
        response = await client.get("/api/config/push/telegram", headers=headers)
        assert response.status_code == 200
        assert response.json()["config"] == {"bot_token": "exampl...oken", "chat_id": "123"}


@pytest.mark.parametrize("url", ["/api/push/test?channel=wxpusher", "/api/config/push/wxpusher/test"])
async def test_personal_test_requires_admin(client, user_token, url):
    with patch.object(push_service, "push_to_channel") as send:
        assert (await client.post(url)).status_code == 401
        response = await client.post(url, headers={"Authorization": f"Bearer {user_token}"})
        assert response.status_code == 403
        send.assert_not_awaited()


async def test_admin_can_use_generic_personal_test(client, admin_token):
    with patch.object(push_service, "push_to_channel", return_value=True) as send:
        response = await client.post("/api/push/test?channel=wxpusher", headers={"Authorization": f"Bearer {admin_token}"})
        assert response.json() == {"success": True, "channel": "wxpusher"}
        send.assert_awaited_once()
        assert send.await_args.args[0] == PushChannel.WXPUSHER


async def test_existing_generic_channel_permissions_are_unchanged(client, user_token):
    with patch.object(push_service, "push_to_channel", return_value=True) as send:
        response = await client.post("/api/push/test?channel=telegram", headers={"Authorization": f"Bearer {user_token}"})
        assert response.json() == {"success": True, "channel": "telegram"}
        send.assert_awaited_once()
        assert send.await_args.args[0] == PushChannel.TELEGRAM
