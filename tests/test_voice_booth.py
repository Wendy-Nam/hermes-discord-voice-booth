"""Unit tests for the zero-core-patch Hermes Discord Voice Booth plugin."""

from __future__ import annotations

import asyncio
import functools
import importlib.util
import sys
import types
import unittest
from pathlib import Path
from types import SimpleNamespace

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
PKG_NAME = "discord_voice_booth"
if PKG_NAME not in sys.modules:
    pkg_spec = importlib.util.spec_from_file_location(
        PKG_NAME,
        PLUGIN_ROOT / "__init__.py",
        submodule_search_locations=[str(PLUGIN_ROOT)],
    )
    assert pkg_spec is not None and pkg_spec.loader is not None
    pkg_mod = importlib.util.module_from_spec(pkg_spec)
    sys.modules[PKG_NAME] = pkg_mod
    pkg_spec.loader.exec_module(pkg_mod)

from discord_voice_booth import _wire_discord_voice_booth, register  # noqa: E402
from discord_voice_booth.booth import (  # noqa: E402
    VoiceBoothConfig,
    VoiceBoothController,
    load_booth_config,
    resolve_runner,
)
import discord_voice_booth.booth as booth_mod  # noqa: E402

GUILD_ID = 10001
VOICE_ROOM_A = 20001
VOICE_ROOM_B = 20002
HOME_TEXT_CH = 30001
ALLOWED_USER_ID = 40001
STRANGER_USER_ID = 40099
BOT_USER_ID = 90001


class _FakeVoiceClient:
    def __init__(self, channel):
        self.channel = channel
        self._connected = True

    def is_connected(self) -> bool:
        return self._connected


class _FakeAdapter:
    def __init__(self, runner, *, owner_profile: str = "default", auto_tts_default: bool = False):
        self.platform = "discord"
        self._owner_profile = owner_profile
        self._auto_tts_default = auto_tts_default
        self._auto_tts_enabled_chats: set[str] = set()
        self._auto_tts_disabled_chats: set[str] = set()
        self._voice_clients: dict[int, _FakeVoiceClient] = {}
        self._voice_text_channels: dict[int, int] = {}
        self._voice_sources: dict[int, dict] = {}
        self._voice_mode_getter = None
        self._on_voice_disconnect = None
        self._voice_input_callback = None
        self.join_calls: list[tuple[int, int | None]] = []
        self.leave_calls: list[int] = []
        self.discard_calls: list[int] = []

        # Mirror GatewayRunner wiring callbacks through closures/bound methods without setting _gateway_runner directly.
        def _closure_msg_handler(_event):
            return runner._touch()

        self._message_handler = _closure_msg_handler
        self._fatal_error_handler = runner._on_fatal

    def _is_allowed_user(self, user_id: str, **_kw) -> bool:
        return int(user_id) == ALLOWED_USER_ID

    async def join_voice_channel(self, channel, *, text_channel_id=None, **_kw) -> bool:
        self.join_calls.append((channel.id, text_channel_id))
        self._voice_clients[channel.guild.id] = _FakeVoiceClient(channel)
        if text_channel_id is not None:
            self._voice_text_channels[channel.guild.id] = text_channel_id
        return True

    async def leave_voice_channel(self, guild_id: int) -> None:
        self.leave_calls.append(guild_id)
        vc = self._voice_clients.pop(guild_id, None)
        if vc:
            vc._connected = False
        self._voice_text_channels.pop(guild_id, None)

    def discard_pending_voice_input(self, guild_id: int) -> None:
        self.discard_calls.append(guild_id)


