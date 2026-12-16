# Discord Bot Project

## Introduction
This project is a custom Discord bot designed to enhance the user experience on your Discord server. The bot is built using Python and the [discord.py](https://discordpy.readthedocs.io/en/stable/) library.

## Features
- **Custom Commands**: Responds to user-defined commands.
- **Music Playback**: Plays music from youtube.
- **Youtube Reminder**: Send notification on new video or stream.
- **Image Downloader**: Download Image from Instagram or Twitter.

## Local Installation
1. Clone the repository:
    ```bash
    git clone https://github.com/ATREE01/DISCORD_BOT.git
    ```
2. Navigate to the project directory:
    ```bash
    cd discord-bot
    ```
3. Install the required dependencies with [uv](https://docs.astral.sh/uv/getting-started/installation/):
    ```bash
    uv sync
    ```
4. The youtube reminder needs a PostgreSQL database. Start one with `docker compose -f postgreSql-compose.yml up -d` and set `DB_HOST=localhost` in `.env`.
5. Ensure you have `FFmpeg` installed on your system, as it is required for music playback.

## Docker Deploy
1. Create the `.env` file and fill in your bot token (`DB_HOST` can stay empty, it is set by docker compose):
    ```bash
    cp .env.example .env
    ```
2. Build and start the bot together with the database:
    ```bash
    docker compose up -d
    ```

## Configuration
1. Create a `.env` file in the project directory and add your Discord bot token:
    ```env
    TOKEN=your_bot_token_here
    ```

## Usage
Start the bot by running:
```bash
uv run bot.py
```

## Update Dependencies
YouTube changes often. If music playback or the youtube reminder stops working, update `yt-dlp` first (`gallery-dl` for Twitter images):
```bash
uv lock --upgrade-package yt-dlp --upgrade-package gallery-dl
uv sync
```
When using Docker, rebuild the image afterwards with `docker compose up --build`.
