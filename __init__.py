"""Discord Voice Booth plugin for Hermes Agent v0.23+ (zero-core-patch)."""

from __future__ import annotations

import asyncio
import logging

from .booth import VoiceBoothController, load_booth_config

logger = logging.getLogger("hermes.plugins.discord_voice_booth")

# Hold strong references per adapter so background startup reconciliations are not GC'd.
_CONTROLLERS: dict[int, VoiceBoothController] = {}
_WIRED_PAIRS: set[tuple[int, int]] = set()


def _wire_discord_voice_booth(native, adapter) -> None:
    """Attach native ``on_voice_state_update`` listener without replacing core handlers."""
    cfg = load_booth_config(adapter)
    if not cfg.enabled:
        logger.info("[discord-voice-booth] Disabled by configuration")
        return

    owner_profile = (getattr(adapter, "_owner_profile", None) or "default").strip() or "default"
    if cfg.allowed_profiles and owner_profile not in cfg.allowed_profiles:
        logger.debug(
            "[discord-voice-booth] Skipping profile '%s' (allowed=%s)",
            owner_profile,
            sorted(cfg.allowed_profiles),
        )
        return

    pair_key = (id(native), id(adapter))
    if pair_key in _WIRED_PAIRS:
        return

    add_listener = getattr(native, "add_listener", None)
    if not callable(add_listener):
        logger.warning("[discord-voice-booth] Discord client lacks add_listener(); skipping")
        return

    controller = VoiceBoothController(native, adapter, cfg)
    _CONTROLLERS[id(adapter)] = controller
    _WIRED_PAIRS.add(pair_key)

    add_listener(controller.handle_voice_state_update, "on_voice_state_update")
    logger.info(
        "[discord-voice-booth] Wired auto-follow voice booth listener (profile=%s, channels=%s)",
        owner_profile,
        sorted(cfg.channel_ids) if cfg.channel_ids else "ALL",
    )

    if cfg.join_on_startup:
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(controller.reconcile_on_startup())
        except RuntimeError:
            pass


def register(ctx) -> None:
    """Register the Discord native platform handler factory with Hermes PluginContext."""
    ctx.register_platform_handler("discord", _wire_discord_voice_booth)
