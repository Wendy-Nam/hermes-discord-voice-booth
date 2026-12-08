"""Core auto-follow & scoped voice-room TTS controller for Hermes v0.23+."""

from __future__ import annotations

import asyncio
from collections import deque
import functools
import logging
import os
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

logger = logging.getLogger("hermes.plugins.discord_voice_booth")


def _parse_int_set(raw: Any) -> frozenset[int]:
    if isinstance(raw, (list, tuple, set, frozenset)):
        vals = raw
    elif isinstance(raw, str):
        vals = [x.strip() for x in raw.split(",") if x.strip()]
    else:
        return frozenset()
    out: set[int] = set()
    for item in vals:
        try:
            out.add(int(str(item).strip()))
        except ValueError:
            continue
    return frozenset(out)


def _parse_str_set(raw: Any, default: frozenset[str]) -> frozenset[str]:
    if raw is None:
        return default
    if isinstance(raw, (list, tuple, set, frozenset)):
        vals = [str(x).strip() for x in raw if str(x).strip()]
    elif isinstance(raw, str):
        vals = [x.strip() for x in raw.split(",") if x.strip()]
    else:
        return default
    if "*" in vals or "all" in [v.lower() for v in vals]:
        return frozenset()
    return frozenset(vals)


def _parse_bool(raw: Any, default: bool) -> bool:
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    return str(raw).strip().lower() not in {"0", "false", "no", "off", ""}


# Note: Audio playback uses Hermes Agent's configured `tts.*` settings in config.yaml.
# Recommended free Korean/multilingual default: tts.provider="edge",
# tts.edge.voice="ko-KR-HyunsuMultilingualNeural", tts.edge.speed=1.3.
@dataclass(frozen=True)
class VoiceBoothConfig:
    enabled: bool = True
    channel_ids: frozenset[int] = field(default_factory=frozenset)
    allowed_profiles: frozenset[str] = field(default_factory=lambda: frozenset({"default", ""}))
    tts_mode: str = "all"
    leave_delay_sec: float = 2.0
    join_on_startup: bool = True


def _read_plugin_yaml_entry() -> dict[str, Any]:
    try:
        from hermes_cli.config import load_config_readonly

        cfg = load_config_readonly() or {}
        entries = ((cfg.get("plugins") or {}).get("entries") or {})
        entry = entries.get("discord-voice-booth")
        return entry if isinstance(entry, dict) else {}
    except Exception:
        return {}


def load_booth_config(adapter: Any = None) -> VoiceBoothConfig:
    """Resolve config from env vars -> settings -> plugin entry -> adapter.config.extra."""
    entry = _read_plugin_yaml_entry()
    entry_settings = entry.get("settings") if isinstance(entry.get("settings"), dict) else {}
    extra = getattr(getattr(adapter, "config", None), "extra", None)
    extra_booth = extra.get("voice_booth") if isinstance(extra, dict) and isinstance(extra.get("voice_booth"), dict) else {}

    def pick(env_key: str, key: str, default: Any = None) -> Any:
        if env_key in os.environ:
            return os.environ[env_key]
        if key in entry_settings:
            return entry_settings[key]
        if key in entry:
            return entry[key]
        if key in extra_booth:
            return extra_booth[key]
        return default

    enabled = _parse_bool(pick("HERMES_VOICE_BOOTH_ENABLED", "enabled", True), True)
    channel_ids = _parse_int_set(pick("HERMES_VOICE_BOOTH_CHANNEL_IDS", "channel_ids", None))
    allowed_profiles = _parse_str_set(
        pick("HERMES_VOICE_BOOTH_PROFILES", "profiles", None),
        frozenset({"default", ""}),
    )
    tts_mode = str(pick("HERMES_VOICE_BOOTH_TTS_MODE", "tts_mode", "all") or "all").strip().lower()
    if tts_mode not in {"all", "voice_only"}:
        tts_mode = "all"
    try:
        leave_delay = max(0.0, float(pick("HERMES_VOICE_BOOTH_LEAVE_DELAY", "leave_delay_sec", 2.0)))
    except (TypeError, ValueError):
        leave_delay = 2.0
    join_on_startup = _parse_bool(pick("HERMES_VOICE_BOOTH_JOIN_ON_STARTUP", "join_on_startup", True), True)

    return VoiceBoothConfig(
        enabled=enabled,
        channel_ids=channel_ids,
        allowed_profiles=allowed_profiles,
        tts_mode=tts_mode,
        leave_delay_sec=leave_delay,
        join_on_startup=join_on_startup,
    )


