import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Any, cast
from urllib.parse import urlparse

import discord
import yt_dlp
from discord import app_commands
from discord.ext import commands
from yt_dlp.utils import YoutubeDLError

logger = logging.getLogger(__name__)

IDLE_TIMEOUT = 180  # seconds without music before the bot leaves the voice channel
STREAM_URL_TTL = 3600  # seconds; the stream urls YouTube hands out expire after a few hours
QUEUE_PAGE_SIZE = 10
QUEUE_VIEW_TIMEOUT = 300  # seconds until the buttons of /queue disappear

YOUTUBE_HOSTS = {'youtube.com', 'www.youtube.com', 'm.youtube.com', 'music.youtube.com', 'youtu.be'}

FFMPEG_OPTIONS = {
    'before_options': '-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 2',
    'options': '-vn',
}


def format_duration(seconds: float) -> str:
    minutes, seconds = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f'{hours}:{minutes:02}:{seconds:02}' if hours else f'{minutes}:{seconds:02}'


@dataclass(eq=False)  # the same song can be queued twice, so compare by identity
class Track:
    url: str
    title: str
    duration: float | None = None
    is_live: bool = False
    channel_name: str | None = None
    channel_url: str | None = None
    thumbnail: str | None = None
    stream_url: str | None = None
    resolved_at: float = 0

    @classmethod
    def from_info(cls, info: dict[str, Any]) -> 'Track':
        thumbnails = info.get('thumbnails') or [{}]
        return cls(
            url=info.get('webpage_url') or info['url'],
            title=info.get('title') or 'Unknown title',
            duration=info.get('duration'),
            is_live=bool(info.get('is_live')),
            channel_name=info.get('channel') or info.get('uploader'),
            channel_url=info.get('channel_url'),
            thumbnail=info.get('thumbnail') or thumbnails[-1].get('url'),
        )

    def set_stream(self, info: dict[str, Any]):
        self.stream_url = info['url']
        self.resolved_at = time.monotonic()

    async def take_stream_url(self) -> str:
        """Return a fresh stream url. It is used only once, so a broken url is never retried."""
        url, self.stream_url = self.stream_url, None
        if url is None or time.monotonic() - self.resolved_at > STREAM_URL_TTL:
            info = await extract_info(self.url)
            self.is_live = bool(info.get('is_live'))
            url = cast(str, info['url'])
        return url

    @property
    def duration_text(self) -> str:
        if self.is_live:
            return 'Live'
        return 'Unknown' if self.duration is None else format_duration(self.duration)

    def link(self, max_length: int = 60) -> str:
        """The title as a markdown link, shortened so that it fits in one line of a list."""
        title = self.title if len(self.title) <= max_length else self.title[:max_length - 1].rstrip() + '…'
        # brackets would break the link
        title = discord.utils.escape_markdown(title.replace('[', '［').replace(']', '］'))
        return f'[{title}]({self.url})'

    def now_playing_embed(self) -> discord.Embed:
        channel = self.channel_name or 'Unknown'
        if self.channel_url:
            channel = f'[{channel}]({self.channel_url})'

        emb = discord.Embed(title='Now playing 🎵: ', color=discord.Color.blue())
        emb.set_thumbnail(url=self.thumbnail)
        emb.add_field(name='Title:', value=self.link(100), inline=False)
        emb.add_field(name='Channel:', value=channel)
        emb.add_field(name='Duration:', value=self.duration_text)
        return emb


def _extract_info(query: str) -> dict[str, Any]:
    with yt_dlp.YoutubeDL({
        'format': 'bestaudio/best',  # live streams may not have an audio only format
        'noplaylist': True,  # "watch?v=...&list=..." means the video, not the whole playlist
        'extract_flat': 'in_playlist',  # don't resolve every song of a playlist / search result
        'quiet': True,
        'no_warnings': True,
    }) as ydl:
        return dict(ydl.extract_info(query, download=False))


async def extract_info(query: str) -> dict[str, Any]:
    return await asyncio.to_thread(_extract_info, query)


async def find_tracks(query: str) -> list[Track]:
    """Turn a YouTube video url, playlist url or keywords into tracks."""
    if query.startswith(('https://', 'http://')):
        if urlparse(query).hostname not in YOUTUBE_HOSTS:
            raise ValueError('Only YouTube links are supported.')
        info = await extract_info(query)
    else:
        info = await extract_info(f'ytsearch1:{query}')

    if 'entries' in info:
        # a channel page contains nested playlists, only keep real videos
        return [Track.from_info(entry) for entry in info['entries'] if entry and entry.get('ie_key') == 'Youtube']

    track = Track.from_info(info)
    track.set_stream(info)
    return [track]


