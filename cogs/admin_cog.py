from __future__ import annotations

from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from ui.readme_view import build_readme_embed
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

    @app_commands.command(
        name="readme",
        description="Post a clean Student User Manual & FAQ embed in this channel (or another chosen channel).",
    )
    @app_commands.describe(
        channel="Optional text channel to post the guide in (defaults to the channel where you run this command)",
    )
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.guild_only()
    async def cmd_readme(
        self,
        interaction: discord.Interaction,
        channel: discord.TextChannel | None = None,
    ) -> None:
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            return
        if not (interaction.user.guild_permissions.manage_guild or interaction.user.guild_permissions.administrator):
            await interaction.response.send_message(
                "You need the **Manage Server** permission to run `/readme`.",
                ephemeral=True,
            )
            return

        target = channel or interaction.channel
        if target is None or not hasattr(target, "send") or isinstance(target, discord.DMChannel):
            await interaction.response.send_message(
                "⚠️ Couldn't post here — please run `/readme` inside a server text channel or select `channel`.",
                ephemeral=True,
            )
            return

        me = interaction.guild.me
        if me is not None and hasattr(target, "permissions_for"):
            perms = target.permissions_for(me)
            need_send = perms.send_messages_in_threads if isinstance(target, discord.Thread) else perms.send_messages
            missing: list[str] = []
            if not perms.view_channel:
                missing.append("View Channel")
            if not need_send:
                missing.append("Send Messages in Threads" if isinstance(target, discord.Thread) else "Send Messages")
            if not perms.embed_links:
                missing.append("Embed Links")
            if missing:
                await interaction.response.send_message(
                    f"⚠️ I'm missing permission(s) in {target.mention}: `" + "`, `".join(missing) + "`.",
                    ephemeral=True,
                )
                return

        await interaction.response.defer(ephemeral=True)
        gs = await self.bot.db.get_guild_settings(interaction.guild.id)
        rooms = await self.bot.db.get_guild_rooms(interaction.guild.id)
        embed = build_readme_embed(interaction.guild.name, gs=gs, rooms=rooms, guild=interaction.guild)

        try:
            await target.send(embed=embed)  # type: ignore[union-attr]
        except discord.Forbidden:
            await interaction.followup.send(
                f"⚠️ I don't have permission to send embeds in {target.mention}. Check **Send Messages** & **Embed Links**.",
                ephemeral=True,
            )
            return
        except discord.HTTPException as exc:
            await interaction.followup.send(
                f"⚠️ Discord rejected posting the guide in {target.mention}: `{exc}`",
                ephemeral=True,
            )
            return

        await interaction.followup.send(
            f"✅ Posted the Student User Manual & FAQs in {target.mention}!",
            ephemeral=True,
        )


async def setup(bot: StudyBot) -> None:
    await bot.add_cog(AdminCog(bot))