def _is_voice_runner(obj: Any) -> bool:
    return (
        obj is not None
        and callable(getattr(obj, "_apply_voice_mode", None))
        and callable(getattr(obj, "_bind_voice_input_callback", None))
    )


def resolve_runner(adapter: Any) -> Optional[Any]:
    """Locate the live GatewayRunner from adapter handler callbacks without patching core."""
    direct = getattr(adapter, "_gateway_runner", None)
    if _is_voice_runner(direct):
        return direct

    queue: deque[tuple[Any, int]] = deque()
    for attr in (
        "_fatal_error_handler",
        "_message_handler",
        "_busy_session_handler",
        "_platform_event_handler",
    ):
        cb = getattr(adapter, attr, None)
        if cb is not None:
            queue.append((cb, 0))

    seen: set[int] = set()
    while queue:
        obj, depth = queue.popleft()
        if obj is None or id(obj) in seen or depth > 3:
            continue
        seen.add(id(obj))
        if _is_voice_runner(obj):
            return obj

        if isinstance(obj, functools.partial):
            queue.append((obj.func, depth + 1))
            continue

        bound_self = getattr(obj, "__self__", None)
        if bound_self is not None:
            if _is_voice_runner(bound_self):
                return bound_self
            queue.append((bound_self, depth + 1))

        closure = getattr(obj, "__closure__", None)
        if closure:
            for cell in closure:
                try:
                    val = cell.cell_contents
                except ValueError:
                    continue
                if _is_voice_runner(val) or callable(val):
                    queue.append((val, depth + 1))
    return None


def _discord_platform() -> Any:
    try:
        from gateway.config import Platform

        return Platform.DISCORD
    except Exception:
        return "discord"


