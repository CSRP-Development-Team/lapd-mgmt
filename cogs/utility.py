import discord
from discord.ext import commands
from discord import app_commands
import time
import io
import contextlib
import logging
import asyncio

from config import LATENCY_API_URL, LOG_SERVER_AUTH, is_support, is_bot_dev
from cogs.helpers import (
    BLANK_COLOR, LAPD_ICON, ONLINE,
    success_embed, error_embed, info_embed, brand_footer, embed_description,
    api_get, generalised_interaction_check_failure,
)
from cogs.settings import member_has_rank_or_higher
from lib.claude_runner import ClaudeRunControl, stream_claude_prompt

start_time = time.time()
CLAUDE_PREVIEW_LIMIT = 1200
CLAUDE_CONTEXT_LIMIT = 6000


def _truncate_tail(value: str, limit: int) -> str:
    value = value.strip()
    if len(value) <= limit:
        return value
    return f"...\n{value[-limit:]}"


def _sanitize_codeblock(value: str) -> str:
    return value.replace("```", "​`​`​`")


class ClaudeReplyModal(discord.ui.Modal, title="Reply to Claude"):
    reply_prompt = discord.ui.TextInput(
        label="Follow-up Prompt",
        style=discord.TextStyle.paragraph,
        max_length=4000,
    )

    def __init__(self, session_view: "ClaudeSessionView"):
        super().__init__()
        self.session_view = session_view

    async def on_submit(self, interaction: discord.Interaction):
        await self.session_view.start_follow_up(interaction, self.reply_prompt.value)


