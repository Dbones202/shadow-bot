"""Store and inventory commands: `/store list|buy|use|additem|edititem|removeitem`,
plus the member-facing `/inventory`.

`/store` stays visible to everyone — like `/hungrygames`, Discord's
`default_member_permissions` only controls a *group's* visibility, and hiding
the group would hide `list`/`buy`/`use` from the members who need them.
`additem`/`edititem`/`removeitem` check `manage_settings` in code instead.

Store items support cosmetic collectibles (`none`) as well as active effects:
- `grant_role` — grants a Discord role
- `remove_role` — removes a Discord role
- `announce` — posts a custom announcement in the channel (mentions restricted
  to the invoking member only)
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from shadow_bot.cogs._permissions import resolve_capability
from shadow_bot.db import economy
from shadow_bot.db import permissions as permissions_db
from shadow_bot.db import store as store_db
from shadow_bot.db.models import GuildSettings, StoreItem
from shadow_bot.domain.amounts import CurrencyStyle, format_money
from shadow_bot.domain.authority import Authority
from shadow_bot.domain.permissions import Capability
from shadow_bot.domain.store import (
    EFFECT_LABELS,
    EffectType,
    StoreError,
    describe_effect,
    effect_role_id,
    is_auto_use,
    render_announce_message,
    validate_effect,
)

if TYPE_CHECKING:
    from shadow_bot.bot import EconomyBot

LOGGER = logging.getLogger(__name__)

NOT_CONFIGURED = "This server has no economy yet. The server owner can create one with `/setup`."
DISABLED = "The economy is currently disabled on this server."
ADMIN_ONLY = (
    "You need the **Manage settings** capability (or be the server owner) to manage the store."
)

EFFECT_CHOICES = [
    app_commands.Choice(name=EFFECT_LABELS[kind], value=kind.value) for kind in EffectType
]

#: Discord permissions too privileged to ever be handed out via a store item.
_PRIVILEGED_ROLE_FLAGS: tuple[str, ...] = (
    "administrator",
    "manage_roles",
    "manage_guild",
    "ban_members",
    "kick_members",
    "moderate_members",
    "manage_channels",
    "manage_webhooks",
)


def _has_privileged_permissions(role: discord.Role) -> bool:
    perms = role.permissions
    return any(bool(getattr(perms, flag, False)) for flag in _PRIVILEGED_ROLE_FLAGS)


class StoreCog(commands.Cog):
    group = app_commands.Group(
        name="store", description="Buy and use items with your server's currency", guild_only=True
    )

    def __init__(self, bot: EconomyBot) -> None:
        self.bot = bot

    # --- Shared guards -----------------------------------------------------

    async def _settings_or_reply(
        self, interaction: discord.Interaction, *, deferred: bool = False
    ) -> GuildSettings | None:
        assert interaction.guild_id is not None
        async with self.bot.database.sessions() as session:
            settings = await economy.get_settings(session, interaction.guild_id)
        send = interaction.followup.send if deferred else interaction.response.send_message
        if settings is None:
            await send(NOT_CONFIGURED, ephemeral=True)
            return None
        if not settings.economy_enabled:
            await send(DISABLED, ephemeral=True)
            return None
        return settings

    async def _manage_standing(self, interaction: discord.Interaction) -> Authority:
        standing, _grant = await resolve_capability(
            self.bot, interaction, Capability.MANAGE_SETTINGS
        )
        return standing

    async def _validate_role_effect_target(
        self,
        interaction: discord.Interaction,
        role: discord.Role,
        kind: EffectType,
        standing: Authority,
        *,
        session=None,
    ) -> str | None:
        """Guard against unsafe or privilege-escalating role effects."""
        if role.is_default():
            return "Store effects cannot target `@everyone`."
        if role.managed:
            return f"{role.mention} is managed by an integration or bot and cannot be assigned."

        guild = interaction.guild
        bot_member = guild.me if guild is not None else None
        if bot_member is not None:
            if not bot_member.guild_permissions.manage_roles:
                return "I need the **Manage Roles** permission to apply role store effects."
            if role >= bot_member.top_role:
                return (
                    f"{role.mention} is at or above my highest role — move my role above it first."
                )

        if kind is EffectType.GRANT_ROLE and _has_privileged_permissions(role):
            return (
                f"{role.mention} has privileged moderation/admin permissions and cannot be "
                "granted by a store item."
            )

        if standing is Authority.DELEGATED:
            actor_top = getattr(interaction.user, "top_role", None)
            if actor_top is not None and role >= actor_top:
                return (
                    f"You cannot bind {role.mention} because it is at or above your highest role."
                )
            if kind is EffectType.GRANT_ROLE and interaction.guild_id is not None:
                if session is not None:
                    role_grants = await permissions_db.list_grants(
                        session, interaction.guild_id, role_id=role.id
                    )
                else:
                    async with self.bot.database.sessions() as read_session:
                        role_grants = await permissions_db.list_grants(
                            read_session, interaction.guild_id, role_id=role.id
                        )
                if role_grants:
                    return (
                        f"{role.mention} holds delegated economy capabilities — only the "
                        "server owner can bind it to a `Grant role` store item."
                    )
        return None

    async def _precheck_effect_execution(
        self,
        interaction: discord.Interaction,
        item: StoreItem,
    ) -> tuple[str | None, discord.Role | None]:
        """Revalidate permissions and role state right before consuming inventory."""
        kind = EffectType(item.effect_type)
        data = item.effect_data or {}
        if kind is EffectType.NONE:
            return f"**{item.name}** is a cosmetic item and has no effect to use.", None

        if kind is EffectType.ANNOUNCE:
            template = data.get("message")
            if not isinstance(template, str) or not template.strip():
                return f"**{item.name}** has no announcement message configured.", None
            if interaction.channel is None or not hasattr(interaction.channel, "send"):
                return "Cannot post an announcement in this channel.", None
            return None, None

        guild = interaction.guild
        if guild is None or not isinstance(interaction.user, discord.Member):
            return "Role effects can only be used inside a server.", None

        rid = effect_role_id(data)
        role = guild.get_role(rid) if rid else None
        if role is None:
            return (
                f"The role configured for **{item.name}** no longer exists on this server.",
                None,
            )
        if role.is_default() or role.managed:
            return f"{role.mention} cannot be changed by a store item.", None

        bot_member = guild.me
        if bot_member is not None:
            if not bot_member.guild_permissions.manage_roles:
                return "I don't have the **Manage Roles** permission to apply this item.", None
            if role >= bot_member.top_role:
                return (
                    f"I cannot manage {role.mention} because it is at or above my highest role.",
                    None,
                )

        if kind is EffectType.GRANT_ROLE:
            if _has_privileged_permissions(role):
                return (
                    f"{role.mention} has privileged server permissions and cannot be granted "
                    "by a store item.",
                    None,
                )
            if not data.get("authorized_by_owner") and interaction.guild_id is not None:
                async with self.bot.database.sessions() as session:
                    role_grants = await permissions_db.list_grants(
                        session, interaction.guild_id, role_id=role.id
                    )
                if role_grants:
                    return (
                        f"{role.mention} now holds delegated economy capabilities and can only "
                        "be granted if the server owner re-approves this store item.",
                        None,
                    )
            if role in interaction.user.roles:
                return f"You already have {role.mention}.", None
        elif kind is EffectType.REMOVE_ROLE and role not in interaction.user.roles:
            return f"You don't currently have {role.mention}.", None

        return None, role

    async def _activate_owned_item(
        self,
        interaction: discord.Interaction,
        item: StoreItem,
    ) -> tuple[bool, str, int | None]:
        """Validate, atomically consume 1 unit matching the validated config, and execute.

        If the item's effect changed concurrently, ``consume_item`` aborts before
        decrementing. If Discord rejects the action after consumption, the unit is
        refunded with a correlated ``store_use_refund`` ledger entry.
        """
        assert interaction.guild_id is not None
        expected_type = item.effect_type
        expected_data = dict(item.effect_data or {})

        problem, role = await self._precheck_effect_execution(interaction, item)
        if problem is not None:
            return False, problem, None

        try:
            async with self.bot.database.sessions.begin() as session:
                _account, consumed_item, remaining, correlation_id = await store_db.consume_item(
                    session,
                    interaction.guild_id,
                    interaction.user.id,
                    item.id,
                    quantity=1,
                    expected_effect_type=expected_type,
                    expected_effect_data=expected_data,
                )
                item_name = consumed_item.name
        except StoreError as exc:
            return False, str(exc), None

        effect_type = EffectType(expected_type)
        try:
            if effect_type is EffectType.GRANT_ROLE:
                assert role is not None and isinstance(interaction.user, discord.Member)
                await interaction.user.add_roles(role, reason=f"Shadow Bot store item: {item_name}")
                summary = f"Granted you {role.mention}."
            elif effect_type is EffectType.REMOVE_ROLE:
                assert role is not None and isinstance(interaction.user, discord.Member)
                await interaction.user.remove_roles(
                    role, reason=f"Shadow Bot store item: {item_name}"
                )
                summary = f"Removed {role.mention}."
            elif effect_type is EffectType.ANNOUNCE:
                template = str(expected_data.get("message") or "")
                rendered = render_announce_message(
                    template,
                    user_mention=interaction.user.mention,
                    display_name=interaction.user.display_name,
                    item_name=item_name,
                )
                assert interaction.channel is not None
                allowed_mentions = discord.AllowedMentions(
                    users=[interaction.user], roles=False, everyone=False
                )
                await interaction.channel.send(rendered, allowed_mentions=allowed_mentions)  # type: ignore[union-attr]
                summary = "Posted your announcement in this channel."
            else:
                summary = f"Used **{item_name}**."
        except (discord.Forbidden, discord.HTTPException) as exc:
            LOGGER.warning(
                "store_effect_failed guild=%s user=%s item=%s effect=%s error=%s",
                interaction.guild_id,
                interaction.user.id,
                item_name,
                effect_type.value,
                exc,
            )
            refund_reason = (
                f"{type(exc).__name__}: {exc.text}"
                if getattr(exc, "text", None)
                else type(exc).__name__
            )
            async with self.bot.database.sessions.begin() as session:
                await store_db.refund_consumed_item(
                    session,
                    interaction.guild_id,
                    interaction.user.id,
                    item.id,
                    quantity=1,
                    item_name=item_name,
                    effect_type=effect_type.value,
                    reason=refund_reason,
                    correlation_id=correlation_id,
                )
            return (
                False,
                f"Discord rejected applying **{item_name}** — your item was refunded to your "
                "inventory.",
                remaining + 1,
            )

        LOGGER.info(
            "store_use guild=%s user=%s item=%s effect=%s remaining=%s",
            interaction.guild_id,
            interaction.user.id,
            item_name,
            effect_type.value,
            remaining,
        )
        return True, summary, remaining

    # --- Autocomplete --------------------------------------------------------

    async def _buyable_item_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        return await self._item_autocomplete(interaction, current, enabled_only=True)

    async def _any_item_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        return await self._item_autocomplete(interaction, current, enabled_only=False)

    async def _usable_item_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        if interaction.guild_id is None:
            return []
        async with self.bot.database.sessions() as session:
            owned = await store_db.list_usable_inventory(
                session, interaction.guild_id, interaction.user.id
            )
        needle = current.lower()
        return [
            app_commands.Choice(name=f"{item.name} (x{qty:,})", value=item.name)
            for item, qty in owned
            if needle in item.name.lower()
        ][:25]

    async def _item_autocomplete(
        self, interaction: discord.Interaction, current: str, *, enabled_only: bool
    ) -> list[app_commands.Choice[str]]:
        if interaction.guild_id is None:
            return []
        async with self.bot.database.sessions() as session:
            items = await store_db.list_items(
                session, interaction.guild_id, enabled_only=enabled_only
            )
        needle = current.lower()
        return [
            app_commands.Choice(name=i.name, value=i.name)
            for i in items
            if needle in i.name.lower()
        ][:25]

    # --- Everyone ------------------------------------------------------------

    @group.command(name="list", description="Show what's for sale")
    async def list_items(self, interaction: discord.Interaction) -> None:
        settings = await self._settings_or_reply(interaction)
        if settings is None:
            return
        assert interaction.guild_id is not None
        async with self.bot.database.sessions() as session:
            items = await store_db.list_items(session, interaction.guild_id)

        if not items:
            await interaction.response.send_message("Nothing is for sale here yet.", ephemeral=True)
            return

        style = CurrencyStyle.from_settings(settings)
        embed = discord.Embed(title="Store", color=discord.Color.blurple())
        for item in items:
            stock_note = "" if item.stock is None else f" — {item.stock:,} left"
            lines = [f"{format_money(item.price, style)}{stock_note}"]
            if item.description:
                lines.append(item.description)
            effect_summary = describe_effect(item.effect_type, item.effect_data)
            if effect_summary:
                lines.append(f"*{effect_summary}*")
            embed.add_field(name=item.name, value="\n".join(lines), inline=False)
        await interaction.response.send_message(embed=embed)

    @group.command(name="buy", description="Buy an item")
    @app_commands.describe(item="What to buy", quantity="How many. Defaults to 1.")
    @app_commands.autocomplete(item=_buyable_item_autocomplete)
    async def buy(
        self,
        interaction: discord.Interaction,
        item: str,
        quantity: app_commands.Range[int, 1] = 1,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        settings = await self._settings_or_reply(interaction, deferred=True)
        if settings is None:
            return
        assert interaction.guild_id is not None
        guild_id = interaction.guild_id
        style = CurrencyStyle.from_settings(settings)

        async with self.bot.database.sessions() as session:
            record = await store_db.get_item(session, guild_id, item)
        if record is None or not record.enabled:
            await interaction.followup.send(
                f"No item called **{item}** is for sale.", ephemeral=True
            )
            return

        try:
            async with self.bot.database.sessions.begin() as session:
                account, bought_item, inventory = await store_db.purchase(
                    session, guild_id, interaction.user.id, record.id, quantity
                )
                cash = account.cash
                owned = inventory.quantity
                name = bought_item.name
        except StoreError as exc:
            await interaction.followup.send(str(exc), ephemeral=True)
            return

        effect_note: str | None = None
        if bought_item.effect_type != EffectType.NONE.value:
            if is_auto_use(bought_item.effect_data) and quantity == 1:
                ok, msg, remaining = await self._activate_owned_item(interaction, bought_item)
                if ok and remaining is not None:
                    owned = remaining
                    effect_note = msg
                else:
                    if remaining is not None:
                        owned = remaining
                    effect_note = f"{msg} Use `/store use` when ready."
            else:
                effect_note = "Run `/store use` whenever you want to activate this item."

        embed = discord.Embed(title=f"Bought {quantity:,}x {name}", color=discord.Color.green())
        embed.add_field(name="You now own", value=f"{owned:,}", inline=True)
        embed.add_field(name="Cash left", value=format_money(cash, style), inline=True)
        if effect_note:
            embed.add_field(name="Effect", value=effect_note, inline=False)
        await interaction.followup.send(embed=embed, ephemeral=True)
        LOGGER.info(
            "store_purchase guild=%s user=%s item=%s quantity=%s",
            guild_id,
            interaction.user.id,
            name,
            quantity,
        )

    @group.command(name="use", description="Activate an item from your inventory")
    @app_commands.describe(item="Which item in your inventory to use")
    @app_commands.autocomplete(item=_usable_item_autocomplete)
    async def use_item(self, interaction: discord.Interaction, item: str) -> None:
        await interaction.response.defer(ephemeral=True)
        settings = await self._settings_or_reply(interaction, deferred=True)
        if settings is None:
            return
        assert interaction.guild_id is not None

        async with self.bot.database.sessions() as session:
            record = await store_db.get_item(session, interaction.guild_id, item)
        if record is None:
            await interaction.followup.send(f"No item called **{item}**.", ephemeral=True)
            return

        ok, summary, remaining = await self._activate_owned_item(interaction, record)
        if not ok:
            await interaction.followup.send(summary, ephemeral=True)
            return

        embed = discord.Embed(
            title=f"Used {record.name}",
            description=summary,
            color=discord.Color.green(),
        )
        if remaining is not None:
            embed.set_footer(text=f"Remaining in inventory: {remaining:,}")
        await interaction.followup.send(embed=embed, ephemeral=True)

    # --- Administrator -------------------------------------------------------

    @group.command(name="additem", description="Add a new item to the store")
    @app_commands.describe(
        name="Item name",
        price="Price in this server's currency",
        description="Shown under the item in /store list",
        stock="Limited quantity available. Leave unset for unlimited.",
        effect="Optional active effect when bought or used",
        role="Target role (for Grant role / Remove role effects)",
        message="Channel message (for Announcement effect; supports {user}, {name}, {item})",
        auto_use="Automatically trigger the effect on single-item purchase",
    )
    @app_commands.choices(effect=EFFECT_CHOICES)
    async def additem(
        self,
        interaction: discord.Interaction,
        name: str,
        price: app_commands.Range[int, 0],
        description: str = "",
        stock: app_commands.Range[int, 0] | None = None,
        effect: app_commands.Choice[str] | None = None,
        role: discord.Role | None = None,
        message: str | None = None,
        auto_use: bool = False,
    ) -> None:
        standing = await self._manage_standing(interaction)
        if standing is Authority.NONE:
            await interaction.response.send_message(ADMIN_ONLY, ephemeral=True)
            return
        settings = await self._settings_or_reply(interaction)
        if settings is None:
            return

        chosen_effect = EffectType(effect.value) if effect else EffectType.NONE
        try:
            kind, effect_data = validate_effect(
                chosen_effect,
                role_id=role.id if role else None,
                message=message,
                auto_use=auto_use,
                authorized_by_owner=standing in {Authority.GUILD_OWNER, Authority.APP_OWNER},
            )
        except StoreError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return

        if role is not None and kind in {EffectType.GRANT_ROLE, EffectType.REMOVE_ROLE}:
            problem = await self._validate_role_effect_target(interaction, role, kind, standing)
            if problem is not None:
                await interaction.response.send_message(problem, ephemeral=True)
                return

        assert interaction.guild_id is not None
        already_exists = False
        async with self.bot.database.sessions.begin() as session:
            existing = await store_db.get_item(session, interaction.guild_id, name)
            if existing is not None:
                already_exists = True
            else:
                await store_db.create_item(
                    session,
                    interaction.guild_id,
                    name=name,
                    description=description,
                    price=price,
                    stock=stock,
                    created_by=interaction.user.id,
                    effect_type=kind,
                    effect_data=effect_data,
                )

        if already_exists:
            await interaction.response.send_message(
                f"**{name}** already exists — use `/store edititem` to change it.",
                ephemeral=True,
            )
            return

        style = CurrencyStyle.from_settings(settings)
        stock_note = "" if stock is None else f", {stock:,} in stock"
        effect_note = describe_effect(kind.value, effect_data)
        suffix = f" ({effect_note})" if effect_note else ""
        await interaction.response.send_message(
            f"Added **{name}** — {format_money(price, style)}{stock_note}{suffix}."
        )

    @group.command(name="edititem", description="Change an existing store item")
    @app_commands.describe(
        name="Item to edit",
        price="New price. Leave unset to keep it.",
        description="New description. Leave unset to keep it.",
        stock="New stock count. Leave unset to keep it.",
        unlimited_stock="Set true to make stock unlimited again.",
        enabled="Show or hide the item in /store list and /store buy.",
        effect="New effect type (set to Cosmetic to clear the current effect)",
        role="Target role (for Grant role / Remove role effects)",
        message="Announcement message (for Announcement effect)",
        auto_use="Whether single purchases auto-apply the effect",
    )
    @app_commands.choices(effect=EFFECT_CHOICES)
    @app_commands.autocomplete(name=_any_item_autocomplete)
    async def edititem(
        self,
        interaction: discord.Interaction,
        name: str,
        price: app_commands.Range[int, 0] | None = None,
        description: str | None = None,
        stock: app_commands.Range[int, 0] | None = None,
        unlimited_stock: bool | None = None,
        enabled: bool | None = None,
        effect: app_commands.Choice[str] | None = None,
        role: discord.Role | None = None,
        message: str | None = None,
        auto_use: bool | None = None,
    ) -> None:
        standing = await self._manage_standing(interaction)
        if standing is Authority.NONE:
            await interaction.response.send_message(ADMIN_ONLY, ephemeral=True)
            return
        assert interaction.guild_id is not None

        updating_effect = any(x is not None for x in (effect, role, message, auto_use))
        if role is not None:
            # Fast-path role target validation when an explicit role is provided.
            prospective_kind = EffectType(effect.value) if effect is not None else None
            if prospective_kind in {EffectType.GRANT_ROLE, EffectType.REMOVE_ROLE}:
                problem = await self._validate_role_effect_target(
                    interaction, role, prospective_kind, standing
                )
                if problem is not None:
                    await interaction.response.send_message(problem, ephemeral=True)
                    return

        error_msg: str | None = None
        item_name = name
        async with self.bot.database.sessions.begin() as session:
            record = await store_db.get_item(session, interaction.guild_id, name, lock=True)
            if record is None:
                error_msg = f"No item called **{name}**."
            else:
                new_effect_type: EffectType | None = None
                new_effect_data: dict[str, object] | None = None
                if updating_effect:
                    target_kind = (
                        EffectType(effect.value)
                        if effect is not None
                        else EffectType(record.effect_type)
                    )
                    current_data = record.effect_data or {}
                    if target_kind is EffectType.NONE:
                        eff_role_id = role.id if role is not None else None
                        eff_msg = message
                        eff_auto = bool(auto_use) if auto_use is not None else False
                        eff_owner_auth = False
                    elif target_kind in {EffectType.GRANT_ROLE, EffectType.REMOVE_ROLE}:
                        eff_role_id = role.id if role is not None else effect_role_id(current_data)
                        eff_msg = message
                        eff_auto = (
                            bool(auto_use) if auto_use is not None else is_auto_use(current_data)
                        )
                        eff_owner_auth = standing in {
                            Authority.GUILD_OWNER,
                            Authority.APP_OWNER,
                        } or (
                            role is None
                            and effect is None
                            and bool(current_data.get("authorized_by_owner"))
                        )
                    else:
                        eff_role_id = role.id if role is not None else None
                        eff_msg = (
                            message
                            if message is not None
                            else (
                                current_data.get("message")
                                if isinstance(current_data.get("message"), str)
                                else None
                            )
                        )
                        eff_auto = (
                            bool(auto_use) if auto_use is not None else is_auto_use(current_data)
                        )
                        eff_owner_auth = False

                    try:
                        new_effect_type, new_effect_data = validate_effect(
                            target_kind,
                            role_id=eff_role_id,
                            message=eff_msg,
                            auto_use=eff_auto,
                            authorized_by_owner=eff_owner_auth,
                        )
                    except StoreError as exc:
                        error_msg = str(exc)

                    if error_msg is None and new_effect_type in {
                        EffectType.GRANT_ROLE,
                        EffectType.REMOVE_ROLE,
                    }:
                        target_role = role or (
                            interaction.guild.get_role(eff_role_id)
                            if interaction.guild and eff_role_id
                            else None
                        )
                        if target_role is not None:
                            problem = await self._validate_role_effect_target(
                                interaction, target_role, new_effect_type, standing, session=session
                            )
                            if problem is not None:
                                error_msg = problem

                if error_msg is None:
                    await store_db.set_item_fields(
                        record,
                        price=price,
                        stock_unlimited=unlimited_stock,
                        stock=stock,
                        description=description,
                        enabled=enabled,
                        effect_type=new_effect_type,
                        effect_data=new_effect_data,
                    )
                    item_name = record.name

        if error_msg is not None:
            await interaction.response.send_message(error_msg, ephemeral=True)
            return
        await interaction.response.send_message(f"Updated **{item_name}**.")

    @group.command(name="removeitem", description="Take an item off the store")
    @app_commands.describe(name="Item to remove")
    @app_commands.autocomplete(name=_any_item_autocomplete)
    async def removeitem(self, interaction: discord.Interaction, name: str) -> None:
        standing = await self._manage_standing(interaction)
        if standing is Authority.NONE:
            await interaction.response.send_message(ADMIN_ONLY, ephemeral=True)
            return
        assert interaction.guild_id is not None

        not_found = False
        item_name = name
        async with self.bot.database.sessions.begin() as session:
            record = await store_db.get_item(session, interaction.guild_id, name, lock=True)
            if record is None:
                not_found = True
            else:
                record.enabled = False
                item_name = record.name

        if not_found:
            await interaction.response.send_message(f"No item called **{name}**.", ephemeral=True)
            return
        await interaction.response.send_message(
            f"**{item_name}** is no longer for sale. Anyone who already owns it keeps it."
        )


class InventoryCog(commands.Cog):
    """Separate from StoreCog only so `/inventory` stays a top-level command
    rather than `/store inventory` — the other member-facing commands
    (`/balance`, `/collect`) are all top-level too."""

    def __init__(self, bot: EconomyBot) -> None:
        self.bot = bot

    @app_commands.command(name="inventory", description="Show what you've bought from the store")
    @app_commands.describe(member="Whose inventory to show. Defaults to you.")
    @app_commands.guild_only()
    async def inventory(
        self, interaction: discord.Interaction, member: discord.Member | None = None
    ) -> None:
        assert interaction.guild_id is not None
        target = member or interaction.user
        if isinstance(target, discord.Member) and target.bot:
            await interaction.response.send_message("Bots do not hold accounts.", ephemeral=True)
            return

        async with self.bot.database.sessions() as session:
            account = await economy.get_or_create_account(session, interaction.guild_id, target.id)
            rows = await store_db.get_inventory(session, account.id)
            all_items = await store_db.list_items(session, interaction.guild_id, enabled_only=False)
            items_by_id = {i.id: i for i in all_items}

        if not rows:
            await interaction.response.send_message(
                f"{target.display_name} hasn't bought anything yet.", ephemeral=True
            )
            return

        lines: list[str] = []
        for row in rows:
            item_obj = items_by_id.get(row.item_id)
            if item_obj is None:
                lines.append(f"- an item that no longer exists x{row.quantity:,}")
            else:
                usable = (
                    " · *usable via `/store use`*"
                    if item_obj.effect_type != EffectType.NONE.value
                    else ""
                )
                lines.append(f"- **{item_obj.name}** x{row.quantity:,}{usable}")
        embed = discord.Embed(
            title=f"{target.display_name}'s inventory",
            description="\n".join(lines),
            color=discord.Color.blurple(),
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)


async def setup(bot: EconomyBot) -> None:
    await bot.add_cog(StoreCog(bot))
    await bot.add_cog(InventoryCog(bot))