class VoiceBoothController:
    """Manages auto-follow join, scoped voice-room TTS state, and empty-room leave."""

    def __init__(self, native_client: Any, adapter: Any, config: Optional[VoiceBoothConfig] = None) -> None:
        self.client = native_client
        self.adapter = adapter
        self.config = config or load_booth_config(adapter)
        self._guild_locks: dict[int, asyncio.Lock] = {}
        self._leave_tasks: dict[int, asyncio.Task[Any]] = {}
        self._runner_cache: Optional[Any] = None

    def _get_runner(self) -> Optional[Any]:
        if _is_voice_runner(self._runner_cache):
            return self._runner_cache
        runner = resolve_runner(self.adapter)
        if _is_voice_runner(runner):
            self._runner_cache = runner
            return runner
        return None

    def _clear_voice_input_if_idle(self) -> None:
        if not hasattr(self.adapter, "_voice_input_callback"):
            return
        vc_map = getattr(self.adapter, "_voice_clients", None)
        if isinstance(vc_map, dict) and any(
            getattr(vc, "is_connected", lambda: True)() for vc in vc_map.values() if vc is not None
        ):
            return
        self.adapter._voice_input_callback = None

    def _lock_for(self, guild_id: int) -> asyncio.Lock:
        return self._guild_locks.setdefault(guild_id, asyncio.Lock())

    def _cancel_pending_leave(self, guild_id: int) -> None:
        task = self._leave_tasks.pop(guild_id, None)
        if task is not None and not task.done():
            task.cancel()

    def _channel_allowed(self, channel_id: int) -> bool:
        return not self.config.channel_ids or channel_id in self.config.channel_ids

    def _member_allowed(self, member: Any, guild: Any) -> bool:
        if member is None or getattr(member, "bot", False):
            return False
        bot_user = getattr(self.client, "user", None)
        if bot_user is not None and getattr(member, "id", None) == getattr(bot_user, "id", None):
            return False
        checker: Optional[Callable[..., bool]] = getattr(self.adapter, "_is_allowed_user", None)
        if not callable(checker):
            return False
        try:
            return bool(checker(str(member.id), guild=guild, is_dm=False))
        except Exception as exc:
            logger.debug("[discord-voice-booth] Allowlist check failed for %s: %s", getattr(member, "id", "?"), exc)
            return False

    def _has_allowed_human(self, channel: Any, guild: Any) -> bool:
        for m in getattr(channel, "members", None) or ():
            if self._member_allowed(m, guild):
                return True
        return False

    def _voice_key_for_chat(self, runner: Any, chat_id: str) -> str:
        platform = getattr(self.adapter, "platform", None) or _discord_platform()
        profile = getattr(self.adapter, "_owner_profile", None)
        fn = getattr(runner, "_voice_key", None)
        if callable(fn):
            try:
                return fn(platform, str(chat_id), profile=profile)
            except TypeError:
                return fn(platform, str(chat_id))
        pname = getattr(platform, "value", str(platform))
        return f"{profile}:{pname}:{chat_id}" if profile else f"{pname}:{chat_id}"

    def _set_room_tts(self, runner: Optional[Any], chat_id: int, mode: str) -> None:
        if runner is None:
            return
        key = self._voice_key_for_chat(runner, str(chat_id))
        runner._apply_voice_mode(self.adapter, key, str(chat_id), mode)

    def _wire_adapter_voice_callbacks(self, runner: Any) -> None:
        runner._bind_voice_input_callback(self.adapter)
        if hasattr(self.adapter, "_on_voice_disconnect") and callable(
            cleanup := getattr(runner, "_handle_voice_timeout_cleanup", None)
        ):
            self.adapter._on_voice_disconnect = functools.partial(cleanup, adapter=self.adapter)
        if hasattr(self.adapter, "_voice_mode_getter"):
            platform = getattr(self.adapter, "platform", None) or _discord_platform()
            profile = getattr(self.adapter, "_owner_profile", None)

            def _mode_getter(chat_id: Any) -> str:
                key = (
                    runner._voice_key(platform, str(chat_id), profile=profile)
                    if callable(getattr(runner, "_voice_key", None))
                    else str(chat_id)
                )
                return getattr(runner, "_voice_mode", {}).get(key, "off")

            self.adapter._voice_mode_getter = _mode_getter

    async def _join_channel(self, guild: Any, channel: Any) -> bool:
        guild_id = guild.id
        self._cancel_pending_leave(guild_id)
        runner = self._get_runner()
        if runner is None:
            logger.warning("[discord-voice-booth] GatewayRunner not ready yet; cannot bind voice callbacks")
            return False

        voice_text_channels = getattr(self.adapter, "_voice_text_channels", None)
        previous_chat = voice_text_channels.get(guild_id) if isinstance(voice_text_channels, dict) else None
        if previous_chat is not None and int(previous_chat) != int(channel.id):
            self._set_room_tts(runner, int(previous_chat), "off")
            if callable(discard := getattr(self.adapter, "discard_pending_voice_input", None)):
                discard(guild_id)

        self._wire_adapter_voice_callbacks(runner)

        vc_map = getattr(self.adapter, "_voice_clients", None)
        existing_vc = vc_map.get(guild_id) if isinstance(vc_map, dict) else None
        if (
            existing_vc is not None
            and getattr(existing_vc, "is_connected", lambda: False)()
            and getattr(getattr(existing_vc, "channel", None), "id", None) == channel.id
            and previous_chat == channel.id
        ):
            # Already connected to this exact room and bound to its text chat; ensure TTS is active.
            self._set_room_tts(runner, channel.id, self.config.tts_mode)
            return True

        try:
            joined = await self.adapter.join_voice_channel(channel, text_channel_id=channel.id)
        except Exception as exc:
            logger.warning("[discord-voice-booth] Failed auto-follow join to #%s: %s", getattr(channel, "name", channel.id), exc)
            self._clear_voice_input_if_idle()
            return False

        if not joined:
            self._clear_voice_input_if_idle()
            return False

        if isinstance(voice_text_channels, dict):
            voice_text_channels[guild_id] = channel.id
        self._set_room_tts(runner, channel.id, self.config.tts_mode)
        logger.info(
            "[discord-voice-booth] Auto-joined #%s (%s) and enabled TTS=%s",
            getattr(channel, "name", channel.id),
            channel.id,
            self.config.tts_mode,
        )
        return True

    async def _leave_if_empty(self, guild: Any, expected_channel_id: int) -> None:
        guild_id = guild.id
        vc_map = getattr(self.adapter, "_voice_clients", None)
        vc = vc_map.get(guild_id) if isinstance(vc_map, dict) else None
        bot_channel = getattr(vc, "channel", None) if vc is not None else None
        if bot_channel is None or bot_channel.id != expected_channel_id:
            return
        if self._has_allowed_human(bot_channel, guild):
            return

        runner = self._get_runner()
        voice_text_channels = getattr(self.adapter, "_voice_text_channels", None)
        bound_chat = (
            voice_text_channels.get(guild_id, expected_channel_id)
            if isinstance(voice_text_channels, dict)
            else expected_channel_id
        )
        self._set_room_tts(runner, int(bound_chat), "off")
        try:
            await self.adapter.leave_voice_channel(guild_id)
        except Exception as exc:
            logger.warning("[discord-voice-booth] Error leaving #%s: %s", getattr(bot_channel, "name", expected_channel_id), exc)
        self._clear_voice_input_if_idle()
        logger.info("[discord-voice-booth] Auto-left empty voice booth #%s (%s)", getattr(bot_channel, "name", expected_channel_id), expected_channel_id)

    def _schedule_debounced_leave(self, guild: Any, channel_id: int) -> None:
        guild_id = guild.id
        self._cancel_pending_leave(guild_id)

        async def _delayed() -> None:
            if self.config.leave_delay_sec > 0:
                await asyncio.sleep(self.config.leave_delay_sec)
            async with self._lock_for(guild_id):
                await self._leave_if_empty(guild, channel_id)

        task = asyncio.create_task(_delayed())
        self._leave_tasks[guild_id] = task

        def _cleanup(done_task: asyncio.Task[Any]) -> None:
            if self._leave_tasks.get(guild_id) is done_task:
                self._leave_tasks.pop(guild_id, None)

        task.add_done_callback(_cleanup)

    async def handle_voice_state_update(self, member: Any, before: Any, after: Any) -> None:
        """Auto-follow allowed users into voice booths and clean up when empty."""
        if not self.config.enabled:
            return
        guild = getattr(member, "guild", None)
        if guild is None:
            return

        before_ch = getattr(before, "channel", None)
        after_ch = getattr(after, "channel", None)
        if before_ch == after_ch:
            return

        if not self._member_allowed(member, guild):
            return

        guild_id = guild.id
        async with self._lock_for(guild_id):
            if after_ch is not None and self._channel_allowed(after_ch.id):
                await self._join_channel(guild, after_ch)
                return

            vc_map = getattr(self.adapter, "_voice_clients", None)
            vc = vc_map.get(guild_id) if isinstance(vc_map, dict) else None
            bot_channel = getattr(vc, "channel", None) if vc is not None else None
            if bot_channel is not None and before_ch is not None and before_ch.id == bot_channel.id:
                if not self._has_allowed_human(bot_channel, guild):
                    if self.config.leave_delay_sec <= 0:
                        await self._leave_if_empty(guild, bot_channel.id)
                    else:
                        self._schedule_debounced_leave(guild, bot_channel.id)

    async def reconcile_on_startup(self, retry_attempts: int = 5, retry_delay_sec: float = 0.5) -> None:
        """If an allowed user is already waiting in a voice booth when Hermes boots, follow in."""
        wait_until_ready = getattr(self.client, "wait_until_ready", None)
        if callable(wait_until_ready):
            try:
                await asyncio.wait_for(wait_until_ready(), timeout=30.0)
            except Exception:
                return
        for attempt in range(max(1, retry_attempts)):
            if self._get_runner() is not None:
                break
            if attempt + 1 < retry_attempts and retry_delay_sec > 0:
                await asyncio.sleep(retry_delay_sec)
        for guild in getattr(self.client, "guilds", None) or ():
            async with self._lock_for(guild.id):
                for ch in getattr(guild, "voice_channels", None) or ():
                    if self._channel_allowed(ch.id) and self._has_allowed_human(ch, guild):
                        await self._join_channel(guild, ch)
                        break