class GuildPlayer:
    """Plays the queue of one guild.

    A single task (`_run`) starts every song. The commands only edit the queue and stop the
    current song, then the task plays whatever is at the front of the queue.
    """

    def __init__(self, guild: discord.Guild):
        self.guild = guild
        self.queue: list[Track] = []
        self.loop = False
        self.text_channel: discord.abc.Messageable | None = None
        self._task: asyncio.Task | None = None
        self._queue_changed = asyncio.Event()
        self._voice_lock = asyncio.Lock()

    @property
    def voice(self) -> discord.VoiceClient | None:
        # `connect` always creates the default client
        return cast(discord.VoiceClient | None, self.guild.voice_client)

    @property
    def is_playing(self) -> bool:
        return self.voice is not None and self.voice.is_playing()

    @property
    def is_paused(self) -> bool:
        return self.voice is not None and self.voice.is_paused()

    async def connect(self, channel: discord.VoiceChannel | discord.StageChannel):
        async with self._voice_lock:
            if self.voice is not None and not self.voice.is_connected():
                await self.voice.disconnect(force=True)

            if self.voice is None:
                await channel.connect()
            elif self.voice.channel != channel and not (self.is_playing or self.is_paused):
                await self.voice.move_to(channel)

    async def disconnect(self):
        """Leave the voice channel. The queue is kept, so `/play` can continue it."""
        # the task must stop first, otherwise it starts the next song while disconnecting
        task, self._task = self._task, None
        if task is not None and task is not asyncio.current_task():
            task.cancel()
        async with self._voice_lock:
            if self.voice is not None:
                await self.voice.disconnect(force=True)

    def start(self):
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run())

    def add(self, tracks: list[Track]):
        self.queue.extend(tracks)
        self._queue_changed.set()

    def stop_current(self):
        if self.voice is not None:
            self.voice.stop()

    def _drop(self, track: Track):
        if self.queue and self.queue[0] is track:
            self.queue.pop(0)

    async def _send(self, *args, **kwargs) -> discord.Message | None:
        if self.text_channel is None:
            return None
        try:
            return await self.text_channel.send(*args, **kwargs)
        except discord.HTTPException as e:
            logger.warning('Can not send message in guild %s: %s', self.guild.id, e)
            return None

    async def _wait_for_queue(self) -> bool:
        """Wait until there is something to play. Return False when idle for too long."""
        self._queue_changed.clear()
        if self.queue:
            return True
        try:
            await asyncio.wait_for(self._queue_changed.wait(), IDLE_TIMEOUT)
        except asyncio.TimeoutError:
            return False
        return True

    async def _run(self):
        while True:
            if not await self._wait_for_queue():
                if self.voice is not None:
                    await self.disconnect()
                    await self._send(embed=discord.Embed(title='Idle for too long! Bye Bye~', color=discord.Color.red()))
                return

            if not self.queue:
                continue

            track = self.queue[0]
            try:
                await self._play(track)
            except Exception:
                logger.exception('Can not play %s', track.url)
                self._drop(track)
                await self._send(f'Can not play this track "{track.title}" skipping to next track.')
                continue

            if self.voice is None or not self.voice.is_connected():
                return  # someone disconnected the bot, keep the queue for the next /play

            if not self.loop:
                self._drop(track)

    async def _play(self, track: Track):
        """Play a track and wait until it ends."""
        stream_url = await track.take_stream_url()
        source = await discord.FFmpegOpusAudio.from_probe(stream_url, **FFMPEG_OPTIONS)

        # the track may have been skipped, or the bot disconnected, while it was loading
        voice = self.voice
        if not self.queue or self.queue[0] is not track or voice is None or not voice.is_connected():
            source.cleanup()
            return

        event_loop = asyncio.get_running_loop()
        finished = asyncio.Event()

        def after(error: Exception | None):  # called from the audio thread
            if error:
                logger.error('Error while playing %s: %s', track.url, error)
            event_loop.call_soon_threadsafe(finished.set)

        voice.play(source, after=after)
        message = None
        try:
            message = await self._send(embed=track.now_playing_embed())
            await finished.wait()
        finally:
            if message is not None:
                try:
                    await message.delete()
                except discord.HTTPException:
                    pass


