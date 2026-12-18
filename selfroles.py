import discord
from discord import app_commands
from discord.ext import commands

from security import DANGEROUS  # don't let members hand themselves a role with risky permissions

MAX_ROLES = 25  # a select menu can only hold 25 options


class SelfRolePanel(discord.ui.View):
    """The role picker on the panel message. Persistent: works again after the bot restarts. Options are whatever
    the panel message currently shows -- they're only rebuilt when staff repost it with /selfrole panel, so the
    callback applies whatever was actually selected rather than trusting stale option text."""

    def __init__(self, cog: "SelfRoles", options: list[discord.SelectOption], max_choices: int = 0):
        super().__init__(timeout=None)
        self.cog = cog
        count = len(options)
        max_values = max_choices if 0 < max_choices <= count else (count or 1)
        select = discord.ui.Select(placeholder="Pick your roles", custom_id="selfrole:select",
                                   min_values=0, max_values=max_values,
                                   options=options or [discord.SelectOption(label="No roles configured yet",
                                                                           value="none")])
        select.callback = self.chosen
        self.add_item(select)

    async def chosen(self, interaction: discord.Interaction):
        values = interaction.data.get("values", [])
        if "none" in values:
            return await interaction.response.send_message(
                "No self-assignable roles are set up yet. Ask staff to run `/selfrole addrole`.", ephemeral=True)
        await self.cog.apply_selection(interaction, [int(v) for v in values])


