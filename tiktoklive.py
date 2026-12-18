import discord
from discord import app_commands
from discord.ext import commands, tasks

try:
    from TikTokLive import TikTokLiveClient
except ImportError:  # not installed yet (e.g. local dev before `pip install -r requirements.txt`)
    TikTokLiveClient = None

POLL_SECONDS = 90  # how often each watched TikTok username is checked
MAX_WATCHES_PER_GUILD = 10


def normalize_username(raw: str) -> str:
    return raw.strip().lstrip("@").lower()


def render(text: str, username: str, role: discord.Role) -> str:
    link = f"https://www.tiktok.com/@{username}/live"
    return text.replace("{role}", role.mention).replace("{user}", username).replace("{link}", link)


DEFAULT_MESSAGE = "{role} **{user}** is live on TikTok! {link}"


class TikTokWatcher(commands.GroupCog, group_name="tiktok",
                    group_description="Ping a role when someone goes live on TikTok"):
    """Polls TikTok's (unofficial, reverse-engineered) live status for configured usernames and pings a role the
    moment one goes live. TikTok has no official API for this, so checks run every POLL_SECONDS rather than
    instantly, and can occasionally fail -- a failed check is skipped rather than treated as "went offline"."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    async def cog_load(self):
        await self.bot.db.execute(
            """CREATE TABLE IF NOT EXISTS tiktok_watch (
                id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER, username TEXT, channel_id INTEGER,
                role_id INTEGER, message TEXT, is_live INTEGER DEFAULT 0, UNIQUE (guild_id, username))""")
        await self.bot.db.commit()
        self.poll_loop.start()

    async def cog_unload(self):
        self.poll_loop.cancel()

    async def is_live(self, username: str) -> bool | None:
        """None means the check itself failed (network hiccup, library issue, etc) -- callers should skip this
        username for the cycle rather than assume they went offline."""
        if TikTokLiveClient is None:
            return None
        client = TikTokLiveClient(unique_id=username)
        try:
            return bool(await client.is_live())
        except Exception as e:  # unofficial API: anything from "user not found" to TikTok changing something
            print(f"tiktok live check failed for @{username}: {e!r}")
            return None
        finally:
            closer = getattr(client, "aclose", None) or getattr(client, "close", None)
            if closer is not None:
                try:
                    result = closer()
                    if hasattr(result, "__await__"):
                        await result
                except Exception:
                    pass

    @tasks.loop(seconds=POLL_SECONDS)
    async def poll_loop(self):
        async with self.bot.db.execute("SELECT DISTINCT username FROM tiktok_watch") as cur:
            usernames = [r[0] for r in await cur.fetchall()]
        for username in usernames:
            live = await self.is_live(username)
            if live is None:
                continue
            async with self.bot.db.execute(
                    "SELECT id, guild_id, channel_id, role_id, message, is_live FROM tiktok_watch WHERE username=?",
                    (username,)) as cur:
                rows = await cur.fetchall()
            for row_id, guild_id, channel_id, role_id, message, was_live in rows:
                if live and not was_live:
                    await self.announce(guild_id, channel_id, role_id, message, username)
                if live != bool(was_live):
                    await self.bot.db.execute("UPDATE tiktok_watch SET is_live=? WHERE id=?", (int(live), row_id))
            await self.bot.db.commit()

    @poll_loop.before_loop
    async def before_poll_loop(self):
        await self.bot.wait_until_ready()

    async def announce(self, guild_id: int, channel_id: int, role_id: int, message: str | None, username: str):
        guild = self.bot.get_guild(guild_id)
        if guild is None:
            return
        channel = guild.get_channel(channel_id)
        role = guild.get_role(role_id)
        if channel is None or role is None:
            return
        text = render(message or DEFAULT_MESSAGE, username, role)
        try:
            await channel.send(text, allowed_mentions=discord.AllowedMentions(roles=[role]))
        except discord.HTTPException:
            pass

    # ---------- commands ----------

    @app_commands.command(name="watch", description="Ping a role here when this TikTok account goes live")
    @app_commands.describe(username="Their TikTok username (with or without the @)",
                           channel="Where to post the ping", role="Role to ping",
                           message="Custom message. Placeholders: {role} {user} {link} "
                                   "(default: \"{role} {user} is live on TikTok! {link}\")")
    @app_commands.guild_only()
    @app_commands.checks.has_permissions(manage_guild=True)
    async def watch(self, interaction: discord.Interaction, username: app_commands.Range[str, 1, 100],
                    channel: discord.TextChannel, role: discord.Role,
                    message: app_commands.Range[str, 1, 500] | None = None):
        if TikTokLiveClient is None:
            return await interaction.response.send_message(
                "The TikTok monitoring library isn't installed on this bot yet -- ask whoever hosts it to "
                "redeploy with the updated `requirements.txt`.", ephemeral=True)
        name = normalize_username(username)
        if not name:
            return await interaction.response.send_message("That doesn't look like a username.", ephemeral=True)
        async with self.bot.db.execute("SELECT 1 FROM tiktok_watch WHERE guild_id=? AND username=?",
                                       (interaction.guild_id, name)) as cur:
            exists = await cur.fetchone()
        if not exists:
            async with self.bot.db.execute("SELECT COUNT(*) FROM tiktok_watch WHERE guild_id=?",
                                           (interaction.guild_id,)) as cur:
                count = (await cur.fetchone())[0]
            if count >= MAX_WATCHES_PER_GUILD:
                return await interaction.response.send_message(
                    f"You already have {MAX_WATCHES_PER_GUILD} TikTok accounts being watched. Remove one first "
                    "with `/tiktok unwatch`.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        live_now = await self.is_live(name)
        if live_now is None:
            return await interaction.followup.send(
                f"Couldn't reach TikTok to check **@{name}** right now. Double check the username and try again "
                "in a bit -- TikTok's unofficial API can be flaky.", ephemeral=True)
        await self.bot.db.execute(
            "INSERT INTO tiktok_watch (guild_id, username, channel_id, role_id, message, is_live) "
            "VALUES (?,?,?,?,?,?) ON CONFLICT(guild_id, username) DO UPDATE SET channel_id=excluded.channel_id, "
            "role_id=excluded.role_id, message=excluded.message",
            (interaction.guild_id, name, channel.id, role.id, message, int(live_now)))
        await self.bot.db.commit()
        await interaction.followup.send(
            f"Watching **@{name}** -- {role.mention} will be pinged in {channel.mention} when they go live"
            + (" (they look live right now, so the next check will ping)." if live_now else "."),
            ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    @app_commands.command(name="unwatch", description="Stop watching a TikTok account")
    @app_commands.describe(username="Their TikTok username (with or without the @)")
    @app_commands.guild_only()
    @app_commands.checks.has_permissions(manage_guild=True)
    async def unwatch(self, interaction: discord.Interaction, username: str):
        name = normalize_username(username)
        cur = await self.bot.db.execute("DELETE FROM tiktok_watch WHERE guild_id=? AND username=?",
                                        (interaction.guild_id, name))
        await self.bot.db.commit()
        if cur.rowcount == 0:
            return await interaction.response.send_message(f"**@{name}** wasn't being watched.", ephemeral=True)
        await interaction.response.send_message(f"Stopped watching **@{name}**.", ephemeral=True)

    @app_commands.command(name="list", description="List the TikTok accounts being watched")
    @app_commands.guild_only()
    async def list_cmd(self, interaction: discord.Interaction):
        async with self.bot.db.execute(
                "SELECT username, channel_id, role_id, is_live FROM tiktok_watch WHERE guild_id=?",
                (interaction.guild_id,)) as cur:
            rows = await cur.fetchall()
        if not rows:
            return await interaction.response.send_message("No TikTok accounts are being watched.", ephemeral=True)
        lines = []
        for username, channel_id, role_id, is_live in rows:
            channel = interaction.guild.get_channel(channel_id)
            role = interaction.guild.get_role(role_id)
            status = "\U0001F534 live" if is_live else "offline"
            lines.append(f"- **@{username}** -> {channel.mention if channel else '#deleted-channel'}, pings "
                         f"{role.mention if role else '@deleted-role'} ({status})")
        await interaction.response.send_message("\n".join(lines), ephemeral=True,
                                                allowed_mentions=discord.AllowedMentions.none())


async def setup(bot: commands.Bot):
    await bot.add_cog(TikTokWatcher(bot))