class _FakeRunner:
    def __init__(self):
        self._voice_mode: dict[str, str] = {}
        self.applied: list[tuple[str, str, str]] = []
        self.voice_input_bound = 0

    def _touch(self):
        return None

    def _on_fatal(self, *_a):
        return None

    def _voice_key(self, platform, chat_id: str, profile=None) -> str:
        pname = getattr(platform, "value", str(platform))
        return f"{profile}:{pname}:{chat_id}" if profile else f"{pname}:{chat_id}"

    def _bind_voice_input_callback(self, adapter) -> None:
        self.voice_input_bound += 1
        adapter._voice_input_callback = functools.partial(self._handle_voice_channel_input, adapter=adapter)

    async def _handle_voice_channel_input(self, *_a, **_kw):
        return None

    def _handle_voice_timeout_cleanup(self, chat_id: str, *, adapter=None) -> None:
        key = self._voice_key("discord", chat_id, profile=getattr(adapter, "_owner_profile", None))
        self._apply_voice_mode(adapter, key, chat_id, "off")

    def _apply_voice_mode(self, adapter, voice_key: str, chat_id: str, mode: str) -> None:
        self._voice_mode[voice_key] = mode
        self.applied.append((voice_key, str(chat_id), mode))
        if mode == "off":
            adapter._auto_tts_enabled_chats.discard(str(chat_id))
            adapter._auto_tts_disabled_chats.add(str(chat_id))
        else:
            adapter._auto_tts_disabled_chats.discard(str(chat_id))
            adapter._auto_tts_enabled_chats.add(str(chat_id))


class _FakeClient:
    def __init__(self, guilds=()):
        self.user = SimpleNamespace(id=BOT_USER_ID, bot=True)
        self.guilds = list(guilds)
        self.listeners: list[tuple[str, object]] = []

    def add_listener(self, fn, name: str) -> None:
        self.listeners.append((name, fn))


def _make_channel(cid: int, guild, name: str, members=()):
    return SimpleNamespace(id=cid, guild=guild, name=name, members=list(members))


