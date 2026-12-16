import asyncio
import logging
import os
import re
import time
from typing import Any
from urllib.parse import unquote

import discord
import yt_dlp
from discord import app_commands
from discord.ext import commands, tasks
from sqlalchemy import URL, create_engine, select
from sqlalchemy.orm import sessionmaker
from yt_dlp.utils import DownloadError

from models.base import Base, GuildTextChannel, LastStream, LastVideo, Reminder, YoutubeChannel

logger = logging.getLogger(__name__)

CHECK_INTERVAL = 15  # minutes
REMIND_BEFORE = 30 * 60  # seconds before a stream starts
RECENT_COUNT = 15  # how many videos / streams of a channel are checked

CHANNEL_URL = re.compile(r'https?://(?:www\.|m\.)?youtube\.com/@([^/?#\s]+)')


def get_tab(channel: str, tab: str) -> list[dict[str, Any]]:
    """List the newest entries of a channel tab ("videos" or "streams"), newest first."""
    try:
        with yt_dlp.YoutubeDL({
            'quiet': True,
            'no_warnings': True,
            'extract_flat': 'in_playlist',
            'playlistend': RECENT_COUNT,
        }) as ydl:
            info = dict(ydl.extract_info(f'https://www.youtube.com/@{channel}/{tab}', download=False))
    except DownloadError as e:
        if 'does not have a' in str(e):  # e.g. a channel that never streamed has no "streams" tab
            return []
        raise
    entries: Any = info.get('entries') or []
    return [{**entry, 'channel': info.get('channel') or channel} for entry in entries if entry]


def get_start_time(url: str) -> int | None:
    """Get the scheduled start of an upcoming stream as a unix timestamp."""
    with yt_dlp.YoutubeDL({'quiet': True, 'no_warnings': True, 'ignore_no_formats_error': True}) as ydl:
        return ydl.extract_info(url, download=False).get('release_timestamp')


def find_new_videos(videos: list[dict[str, Any]], last_url: str | None) -> list[dict[str, Any]]:
    """Return the videos uploaded after `last_url`, oldest first.

    When `last_url` isn't in the list (first check, deleted video, or the bot was offline for long)
    it's unknown which ones are new, so nothing is returned instead of announcing old videos.
    """
    urls = [video['url'] for video in videos]
    if last_url not in urls:
        return []
    return videos[:urls.index(last_url)][::-1]