class QueueView(discord.ui.View):
    """The queue with buttons to change the page. It always shows the current state of the player."""

    def __init__(self, player: GuildPlayer, page: int = 0):
        super().__init__(timeout=QUEUE_VIEW_TIMEOUT)
        self.player = player
        self.page = page
        self.message: discord.InteractionMessage | None = None

    def embed(self) -> discord.Embed:
        """Build the current page and update the buttons."""
        queue = self.player.queue
        pages = max(1, (len(queue) - 2) // QUEUE_PAGE_SIZE + 1)  # the first song has its own section
        self.page = max(0, min(self.page, pages - 1))
        self.previous_page.disabled = self.page == 0
        self.next_page.disabled = self.page == pages - 1

        emb = discord.Embed(title='🎶 Music Queue', color=discord.Color.blurple())
        if not queue:
            emb.description = 'No music in the queue. Use `/play` to add some!'
            return emb

        current = queue[0]
        if self.player.is_paused:
            status = '⏸️ Paused'
        elif self.player.is_playing:
            status = '▶️ Now Playing'
        else:
            status = '⏹️ Up First'
        if self.player.loop:
            status += ' · 🔁 Looping'
        lines = [f'**{status}**', current.link(), f'`{current.duration_text}` · {current.channel_name or "Unknown"}']

        start = 1 + self.page * QUEUE_PAGE_SIZE
        upcoming = queue[start:start + QUEUE_PAGE_SIZE]
        if upcoming:
            lines += ['', '**⏭️ Up Next**']
            # the numbers are the ones used by /jump and /remove
            lines += [f'`{number}.` {track.link()} `{track.duration_text}`' for number, track in enumerate(upcoming, start + 1)]
        emb.description = '\n'.join(lines)
        emb.set_thumbnail(url=current.thumbnail)

        total = sum(track.duration or 0 for track in queue if not track.is_live)
        songs = '1 song' if len(queue) == 1 else f'{len(queue)} songs'
        emb.set_footer(text=f'Page {self.page + 1}/{pages} · {songs} · Total {format_duration(total)}')
        return emb

    async def on_timeout(self):
        if self.message is not None:
            try:
                await self.message.edit(view=None)
            except discord.HTTPException:
                pass

    @discord.ui.button(emoji='◀️')
    async def previous_page(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.page -= 1
        await interaction.response.edit_message(embed=self.embed(), view=self)

    @discord.ui.button(emoji='▶️')
    async def next_page(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.page += 1
        await interaction.response.edit_message(embed=self.embed(), view=self)

    @discord.ui.button(emoji='🔄')
    async def refresh(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(embed=self.embed(), view=self)


class Music(commands.Cog, description="Commands for playing music from youtube."):
    def __init__(self, bot):
        self.bot = bot
        self.players: dict[int, GuildPlayer] = {}

    async def cog_unload(self):
        for player in self.players.values():
            await player.disconnect()

    def get_player(self, interaction: discord.Interaction) -> GuildPlayer:
        guild = interaction.guild
        assert guild is not None  # every command is guild only
        if guild.id not in self.players:
            self.players[guild.id] = GuildPlayer(guild)
        return self.players[guild.id]

    @app_commands.guild_only()
    @app_commands.command(name='play', description='Play music from youtube')
    @app_commands.describe(query='YouTube link, playlist link or keywords. Leave empty to resume.')
    async def play(self, interaction: discord.Interaction, query: str | None = None):
        user_voice = interaction.user.voice if isinstance(interaction.user, discord.Member) else None
        if user_voice is None or user_voice.channel is None:
            await interaction.response.send_message('You must be in a voice channel to use this command.')
            return

        player = self.get_player(interaction)
        query = query.strip() if query else None

        if not query:
            voice = player.voice
            if voice is not None and voice.is_playing():
                await interaction.response.send_message('Music is already playing.')
                return
            if voice is not None and voice.is_paused():
                voice.resume()
                await interaction.response.send_message('Resume playing music.')
                return
            if not player.queue:
                await interaction.response.send_message('No music in the queue.')
                return

        # connecting and searching can take longer than the 3 seconds discord allows
        await interaction.response.defer()
        if isinstance(interaction.channel, discord.abc.Messageable):
            player.text_channel = interaction.channel
        try:
            await player.connect(user_voice.channel)
        except (discord.DiscordException, asyncio.TimeoutError) as e:
            logger.warning('Can not join voice channel in guild %s: %r', interaction.guild_id, e)
            await interaction.followup.send('Can not join your voice channel.')
            return
        player.start()

        if not query:
            await interaction.followup.send('Resume playing music.')
            return

        try:
            tracks = await find_tracks(query)
        except ValueError as e:
            await interaction.followup.send(str(e))
            return
        except YoutubeDLError as e:
            logger.warning('Can not load %r: %s', query, e)
            await interaction.followup.send('Can not load this track. Please check the link and try again.')
            return

        if not tracks:
            await interaction.followup.send('No music found.')
            return

        player.add(tracks)
        if len(tracks) == 1:
            await interaction.followup.send(f'Added to the queue: {tracks[0].title}')
        else:
            await interaction.followup.send(f'{len(tracks)} songs added to the queue.')

    @app_commands.guild_only()
    @app_commands.command(name='pause', description='Pause the music')
    async def pause(self, interaction: discord.Interaction):
        voice = self.get_player(interaction).voice
        if voice is not None and voice.is_playing():
            voice.pause()
            await interaction.response.send_message('Music paused. ⏸️')
        else:
            await interaction.response.send_message('No music is playing.')

    @app_commands.guild_only()
    @app_commands.command(name='skip', description='Skip the current song')
    async def skip(self, interaction: discord.Interaction):
        player = self.get_player(interaction)
        if player.queue:
            player.queue.pop(0)
            player.stop_current()
            await interaction.response.send_message('Music skipped. ⏭️')
        else:
            await interaction.response.send_message('No music is playing.')

    @app_commands.guild_only()
    @app_commands.command(name='jump', description="Jump to a specific song in the queue(except current one).")
    async def jump(self, interaction: discord.Interaction, index: int):
        player = self.get_player(interaction)
        if 1 < index <= len(player.queue):
            del player.queue[:index - 1]
            player.stop_current()
            await interaction.response.send_message(f'Jumped to number {index} ⏭️')
        else:
            await interaction.response.send_message('Index out of range.')

    @app_commands.guild_only()
    @app_commands.command(name='remove', description="Remove a specific song from the queue.")
    async def remove(self, interaction: discord.Interaction, index: int):
        player = self.get_player(interaction)
        if 1 <= index <= len(player.queue):
            track = player.queue.pop(index - 1)
            if index == 1:  # the song currently playing
                player.stop_current()
            await interaction.response.send_message(f'Music removed: {track.title}')
        else:
            await interaction.response.send_message('Index out of range.')

    @app_commands.guild_only()
    @app_commands.command(name='loop', description='Change the loop state of the music currently playing.')
    async def loop(self, interaction: discord.Interaction):
        player = self.get_player(interaction)
        if player.is_playing or player.is_paused:
            player.loop = not player.loop
            await interaction.response.send_message('Looping the music.' if player.loop else 'Stop looping the music.')
        else:
            await interaction.response.send_message('No music is playing.')

    @app_commands.guild_only()
    @app_commands.command(name='queue', description='Show the current queue')
    async def queue(self, interaction: discord.Interaction, page: int = 1):
        player = self.get_player(interaction)
        if not player.queue:
            await interaction.response.send_message('No music in the queue.')
            return

        view = QueueView(player, page - 1)
        await interaction.response.send_message(embed=view.embed(), view=view)
        view.message = await interaction.original_response()

    @app_commands.guild_only()
    @app_commands.command(name='clear', description='Remove the queue except first one.')
    async def clear(self, interaction: discord.Interaction):
        player = self.get_player(interaction)
        if len(player.queue) > 1:
            del player.queue[1:]
            await interaction.response.send_message('Queue cleared.')
        else:
            await interaction.response.send_message('No music in the queue.')

    @app_commands.guild_only()
    @app_commands.command(name='leave', description="Leave voice channel")
    async def leave(self, interaction: discord.Interaction):
        player = self.get_player(interaction)
        if player.voice is None:
            await interaction.response.send_message('I am not in a voice channel.')
            return
        await interaction.response.defer()
        await player.disconnect()
        await interaction.followup.send('Bye Bye~. 👋')


async def setup(bot):
    await bot.add_cog(Music(bot))