class SelfRoles(commands.GroupCog, group_name="selfrole", group_description="Roles members can give themselves"):
    """Staff pick a set of roles (up to 25) and post a dropdown panel; members choose any that apply and the bot
    adds/removes them to match, no staff involvement needed."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    async def cog_load(self):
        db = self.bot.db
        await db.execute(
            """CREATE TABLE IF NOT EXISTS self_role_config (
                guild_id INTEGER PRIMARY KEY, channel_id INTEGER, message_id INTEGER, max_choices INTEGER DEFAULT 0)""")
        await db.execute(
            """CREATE TABLE IF NOT EXISTS self_roles (
                guild_id INTEGER, role_id INTEGER, label TEXT, PRIMARY KEY (guild_id, role_id))""")
        await db.commit()
        self.bot.add_view(SelfRolePanel(self, []))

    async def roles_for(self, guild_id: int):
        async with self.bot.db.execute(
                "SELECT role_id, label FROM self_roles WHERE guild_id=? ORDER BY rowid", (guild_id,)) as cur:
            rows = await cur.fetchall()
        return [{"role_id": r[0], "label": r[1]} for r in rows]

    def build_options(self, guild: discord.Guild, roles: list[dict]) -> list[discord.SelectOption]:
        options = []
        for r in roles[:MAX_ROLES]:
            role = guild.get_role(r["role_id"])
            if role is None:
                continue
            options.append(discord.SelectOption(label=(r["label"] or role.name)[:100], value=str(r["role_id"])))
        return options

    # ---------- managing the role pool ----------

    @app_commands.command(name="addrole", description="Add a role members can give themselves from the panel")
    @app_commands.describe(role="The role to make self-assignable",
                           label="Shown on the dropdown (defaults to the role's own name)")
    @app_commands.guild_only()
    @app_commands.checks.has_permissions(manage_guild=True)
    async def addrole(self, interaction: discord.Interaction, role: discord.Role,
                      label: app_commands.Range[str, 1, 100] | None = None):
        if role.is_default():
            return await interaction.response.send_message("You can't use @everyone.", ephemeral=True)
        if role.managed or role.is_premium_subscriber():
            return await interaction.response.send_message(
                f"**{role.name}** is managed by a bot/integration or is the booster role, so it can't be "
                "self-assigned.", ephemeral=True)
        risky = [name for key, name in DANGEROUS.items() if getattr(role.permissions, key, False)]
        if risky:
            return await interaction.response.send_message(
                f"**{role.name}** grants {', '.join(risky)}, so it's too risky to let members give it to "
                "themselves.", ephemeral=True)
        if role >= interaction.guild.me.top_role:
            return await interaction.response.send_message(
                f"My highest role is below **{role.name}**, so I can't add or remove it. Move my role above it "
                "first.", ephemeral=True)
        async with self.bot.db.execute("SELECT 1 FROM self_roles WHERE guild_id=? AND role_id=?",
                                       (interaction.guild_id, role.id)) as cur:
            exists = await cur.fetchone()
        if not exists and len(await self.roles_for(interaction.guild_id)) >= MAX_ROLES:
            return await interaction.response.send_message(
                f"You already have {MAX_ROLES} self-assignable roles, which is the most a dropdown can show. "
                "Remove one first with `/selfrole removerole`.", ephemeral=True)
        await self.bot.db.execute(
            "INSERT INTO self_roles (guild_id, role_id, label) VALUES (?,?,?) "
            "ON CONFLICT(guild_id, role_id) DO UPDATE SET label=excluded.label",
            (interaction.guild_id, role.id, label))
        await self.bot.db.commit()
        await interaction.response.send_message(
            f"**{role.name}** added. Run `/selfrole panel` to (re)post the panel so the dropdown picks it up.",
            ephemeral=True)

    @app_commands.command(name="removerole", description="Stop a role from being self-assignable")
    @app_commands.describe(role="The role to remove from the panel")
    @app_commands.guild_only()
    @app_commands.checks.has_permissions(manage_guild=True)
    async def removerole(self, interaction: discord.Interaction, role: discord.Role):
        cur = await self.bot.db.execute("DELETE FROM self_roles WHERE guild_id=? AND role_id=?",
                                        (interaction.guild_id, role.id))
        await self.bot.db.commit()
        if cur.rowcount == 0:
            return await interaction.response.send_message(f"**{role.name}** wasn't a self-assignable role.",
                                                           ephemeral=True)
        await interaction.response.send_message(
            f"Removed **{role.name}**. Run `/selfrole panel` to (re)post the panel so the dropdown picks it up.",
            ephemeral=True)

    @app_commands.command(name="list", description="List the self-assignable roles")
    @app_commands.guild_only()
    async def list_cmd(self, interaction: discord.Interaction):
        roles = await self.roles_for(interaction.guild_id)
        if not roles:
            return await interaction.response.send_message("No self-assignable roles are set up yet.",
                                                           ephemeral=True)
        lines = []
        for r in roles:
            role = interaction.guild.get_role(r["role_id"])
            shown = role.mention if role else "*(deleted role)*"
            lines.append(f"- {shown}" + (f" -- shown as **{r['label']}**" if r["label"] else ""))
        await interaction.response.send_message("\n".join(lines), ephemeral=True,
                                                allowed_mentions=discord.AllowedMentions.none())

    # ---------- the panel ----------

    @app_commands.command(name="panel", description="Post (or refresh) the self-role panel in a channel")
    @app_commands.describe(channel="Where to post the panel", title="Embed title", description="Embed text",
                           max_choices="Most roles a member can hold from this panel at once (0 = no limit)")
    @app_commands.guild_only()
    @app_commands.checks.has_permissions(manage_guild=True)
    @app_commands.checks.bot_has_permissions(manage_roles=True, embed_links=True)
    async def panel(self, interaction: discord.Interaction, channel: discord.TextChannel,
                    title: app_commands.Range[str, 1, 256] = "Pick your roles",
                    description: app_commands.Range[str, 1, 4000] = "Select any that apply. Pick again to remove one.",
                    max_choices: app_commands.Range[int, 0, MAX_ROLES] = 0):
        perms = channel.permissions_for(interaction.guild.me)
        if not (perms.view_channel and perms.send_messages and perms.embed_links):
            return await interaction.response.send_message(
                f"I need View Channel, Send Messages and Embed Links in {channel.mention}.", ephemeral=True)
        roles = await self.roles_for(interaction.guild_id)
        embed = discord.Embed(title=title, description=description, color=discord.Color.blurple())
        view = SelfRolePanel(self, self.build_options(interaction.guild, roles), max_choices)
        try:
            msg = await channel.send(embed=embed, view=view)
        except discord.HTTPException:
            return await interaction.response.send_message("I couldn't post in that channel.", ephemeral=True)
        await self.bot.db.execute(
            "INSERT INTO self_role_config (guild_id, channel_id, message_id, max_choices) VALUES (?,?,?,?) "
            "ON CONFLICT(guild_id) DO UPDATE SET channel_id=excluded.channel_id, message_id=excluded.message_id, "
            "max_choices=excluded.max_choices", (interaction.guild_id, channel.id, msg.id, max_choices))
        await self.bot.db.commit()
        await interaction.response.send_message(f"Panel posted in {channel.mention}.", ephemeral=True)

    # ---------- applying a member's selection ----------

    async def apply_selection(self, interaction: discord.Interaction, selected_ids: list[int]):
        guild, member = interaction.guild, interaction.user
        configured_ids = {r["role_id"] for r in await self.roles_for(guild.id)}
        added, removed, failed = [], [], []
        for role_id in configured_ids:
            role = guild.get_role(role_id)
            if role is None:
                continue
            has, want = role in member.roles, role_id in selected_ids
            if want and not has:
                try:
                    await member.add_roles(role, reason="Self-role panel")
                    added.append(role.name)
                except discord.HTTPException:
                    failed.append(role.name)
            elif not want and has:
                try:
                    await member.remove_roles(role, reason="Self-role panel")
                    removed.append(role.name)
                except discord.HTTPException:
                    failed.append(role.name)
        parts = []
        if added:
            parts.append("Added: " + ", ".join(added))
        if removed:
            parts.append("Removed: " + ", ".join(removed))
        if failed:
            parts.append("Couldn't change: " + ", ".join(failed) + " (check my role position/permissions)")
        await interaction.response.send_message("\n".join(parts) if parts else "No changes.", ephemeral=True)


async def setup(bot: commands.Bot):
    await bot.add_cog(SelfRoles(bot))
