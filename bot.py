"""
Audiophile Slowed + Reverb Discord Bot
--------------------------------------
Features:
  - /slowed  : Upload any audio file -> 48kHz Pedalboard + libsoxr slowed & reverb MP3/FLAC/ALAC/WAV
               Defaults to `car-bass` (0.91x Midnight Car - Bass), plus quick-tweak buttons!
  - /presets : View all 11 studio presets and their exact DSP settings.
  - /play    : Render an uploaded track through the studio engine and stream it in Voice Chat.
  - /skip, /stop, /leave : Voice channel playback controls.
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import shutil
import signal
import tempfile
import time
import uuid
from collections import OrderedDict, deque
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import aiohttp
from aiohttp import web
import discord
from discord import app_commands
from dotenv import load_dotenv

from engine import (
    AUDIO_EXTS,
    INTERNAL_SR,
    IRCache,
    PRESETS,
    StreamingVoiceDSP,
    clean_track_name,
    extract_cover_thumbnail,
    probe_audio,
    process_for_discord,
    resolve_preset_cfg,
)

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
)
log = logging.getLogger("slowed-bot")

IS_RENDER = bool(os.getenv("RENDER"))
MAX_INPUT_MB = int(os.getenv("MAX_INPUT_MB", "50"))
MAX_CONCURRENT_JOBS = max(1, int(os.getenv("MAX_CONCURRENT_JOBS", "1" if IS_RENDER else "2")))
REMIX_CACHE_MAX = max(1, int(os.getenv("REMIX_CACHE_MAX", "6" if IS_RENDER else "12")))
REMIX_CACHE_TTL_S = 900  # 15 minutes
START_TIME = time.monotonic()
EMOJI_DIR = Path(__file__).resolve().parent / "assets" / "emojis"

PRESET_CHOICES = [
    app_commands.Choice(name=f"{cfg['label']} ({cfg['speed']:.2f}x)", value=key)
    for key, cfg in PRESETS.items()
]

FORMAT_CHOICES = [
    app_commands.Choice(name="MP3 (320 kbps VHQ, auto-fits Discord limit)", value="mp3"),
    app_commands.Choice(name="FLAC (Lossless)", value="flac"),
    app_commands.Choice(name="ALAC (.m4a Apple Lossless)", value="alac"),
    app_commands.Choice(name="WAV (24-bit Uncompressed)", value="wav"),
]


def fmt_duration(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    mins, secs = divmod(total, 60)
    return f"{mins}:{secs:02d}"


def guild_upload_budget(guild: Optional[discord.Guild]) -> int:
    limit = guild.filesize_limit if guild is not None else 10 * 1024 * 1024
    # Leave a small 4% buffer for multipart form overhead
    return int(limit * 0.96)


@dataclass
class CachedUpload:
    token: str
    path: Path
    original_name: str
    created_at: float
    owner_id: int


class UploadCache:
    """Bounded temporary file cache enabling instant 1-click remix buttons."""

    def __init__(self, max_items: int = REMIX_CACHE_MAX, ttl_s: int = REMIX_CACHE_TTL_S) -> None:
        self._dir = tempfile.TemporaryDirectory(prefix="slowed_uploads_")
        self.root = Path(self._dir.name)
        self.max_items = max_items
        self.ttl_s = ttl_s
        self._items: OrderedDict[str, CachedUpload] = OrderedDict()

    def _prune(self) -> None:
        now = time.monotonic()
        expired = [k for k, v in self._items.items() if now - v.created_at > self.ttl_s]
        for k in expired:
            self._remove(k)
        while len(self._items) > self.max_items:
            oldest_key = next(iter(self._items))
            self._remove(oldest_key)

    def _remove(self, key: str) -> None:
        item = self._items.pop(key, None)
        if item is not None:
            item.path.unlink(missing_ok=True)

    def store(self, src_path: Path, original_name: str, owner_id: int) -> CachedUpload:
        self._prune()
        token = uuid.uuid4().hex[:12]
        ext = Path(original_name).suffix.lower() or ".mp3"
        cached_path = self.root / f"{token}{ext}"
        shutil.copy2(src_path, cached_path)
        item = CachedUpload(
            token=token,
            path=cached_path,
            original_name=original_name,
            created_at=time.monotonic(),
            owner_id=owner_id,
        )
        self._items[token] = item
        self._prune()
        return item

    def get(self, token: str) -> Optional[CachedUpload]:
        self._prune()
        item = self._items.get(token)
        if item is None or not item.path.exists():
            return None
        self._items.move_to_end(token)
        return item

    def cleanup(self) -> None:
        self._items.clear()
        self._dir.cleanup()


@dataclass
class VoiceTrack:
    title: str
    preset_label: str
    speed: float
    duration: float
    src_path: Path
    cfg: dict
    requested_by: str
    pre_stream: Optional[StreamingVoiceDSP] = None


class StreamingOpusAudio(discord.FFmpegOpusAudio):
    """FFmpegOpusAudio backed by real-time StreamingVoiceDSP with clean resource teardown."""

    def __init__(self, dsp_stream: StreamingVoiceDSP, *, bitrate: int) -> None:
        self._dsp_stream = dsp_stream
        super().__init__(
            dsp_stream,
            pipe=True,
            bitrate=bitrate,
            before_options="-f s16le -ar 48000 -ac 2",
        )

    def cleanup(self) -> None:
        try:
            self._dsp_stream.close()
        finally:
            super().cleanup()


class GuildVoiceQueue:
    def __init__(self) -> None:
        self.queue: deque[VoiceTrack] = deque()
        self.current: Optional[VoiceTrack] = None

    def clear(self) -> None:
        while self.queue:
            t = self.queue.popleft()
            if t.pre_stream is not None:
                t.pre_stream.close()
                t.pre_stream = None
            t.src_path.unlink(missing_ok=True)
        if self.current is not None:
            if self.current.pre_stream is not None:
                self.current.pre_stream.close()
                self.current.pre_stream = None
            self.current.src_path.unlink(missing_ok=True)
            self.current = None


PRESET_COLORS: dict[str, int] = {
    "car-bass": 0x8B5CF6,    # Midnight Violet
    "8d-audio": 0x06B6D4,    # Spatial Cyan
    "8d-slowed": 0x6366F1,   # Neon Indigo
    "classic": 0xA855F7,     # Royal Lavender
    "dreamy": 0x7DD3FC,      # Ice Periwinkle
    "rnb-hall": 0xEC4899,    # Velvet Rose
    "vhs-tape": 0xF59E0B,    # Retro Amber
    "screwed": 0x9333EA,     # Houston Purple
    "cathedral": 0x38BDF8,   # Ethereal Sky
    "rainy-night": 0x14B8A6, # Storm Teal
    "bathroom": 0xD946EF,    # Club Magenta
    "subtle": 0x94A3B8,      # Soft Slate
}

PRESET_EMOJI_KEYS: dict[str, str] = {
    "car-bass": "sr_car_bass",
    "8d-audio": "sr_8d_audio",
    "8d-slowed": "sr_8d_slowed",
    "classic": "sr_classic",
    "dreamy": "sr_dreamy",
}


def build_result_embed(
    result: dict,
    requester: discord.abc.User,
    bot_ref: Optional[SlowedReverbBot] = None,
) -> discord.Embed:
    cfg = result["cfg"]
    preset_key = result["preset_key"]
    preset_label = cfg["label"]
    st = result["semitones"]
    bass_db = float(cfg.get("bass_db", 0.0))
    bass_hz = int(cfg.get("bass_hz", 65))
    bass_sign = "+" if bass_db >= 0 else ""

    fmt_label = (
        f"{result['format'].upper()} {result['bitrate']}"
        if result["bitrate"] != "lossless"
        else f"{result['format'].upper()} Lossless"
    )
    if result.get("fell_back_from_lossless"):
        fmt_label += " (fit)"

    accent = PRESET_COLORS.get(preset_key, 0x8B5CF6)
    emoji_prefix = ""
    if bot_ref is not None:
        ekey = PRESET_EMOJI_KEYS.get(preset_key, "sr_car_bass")
        tag = bot_ref.emoji_markup(ekey)
        if tag:
            emoji_prefix = f"{tag} "

    title = result.get("title") or Path(result["dst"]).stem
    artist = result.get("artist", "").strip()
    if artist and artist.lower() not in title.lower():
        title = f"{artist} — {title}"

    desc = f"{emoji_prefix}**{preset_label}** · *{cfg['vibe']}*"

    embed = discord.Embed(
        title=title[:256],
        description=desc,
        color=discord.Color(accent),
    )
    avatar_url = requester.display_avatar.url if requester.display_avatar else None
    embed.set_author(
        name=f"MASTERED FOR {requester.display_name.upper()}",
        icon_url=avatar_url,
    )

    if result.get("cover_path"):
        embed.set_thumbnail(url="attachment://cover.jpg")

    embed.add_field(
        name="Tempo & Pitch",
        value=f"**{cfg['speed']:.2f}x** · `{st:+.2f} st`\n`{fmt_duration(result['orig_dur'])}` → **{fmt_duration(result['new_dur'])}**",
        inline=True,
    )
    embed.add_field(
        name="Tone & Space",
        value=f"Bass **{bass_sign}{bass_db:.1f} dB** *({bass_hz}Hz)*\nReverb **{cfg['rt60']:.1f}s** · `{cfg['wet_db']:.1f} dB`",
        inline=True,
    )
    embed.add_field(
        name="Master",
        value=f"**{fmt_label}** · {result['size_mb']:.2f} MB\nRMS `{result['mean_db']}` · Peak `{result['max_db']} dB`",
        inline=True,
    )
    embed.set_footer(text="48 kHz Studio Pedalboard · libsoxr  •  Quick remix buttons active 15m")
    return embed


class QuickRemixView(discord.ui.View):
    """One-click preset & tweak buttons attached to rendered tracks."""

    def __init__(
        self,
        bot: SlowedReverbBot,
        cache_token: str,
        current_preset: str,
        current_speed: float,
        current_bass_db: float,
        out_format: str,
    ) -> None:
        super().__init__(timeout=REMIX_CACHE_TTL_S)
        self.bot = bot
        self.cache_token = cache_token
        self.current_preset = current_preset
        self.current_speed = current_speed
        self.current_bass_db = current_bass_db
        self.out_format = out_format

        # Apply custom animated Discord Application Emojis when synced
        self.btn_car_bass.emoji = bot.button_emoji("sr_car_bass", "🚗")
        self.btn_8d_audio.emoji = bot.button_emoji("sr_8d_audio", "🎧")
        self.btn_classic.emoji = bot.button_emoji("sr_classic", "🌙")
        self.btn_dreamy.emoji = bot.button_emoji("sr_dreamy", "☁️")
        self.btn_8d_slowed.emoji = bot.button_emoji("sr_8d_slowed", "🌀")
        self.btn_slower.emoji = bot.button_emoji("sr_slower", "🐢")
        self.btn_more_bass.emoji = bot.button_emoji("sr_bass_boost", "🔊")

    async def _rerender(
        self,
        interaction: discord.Interaction,
        *,
        preset_key: str,
        speed: Optional[float] = None,
        bass_db: Optional[float] = None,
    ) -> None:
        cached = self.bot.upload_cache.get(self.cache_token)
        if cached is None:
            await interaction.response.send_message(
                "That quick-remix cache expired (15 min). Re-run `/slowed` with your file!",
                ephemeral=True,
            )
            return

        await interaction.response.defer(thinking=True)
        max_bytes = guild_upload_budget(interaction.guild)
        try:
            with tempfile.TemporaryDirectory(prefix="slowed_out_") as out_td:
                src_copy = Path(out_td) / cached.original_name
                shutil.copy2(cached.path, src_copy)
                async with self.bot.job_semaphore:
                    result = await asyncio.to_thread(
                        process_for_discord,
                        src_copy,
                        Path(out_td),
                        self.bot.ir_cache,
                        preset_key,
                        speed,
                        bass_db,
                        None,
                        None,
                        self.out_format,
                        max_bytes,
                    )
                embed = build_result_embed(result, interaction.user, self.bot)
                files = [discord.File(str(result["dst_path"]), filename=result["dst"])]
                if result.get("cover_path"):
                    files.append(discord.File(str(result["cover_path"]), filename="cover.jpg"))
                new_view = QuickRemixView(
                    bot=self.bot,
                    cache_token=self.cache_token,
                    current_preset=preset_key,
                    current_speed=result["cfg"]["speed"],
                    current_bass_db=result["cfg"].get("bass_db", 0.0),
                    out_format=self.out_format,
                )
                await interaction.followup.send(embed=embed, files=files, view=new_view)
        except Exception as exc:
            log.exception("Quick remix failed")
            await interaction.followup.send(f"Failed to render remix: `{exc}`", ephemeral=True)

    @discord.ui.button(label="Car Bass 0.91x", style=discord.ButtonStyle.primary, emoji="🚗", row=0)
    async def btn_car_bass(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await self._rerender(interaction, preset_key="car-bass")

    @discord.ui.button(label="8D Audio", style=discord.ButtonStyle.primary, emoji="🎧", row=0)
    async def btn_8d_audio(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await self._rerender(interaction, preset_key="8d-audio")

    @discord.ui.button(label="Classic 0.85x", style=discord.ButtonStyle.secondary, emoji="🌙", row=0)
    async def btn_classic(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await self._rerender(interaction, preset_key="classic")

    @discord.ui.button(label="Dreamy 0.80x", style=discord.ButtonStyle.secondary, emoji="☁️", row=0)
    async def btn_dreamy(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await self._rerender(interaction, preset_key="dreamy")

    @discord.ui.button(label="8D Slowed", style=discord.ButtonStyle.secondary, emoji="🌀", row=1)
    async def btn_8d_slowed(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await self._rerender(interaction, preset_key="8d-slowed")

    @discord.ui.button(label="Slower (-0.05x)", style=discord.ButtonStyle.secondary, emoji="🐢", row=1)
    async def btn_slower(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        next_speed = round(max(0.55, self.current_speed - 0.05), 2)
        await self._rerender(
            interaction,
            preset_key=self.current_preset,
            speed=next_speed,
            bass_db=self.current_bass_db,
        )

    @discord.ui.button(label="+1.5 dB Bass", style=discord.ButtonStyle.success, emoji="🔊", row=1)
    async def btn_more_bass(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        next_bass = round(min(9.0, self.current_bass_db + 1.5), 1)
        await self._rerender(
            interaction,
            preset_key=self.current_preset,
            speed=self.current_speed,
            bass_db=next_bass,
        )


class SlowedReverbBot(discord.Client):
    def __init__(self) -> None:
        intents = discord.Intents.default()
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)
        self.ir_cache = IRCache()
        self.upload_cache = UploadCache()
        self.job_semaphore = asyncio.Semaphore(MAX_CONCURRENT_JOBS)
        self.voice_queues: dict[int, GuildVoiceQueue] = {}
        self.voice_temp_dir = tempfile.TemporaryDirectory(prefix="slowed_vc_audio_")
        self._warm_task: Optional[asyncio.Task[None]] = None
        self.app_emojis: dict[str, discord.Emoji] = {}

    def button_emoji(self, name: str, fallback: str) -> discord.PartialEmoji | str:
        emoji = self.app_emojis.get(name)
        if emoji is not None:
            return discord.PartialEmoji(name=emoji.name, id=emoji.id, animated=emoji.animated)
        return fallback

    def emoji_markup(self, name: str) -> str:
        emoji = self.app_emojis.get(name)
        if emoji is None:
            return ""
        prefix = "a" if emoji.animated else ""
        return f"<{prefix}:{emoji.name}:{emoji.id}>"

    async def sync_application_emojis(self) -> None:
        if not EMOJI_DIR.exists():
            return
        try:
            existing = {e.name: e for e in await self.fetch_application_emojis()}
            uploaded = 0
            for path in sorted(EMOJI_DIR.iterdir()):
                if path.suffix.lower() not in {".gif", ".png", ".webp"}:
                    continue
                name = path.stem
                want_animated = path.suffix.lower() == ".gif"
                cur = existing.get(name)
                if cur is not None and (not want_animated or cur.animated):
                    self.app_emojis[name] = cur
                    continue
                if cur is not None:
                    try:
                        await cur.delete()
                    except discord.HTTPException:
                        pass
                created = await self.create_application_emoji(name=name, image=path.read_bytes())
                self.app_emojis[name] = created
                uploaded += 1
            log.info(
                "Custom animated emojis ready (%d active, %d newly uploaded).",
                len(self.app_emojis),
                uploaded,
            )
        except Exception:
            log.exception("Failed to sync custom application emojis (falling back to defaults)")

    def get_voice_queue(self, guild_id: int) -> GuildVoiceQueue:
        if guild_id not in self.voice_queues:
            self.voice_queues[guild_id] = GuildVoiceQueue()
        return self.voice_queues[guild_id]

    async def _warm_remaining_irs(self) -> None:
        try:
            count = await asyncio.to_thread(self.ir_cache.warm_presets)
            log.info("Warmed all %d unique velvet reverb IRs.", count)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Background IR warming failed")

    async def setup_hook(self) -> None:
        await self.sync_application_emojis()

        # Warm default preset immediately so /slowed is instant, then warm the rest in the background
        default_cfg = PRESETS["car-bass"]
        await asyncio.to_thread(
            self.ir_cache.get_ir, default_cfg.get("ir_style", "room"), default_cfg["rt60"]
        )
        log.info("Warmed default car-bass velvet IR; warming remaining presets in background...")
        self._warm_task = asyncio.create_task(self._warm_remaining_irs())

        guild_id_env = os.getenv("DISCORD_GUILD_ID", "").strip()
        if guild_id_env.isdigit():
            guild = discord.Object(id=int(guild_id_env))
            self.tree.copy_global_to(guild=guild)
            synced = await self.tree.sync(guild=guild)
            log.info("Synced %d slash command(s) to guild %s.", len(synced), guild_id_env)
        else:
            synced = await self.tree.sync()
            log.info("Synced %d global slash command(s).", len(synced))

    async def on_ready(self) -> None:
        assert self.user is not None
        log.info("Logged in as %s (ID: %s)", self.user, self.user.id)
        await self.change_presence(
            activity=discord.Activity(
                type=discord.ActivityType.listening,
                name="/slowed • Car Bass 0.91x",
            )
        )

    async def close(self) -> None:
        if self._warm_task is not None and not self._warm_task.done():
            self._warm_task.cancel()
        for q in self.voice_queues.values():
            q.clear()
        self.upload_cache.cleanup()
        self.ir_cache.cleanup()
        self.voice_temp_dir.cleanup()
        await super().close()

    def play_next_in_guild(self, guild: discord.Guild) -> None:
        vc = guild.voice_client
        gq = self.get_voice_queue(guild.id)

        if gq.current is not None:
            if gq.current.pre_stream is not None:
                gq.current.pre_stream.close()
                gq.current.pre_stream = None
            gq.current.src_path.unlink(missing_ok=True)
            gq.current = None

        if vc is None or not vc.is_connected() or not gq.queue:
            return

        next_track = gq.queue.popleft()
        gq.current = next_track
        vc_bitrate_kbps = max(64, min(256, getattr(vc.channel, "bitrate", 64000) // 1000))
        conn = getattr(vc, "_connection", None)
        log.info(
            "VC play in guild %s: %s | bitrate=%dk | dave_v=%s | can_encrypt=%s | mode=%s",
            guild.id,
            next_track.title,
            vc_bitrate_kbps,
            getattr(conn, "dave_protocol_version", "?"),
            getattr(conn, "can_encrypt", "?"),
            getattr(vc, "mode", "?"),
        )

        dsp_stream = next_track.pre_stream
        next_track.pre_stream = None
        if dsp_stream is None:
            est_frames = int(round(next_track.duration * INTERNAL_SR))
            dsp_stream = StreamingVoiceDSP(next_track.src_path, self.ir_cache, next_track.cfg, est_frames)

        source = StreamingOpusAudio(dsp_stream, bitrate=vc_bitrate_kbps)

        def _after(error: Optional[Exception]) -> None:
            if error:
                log.error("Voice playback error in guild %s: %s", guild.id, error)
            self.loop.call_soon_threadsafe(self.play_next_in_guild, guild)

        vc.play(source, after=_after)


bot = SlowedReverbBot()


def _validate_attachment(attachment: discord.Attachment) -> Optional[str]:
    ext = Path(attachment.filename).suffix.lower()
    if ext not in AUDIO_EXTS:
        allowed = ", ".join(sorted(AUDIO_EXTS))
        return f"Unsupported file type `{ext or 'unknown'}`. Supported formats: `{allowed}`."
    max_input_bytes = MAX_INPUT_MB * 1024 * 1024
    if attachment.size > max_input_bytes:
        return f"File is too large (`{attachment.size / (1024 * 1024):.1f} MB`). Max input size is `{MAX_INPUT_MB} MB`."
    return None


@bot.tree.command(
    name="slowed",
    description="Master any audio track with 48kHz studio slowed + reverb (default: Car Bass 0.91x)",
)
@app_commands.describe(
    audio="Audio file (.mp3, .wav, .flac, .m4a, .aac, .ogg, .opus)",
    preset="Mastering preset (default: Midnight Car - Bass 0.91x)",
    speed="Optional custom speed multiplier (0.55 to 1.35, e.g. 0.91)",
    bass_db="Optional 62Hz sub-bass boost in dB (-6.0 to +9.0)",
    wet_db="Optional reverb wet level in dB (-24.0 to 0.0)",
    rt60="Optional reverb decay time in seconds (0.5 to 7.0)",
    output_format="Output format (default: 320k MP3 with auto-fit for Discord upload limits)",
)
@app_commands.choices(preset=PRESET_CHOICES, output_format=FORMAT_CHOICES)
async def cmd_slowed(
    interaction: discord.Interaction,
    audio: discord.Attachment,
    preset: app_commands.Choice[str] = None,  # type: ignore[assignment]
    speed: Optional[app_commands.Range[float, 0.55, 1.35]] = None,
    bass_db: Optional[app_commands.Range[float, -6.0, 9.0]] = None,
    wet_db: Optional[app_commands.Range[float, -24.0, 0.0]] = None,
    rt60: Optional[app_commands.Range[float, 0.5, 7.0]] = None,
    output_format: app_commands.Choice[str] = None,  # type: ignore[assignment]
) -> None:
    err = _validate_attachment(audio)
    if err:
        await interaction.response.send_message(err, ephemeral=True)
        return

    preset_key = preset.value if preset is not None else "car-bass"
    fmt = output_format.value if output_format is not None else "mp3"
    max_bytes = guild_upload_budget(interaction.guild)

    await interaction.response.defer(thinking=True)

    try:
        with tempfile.TemporaryDirectory(prefix="slowed_cmd_") as td:
            td_path = Path(td)
            src_path = td_path / audio.filename
            await audio.save(src_path)

            cached = bot.upload_cache.store(src_path, audio.filename, interaction.user.id)

            async with bot.job_semaphore:
                result = await asyncio.to_thread(
                    process_for_discord,
                    src_path,
                    td_path,
                    bot.ir_cache,
                    preset_key,
                    speed,
                    bass_db,
                    wet_db,
                    rt60,
                    fmt,
                    max_bytes,
                )

            embed = build_result_embed(result, interaction.user, bot)
            files = [discord.File(str(result["dst_path"]), filename=result["dst"])]
            if result.get("cover_path"):
                files.append(discord.File(str(result["cover_path"]), filename="cover.jpg"))
            view = QuickRemixView(
                bot=bot,
                cache_token=cached.token,
                current_preset=preset_key,
                current_speed=result["cfg"]["speed"],
                current_bass_db=result["cfg"].get("bass_db", 0.0),
                out_format=fmt,
            )
            await interaction.followup.send(embed=embed, files=files, view=view)
    except Exception as exc:
        log.exception("Error in /slowed for %s", audio.filename)
        try:
            await interaction.followup.send(f"Could not process `{audio.filename}`: `{exc}`", ephemeral=True)
        except discord.HTTPException:
            pass


@bot.tree.command(
    name="presets",
    description="List all 12 studio slowed, reverb & 8D presets and their DSP settings",
)
async def cmd_presets(interaction: discord.Interaction) -> None:
    hdr_icon = bot.emoji_markup("sr_car_bass")
    embed = discord.Embed(
        title="Studio Mastering Presets",
        description=f"{hdr_icon + ' ' if hdr_icon else ''}48 kHz / 32-bit Pedalboard · `libsoxr` varispeed · Binaural 8D",
        color=discord.Color(0x8B5CF6),
    )
    for key, cfg in PRESETS.items():
        st = 12.0 * math.log2(cfg["speed"])
        default_tag = "  ★" if key == "car-bass" else ""
        ekey = PRESET_EMOJI_KEYS.get(key)
        em = (bot.emoji_markup(ekey) + " ") if ekey and bot.emoji_markup(ekey) else ""
        embed.add_field(
            name=f"{em}{cfg['label']}{default_tag}",
            value=(
                f"*{cfg['vibe']}*\n"
                f"**{cfg['speed']:.2f}x** (`{st:+.1f} st`) · Bass **+{cfg.get('bass_db', 0):.1f} dB** · RT60 **{cfg['rt60']}s**"
            ),
            inline=True,
        )
    embed.set_footer(text="Use /slowed or /play and pick any preset from the menu")
    await interaction.response.send_message(embed=embed)


@bot.tree.command(
    name="play",
    description="Process an uploaded audio track and stream it in your Voice Channel",
)
@app_commands.describe(
    audio="Audio file to render and play in Voice Chat",
    preset="Mastering preset (default: Midnight Car - Bass 0.91x)",
    speed="Optional custom speed multiplier (0.55 to 1.35)",
    bass_db="Optional 62Hz sub-bass boost in dB (-6.0 to +9.0)",
    wet_db="Optional reverb wet level in dB (-24.0 to 0.0)",
)
@app_commands.choices(preset=PRESET_CHOICES)
async def cmd_play(
    interaction: discord.Interaction,
    audio: discord.Attachment,
    preset: app_commands.Choice[str] = None,  # type: ignore[assignment]
    speed: Optional[app_commands.Range[float, 0.55, 1.35]] = None,
    bass_db: Optional[app_commands.Range[float, -6.0, 9.0]] = None,
    wet_db: Optional[app_commands.Range[float, -24.0, 0.0]] = None,
) -> None:
    if interaction.guild is None or not isinstance(interaction.user, discord.Member):
        await interaction.response.send_message("`/play` can only be used inside a server.", ephemeral=True)
        return

    if interaction.user.voice is None or interaction.user.voice.channel is None:
        await interaction.response.send_message("Join a voice channel first!", ephemeral=True)
        return

    try:
        import nacl  # noqa: F401
        import davey  # noqa: F401
    except ImportError:
        await interaction.response.send_message(
            "Voice playback requires `discord.py[voice]` (`PyNaCl` + `davey`). Use `/slowed` to render files!",
            ephemeral=True,
        )
        return

    err = _validate_attachment(audio)
    if err:
        await interaction.response.send_message(err, ephemeral=True)
        return

    preset_key = preset.value if preset is not None else "car-bass"
    target_channel = interaction.user.voice.channel
    await interaction.response.defer(thinking=True)

    ext = Path(audio.filename).suffix.lower() or ".mp3"
    src_saved = Path(bot.voice_temp_dir.name) / f"vc_src_{uuid.uuid4().hex}{ext}"
    pre_stream: Optional[StreamingVoiceDSP] = None
    try:
        # 1. Join VC immediately (<1s) AND download the uploaded file in parallel
        async def _ensure_vc() -> tuple[discord.VoiceClient, bool]:
            existing = interaction.guild.voice_client  # type: ignore[union-attr]
            if existing is None or not existing.is_connected():
                return await target_channel.connect(self_deaf=True), True
            if existing.channel != target_channel:
                await existing.move_to(target_channel)
                return existing, True
            return existing, False

        (vc, just_connected), _ = await asyncio.gather(
            _ensure_vc(),
            audio.save(src_saved),
        )

        # 2. Quick probe & config resolution (<0.2s)
        info = await asyncio.to_thread(probe_audio, src_saved)
        if not info["has_audio"]:
            raise ValueError("Uploaded file does not contain a valid audio stream.")

        cfg = resolve_preset_cfg(preset_key, speed, bass_db, wet_db)
        tail_pad = min(max(cfg["rt60"] * 1.25, 2.5), 5.5)
        est_dur = round((info["duration"] / max(cfg["speed"], 0.1)) + tail_pad, 1)
        est_frames = int(round(est_dur * INTERNAL_SR))

        gq = bot.get_voice_queue(interaction.guild.id)
        will_play_now = not (vc.is_playing() or vc.is_paused())

        # 3. Prime the first 2-second DSP chunk + wait for DAVE E2EE readiness in parallel (~1-3s)
        async def _wait_dave() -> None:
            if not just_connected:
                return
            conn = getattr(vc, "_connection", None)
            deadline = time.monotonic() + 2.5
            while time.monotonic() < deadline:
                if conn is not None and getattr(conn, "can_encrypt", False):
                    break
                await asyncio.sleep(0.1)

        if will_play_now:
            pre_stream = StreamingVoiceDSP(src_saved, bot.ir_cache, cfg, est_frames)
            await asyncio.gather(
                asyncio.to_thread(pre_stream.prime, 20.0),
                _wait_dave(),
            )
        else:
            await _wait_dave()

        track = VoiceTrack(
            title=clean_track_name(audio.filename),
            preset_label=cfg["label"],
            speed=cfg["speed"],
            duration=est_dur,
            src_path=src_saved,
            cfg=cfg,
            requested_by=interaction.user.display_name,
            pre_stream=pre_stream,
        )
        pre_stream = None  # ownership transferred to track
        gq.queue.append(track)

        status = "Now Playing"
        if vc.is_playing() or vc.is_paused():
            status = f"Queued (#{len(gq.queue)})"
        else:
            bot.play_next_in_guild(interaction.guild)

        vc_bitrate_kbps = max(64, min(256, getattr(target_channel, "bitrate", 64000) // 1000))
        ekey = PRESET_EMOJI_KEYS.get(preset_key, "sr_car_bass")
        etag = bot.emoji_markup(ekey)
        accent = PRESET_COLORS.get(preset_key, 0x22C55E)

        cover_tmp = Path(bot.voice_temp_dir.name) / f"cover_{uuid.uuid4().hex}.jpg"
        cover_file = None
        if info.get("has_cover"):
            extracted = await asyncio.to_thread(extract_cover_thumbnail, src_saved, cover_tmp)
            if extracted is not None:
                cover_file = discord.File(str(extracted), filename="cover.jpg")

        embed = discord.Embed(
            title=track.title[:256],
            description=f"{etag + ' ' if etag else ''}**{track.preset_label}** · *{cfg['vibe']}*",
            color=discord.Color(accent),
        )
        avatar_url = interaction.user.display_avatar.url if interaction.user.display_avatar else None
        embed.set_author(
            name=f"{status.upper()}  •  {interaction.user.display_name.upper()}",
            icon_url=avatar_url,
        )
        if cover_file is not None:
            embed.set_thumbnail(url="attachment://cover.jpg")
        embed.add_field(name="Speed", value=f"**{track.speed:.2f}x**", inline=True)
        embed.add_field(name="Length", value=f"**~{fmt_duration(track.duration)}**", inline=True)
        embed.add_field(name="Channel", value=target_channel.mention, inline=True)
        embed.set_footer(text=f"Live 48 kHz Stream · {vc_bitrate_kbps} kbps Opus")

        try:
            if cover_file is not None:
                await interaction.followup.send(embed=embed, file=cover_file)
            else:
                await interaction.followup.send(embed=embed)
        finally:
            cover_tmp.unlink(missing_ok=True)
    except Exception as exc:
        if pre_stream is not None:
            pre_stream.close()
        src_saved.unlink(missing_ok=True)
        log.exception("Error in /play")
        try:
            await interaction.followup.send(f"Could not play `{audio.filename}`: `{exc}`", ephemeral=True)
        except discord.HTTPException:
            pass


@bot.tree.command(name="skip", description="Skip the current slowed + reverb track in Voice Chat")
async def cmd_skip(interaction: discord.Interaction) -> None:
    if interaction.guild is None or interaction.guild.voice_client is None:
        await interaction.response.send_message("Not connected to a voice channel.", ephemeral=True)
        return
    vc = interaction.guild.voice_client
    if vc.is_playing() or vc.is_paused():
        vc.stop()
        await interaction.response.send_message("⏭️ Skipped.")
    else:
        await interaction.response.send_message("Nothing is playing right now.", ephemeral=True)


@bot.tree.command(name="stop", description="Stop playback and clear the Voice Chat queue")
async def cmd_stop(interaction: discord.Interaction) -> None:
    if interaction.guild is None or interaction.guild.voice_client is None:
        await interaction.response.send_message("Not connected to a voice channel.", ephemeral=True)
        return
    gq = bot.get_voice_queue(interaction.guild.id)
    gq.clear()
    vc = interaction.guild.voice_client
    if vc.is_playing() or vc.is_paused():
        vc.stop()
    await interaction.response.send_message("⏹️ Stopped playback and cleared the queue.")


@bot.tree.command(name="leave", description="Disconnect the bot from Voice Chat")
async def cmd_leave(interaction: discord.Interaction) -> None:
    if interaction.guild is None or interaction.guild.voice_client is None:
        await interaction.response.send_message("Not connected to a voice channel.", ephemeral=True)
        return
    gq = bot.get_voice_queue(interaction.guild.id)
    gq.clear()
    await interaction.guild.voice_client.disconnect()
    await interaction.response.send_message("👋 Disconnected from voice channel.")


async def start_health_server(port: int) -> web.AppRunner:
    """Tiny HTTP health server for Render Web Service checks and external keep-alive pings."""
    async def handle_health(request: web.Request) -> web.Response:
        ua = (request.headers.get("User-Agent") or "unknown")[:48]
        log.info("Health ping: %s %s (ua=%s)", request.method, request.path, ua)
        return web.json_response(
            {
                "status": "ok",
                "bot_ready": bot.is_ready(),
                "guilds": len(bot.guilds),
                "uptime_s": int(time.monotonic() - START_TIME),
            }
        )

    app = web.Application()
    # add_get(..., allow_head=True) supports both GET and HEAD (used by UptimeRobot)
    app.router.add_get("/", handle_health, allow_head=True)
    app.router.add_get("/health", handle_health, allow_head=True)

    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, host="0.0.0.0", port=port)
    await site.start()
    log.info("Health server listening on 0.0.0.0:%d (/health)", port)
    return runner


async def _keep_alive_loop(external_url: str, interval_s: int = 480) -> None:
    """Send an external HTTP GET ping to our own public Render URL every 8 min to prevent 15m idle sleep."""
    target = f"{external_url.rstrip('/')}/health"
    log.info("Starting built-in keep-alive pinger -> %s every %ds", target, interval_s)
    timeout = aiohttp.ClientTimeout(total=15)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        while True:
            await asyncio.sleep(interval_s)
            try:
                async with session.get(target, headers={"User-Agent": "SlowedBot-KeepAlive/1.0"}) as resp:
                    await resp.read()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("Self keep-alive ping failed: %s", exc)


async def _run_bot(token: str) -> None:
    port_env = os.getenv("PORT", os.getenv("HEALTH_PORT", "")).strip()
    runner: Optional[web.AppRunner] = None
    keep_alive_task: Optional[asyncio.Task[None]] = None

    if port_env.isdigit() and int(port_env) > 0:
        runner = await start_health_server(int(port_env))

    external_url = os.getenv("RENDER_EXTERNAL_URL", "").strip()
    if external_url.startswith("http"):
        keep_alive_task = asyncio.create_task(_keep_alive_loop(external_url))

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, lambda: asyncio.create_task(bot.close()))
        except NotImplementedError:
            pass

    try:
        async with bot:
            await bot.start(token)
    finally:
        if keep_alive_task is not None:
            keep_alive_task.cancel()
            try:
                await keep_alive_task
            except asyncio.CancelledError:
                pass
        if runner is not None:
            await runner.cleanup()


def main() -> None:
    token = os.getenv("DISCORD_TOKEN", "").strip()
    if not token:
        raise SystemExit(
            "Missing DISCORD_TOKEN. Copy .env.example to .env and paste your Discord bot token."
        )
    try:
        asyncio.run(_run_bot(token))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
