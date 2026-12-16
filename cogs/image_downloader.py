import asyncio
import io
import json
import logging
import re
import sys

import discord
import requests
from discord import app_commands
from discord.ext import commands

logger = logging.getLogger(__name__)

TWITTER_URL = re.compile(r'https?://(?:www\.|mobile\.)?(?:twitter|x)\.com/(\w+)/status/(\d+)')
INSTAGRAM_URL = re.compile(r'https?://(?:www\.)?instagram\.com/(?:[\w.]+/)?(?:p|reel)/([\w-]+)')

FILES_PER_MESSAGE = 10  # limit of discord
REQUEST_TIMEOUT = 30
EXTENSIONS = {'image/jpeg': 'jpg', 'image/png': 'png', 'image/webp': 'webp', 'image/gif': 'gif'}


async def get_twitter_images(user: str, tweet_id: str) -> list[str]:
    """Let gallery-dl find the images, it is updated whenever the website changes."""
    process = await asyncio.create_subprocess_exec(
        sys.executable, '-m', 'gallery_dl', '--config-ignore', '--get-urls',
        '--filter', "extension in ('jpg', 'jpeg', 'png', 'webp')",
        f'https://x.com/{user}/status/{tweet_id}',
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), REQUEST_TIMEOUT * 2)
    except asyncio.TimeoutError:
        process.kill()
        await process.wait()
        raise
    if process.returncode != 0:
        raise RuntimeError(f'gallery-dl failed: {stderr.decode(errors="replace").strip()}')
    # lines starting with "| " are fallbacks of the url above them
    return [line for line in stdout.decode().splitlines() if line.startswith('https://')]


def get_instagram_images(shortcode: str) -> list[str]:
    """Read the post from the embed page, which is the only one that works without login."""
    response = requests.get(
        f'https://www.instagram.com/p/{shortcode}/embed/captioned/',
        headers={'User-Agent': 'Mozilla/5.0'},
        timeout=REQUEST_TIMEOUT,
    )
    response.raise_for_status()
    return parse_instagram_embed(response.text)


def parse_instagram_embed(html: str) -> list[str]:
    # the page contains the data of the post as a JSON string inside of another JSON
    match = re.search(r'"contextJSON":("(?:[^"\\]|\\.)*")', html)
    if match:
        context = json.loads(json.loads(match[1]))
        media = (context.get('gql_data') or {}).get('shortcode_media')
        if media:
            children = (media.get('edge_sidecar_to_children') or {}).get('edges') or []
            nodes = [edge['node'] for edge in children] or [media]
            return [node['display_url'] for node in nodes if not node.get('is_video')]

    # posts with a single image may only have the <img> tag
    match = re.search(r'<img[^>]*class="EmbeddedMediaImage"[^>]*?\ssrc="([^"]+)"', html)
    return [match[1].replace('&amp;', '&')] if match else []


def download(url: str) -> tuple[bytes, str]:
    """Return the content and the file extension of an image."""
    response = requests.get(url, timeout=REQUEST_TIMEOUT)
    response.raise_for_status()
    content_type = response.headers.get('Content-Type', '').split(';')[0]
    return response.content, EXTENSIONS.get(content_type, 'jpg')


class ImageDownloader(commands.Cog, description="Use to download photo from website."):
    def __init__(self, bot):
        self.bot = bot

    @app_commands.command(name='download_img', description="download img from instagram or twitter")
    @app_commands.describe(url='Link of an Instagram or Twitter (X) post')
    async def download_img(self, interaction: discord.Interaction, url: str):
        twitter = TWITTER_URL.match(url.strip())
        instagram = INSTAGRAM_URL.match(url.strip())
        if not twitter and not instagram:
            await interaction.response.send_message('Please give the link of an Instagram or Twitter (X) post.')
            return

        await interaction.response.defer()
        try:
            if twitter:
                image_urls = await get_twitter_images(twitter[1], twitter[2])
            else:
                assert instagram is not None
                image_urls = await asyncio.to_thread(get_instagram_images, instagram[1])
            images = await asyncio.gather(*(asyncio.to_thread(download, image_url) for image_url in image_urls))
        except Exception:
            logger.exception('Can not download images from %s', url)
            await interaction.followup.send('Some error occured. Please check the url and try again.')
            return

        if not images:
            await interaction.followup.send('No image found. The post may be private, deleted, or only contain videos.')
            return

        # send as many images as possible in one message, without exceeding the upload limit
        batch: list[discord.File] = []
        batch_size = 0
        for number, (image_url, (content, extension)) in enumerate(zip(image_urls, images), 1):
            if len(content) > interaction.filesize_limit:
                await interaction.followup.send(f'Image {number} is too large to upload: {image_url}')
                continue
            if batch and (len(batch) == FILES_PER_MESSAGE or batch_size + len(content) > interaction.filesize_limit):
                await interaction.followup.send(files=batch)
                batch, batch_size = [], 0
            batch.append(discord.File(io.BytesIO(content), f'image_{number}.{extension}'))
            batch_size += len(content)
        if batch:
            await interaction.followup.send(files=batch)


async def setup(bot):
    await bot.add_cog(ImageDownloader(bot))
