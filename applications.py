import json
import time
from datetime import datetime, timezone

import discord
from discord import app_commands
from discord.ext import commands

MAX_QUESTIONS = 5  # a Discord modal can only hold 5 components
MAX_TYPES = 25  # a select menu can only hold 25 options
STATUS_COLOR = {"pending": discord.Color.blurple(), "accepted": discord.Color.green(),
                "denied": discord.Color.red()}


def is_staff(member: discord.Member, cfg: dict) -> bool:
    return member.guild_permissions.manage_guild or any(r.id == cfg["staff_role_id"] for r in member.roles)


class ApplicationModal(discord.ui.Modal):
    """Built at runtime from whatever questions staff configured for this application type (up to 5)."""

    def __init__(self, cog: "Applications", type_id: int, type_name: str, questions: list[str]):
        super().__init__(title=type_name[:45])
        self.cog = cog
        self.type_id = type_id
        self.type_name = type_name
        self.inputs = []
        for q in questions:
            field = discord.ui.TextInput(label=q[:45], style=discord.TextStyle.paragraph,
                                         max_length=1000, required=True)
            self.inputs.append((q, field))
            self.add_item(field)

    async def on_submit(self, interaction: discord.Interaction):
        answers = [(q, str(field.value)) for q, field in self.inputs]
        await self.cog.submit(interaction, self.type_id, self.type_name, answers)


class ApplicationPanel(discord.ui.View):
    """The select menu on the panel message. Persistent: works again after the bot restarts. Options are whatever
    the panel message currently shows -- they're only rebuilt when staff repost the panel with /applications panel,
    so the callback looks the chosen type up fresh from the database rather than trusting stale option text."""

    def __init__(self, cog: "Applications", options: list[discord.SelectOption]):
        super().__init__(timeout=None)
        self.cog = cog
        select = discord.ui.Select(placeholder="Make a selection", custom_id="applications:select",
                                   options=options or [discord.SelectOption(label="No applications configured yet",
                                                                           value="none")])
        select.callback = self.chosen
        self.add_item(select)

    async def chosen(self, interaction: discord.Interaction):
        value = interaction.data["values"][0]
        if value == "none":
            return await interaction.response.send_message(
                "No application types are set up yet. Ask staff to run `/applications addtype`.", ephemeral=True)
        await self.cog.open_form(interaction, int(value))


class ApplicationReplyModal(discord.ui.Modal, title="Reply to applicant"):
    """Lets staff send the applicant a custom message, separate from the Accept/Deny decision itself."""

    message = discord.ui.TextInput(label="Your reply", style=discord.TextStyle.paragraph,
                                   max_length=1800, placeholder="Sent to them as a DM.")

    def __init__(self, cog: "Applications", review_message_id: int):
        super().__init__()
        self.cog = cog
        self.review_message_id = review_message_id

    async def on_submit(self, interaction: discord.Interaction):
        await self.cog.handle_reply(interaction, self.review_message_id, str(self.message.value))


class ApplicationReview(discord.ui.View):
    """Accept/Deny/Reply buttons on the review embed. Persistent: works again after the bot restarts."""

    def __init__(self, cog: "Applications", decided: bool = False):
        super().__init__(timeout=None)
        self.cog = cog
        accept = discord.ui.Button(label="Accept", style=discord.ButtonStyle.success,
                                   custom_id="applications:accept", disabled=decided)
        deny = discord.ui.Button(label="Deny", style=discord.ButtonStyle.danger,
                                 custom_id="applications:deny", disabled=decided)
        reply = discord.ui.Button(label="Reply", style=discord.ButtonStyle.secondary,
                                  custom_id="applications:reply")
        accept.callback, deny.callback = self.decide("accepted"), self.decide("denied")
        reply.callback = self.open_reply
        self.add_item(accept)
        self.add_item(deny)
        self.add_item(reply)

    def decide(self, status: str):
        async def callback(interaction: discord.Interaction):
            await self.cog.handle_decide(interaction, status)
        return callback

    async def open_reply(self, interaction: discord.Interaction):
        cfg = await self.cog.config(interaction.guild_id)
        if not cfg or not is_staff(interaction.user, cfg):
            return await interaction.response.send_message("Only staff can reply to applications.", ephemeral=True)
        await interaction.response.send_modal(ApplicationReplyModal(self.cog, interaction.message.id))


