from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio

from axitools.api.server import build_app, generate_app_key, hash_app_key
from axitools.panels.model import PanelError
from axitools.panels.service import PanelService
from tests.test_api_server import FakeBot, _auth

G = 123
AUTH = _auth()


@pytest.fixture(autouse=True)
def _allow_global_token(monkeypatch):
    monkeypatch.setenv("AXITOOLS_ALLOW_GLOBAL_TOKEN", "1")


@pytest.fixture
def bot(tmp_path):
    return FakeBot(tmp_path)


@pytest.fixture
def fake_service(bot):
    svc = MagicMock(spec=PanelService)
    for name in ("list", "get", "upsert", "import_message", "delete", "repost",
                 "schedule_set", "run_add", "run_update", "run_remove"):
        setattr(svc, name, AsyncMock(return_value={}))
    bot.panel_service = svc
    return svc


@pytest_asyncio.fixture
async def client(aiohttp_client, bot):
    return await aiohttp_client(build_app(bot, token="test-token"))


@pytest.mark.asyncio
async def test_put_maps_to_upsert(client, fake_service):
    fake_service.upsert.return_value = {"name": "rules", "channel_id": 5, "created": False}
    body = {"content": "x", "channel_id": "5"}
    r = await client.put(f"/guilds/{G}/panels/rules", json=body, headers=AUTH)
    assert r.status == 200
    assert (await r.json())["channel_id"] == "5"
    fake_service.upsert.assert_awaited_once_with(G, "rules", body)


@pytest.mark.asyncio
async def test_put_created_is_201(client, fake_service):
    fake_service.upsert.return_value = {"name": "rules", "created": True}
    r = await client.put(f"/guilds/{G}/panels/rules", json={"content": "x"}, headers=AUTH)
    assert r.status == 201


@pytest.mark.asyncio
async def test_list_and_get(client, fake_service):
    fake_service.list.return_value = [{"name": "a", "message_id": 9}]
    fake_service.get.return_value = {"name": "a"}
    r = await client.get(f"/guilds/{G}/panels", headers=AUTH)
    assert await r.json() == [{"name": "a", "message_id": "9"}]
    r = await client.get(f"/guilds/{G}/panels/a", headers=AUTH)
    assert r.status == 200
    fake_service.get.assert_awaited_once_with(G, "a")


@pytest.mark.asyncio
async def test_panel_error_maps_status_and_extra(client, fake_service):
    fake_service.upsert.side_effect = PanelError("message was deleted; saved, use repost", 409, saved=True)
    r = await client.put(f"/guilds/{G}/panels/rules", json={"content": "x"}, headers=AUTH)
    assert r.status == 409
    assert await r.json() == {"error": "message was deleted; saved, use repost", "saved": True}


@pytest.mark.asyncio
async def test_bad_name_400(client, fake_service):
    r = await client.get(f"/guilds/{G}/panels/Bad!Name", headers=AUTH)
    assert r.status == 400
    fake_service.get.assert_not_awaited()


@pytest.mark.asyncio
async def test_invalid_json_body_400(client, fake_service):
    r = await client.put(f"/guilds/{G}/panels/rules", data="{nope", headers=AUTH)
    assert r.status == 400
    assert "error" in await r.json()


@pytest.mark.asyncio
async def test_delete_keep_message_query(client, fake_service):
    await client.delete(f"/guilds/{G}/panels/rules?keep_message=1", headers=AUTH)
    fake_service.delete.assert_awaited_with(G, "rules", keep_message=True)
    await client.delete(f"/guilds/{G}/panels/rules", headers=AUTH)
    fake_service.delete.assert_awaited_with(G, "rules", keep_message=False)


@pytest.mark.asyncio
async def test_import_forwards_ints(client, fake_service):
    fake_service.import_message.return_value = {"name": "rules", "created": True}
    r = await client.post(
        f"/guilds/{G}/panels/rules/import",
        json={"channel_id": "11", "message_id": 22, "target_channel_id": "33"}, headers=AUTH)
    assert r.status == 201
    fake_service.import_message.assert_awaited_once_with(
        G, "rules", message_link=None, channel_id=11, message_id=22, target_channel_id=33)
    link = "https://discord.com/channels/1/2/3"
    await client.post(f"/guilds/{G}/panels/rules/import", json={"message_link": link}, headers=AUTH)
    assert fake_service.import_message.await_args.kwargs["message_link"] == link
    r = await client.post(f"/guilds/{G}/panels/rules/import",
                          json={"channel_id": "abc", "message_id": 1}, headers=AUTH)
    assert r.status == 400


@pytest.mark.asyncio
async def test_repost_and_schedule(client, fake_service):
    r = await client.post(f"/guilds/{G}/panels/rules/repost", headers=AUTH)
    assert r.status == 200
    fake_service.repost.assert_awaited_once_with(G, "rules")
    fake_service.schedule_set.return_value = {"created": True}
    body = {"timezone": "UTC"}
    r = await client.put(f"/guilds/{G}/panels/rules/schedule", json=body, headers=AUTH)
    assert r.status == 201
    fake_service.schedule_set.assert_awaited_once_with(G, "rules", body)


@pytest.mark.asyncio
async def test_runs_routes(client, fake_service):
    r = await client.post(f"/guilds/{G}/panels/rules/runs", json={"at": "x"}, headers=AUTH)
    assert r.status == 201
    fake_service.run_add.assert_awaited_once_with(G, "rules", {"at": "x"})
    r = await client.patch(f"/guilds/{G}/panels/rules/runs/r1", json={"at": "y"}, headers=AUTH)
    assert r.status == 200
    fake_service.run_update.assert_awaited_once_with(G, "rules", "r1", {"at": "y"})
    r = await client.delete(f"/guilds/{G}/panels/rules/runs/r1", headers=AUTH)
    assert r.status == 200
    fake_service.run_remove.assert_awaited_once_with(G, "rules", "r1")


@pytest.mark.asyncio
async def test_other_guild_key_forbidden(client, bot, fake_service):
    key = generate_app_key()
    bot.storage.add_app_key(999, hash_app_key(key), created_by=1)
    r = await client.get(f"/guilds/{G}/panels", headers={"Authorization": f"Bearer {key}"})
    assert r.status == 403
    fake_service.list.assert_not_awaited()
