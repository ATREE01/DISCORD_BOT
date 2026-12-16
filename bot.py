import discord
from discord.ext import commands
from discord import app_commands

import os
import logging
from dotenv import load_dotenv
load_dotenv()

import time
from colorama import Back, Fore, Style

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(name)s - %(message)s')
logger = logging.getLogger(__name__)

class Bot(commands.Bot):
    def __init__(self):
        super().__init__(command_prefix="$",intents=discord.Intents().all(), heartbeat_timeout=100)
    
    disable_cogs: list[str] = []
    
    async def setup_hook(self):
        for filename in os.listdir("./cogs"):
            if filename in self.disable_cogs:
                continue
            if filename.endswith(".py"):
                try:
                    await bot.load_extension(f"cogs.{filename[:-3]}")
                except commands.ExtensionError:
                    # e.g. without the database only the youtube reminder is unavailable
                    logger.exception(f"Can not load {filename}")

    async def on_ready(self):
        await bot.change_presence(activity=discord.Game(name="/help for more inforemation"))
        prefx = (Back.BLACK + Fore.GREEN + time.strftime("%H:%M:%S", time.localtime()) + Back.RESET + Fore.WHITE + Style.BRIGHT)
        logger.info(prefx + f' Logged in as: {self.user}')
        sycned = await bot.tree.sync()
        logger.info(prefx + f" Slash CMDS Synced {len(sycned)} Commands")

bot = Bot()

@bot.tree.command(name='help',description = "Shows help for ATREE_BOT's slash commands.")
@app_commands.describe(command = "The command to get help for")
async def help(interaction: discord.Interaction, command: str | None = None):
    
    emb = discord.Embed(title='Shows help for ATREE_BOT\'s slash commands.', color=discord.Color.blue(),
                        description=f'Use `/help <command>` to gain more information about that command 'f':smiley:\n')
    
    # iterating trough cogs
    if command == None:
        commands = []
        for cog_name, cog in bot.cogs.items():
            emb.add_field(name=f'`{cog_name}`', value=f"Description: {cog.description} ", inline=False)
            commands_name = ''
            for cmd in cog.get_app_commands():
                commands.append(cmd.name)
                if len(commands_name):
                    commands_name += ','    
                commands_name += f'`/{cmd.name}`'
            emb.add_field(name=f"{commands_name}",value='', inline=False)
            
        for cmd in bot.tree.get_commands():
            if cmd.name not in commands:
                emb.add_field(name=f'`/{cmd.name}`', value=f"Description: {getattr(cmd, 'description', '')}",inline=False)
    else :
        flag = False
        for cmd in bot.tree.get_commands():
            if cmd.name == command:
                flag = True
                emb.add_field(name=f'`{cmd.name}`', value=f'Description: {getattr(cmd, "description", "")}',inline=False)
                break
        if not flag:
            emb.add_field(name='The command doesn\'t exist. Plese check the name of the command.',value='',inline=False)
    
    await interaction.response.send_message(embed = emb)

if __name__ == '__main__':
    token = os.getenv("TOKEN")
    if not token:
        raise SystemExit("TOKEN is not set. Please add it to the .env file.")
    bot.run(token)