class Applications(commands.GroupCog, group_name="applications",
                   group_description="Custom application forms (staff, NPC, etc.)"):
    """Staff define any number of application types with their own questions, post a panel, and members pick one
    from a dropdown to fill out. Submissions land in a review channel with Accept/Deny/Reply buttons: Accept/Deny
    DMs the applicant the decision, and Reply lets staff send a custom message back at any time."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    async def cog_load(self):
        db = self.bot.db
        await db.execute(
            """CREATE TABLE IF NOT EXISTS application_config (
                guild_id INTEGER PRIMARY KEY, review_channel_id INTEGER, staff_role_id INTEGER)""")
        await db.execute(
            """CREATE TABLE IF NOT EXISTS application_types (
                type_id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER, name TEXT, questions TEXT)""")
        await db.execute(
            """CREATE TABLE IF NOT EXISTS application_panel (
                guild_id INTEGER PRIMARY KEY, channel_id INTEGER, message_id INTEGER)""")
        await db.execute(
            """CREATE TABLE IF NOT EXISTS applications (
                id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER, user_id INTEGER, type_id INTEGER,
                type_name TEXT, answers TEXT, status TEXT DEFAULT 'pending', message_id INTEGER,
                created_at INTEGER)""")
        await db.commit()
        self.bot.add_view(ApplicationPanel(self, []))
        self.bot.add_view(ApplicationReview(self))

    async def config(self, guild_id: int):
        async with self.bot.db.execute(
                "SELECT review_channel_id, staff_role_id FROM application_config WHERE guild_id=?",
                (guild_id,)) as cur:
            row = await cur.fetchone()
        return {"review_channel_id": row[0], "staff_role_id": row[1]} if row else None

    async def types_for(self, guild_id: int):
        async with self.bot.db.execute(
                "SELECT type_id, name, questions FROM application_types WHERE guild_id=? ORDER BY type_id",
                (guild_id,)) as cur:
            rows = await cur.fetchall()
        return [{"type_id": r[0], "name": r[1], "questions": json.loads(r[2])} for r in rows]

    def build_options(self, types: list[dict]) -> list[discord.SelectOption]:
        return [discord.SelectOption(label=t["name"][:100], value=str(t["type_id"])) for t in types[:MAX_TYPES]]

    # ---------- setup ----------

    @app_commands.command(name="setup", description="Set where applications are reviewed")
    @app_commands.describe(review_channel="Where submitted applications are posted for staff to decide",
                           staff_role="Role that can accept/deny applications")
    @app_commands.guild_only()
    @app_commands.checks.has_permissions(manage_guild=True)
    @app_commands.checks.bot_has_permissions(embed_links=True)
    async def setup_cmd(self, interaction: discord.Interaction, review_channel: discord.TextChannel,
                        staff_role: discord.Role):
        perms = review_channel.permissions_for(interaction.guild.me)
        if not (perms.view_channel and perms.send_messages and perms.embed_links):
            return await interaction.response.send_message(
                f"I need View Channel, Send Messages and Embed Links in {review_channel.mention}.", ephemeral=True)
        await self.bot.db.execute(
            "INSERT INTO application_config (guild_id, review_channel_id, staff_role_id) VALUES (?,?,?) "
            "ON CONFLICT(guild_id) DO UPDATE SET review_channel_id=excluded.review_channel_id, "
            "staff_role_id=excluded.staff_role_id", (interaction.guild_id, review_channel.id, staff_role.id))
        await self.bot.db.commit()
        await interaction.response.send_message(
            f"Applications will be reviewed in {review_channel.mention} by {staff_role.mention}.", ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none())

    # ---------- managing types ----------

    @app_commands.command(name="addtype", description="Add (or replace) an application type and its questions")
    @app_commands.describe(name="Shown on the panel's dropdown, e.g. \"NPC Application\"",
                           question1="First question (required)", question2="Second question (optional)",
                           question3="Third question (optional)", question4="Fourth question (optional)",
                           question5="Fifth question (optional)")
    @app_commands.guild_only()
    @app_commands.checks.has_permissions(manage_guild=True)
    async def addtype(self, interaction: discord.Interaction, name: app_commands.Range[str, 1, 100],
                      question1: app_commands.Range[str, 1, 45],
                      question2: app_commands.Range[str, 1, 45] | None = None,
                      question3: app_commands.Range[str, 1, 45] | None = None,
                      question4: app_commands.Range[str, 1, 45] | None = None,
                      question5: app_commands.Range[str, 1, 45] | None = None):
        questions = [q for q in (question1, question2, question3, question4, question5) if q]
        async with self.bot.db.execute(
                "SELECT type_id FROM application_types WHERE guild_id=? AND name=?",
                (interaction.guild_id, name)) as cur:
            existing = await cur.fetchone()
        if existing:
            await self.bot.db.execute("UPDATE application_types SET questions=? WHERE type_id=?",
                                      (json.dumps(questions), existing[0]))
            msg = f"Updated **{name}**'s questions."
        else:
            count = len(await self.types_for(interaction.guild_id))
            if count >= MAX_TYPES:
                return await interaction.response.send_message(
                    f"You already have {MAX_TYPES} application types, which is the most a dropdown can show. "
                    "Remove one first with `/applications removetype`.", ephemeral=True)
            await self.bot.db.execute("INSERT INTO application_types (guild_id, name, questions) VALUES (?,?,?)",
                                      (interaction.guild_id, name, json.dumps(questions)))
            msg = f"Added **{name}** with {len(questions)} question(s)."
        await self.bot.db.commit()
        await interaction.response.send_message(
            f"{msg} Run `/applications panel` to (re)post the panel so the dropdown picks it up.", ephemeral=True)

    @app_commands.command(name="removetype", description="Remove an application type")
    @app_commands.describe(name="The application type's name, exactly as shown in /applications list")
    @app_commands.guild_only()
    @app_commands.checks.has_permissions(manage_guild=True)
    async def removetype(self, interaction: discord.Interaction, name: str):
        cur = await self.bot.db.execute("DELETE FROM application_types WHERE guild_id=? AND name=?",
                                        (interaction.guild_id, name))
        await self.bot.db.commit()
        if cur.rowcount == 0:
            return await interaction.response.send_message(f"No application type named **{name}**.", ephemeral=True)
        await interaction.response.send_message(
            f"Removed **{name}**. Run `/applications panel` to (re)post the panel so the dropdown picks it up.",
            ephemeral=True)

    @app_commands.command(name="list", description="List configured application types")
    @app_commands.guild_only()
    async def list_cmd(self, interaction: discord.Interaction):
        types = await self.types_for(interaction.guild_id)
        if not types:
            return await interaction.response.send_message("No application types are set up yet.", ephemeral=True)
        lines = [f"**{t['name']}** -- {len(t['questions'])} question(s)" for t in types]
        await interaction.response.send_message("\n".join(lines), ephemeral=True)

    # ---------- the panel ----------

    @app_commands.command(name="panel", description="Post (or refresh) the application panel in a channel")
    @app_commands.describe(channel="Where to post the panel")
    @app_commands.guild_only()
    @app_commands.checks.has_permissions(manage_guild=True)
    @app_commands.checks.bot_has_permissions(embed_links=True)
    async def panel(self, interaction: discord.Interaction, channel: discord.TextChannel):
        perms = channel.permissions_for(interaction.guild.me)
        if not (perms.view_channel and perms.send_messages and perms.embed_links):
            return await interaction.response.send_message(
                f"I need View Channel, Send Messages and Embed Links in {channel.mention}.", ephemeral=True)
        types = await self.types_for(interaction.guild_id)
        embed = discord.Embed(title="New Panel", description="Select an option to begin!",
                              color=discord.Color.blurple())
        try:
            msg = await channel.send(embed=embed, view=ApplicationPanel(self, self.build_options(types)))
        except discord.HTTPException:
            return await interaction.response.send_message("I couldn't post in that channel.", ephemeral=True)
        await self.bot.db.execute(
            "INSERT INTO application_panel (guild_id, channel_id, message_id) VALUES (?,?,?) "
            "ON CONFLICT(guild_id) DO UPDATE SET channel_id=excluded.channel_id, message_id=excluded.message_id",
            (interaction.guild_id, channel.id, msg.id))
        await self.bot.db.commit()
        await interaction.response.send_message(f"Panel posted in {channel.mention}.", ephemeral=True)

    # ---------- opening the form ----------

    async def open_form(self, interaction: discord.Interaction, type_id: int):
        types = {t["type_id"]: t for t in await self.types_for(interaction.guild_id)}
        t = types.get(type_id)
        if t is None:
            return await interaction.response.send_message(
                "That application type doesn't exist anymore. Ask staff to repost the panel.", ephemeral=True)
        async with self.bot.db.execute(
                "SELECT 1 FROM applications WHERE guild_id=? AND user_id=? AND type_id=? AND status='pending'",
                (interaction.guild_id, interaction.user.id, type_id)) as cur:
            if await cur.fetchone():
                return await interaction.response.send_message(
                    f"You already have a pending **{t['name']}** application.", ephemeral=True)
        await interaction.response.send_modal(ApplicationModal(self, type_id, t["name"], t["questions"]))

    async def submit(self, interaction: discord.Interaction, type_id: int, type_name: str,
                     answers: list[tuple[str, str]]):
        cfg = await self.config(interaction.guild_id)
        review_channel = interaction.guild.get_channel(cfg["review_channel_id"]) if cfg else None
        staff_role = interaction.guild.get_role(cfg["staff_role_id"]) if cfg else None
        if not cfg or review_channel is None or staff_role is None:
            return await interaction.response.send_message(
                "Applications aren't set up properly. Ask staff to run `/applications setup` again.",
                ephemeral=True)

        user = interaction.user
        embed = discord.Embed(title=type_name, color=STATUS_COLOR["pending"], timestamp=datetime.now(timezone.utc))
        embed.set_author(name=str(user), icon_url=user.display_avatar.url)
        for q, a in answers:
            embed.add_field(name=q[:256], value=a[:1024] or "-", inline=False)
        embed.set_footer(text=f"Pending | {user.id}")
        try:
            message = await review_channel.send(content=staff_role.mention, embed=embed, view=ApplicationReview(self),
                                                allowed_mentions=discord.AllowedMentions(roles=[staff_role]))
        except discord.HTTPException:
            return await interaction.response.send_message(
                f"I couldn't post in {review_channel.mention}. Tell staff to check my permissions there.",
                ephemeral=True)
        await self.bot.db.execute(
            "INSERT INTO applications (guild_id, user_id, type_id, type_name, answers, message_id, created_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (interaction.guild_id, user.id, type_id, type_name, json.dumps(answers), message.id, int(time.time())))
        await self.bot.db.commit()
        await interaction.response.send_message(
            f"Your **{type_name}** application was submitted. You'll get a DM with the result.", ephemeral=True)
        await self.bot.log(interaction.guild, "Application submitted", f"{user} applied for {type_name}")

    # ---------- deciding ----------

    async def handle_decide(self, interaction: discord.Interaction, status: str):
        cfg = await self.config(interaction.guild_id)
        if not cfg or not is_staff(interaction.user, cfg):
            return await interaction.response.send_message("Only staff can decide applications.", ephemeral=True)
        async with self.bot.db.execute(
                "SELECT id, user_id, type_name, status FROM applications WHERE message_id=?",
                (interaction.message.id,)) as cur:
            row = await cur.fetchone()
        if not row:
            return await interaction.response.send_message("I can't find this application anymore.", ephemeral=True)
        app_id, user_id, type_name, current = row
        if current != "pending":
            return await interaction.response.send_message("This application has already been decided.",
                                                            ephemeral=True)
        await self.bot.db.execute("UPDATE applications SET status=? WHERE id=?", (status, app_id))
        await self.bot.db.commit()
        embed = interaction.message.embeds[0]
        embed.color = STATUS_COLOR[status]
        embed.set_footer(text=f"{status.title()} by {interaction.user} | {user_id}")
        await interaction.response.edit_message(embed=embed, view=ApplicationReview(self, decided=True))

        member = interaction.guild.get_member(user_id)
        dm_sent = False
        if member is not None:
            verb = "accepted" if status == "accepted" else "denied"
            try:
                await member.send(f"Your **{type_name}** application in **{interaction.guild.name}** was {verb}.")
                dm_sent = True
            except discord.HTTPException:
                pass
        await self.bot.log(
            interaction.guild, f"Application {status}",
            f"{type_name} by <@{user_id}>, decided by {interaction.user}" + ("" if dm_sent else " (DM failed)"),
            STATUS_COLOR[status])

    # ---------- replying ----------

    async def handle_reply(self, interaction: discord.Interaction, review_message_id: int, message: str):
        cfg = await self.config(interaction.guild_id)
        if not cfg or not is_staff(interaction.user, cfg):
            return await interaction.response.send_message("Only staff can reply to applications.", ephemeral=True)
        async with self.bot.db.execute(
                "SELECT user_id, type_name FROM applications WHERE message_id=?", (review_message_id,)) as cur:
            row = await cur.fetchone()
        if not row:
            return await interaction.response.send_message("I can't find this application anymore.", ephemeral=True)
        user_id, type_name = row
        member = interaction.guild.get_member(user_id)
        if member is None:
            return await interaction.response.send_message(
                "That applicant isn't in the server anymore, so I can't DM them.", ephemeral=True)
        try:
            await member.send(
                f"**{interaction.user}** replied to your **{type_name}** application in "
                f"**{interaction.guild.name}**:\n\n{message}")
        except discord.HTTPException:
            return await interaction.response.send_message(
                "I couldn't DM them -- they may have DMs off.", ephemeral=True)
        await interaction.response.send_message(f"Reply sent to {member.mention}.", ephemeral=True,
                                                 allowed_mentions=discord.AllowedMentions.none())
        await self.bot.log(interaction.guild, "Application reply sent",
                           f"{type_name} by <@{user_id}>, replied to by {interaction.user}")


async def setup(bot: commands.Bot):
    await bot.add_cog(Applications(bot))
