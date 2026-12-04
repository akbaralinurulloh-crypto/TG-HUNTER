"""Agentlar ofisi ulanishi: ruxsat, holat va tasdiqsiz jonli amal bajarilmasligi."""
from datetime import datetime, timezone

import pytest
from aiohttp.test_utils import TestClient, TestServer

from app.bot_admin import AdminContext, is_dry_run, is_paused
from app.db.repository import NormalizedUnit
from app.health import start_health_server, server_port
from app.office import Office, OfficeLink, office_settings
from tests.fakes import FakeLLM

TOKEN = "sinov-" + "x" * 30
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def make_office(repo, calls):
    async def status():
        return "Agent ishlayapti."

    async def publish(unit_id):
        calls.append(("publish", unit_id))
        return "joylandi"

    async def recheck():
        calls.append(("recheck",))
        return "qayta tekshirildi"

    ctx = AdminContext(repo, ["@manba"], "@kanal", status, llm=FakeLLM(), publish_fn=publish, recheck_fn=recheck)
    return Office(ctx, dry_run_default=True, sources=lambda: ["Manba kanal"])


async def add_post(repo, message_id=1):
    unit, _ = await repo.add_unit(NormalizedUnit(-100, "Manba kanal", [message_id], None, "maxfiy matn", ["photo"], datetime.now(timezone.utc)))
    return unit


def test_settings():
    assert office_settings("", "", None, {}) is None
    local = office_settings(TOKEN, "", None, {})
    assert (local.host, local.port, local.shared) == ("127.0.0.1", 8772, False)
    cloud = office_settings(TOKEN, "", None, {"PORT": "10000"})
    assert (cloud.port, cloud.shared) == (10000, True)
    railway = office_settings(TOKEN, "", None, {"RAILWAY_ENVIRONMENT_ID": "x"})
    assert (railway.host, railway.port, railway.shared) == ("0.0.0.0", 8772, False)
    with pytest.raises(ValueError):
        office_settings("qisqa", "", None, {})


async def test_status_counts_real_posts_without_their_text(repo):
    unit = await add_post(repo)
    await repo.record_decision(unit.id, "rejected", "low_score", score=4.2)
    await add_post(repo, 2)
    status = await make_office(repo, []).status()
    assert status["today"] == {"rejected": 1, "received": 1}
    assert status["pending"] == 1 and status["history"][-1]["rejected"] == 1
    assert status["reasons"] == [{"name": "past ball", "count": 1}]
    assert {e["state"] for e in status["events"]} == {"rejected", "received"}
    assert status["dry_run"] is True and status["sources"] == ["Manba kanal"]
    assert "maxfiy matn" not in str(status)


async def test_actions_that_reach_the_channel_need_confirmation(repo):
    calls = []
    office = make_office(repo, calls)
    for text in ("/dryrun off", "jonli rejim", "joyla 5", "shuni joyla 5"):
        answer = await office.chat(text)
        assert answer["needs_confirm"], text
    assert calls == [] and await is_dry_run(repo, True)

    assert not (await office.chat("/dryrun off", confirmed=True))["needs_confirm"]
    assert not await is_dry_run(repo, True)
    assert not (await office.chat("/pause"))["needs_confirm"] and await is_paused(repo)
    assert (await office.chat("/resume"))["needs_confirm"] and await is_paused(repo)
    assert (await office.chat("/recheck"))["needs_confirm"] and calls == []
    assert (await office.chat("/dryrun on"))["needs_confirm"] is False
    assert (await office.chat("/resume"))["needs_confirm"] is False and not await is_paused(repo)
    assert (await office.chat("joyla 5", confirmed=True))["reply"] == "joylandi"
    assert calls == [("publish", 5)]


async def test_http_requires_token_and_a_started_agent(repo):
    link = OfficeLink(TOKEN)
    runner = await start_health_server(0, host="127.0.0.1", register=link.register)
    try:
        import aiohttp

        base = f"http://127.0.0.1:{server_port(runner)}"
        async with aiohttp.ClientSession() as http:
            async with http.get(f"{base}/health") as response:
                assert response.status == 200
            async with http.get(f"{base}/office/v1/status") as response:
                assert response.status == 401
            async with http.get(f"{base}/office/v1/status", headers=AUTH) as response:
                assert response.status == 503
            link.office = make_office(repo, [])
            async with http.post(f"{base}/office/v1/chat", headers=AUTH, json={"text": "salom do'stim"}) as response:
                assert "fake-response" in (await response.json())["reply"]
            async with http.post(f"{base}/office/v1/chat", headers=AUTH, json=["x"]) as response:
                assert response.status == 400
    finally:
        await runner.cleanup()
