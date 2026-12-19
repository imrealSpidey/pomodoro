from __future__ import annotations

from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from ui.setup_view import SetupWizardView, build_setup_embed

if TYPE_CHECKING:
    from bot import StudyBot


class AdminCog(commands.Cog):
    def __init__(self, bot: StudyBot):
        self.bot = bot

    @app_commands.command(
        name="setup",
        description="Interactive wizard to configure Pomodoro VCs, Join-to-Create hub, check-ins, and panels.",
    )
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.guild_only()
    async def cmd_setup(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            return
        if not (interaction.user.guild_permissions.manage_guild or interaction.user.guild_permissions.administrator):
            await interaction.response.send_message(
                "You need the **Manage Server** permission to run `/setup`.",
                ephemeral=True,
            )
            return

        gs = await self.bot.db.get_guild_settings(interaction.guild.id)
        embed = await build_setup_embed(self.bot, interaction.guild)
        view = SetupWizardView(self.bot, interaction.guild, gs)
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)


async def setup(bot: StudyBot) -> None:
    await bot.add_cog(AdminCog(bot))