class ClaudeSessionView(discord.ui.View):
    def __init__(self, cog: "Utility", ctx: commands.Context, prompt: str):
        super().__init__(timeout=3600)
        self.cog = cog
        self.ctx = ctx
        self.owner = ctx.author
        self.prompt = prompt
        self.message: discord.Message | None = None
        self.control: ClaudeRunControl | None = None
        self.latest_stdout = ""
        self.latest_stderr = ""
        self.last_return_code: int | None = None
        self.last_error: str | None = None
        self.run_task: asyncio.Task | None = None
        self.finished = False
        self.stop_requested = False
        self.timed_out = False
        self._set_button_states()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner.id:
            await generalised_interaction_check_failure(interaction)
            return False
        return True

    def _set_button_states(self) -> None:
        if self.timed_out:
            for child in self.children:
                child.disabled = True
            return
        self.reply_button.disabled = not self.finished
        self.stop_button.disabled = self.finished
        self.restart_button.disabled = not self.finished

    def build_embed(self) -> discord.Embed:
        summary = []
        if self.last_error:
            summary.append("> **Status:** Failed to Start")
        elif self.finished:
            if self.stop_requested:
                summary.append("> **Status:** Stopped")
            else:
                summary.append(f"> **Status:** {'Completed' if self.last_return_code == 0 else 'Failed'}")
            if self.last_return_code is not None:
                summary.append(f"> **Exit Code:** `{self.last_return_code}`")
            summary.append("> **Controls:** Use `Reply to Claude` below to continue this session")
        else:
            summary.append("> **Status:** Running")
            summary.append("> **Controls:** Use `Stop Claude` below to cancel this run")
        summary.append(f"> **User:** {self.owner.mention}")
        summary.append(f"> **Prompt:** `{self.prompt[:200]}`")
        if self.latest_stdout.strip():
            preview = _sanitize_codeblock(_truncate_tail(self.latest_stdout, CLAUDE_PREVIEW_LIMIT))
            summary.append(f"**Stdout Preview:**\n```\n{preview}\n```")
        filtered_stderr = "\n".join(
            line for line in self.latest_stderr.splitlines()
            if "no stdin data received" not in line
        )
        if filtered_stderr.strip():
            preview = _sanitize_codeblock(_truncate_tail(filtered_stderr, CLAUDE_PREVIEW_LIMIT))
            summary.append(f"**Stderr Preview:**\n```\n{preview}\n```")
        if self.last_error:
            summary.append(f"> **Error:** `{self.last_error[:300]}`")

        description = "\n".join(summary)
        if len(description) > 4000:
            description = description[:4000] + "\n..."

        embed = discord.Embed(
            title="Claude Command Complete" if self.finished else "Claude Command Running",
            description=description,
            color=BLANK_COLOR if (self.last_return_code in (None, 0) and not self.last_error) else discord.Color.red(),
        )
        author_name = self.ctx.guild.name if self.ctx.guild else self.owner.display_name
        embed.set_author(
            name=author_name,
            icon_url=self.ctx.guild.icon.url if self.ctx.guild and self.ctx.guild.icon else "",
        )
        brand_footer(embed)
        return embed

    async def refresh_message(self) -> None:
        self._set_button_states()
        if not self.message:
            return
        try:
            await self.message.edit(embed=self.build_embed(), view=self)
        except discord.HTTPException as exc:
            logging.warning("Failed to update Claude session embed: %s", exc)

    def _build_follow_up_prompt(self, prompt: str) -> str:
        prior_stdout = _truncate_tail(self.latest_stdout, CLAUDE_CONTEXT_LIMIT) or "(no stdout)"
        prior_stderr = _truncate_tail(self.latest_stderr, CLAUDE_CONTEXT_LIMIT // 2) or "(no stderr)"
        return (
            "Continue this Claude task using the previous run as context.\n\n"
            f"Previous prompt:\n{self.prompt}\n\n"
            f"Previous stdout:\n{prior_stdout}\n\n"
            f"Previous stderr:\n{prior_stderr}\n\n"
            f"Follow-up request:\n{prompt}"
        )

    async def _send_output_file(self) -> None:
        output_sections = []
        if self.latest_stdout.strip():
            output_sections.append(self.latest_stdout.strip())
        if self.last_error:
            output_sections.append(f"ERROR\n{'=' * 5}\n{self.last_error}")

        if not output_sections:
            return

        with contextlib.suppress(discord.HTTPException):
            output_file = discord.File(
                io.BytesIO("\n\n".join(output_sections).encode("utf-8")),
                filename="claude-output.txt",
            )
            await self.ctx.send(file=output_file)

    async def start_run(self, prompt: str) -> None:
        self.prompt = prompt
        self.latest_stdout = ""
        self.latest_stderr = ""
        self.last_return_code = None
        self.last_error = None
        self.finished = False
        self.stop_requested = False
        self.control = ClaudeRunControl()
        await self.refresh_message()

        async def on_update(stdout_text: str, stderr_text: str, finished: bool):
            self.latest_stdout = stdout_text
            self.latest_stderr = stderr_text
            if not finished:
                await self.refresh_message()

        try:
            return_code, stdout, stderr = await stream_claude_prompt(
                prompt,
                on_update=on_update,
                update_interval=15,
                control=self.control,
            )
            self.last_return_code = return_code
            self.latest_stdout = stdout
            self.latest_stderr = stderr
        except OSError as exc:
            self.last_error = str(exc)
        finally:
            self.finished = True
            self.control = None
            if self.cog._active_claude_sessions.get(self.owner.id) is self:
                self.cog._active_claude_sessions.pop(self.owner.id, None)
            await self._send_output_file()
            await self.refresh_message()

    async def start_follow_up(self, interaction: discord.Interaction, reply_prompt: str) -> None:
        if not self.finished:
            await interaction.response.send_message(
                embed=error_embed("Claude Busy", "Wait for the current Claude run to finish before replying."),
                ephemeral=True,
            )
            return

        if self.run_task and not self.run_task.done():
            await interaction.response.send_message(
                embed=error_embed("Claude Busy", "A follow-up run is already starting."),
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=False)
        follow_up_prompt = self._build_follow_up_prompt(reply_prompt)
        self.cog._active_claude_sessions[self.owner.id] = self
        self.cog._track_claude_session_task(self, self.start_run(follow_up_prompt))
        await interaction.followup.send("Started follow-up Claude run.", ephemeral=True)

    @discord.ui.button(label="Reply to Claude", style=discord.ButtonStyle.primary)
    async def reply_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(ClaudeReplyModal(self))

    @discord.ui.button(label="Stop Claude", style=discord.ButtonStyle.danger)
    async def stop_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.finished or self.control is None:
            await interaction.response.send_message(
                embed=info_embed("Claude Not Running", "There is no active Claude process to stop."),
                ephemeral=True,
            )
            return

        self.stop_requested = True
        await interaction.response.defer(ephemeral=True, thinking=False)
        await self.control.stop()
        await interaction.followup.send("Stopping the active Claude run.", ephemeral=True)

    @discord.ui.button(label="Restart Bot", style=discord.ButtonStyle.secondary)
    async def restart_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not self.finished:
            await interaction.response.send_message(
                embed=error_embed("Claude Running", "Wait for the Claude run to finish before restarting."),
                ephemeral=True,
            )
            return

        await interaction.response.send_message(
            embed=success_embed("Restarting", "Restarting bot with PM2..."),
            ephemeral=True,
        )
        asyncio.create_task(self._pm2_restart())

    async def _pm2_restart(self) -> None:
        await asyncio.sleep(1.0)
        try:
            process = await asyncio.create_subprocess_exec(
                "pm2", "restart", "bot",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            await process.communicate()
        except Exception as exc:
            logging.error("Failed to restart bot with pm2: %s", exc)

    async def on_timeout(self):
        if self.run_task and not self.run_task.done():
            return
        self.timed_out = True
        await self.refresh_message()


class Utility(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.start_time = start_time
        self._active_claude_sessions: dict[int, ClaudeSessionView] = {}

    def _iter_slash_commands(self):
        for command in self.bot.tree.walk_commands():
            if isinstance(command, app_commands.ContextMenu):
                continue
            yield command

    def _command_lookup(self):
        return {
            command.qualified_name.lower(): command
            for command in self._iter_slash_commands()
        }

    def _command_parameters(self, command) -> str:
        params = getattr(command, "parameters", [])
        if isinstance(params, dict):
            params = params.values()

        parts = []
        for param in params:
            display_name = getattr(param, "display_name", None) or getattr(param, "name", None)
            if not display_name:
                continue
            required = getattr(param, "required", False)
            parts.append(f"<{display_name}>" if required else f"[{display_name}]")
        return " ".join(parts) if parts else "None"

    def _track_claude_session_task(self, session_view: ClaudeSessionView, coro) -> None:
        task = asyncio.create_task(coro)
        session_view.run_task = task

        def _consume_task_result(completed_task: asyncio.Task) -> None:
            with contextlib.suppress(asyncio.CancelledError):
                exc = completed_task.exception()
                if exc is not None:
                    logging.error(
                        "Unhandled error in Claude session task",
                        exc_info=(type(exc), exc, exc.__traceback__),
                    )

        task.add_done_callback(_consume_task_result)

    def _command_category(self, qualified_name: str) -> str:
        exact_map = {
            "ban": "Moderation",
            "clear_all_modlogs": "Moderation",
            "clear_modlogs": "Moderation",
            "infract": "Moderation",
            "kick": "Moderation",
            "lookup": "Moderation",
            "modlogs": "Moderation",
            "moderationsync": "Moderation",
            "mute": "Moderation",
            "unban": "Moderation",
            "unmute": "Moderation",
            "warn": "Moderation",
            "demote": "Staff",
            "retire": "Staff",
            "reinstate": "Staff",
            "infract2": "Staff",
            "promote": "Staff",
            "promote2": "Staff",
            "afk": "Fun",
            "trivia": "Fun",
            "1v1trivia": "Fun",
            "remindme": "Fun",
            "ship": "Fun",
            "coinflip": "Fun",
            "8ball": "Fun",
            "avatar": "Fun",
            "dog": "Fun",
            "cat": "Fun",
            "join": "Music",
            "leave": "Music",
            "play": "Music",
            "search": "Music",
            "skip": "Music",
            "pause": "Music",
            "resume": "Music",
            "stop": "Music",
            "queue": "Music",
            "nowplaying": "Music",
            "loop": "Music",
            "shuffle": "Music",
            "removesong": "Music",
            "clear": "Music",
            "volume": "Music",
            "ari": "Music",
            "endari": "Music",
            "tts": "Music",
            "speak": "Music",
            "ttsstatus": "Music",
            "ttsengine": "Music",
            "ttslang": "Music",
            "deploy": "Misc",
            "enddeploy": "Misc",
            "training": "Staff",
            "training request": "Staff",
            "open": "Tickets",
            "close": "Tickets",
            "closerequest": "Tickets",
            "add": "Tickets",
            "remove": "Tickets",
            "rename": "Tickets",
            "claim": "Tickets",
            "unclaim": "Tickets",
            "transfer": "Tickets",
            "transcript": "Tickets",
            "inactive": "Tickets",
            "tickets": "Tickets",
            "ticketlist": "Tickets",
            "ticketblacklist": "Tickets",
        }
        return exact_map.get(qualified_name, "Utility")

    @commands.hybrid_command(name="ping", description="Shows the bot's latency.")
    async def ping(self, ctx):
        bot_latency = round(self.bot.latency * 1000)
        api_latency = "N/A"
        try:
            headers = {"Authorization": LOG_SERVER_AUTH}
            status, data = await api_get(LATENCY_API_URL, headers=headers, timeout=5)
            if data:
                api_latency = data.get('latency', 'N/A')
        except Exception:
            pass

        embed = discord.Embed(
            title="Pong!",
            description=(
                f"> **Bot Latency:** `{bot_latency}ms`\n"
                f"> **API Latency:** `{api_latency}`"
            ),
            color=BLANK_COLOR,
        )
        embed.set_author(name=ctx.guild.name, icon_url=ctx.guild.icon.url if ctx.guild.icon else "")
        brand_footer(embed)
        await ctx.send(embed=embed)

    @commands.command(name="uptime", help="Shows how long the bot has been online.")
    async def uptime(self, ctx):
        uptime_seconds = int(time.time() - self.start_time)
        days, remainder = divmod(uptime_seconds, 86400)
        hours, remainder = divmod(remainder, 3600)
        minutes, seconds = divmod(remainder, 60)

        parts = []
        if days:
            parts.append(f"**{days}**d")
        if hours:
            parts.append(f"**{hours}**h")
        if minutes:
            parts.append(f"**{minutes}**m")
        parts.append(f"**{seconds}**s")

        embed = discord.Embed(
            title="Uptime",
            description=(
                f"> **Duration:** {' '.join(parts)}\n"
                f"> **Started:** <t:{int(self.start_time)}:R>"
            ),
            color=BLANK_COLOR,
        )
        embed.set_author(name=ctx.guild.name, icon_url=ctx.guild.icon.url if ctx.guild.icon else "")
        brand_footer(embed)
        await ctx.send(embed=embed)

    @commands.hybrid_command(name="help", description="Get help with the bot.")
    async def help(self, ctx):
        latency = round(self.bot.latency * 1000)
        categories = {}
        for command in sorted(self._iter_slash_commands(), key=lambda cmd: cmd.qualified_name):
            qualified_name = command.qualified_name
            category = self._command_category(qualified_name)
            categories.setdefault(category, []).append(f"`/{qualified_name}`")

        category_order = ["Moderation", "Staff", "Tickets", "Music", "Fun", "Misc", "Utility"]
        command_sections = []
        for category in category_order:
            commands_in_category = categories.get(category)
            if commands_in_category:
                command_sections.append(f"> **{category}** — {', '.join(commands_in_category)}")

        embed = discord.Embed(
            title="LAPD Management",
            description=embed_description(
                f"Hello, **{ctx.author.name}**! Here is some information about the bot.",
                (
                    f"> {ONLINE} **Online**\n"
                    f"> **Latency:** `{latency}ms`\n"
                    f"> **Uptime:** <t:{int(self.start_time)}:R>"
                ),
                "\n".join(command_sections),
            ),
            color=BLANK_COLOR,
        )
        embed.set_author(name="LAPD Management", icon_url=LAPD_ICON)
        embed.set_thumbnail(url=ctx.author.display_avatar.url)
        brand_footer(embed)
        await ctx.reply(embed=embed)

    @commands.hybrid_command(name="help_command", description="Get help with a specific command.")
    @app_commands.describe(command="The name of the command to get help with.")
    async def help_command(self, ctx: commands.Context, command: str):
        lookup = self._command_lookup()
        app_command = lookup.get(command.lower().strip())
        if not app_command:
            await ctx.send(embed=error_embed("Command Not Found", f"Command `{command}` not found. Use `/help` to see all commands."))
            return

        description = getattr(app_command, "description", None) or "No description provided."
        params = self._command_parameters(app_command)
        category = self._command_category(app_command.qualified_name)
        embed = discord.Embed(
            title=f"Help — /{app_command.qualified_name}",
            description=(
                f"> **Description:** {description}\n"
                f"> **Category:** `{category}`\n"
                f"> **Parameters:** `{params}`\n"
                f"> **Access:** `Role and permission checks apply in-server.`"
            ),
            color=BLANK_COLOR,
        )
        embed.set_author(name="LAPD Management", icon_url=LAPD_ICON)
        embed.set_thumbnail(url=LAPD_ICON)
        brand_footer(embed)
        await ctx.send(embed=embed)

    @help_command.autocomplete("command")
    async def command_autocomplete(self, interaction: discord.Interaction, current: str):
        command_list = sorted(self._command_lookup())
        return [app_commands.Choice(name=cmd, value=cmd) for cmd in command_list if current.lower() in cmd.lower()][:25]

    @commands.command(name="say", help="Repeats the given message.")
    @is_support()
    async def say(self, ctx, *, message: str):
        channel = ctx.channel
        allowed_mentions = None
        if not member_has_rank_or_higher(ctx.author, "Sergeant I"):
            allowed_mentions = discord.AllowedMentions(users=True, roles=False, everyone=False)
        if ctx.interaction:
            await ctx.interaction.response.send_message("Done!", ephemeral=True)
            await channel.send(message, allowed_mentions=allowed_mentions)
        else:
            permissions = channel.permissions_for(ctx.guild.me)
            if permissions.manage_messages:
                try:
                    await ctx.message.delete()
                except (discord.NotFound, discord.Forbidden):
                    pass
            await channel.send(message, allowed_mentions=allowed_mentions)

    @commands.hybrid_command(name="claude", description="Run a Claude prompt from Discord.")
    @is_bot_dev()
    @app_commands.describe(prompt="The prompt to send to Claude")
    async def claude(self, ctx: commands.Context, *, prompt: str):
        await ctx.defer()
        active_session = self._active_claude_sessions.get(ctx.author.id)
        if active_session and not active_session.finished:
            await ctx.send(embed=error_embed("Claude Busy", "You already have a Claude run in progress. Use the existing Stop button first."))
            return

        session_view = ClaudeSessionView(self, ctx, prompt)
        progress_message = await ctx.send(embed=session_view.build_embed(), view=session_view)
        session_view.message = progress_message
        self._active_claude_sessions[ctx.author.id] = session_view
        self._track_claude_session_task(session_view, session_view.start_run(prompt))


async def setup(bot):
    await bot.add_cog(Utility(bot))