class YoutubeReminder(commands.Cog, description="Commands for youtube remineder"):
    def __init__(self, bot):
        self.bot = bot
        self.Session = self.init_database()

    async def cog_load(self):
        self.detect_update.start()

    async def cog_unload(self):
        self.detect_update.cancel()

    def init_database(self):
        engine = create_engine(URL.create(
            'postgresql+psycopg2',
            username=os.getenv('POSTGRES_USER'),
            password=os.getenv('POSTGRES_PASSWORD'),
            host=os.getenv('DB_HOST') or 'localhost',
            port=int(os.getenv('DB_PORT') or 5432),
            database=os.getenv('POSTGRES_DB'),
        ), pool_pre_ping=True)
        Base.metadata.create_all(engine)
        return sessionmaker(bind=engine)

    @app_commands.command(name='set_channel', description="Set this channel for remind message")
    @app_commands.guild_only()
    async def set_channel(self, interaction: discord.Interaction):
        with self.Session.begin() as session:
            session.merge(GuildTextChannel(
                guild_id=str(interaction.guild_id),
                text_channel_id=str(interaction.channel_id),
            ))
        await interaction.response.send_message("Setting complete.")

    @app_commands.command(name="add_youtube_channel", description="Add youtube channel you want to receive remind.")
    @app_commands.describe(channel_url="e.g. \"https://www.youtube.com/@*channel_name*\"")
    @app_commands.guild_only()
    async def add_channel(self, interaction: discord.Interaction, channel_url: str):
        guild_id = str(interaction.guild_id)
        match = CHANNEL_URL.match(channel_url.strip())
        if not match:
            await interaction.response.send_message("Please check your URL and try again.")
            return
        channel = unquote(match[1])

        with self.Session() as session:
            if session.get(GuildTextChannel, guild_id) is None:
                await interaction.response.send_message("Haven't set the channel for remind. Must use \"set_channel\" first.")
                return
            if session.get(Reminder, (guild_id, channel)) is not None:
                await interaction.response.send_message("Channel already existed.")
                return

        await interaction.response.defer()
        try:
            videos = await asyncio.to_thread(get_tab, channel, 'videos')
        except DownloadError as e:
            logger.warning('Can not find youtube channel %s: %s', channel, e)
            await interaction.followup.send("Can not find this channel. Please check your URL and try again.")
            return

        with self.Session.begin() as session:
            session.merge(YoutubeChannel(channel_name=channel))
            session.flush()
            # only videos uploaded from now on are new, unless another server already follows the channel
            followed = session.scalar(select(Reminder).filter_by(channel_name=channel).limit(1)) is not None
            if videos and not followed:
                session.merge(LastVideo(channel_name=channel, video_link=videos[0]['url']))
            session.merge(Reminder(guild_id=guild_id, channel_name=channel))
        await interaction.followup.send("Channel added successfully.")

    @app_commands.command(name="show_remind_list", description="Show youtube channel in remind list.")
    @app_commands.guild_only()
    async def show_remind_list(self, interaction: discord.Interaction):
        with self.Session() as session:
            channels = session.scalars(
                select(Reminder.channel_name).filter_by(guild_id=str(interaction.guild_id)).order_by(Reminder.channel_name)
            ).all()

        emb = discord.Embed(title='List of channel to be remind.', color=discord.Color.blue())
        emb.description = '\n'.join(f'`{channel}`' for channel in channels)[:4096] or 'You haven\'t add any channel yet!'
        await interaction.response.send_message(embed=emb)

    @app_commands.command(name="remove_youtube_channel", description="Remove channel setted for remind.")
    @app_commands.describe(name="e.g. @\"channelname\"")
    @app_commands.guild_only()
    async def remove_channel(self, interaction: discord.Interaction, name: str):
        with self.Session.begin() as session:
            reminder = session.get(Reminder, (str(interaction.guild_id), name.strip().removeprefix('@')))
            if reminder is not None:
                session.delete(reminder)
        if reminder is not None:
            await interaction.response.send_message("Successfully remove channel.")
        else:
            await interaction.response.send_message("Please check the name and try again.")

    async def notify(self, channel: str, message: str):
        """Send a message to every server following the channel."""
        with self.Session() as session:
            text_channel_ids = session.scalars(
                select(GuildTextChannel.text_channel_id)
                .join(Reminder, Reminder.guild_id == GuildTextChannel.guild_id)
                .where(Reminder.channel_name == channel)
            ).all()

        for text_channel_id in text_channel_ids:
            text_channel = self.bot.get_channel(int(text_channel_id))
            if text_channel is None:
                logger.warning('Text channel %s does not exist anymore', text_channel_id)
                continue
            try:
                await text_channel.send(message)
            except discord.HTTPException as e:
                logger.error('Failed to send message to channel %s: %s', text_channel_id, e)

    async def check_videos(self, channel: str):
        videos = await asyncio.to_thread(get_tab, channel, 'videos')
        if not videos:
            return

        with self.Session.begin() as session:
            last = session.get(LastVideo, channel)
            new_videos = find_new_videos(videos, last.video_link if last else None)
            session.merge(LastVideo(channel_name=channel, video_link=videos[0]['url']))

        for video in new_videos:
            await self.notify(channel, f"**Video reminder**\n{video['channel']} upload a new video\n{video['url']}")

    async def check_streams(self, channel: str):
        streams = await asyncio.to_thread(get_tab, channel, 'streams')
        now = time.time()
        starting = []
        for stream in streams:
            if stream.get('live_status') != 'is_upcoming':
                continue
            start = await asyncio.to_thread(get_start_time, stream['url'])
            # streams can be late, but ignore waiting rooms that were abandoned
            if start is not None and abs(start - now) <= REMIND_BEFORE:
                starting.append((start, stream))
        if not starting:
            return

        # only the last stream is stored, so handle one at a time
        start, stream = min(starting, key=lambda item: item[0])
        with self.Session.begin() as session:
            last = session.get(LastStream, channel)
            if last is not None and last.stream_link == stream['url']:
                return
            session.merge(LastStream(channel_name=channel, stream_link=stream['url']))

        # discord shows <t:...> in the timezone of each user
        await self.notify(channel, f"**New stream at <t:{start}:t> (<t:{start}:R>)**\n"
                                   f"{stream['channel']} has a new stream:\n{stream.get('title')}\n{stream['url']}")

    @tasks.loop(minutes=CHECK_INTERVAL)
    async def detect_update(self):
        try:
            with self.Session() as session:
                channels = session.scalars(select(Reminder.channel_name).distinct()).all()
        except Exception:  # an unhandled exception would stop the loop forever
            logger.exception('Can not read the remind list')
            return

        logger.info('Checking %d youtube channels', len(channels))
        for channel in channels:
            for check in (self.check_videos, self.check_streams):
                try:
                    await check(channel)
                except Exception:
                    logger.exception('%s failed for %s', check.__name__, channel)

    @detect_update.before_loop
    async def before_detect(self):
        await self.bot.wait_until_ready()


async def setup(bot):
    await bot.add_cog(YoutubeReminder(bot))
