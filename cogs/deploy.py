import discord
from discord.ext import commands

from config import is_bot_admin, is_deploy_authorized
from cogs.helpers import error_embed
from cogs.settings import get_guild_settings

DEPLOY_COLOR = 0x162CE4

# `-deployment request` asks the ranks who host deployments for one. Only the ranks
# below may ask, and only these two roles are pinged when they do.
DEPLOYMENT_REQUEST_ROLE_IDS = frozenset({
    1533914640785080370,
    1533914681847316722,
    1246283518158438430,
})
DEPLOYMENT_PING_ROLE_IDS = (1262537101920964648, 1388868506983862406)

# The one channel a deployment may be requested in. Asking anywhere else is refused
# rather than quietly pinging the hosting ranks somewhere they do not watch.
DEPLOYMENT_REQUEST_CHANNEL_ID = 1533917011338465440

REQUEST_MENTIONS = discord.AllowedMentions(roles=True, users=True, everyone=False)
DEPLOY_IMAGE_URL = "https://media.discordapp.net/attachments/1357348025005244507/1395338056063516777/image.png?ex=6a56ab94&is=6a555a14&hm=25a3d94f53295851517551ecd9357133c0b9b6cfc1266d64e7336c5c85ff8e2b&=&format=webp&quality=lossless&width=914&height=426"

DEPLOY_DESCRIPTION_TEMPLATE = (
    "A deployment has being hosted by {host} !\n\n"
    "——————————————————————————\n"
    "**Host:** {host}\n"
    "**Supervisor:** Highest Rank in-game!\n"
    "——————————————————————————\n"
    "**Location:** Meeting Room.\n"
    "**Deployment Type:** Patrol.\n"
    "——————————————————————————\n"
    "**Reason:** LAPD Activity.\n"
    "**Starts In:** 10  minutes.\n"
    "——————————————————————————\n"
    "**Clarifications:**\n"
    "If the deployment is promotional, promotions will only be given out to low ranks.\n"
    "If you react the deployment, but don't end up joining, you'll be warned via the circle !warn command.\n"
    "Once you join in game, you setup your inventory with the required accessories, uniforms etc, spawn in your police unit, then continue to head to the meeting room.\n"
    "Supervisors are randomly picked from the positions Police Sergeant I +.\n"
    "——————————————————————————"
)

END_DEPLOY_DESCRIPTION = (
    "The Los Angeles Police Department Deployment has ended, thank you to all officers "
    "who has attended today's deployment. Any other one could potentially be hosted by a "
    "High Ranking Officer. **However,** just becuase there isn't an active deployment "
    "doesn't mean you can't go on duty! You may go on duty whenever you like as long as "
    "there is 5+ players in-game and there is an active SSU!"
)


class Deploy(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def post_deployment(
        self,
        ctx: commands.Context,
        description: str,
        *,
        noun: str,
        ping: bool = True,
        title: str = "Los Angeles Police Department Deployment",
    ):
        """Send a deployment announcement to the configured channel."""
        settings = get_guild_settings(ctx.guild.id)
        channel_id = settings.get("deploy_channel")
        channel = self.bot.get_channel(channel_id) if channel_id else ctx.channel
        if channel is None:
            await ctx.send(embed=error_embed("Channel Not Found", "The deploy channel could not be found."))
            return

        ping_role_id = settings.get("deploy_ping_role") if ping else None
        content = f"<@&{ping_role_id}>" if ping_role_id else None

        embed = discord.Embed(
            title=title,
            description=description,
            color=DEPLOY_COLOR,
        )
        embed.set_image(url=DEPLOY_IMAGE_URL)

        allowed_mentions = (
            discord.AllowedMentions(roles=True, users=True) if ping else discord.AllowedMentions.none()
        )
        await channel.send(content=content, embed=embed, allowed_mentions=allowed_mentions)

        if ctx.interaction:
            await ctx.send(f"{noun} posted.", ephemeral=True)
        elif channel.id != ctx.channel.id:
            await ctx.send(f"{noun} posted in {channel.mention}.")

    @commands.hybrid_command(name="deploy", description="Deploys the LAPD.")
    @is_deploy_authorized()
    async def deploy(self, ctx: commands.Context):
        await self.post_deployment(
            ctx,
            DEPLOY_DESCRIPTION_TEMPLATE.format(host=ctx.author.mention),
            noun="Deployment",
        )

    @commands.group(
        name="deployment",
        invoke_without_command=True,
        help="Deployment tools. Try -deployment request.",
    )
    @commands.guild_only()
    async def deployment(self, ctx: commands.Context):
        await ctx.send(
            embed=error_embed(
                "Deployment",
                "> Ask for a deployment to be hosted with `-deployment request`.",
            )
        )

    @deployment.command(name="request", help="Ask for a deployment to be hosted.")
    @commands.guild_only()
    async def deployment_request(self, ctx: commands.Context):
        if ctx.channel.id != DEPLOYMENT_REQUEST_CHANNEL_ID:
            await ctx.send(
                embed=error_embed(
                    "Wrong Channel",
                    f"> Deployments can only be requested in <#{DEPLOYMENT_REQUEST_CHANNEL_ID}>.",
                ),
                ephemeral=True,
            )
            return

        if not self._may_request(ctx.author):
            await ctx.send(
                embed=error_embed(
                    "Not Permitted",
                    "> You do not have permission to request a deployment.",
                ),
                ephemeral=True,
            )
            return

        pings = " ".join(f"<@&{role_id}>" for role_id in DEPLOYMENT_PING_ROLE_IDS)
        await ctx.send(
            f"{pings} — {ctx.author.mention} has requested a deployment.",
            allowed_mentions=REQUEST_MENTIONS,
        )

    @staticmethod
    def _may_request(member: discord.Member) -> bool:
        if is_bot_admin(member):
            return True
        if not isinstance(member, discord.Member):
            return False
        return bool({role.id for role in member.roles} & DEPLOYMENT_REQUEST_ROLE_IDS)

    @commands.hybrid_command(name="enddeploy", description="Ends the LAPD deployment.")
    @is_deploy_authorized()
    async def enddeploy(self, ctx: commands.Context):
        # Ending a deployment is not worth a ping for the whole department.
        await self.post_deployment(
            ctx,
            END_DEPLOY_DESCRIPTION,
            noun="Deployment ending",
            ping=False,
            title="LAPD Deployment Ended",
        )


async def setup(bot):
    await bot.add_cog(Deploy(bot))