class DiscordVoiceBoothTests(unittest.TestCase):
    def test_resolve_runner_finds_runner_from_callbacks(self):
        runner = _FakeRunner()
        adapter = _FakeAdapter(runner)
        self.assertIs(resolve_runner(adapter), runner)

    def test_auto_follow_join_binds_voice_room_not_home_and_auto_leaves(self):
        async def scenario():
            runner = _FakeRunner()
            adapter = _FakeAdapter(runner)
            client = _FakeClient()
            cfg = VoiceBoothConfig(leave_delay_sec=0.0, join_on_startup=False)
            ctrl = VoiceBoothController(client, adapter, cfg)

            guild = SimpleNamespace(id=GUILD_ID, voice_channels=[])
            human = SimpleNamespace(id=ALLOWED_USER_ID, bot=False, guild=guild)
            room_a = _make_channel(VOICE_ROOM_A, guild, "voice-booth", members=[human])

            # 1. Allowed human joins voice room A
            await ctrl.handle_voice_state_update(
                human, SimpleNamespace(channel=None), SimpleNamespace(channel=room_a)
            )
            self.assertEqual(adapter.join_calls, [(VOICE_ROOM_A, VOICE_ROOM_A)])
            self.assertIn(str(VOICE_ROOM_A), adapter._auto_tts_enabled_chats)
            self.assertNotIn(str(HOME_TEXT_CH), adapter._auto_tts_enabled_chats)
            self.assertIsNotNone(adapter._voice_input_callback)

            # 2. Same user switches to voice room B -> turns A off, discards old input, turns B on
            room_a.members = []
            room_b = _make_channel(VOICE_ROOM_B, guild, "booth-2", members=[human])
            await ctrl.handle_voice_state_update(
                human, SimpleNamespace(channel=room_a), SimpleNamespace(channel=room_b)
            )
            self.assertEqual(adapter.join_calls[-1], (VOICE_ROOM_B, VOICE_ROOM_B))
            self.assertEqual(adapter.discard_calls, [GUILD_ID])
            self.assertIn(str(VOICE_ROOM_A), adapter._auto_tts_disabled_chats)
            self.assertIn(str(VOICE_ROOM_B), adapter._auto_tts_enabled_chats)

            # 3. User disconnects from voice room B -> turns B off and leaves VC
            room_b.members = []
            await ctrl.handle_voice_state_update(
                human, SimpleNamespace(channel=room_b), SimpleNamespace(channel=None)
            )
            self.assertEqual(adapter.leave_calls, [GUILD_ID])
            self.assertIn(str(VOICE_ROOM_B), adapter._auto_tts_disabled_chats)
            self.assertIsNone(adapter._voice_input_callback)

        asyncio.run(scenario())

    def test_ignores_unauthorized_user_bots_and_unlisted_channels(self):
        async def scenario():
            runner = _FakeRunner()
            adapter = _FakeAdapter(runner)
            client = _FakeClient()
            cfg = VoiceBoothConfig(channel_ids=frozenset({VOICE_ROOM_A}), leave_delay_sec=0.0, join_on_startup=False)
            ctrl = VoiceBoothController(client, adapter, cfg)

            guild = SimpleNamespace(id=GUILD_ID, voice_channels=[])
            stranger = SimpleNamespace(id=STRANGER_USER_ID, bot=False, guild=guild)
            other_bot = SimpleNamespace(id=88888, bot=True, guild=guild)
            allowed = SimpleNamespace(id=ALLOWED_USER_ID, bot=False, guild=guild)
            room_a = _make_channel(VOICE_ROOM_A, guild, "booth-1", members=[])
            room_b = _make_channel(VOICE_ROOM_B, guild, "other-room", members=[allowed])

            await ctrl.handle_voice_state_update(stranger, SimpleNamespace(channel=None), SimpleNamespace(channel=room_a))
            await ctrl.handle_voice_state_update(other_bot, SimpleNamespace(channel=None), SimpleNamespace(channel=room_a))
            await ctrl.handle_voice_state_update(allowed, SimpleNamespace(channel=None), SimpleNamespace(channel=room_b))
            self.assertEqual(adapter.join_calls, [])

        asyncio.run(scenario())

    def test_register_skips_secondary_profile_and_wires_default(self):
        registered = []
        ctx = types.SimpleNamespace(register_platform_handler=lambda plat, fn: registered.append((plat, fn)))
        register(ctx)
        self.assertEqual(len(registered), 1)
        plat, factory = registered[0]
        self.assertEqual(plat, "discord")

        runner = _FakeRunner()
        sec_adapter = _FakeAdapter(runner, owner_profile="creator")
        sec_client = _FakeClient()
        factory(sec_client, sec_adapter)
        self.assertEqual(sec_client.listeners, [])

        def_adapter = _FakeAdapter(runner, owner_profile="default")
        def_client = _FakeClient()
        factory(def_client, def_adapter)
        self.assertEqual(len(def_client.listeners), 1)
        self.assertEqual(def_client.listeners[0][0], "on_voice_state_update")

    def test_load_booth_config_reads_nested_settings_block(self):
        orig = booth_mod._read_plugin_yaml_entry
        booth_mod._read_plugin_yaml_entry = lambda: {
            "settings": {
                "channel_ids": [VOICE_ROOM_A],
                "tts_mode": "voice_only",
                "leave_delay_sec": 5.0,
            }
        }
        try:
            cfg = load_booth_config()
            self.assertEqual(cfg.channel_ids, frozenset({VOICE_ROOM_A}))
            self.assertEqual(cfg.tts_mode, "voice_only")
            self.assertEqual(cfg.leave_delay_sec, 5.0)
        finally:
            booth_mod._read_plugin_yaml_entry = orig

    def test_multi_guild_leave_keeps_voice_input_callback_until_all_guilds_leave(self):
        async def scenario():
            runner = _FakeRunner()
            adapter = _FakeAdapter(runner)
            client = _FakeClient()
            cfg = VoiceBoothConfig(leave_delay_sec=0.0, join_on_startup=False)
            ctrl = VoiceBoothController(client, adapter, cfg)

            g1 = SimpleNamespace(id=10001, voice_channels=[])
            g2 = SimpleNamespace(id=10002, voice_channels=[])
            h1 = SimpleNamespace(id=ALLOWED_USER_ID, bot=False, guild=g1)
            h2 = SimpleNamespace(id=ALLOWED_USER_ID, bot=False, guild=g2)
            r1 = _make_channel(VOICE_ROOM_A, g1, "booth-1", members=[h1])
            r2 = _make_channel(VOICE_ROOM_B, g2, "booth-2", members=[h2])

            await ctrl.handle_voice_state_update(h1, SimpleNamespace(channel=None), SimpleNamespace(channel=r1))
            await ctrl.handle_voice_state_update(h2, SimpleNamespace(channel=None), SimpleNamespace(channel=r2))
            self.assertIsNotNone(adapter._voice_input_callback)

            r1.members = []
            await ctrl.handle_voice_state_update(h1, SimpleNamespace(channel=r1), SimpleNamespace(channel=None))
            self.assertIsNotNone(adapter._voice_input_callback)

            r2.members = []
            await ctrl.handle_voice_state_update(h2, SimpleNamespace(channel=r2), SimpleNamespace(channel=None))
            self.assertIsNone(adapter._voice_input_callback)

        asyncio.run(scenario())

    def test_reconcile_on_startup_retries_until_runner_ready_and_caches_runner(self):
        async def scenario():
            runner = _FakeRunner()
            adapter = _FakeAdapter(runner)
            # Detach runner references initially
            saved_msg = adapter._message_handler
            saved_fatal = adapter._fatal_error_handler
            adapter._message_handler = lambda _e: None
            adapter._fatal_error_handler = None

            guild = SimpleNamespace(id=GUILD_ID, voice_channels=[])
            human = SimpleNamespace(id=ALLOWED_USER_ID, bot=False, guild=guild)
            room = _make_channel(VOICE_ROOM_A, guild, "booth-1", members=[human])
            guild.voice_channels = [room]
            client = _FakeClient(guilds=[guild])
            ctrl = VoiceBoothController(client, adapter, VoiceBoothConfig(join_on_startup=True))

            async def attach_later():
                await asyncio.sleep(0.02)
                adapter._message_handler = saved_msg
                adapter._fatal_error_handler = saved_fatal

            await asyncio.gather(
                ctrl.reconcile_on_startup(retry_attempts=6, retry_delay_sec=0.01),
                attach_later(),
            )
            self.assertEqual(adapter.join_calls, [(VOICE_ROOM_A, VOICE_ROOM_A)])
            self.assertIs(ctrl._runner_cache, runner)

        asyncio.run(scenario())

    def test_debounced_leave_cleans_task_dict_and_rewire_is_idempotent(self):
        async def scenario():
            runner = _FakeRunner()
            adapter = _FakeAdapter(runner)
            client = _FakeClient()
            cfg = VoiceBoothConfig(leave_delay_sec=0.01, join_on_startup=False)
            ctrl = VoiceBoothController(client, adapter, cfg)

            guild = SimpleNamespace(id=GUILD_ID, voice_channels=[])
            human = SimpleNamespace(id=ALLOWED_USER_ID, bot=False, guild=guild)
            room = _make_channel(VOICE_ROOM_A, guild, "booth-1", members=[human])

            await ctrl.handle_voice_state_update(human, SimpleNamespace(channel=None), SimpleNamespace(channel=room))
            room.members = []
            await ctrl.handle_voice_state_update(human, SimpleNamespace(channel=room), SimpleNamespace(channel=None))
            self.assertIn(GUILD_ID, ctrl._leave_tasks)
            await asyncio.sleep(0.05)
            self.assertNotIn(GUILD_ID, ctrl._leave_tasks)

            # Re-wiring same (client, adapter) must not add duplicate listeners
            _wire_discord_voice_booth(client, adapter)
            _wire_discord_voice_booth(client, adapter)
            self.assertEqual(len(client.listeners), 1)

        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()
