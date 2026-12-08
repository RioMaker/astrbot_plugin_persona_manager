
"""Migration checks against installed AstrBot, using only isolated fixture data."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest


def test_real_star_initializes_and_checks_session_policy(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTRBOT_ROOT", str(tmp_path))
    pytest.importorskip("astrbot")
    from astrbot.api.star import Context, Star
    from astrbot_plugin_persona_manager import main

    assert issubclass(main.PersonaManagerPlugin, Star)
    monkeypatch.setattr(main, "get_astrbot_data_path", lambda: str(tmp_path))
    context = object.__new__(Context)
    context.register_web_api = Mock()
    config = {
        "plugin_set": ["*"],
        "disabled_plugins": [],
        "provider_settings": {"enable": True},
        "platform_settings": {"id_blacklist": []},
    }
    context.get_config = lambda **_: config
    gate = SimpleNamespace(
        name=main.GATE_NAME, activated=True, star_cls=object()
    )
    context.get_all_stars = lambda: [gate]
    umo = "fake-platform:GroupMessage:123"
    event = SimpleNamespace(
        unified_msg_origin=umo, get_group_id=lambda: "123", plugins_name=None
    )

    async def run():
        try:
            from astrbot.core.star.session_llm_manager import SessionServiceManager
            from astrbot.core.star.session_plugin_manager import SessionPluginManager
        except ModuleNotFoundError:
            # 4.30 uses the effective configuration above.
            assert not await main.PersonaManagerPlugin._session_allows(
                SimpleNamespace(context=context), umo, "123",
                (main.GATE_NAME,), {"plugin_set": ["*"]}
            )
        else:
            # Set legacy preferences on this test process's isolated core store.
            await SessionServiceManager.set_llm_status_for_session(umo, True)
            assert await SessionPluginManager.is_plugin_enabled_for_session(
                umo, main.GATE_NAME
            )
        plugin = main.PersonaManagerPlugin(context, {})
        await plugin.initialize()
        try:
            assert context.register_web_api.call_count == 5
            assert await plugin._gate_allowed(event)
            config["platform_settings"]["id_blacklist"] = [123]
            assert not await plugin._gate_allowed(event)
            config["platform_settings"]["id_blacklist"] = [umo]
            assert not await plugin._gate_allowed(event)
            config["platform_settings"]["id_blacklist"] = []
            config["disabled_plugins"] = [main.PLUGIN_NAME]
            assert not await plugin._gate_allowed(event)
            config["disabled_plugins"] = []
            config["plugin_set"] = [main.PLUGIN_NAME]
            assert not await plugin._gate_allowed(event)
            config["plugin_set"] = ["*", main.PLUGIN_NAME]
            assert not await plugin._gate_allowed(event)
            config["plugin_set"] = ["*"]
            assert not await main.PersonaManagerPlugin._session_allows(
                SimpleNamespace(context=context), umo, "123", (main.GATE_NAME,),
                {**config, "provider_settings": {"enable": "true"}}
            )
            config["provider_settings"]["enable"] = False
            assert not await plugin._gate_allowed(event)
            config["provider_settings"]["enable"] = True
            if "SessionServiceManager" in locals():
                await SessionServiceManager.set_llm_status_for_session(umo, False)
                assert not await plugin._gate_allowed(event)
        finally:
            await plugin.terminate()

    asyncio.run(run())


def test_real_native_history_revision_reset(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTRBOT_ROOT", str(tmp_path))
    pytest.importorskip("astrbot")
    live = pytest.importorskip(
        "astrbot.core.astr_agent_runtime.history",
        reason="Only AstrBot 4.30 has a revision-bound conversation writer",
    )
    from astrbot.api.provider import ProviderRequest
    from astrbot.core.conversation_mgr import ConversationManager
    from astrbot.core.db.conversation import ConversationConflictError
    from astrbot.core.db.sqlite import SQLiteDatabase
    from astrbot_plugin_persona_manager.dream_context import DreamContext
    from astrbot_plugin_persona_manager.storage import Store

    umo, persona = "fake-platform:GroupMessage:123", "test-persona"
    old = [{"role": "user", "content": "history from before the dream"}]
    fresh = {"role": "user", "content": "new turn after the dream"}
    extras = {}
    event = SimpleNamespace(
        unified_msg_origin=umo,
        set_extra=extras.__setitem__,
        get_extra=extras.get,
    )
    path = tmp_path / "persona.sqlite3"
    store = Store(path)

    async def db(method, *args):
        return getattr(store, method)(*args)

    async def run():
        nonlocal store
        sqlite = SQLiteDatabase(str(tmp_path / "core.sqlite3"))
        await sqlite.initialize()
        manager = ConversationManager(sqlite)
        dream = DreamContext(
            SimpleNamespace(db=db, context=SimpleNamespace(conversation_manager=manager))
        )
        cid = await manager.new_conversation(umo, platform_id="fake-platform")
        await manager.update_conversation(umo, cid, history=old)
        conversation = await manager.get_conversation(umo, cid)
        stale_writer = await manager.create_event_writer(
            cid, unified_msg_origin=umo, expected_revision=conversation.revision
        )
        stale = ProviderRequest(conversation=conversation, contexts=list(old))
        await dream.prepare(event, stale, persona)
        store.set_meta("dream_context:" + persona, 1)
        await dream.discard_stale(event)
        assert stale.conversation is None
        assert not await live.save_agent_history(
            req=stale, llm_response=None, all_messages=[], runner_stats=None,
            commit=None,
        )
        req = ProviderRequest(conversation=conversation, contexts=list(old))
        writer = await manager.create_event_writer(
            cid, unified_msg_origin=umo, expected_revision=conversation.revision
        )
        await dream.prepare(event, req, persona)
        assert not req.contexts
        key = dream.applied_key(persona, umo, cid)
        await dream.discard_stale(event)
        assert store.get_meta(key, 0) == 0
        assert json.loads((await manager.get_conversation(umo, cid)).history) == old
        live.ConversationHistoryObserver(writer, req)("plugin")
        await writer.start_turn({"kind": "test", "umo": umo})
        await writer.save_history([fresh])
        await dream.discard_stale(event)
        assert store.get_meta(key, 0) == 1
        await writer.finish_turn("completed")
        with pytest.raises(ConversationConflictError):
            await stale_writer.save_history(
                [*old, {"role": "assistant", "content": "obsolete delayed response"}]
            )
        assert json.loads((await manager.get_conversation(umo, cid)).history) == [fresh]
        # Reconstruct the plugin store explicitly, as on reload.
        store = Store(path)
        req = ProviderRequest(
            conversation=await manager.get_conversation(umo, cid), contexts=[fresh]
        )
        await dream.prepare(event, req, persona)
        assert req.contexts == [fresh]
        await sqlite.engine.dispose()

    asyncio.run(run())
