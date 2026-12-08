# Hermes Discord Voice Booth (`discord-voice-booth`)

Lightweight, **zero-core-patch** Discord voice-channel auto-follow plugin for **Hermes Agent `v0.23+`**.

Upgrades to Hermes `v0.23.x` overwrite legacy monkeypatches in `/opt/hermes` (such as old `_voice_auto_follow_join` hooks). This plugin uses Hermes' native `ctx.register_platform_handler("discord", ...)` API so it survives container upgrades untouched and never replaces core's DAVE E2EE `on_voice_state_update` listener.

## What It Does

1. **Auto-Follow Join**: When an allowed Discord user (`DISCORD_ALLOWED_USERS`) enters a voice channel, the bot automatically joins that voice channel and binds transcription exclusively to that voice channel's own text chat (`text_channel_id = voice_channel.id`) rather than hijacking your home text channel.
2. **Scoped TTS-On**: Automatically turns auto-TTS (`all`) **on** only for that bound voice channel chat while keeping outside threads silent (`voice.auto_tts: false`).
3. **Room Switch & Auto-Leave**: Moving between voice channels cleanly switches TTS off in the old room and on in the new room; leaving disconnects after a brief debounce (`2s` default) and sets TTS back to `off`.
4. **Multiplex Safe**: Defaults to `default` profile only (`HERMES_VOICE_BOOTH_PROFILES=default`), preventing secondary multiplexed profile bots from joining the same voice channel twice.

## Install on Hermes Agent

Copy or symlink this folder into your Hermes plugins directory (e.g. `~/.hermes/plugins/discord-voice-booth` or `/opt/data/plugins/discord-voice-booth`):

```bash
mkdir -p ~/.hermes/plugins
git clone https://github.com/Wendy-Nam/hermes-discord-voice-booth.git ~/.hermes/plugins/discord-voice-booth
hermes plugins enable discord-voice-booth
```

Then restart (or hot-reload) your Hermes Discord gateway (`voice.auto_tts` can remain `false` globally so TTS only activates inside voice booths).

## Optional Configuration

Configure via `config.yaml` (`plugins.entries.discord-voice-booth`) or environment variables:

| Env Var | YAML Key (`plugins.entries.discord-voice-booth`) | Default | Description |
|---|---|---|---|
| `HERMES_VOICE_BOOTH_ENABLED` | `enabled` | `true` | Enable or disable auto-follow |
| `HERMES_VOICE_BOOTH_CHANNEL_IDS` | `channel_ids` | *(empty = all)* | Comma-separated voice channel IDs to follow |
| `HERMES_VOICE_BOOTH_PROFILES` | `profiles` | `default` | Profiles allowed to auto-follow (`*` for all) |
| `HERMES_VOICE_BOOTH_TTS_MODE` | `tts_mode` | `all` | `all` or `voice_only` |
| `HERMES_VOICE_BOOTH_LEAVE_DELAY` | `leave_delay_sec` | `2.0` | Debounce seconds before leaving empty booth |
| `HERMES_VOICE_BOOTH_JOIN_ON_STARTUP` | `join_on_startup` | `true` | Auto-join if allowed user is already in a booth on startup |

## Recommended TTS Setup (Korean / Free Default)

Voice booths speak using Hermes Agent's configured `tts.*` provider. For natural Korean/English speech without needing a paid TTS API key, we recommend setting Edge TTS with `ko-KR-HyunsuMultilingualNeural` in your `config.yaml`:

```yaml
tts:
  provider: edge
  edge:
    voice: ko-KR-HyunsuMultilingualNeural
    speed: 1.3
```

If you already use another provider (e.g., `elevenlabs` or `openai`), keep your existing `tts.provider` configuration as-is.

## Requirements

Hermes Discord voice dependencies already built into `hermes-agent[discord]` (`discord.py`, `PyNaCl`, `davey`, `ffmpeg`, plus your configured STT & TTS providers). Verify with:

```bash
python /opt/hermes/scripts/discord-voice-doctor.py
```

## Tests

```bash
python3 -m unittest discover -s tests -v
```
