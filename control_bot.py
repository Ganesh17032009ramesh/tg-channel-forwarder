"""Admin-only Telegram control bot with inline buttons and slash commands."""

from __future__ import annotations

import html
import logging
import re

from pyrogram import Client, filters
from pyrogram.enums import ChatMemberStatus, ChatType, ParseMode
from pyrogram.errors import RPCError
from pyrogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from database import Database
from forwarder import ForwarderService

logger = logging.getLogger(__name__)

_PAGE_SIZE = 6
_PRIVATE_LINK_RE = re.compile(r"(?:https?://)?t\.me/c/(\d+)(?:/\d+)?", re.IGNORECASE)
_PUBLIC_LINK_RE = re.compile(r"(?:https?://)?t\.me/([A-Za-z0-9_]{4,})(?:/\d+)?", re.IGNORECASE)


def _short_title(title: str, max_len: int = 28) -> str:
    clean = " ".join(title.split()) or "Untitled"
    return clean if len(clean) <= max_len else clean[: max_len - 1] + "…"


def _escape(text: str) -> str:
    return html.escape(text, quote=False)


def _parse_chat_ref(raw: str) -> int | str:
    ref = raw.strip()
    if ref.lstrip("-").isdigit():
        return int(ref)

    private_match = _PRIVATE_LINK_RE.fullmatch(ref)
    if private_match:
        return int(f"-100{private_match.group(1)}")

    # Preserve invite links so get_chat can attempt resolution.
    if "/+" in ref or "joinchat/" in ref:
        return ref

    public_match = _PUBLIC_LINK_RE.fullmatch(ref)
    if public_match:
        return public_match.group(1)

    return ref


def _is_channel_type(chat_type: ChatType | None) -> bool:
    return chat_type == ChatType.CHANNEL


def _is_group_type(chat_type: ChatType | None) -> bool:
    return chat_type in (ChatType.GROUP, ChatType.SUPERGROUP)


class ControlBot:
    """Separate Bot API client restricted to configured admin user IDs."""

    def __init__(
        self,
        bot_client: Client,
        user_client: Client,
        db: Database,
        forwarder: ForwarderService,
        admin_ids: frozenset[int],
    ) -> None:
        self.bot_client = bot_client
        self.user_client = user_client
        self.db = db
        self.forwarder = forwarder
        self.admin_ids = admin_ids
        self._channel_cache: list[tuple[int, str]] = []
        self._group_cache: list[tuple[int, str]] = []

    def _is_admin(self, user_id: int | None) -> bool:
        return user_id is not None and user_id in self.admin_ids

    def register_handlers(self) -> None:
        admin_filter = filters.private & filters.user(list(self.admin_ids))

        @self.bot_client.on_message(admin_filter & filters.command(["start", "menu", "help"]))
        async def _cmd_menu(_c: Client, message: Message) -> None:
            text, markup = self._render_home()
            await message.reply_text(
                text, parse_mode=ParseMode.HTML, reply_markup=markup, disable_web_page_preview=True
            )

        @self.bot_client.on_message(admin_filter & filters.command("channels"))
        async def _cmd_channels(_c: Client, message: Message) -> None:
            text, markup = self._render_channels_list(0)
            await message.reply_text(
                text, parse_mode=ParseMode.HTML, reply_markup=markup, disable_web_page_preview=True
            )

        @self.bot_client.on_message(admin_filter & filters.command("groups"))
        async def _cmd_groups(_c: Client, message: Message) -> None:
            text, markup = self._render_groups_list(0)
            await message.reply_text(
                text, parse_mode=ParseMode.HTML, reply_markup=markup, disable_web_page_preview=True
            )

        @self.bot_client.on_message(admin_filter & filters.command("addchannel"))
        async def _cmd_addchannel(_c: Client, message: Message) -> None:
            parts = (message.text or "").split(maxsplit=1)
            if len(parts) < 2:
                await message.reply_text(
                    "Usage: <code>/addchannel &lt;id | @username | t.me/c/...&gt;</code>\n"
                    "Or open /menu → <b>Scan My Channels</b> to tap from your account.",
                    parse_mode=ParseMode.HTML,
                )
                return
            await self._add_channel_from_ref(message, parts[1])

        @self.bot_client.on_message(admin_filter & filters.command("addgroup"))
        async def _cmd_addgroup(_c: Client, message: Message) -> None:
            parts = (message.text or "").split(maxsplit=1)
            if len(parts) < 2:
                await message.reply_text(
                    "Usage: <code>/addgroup &lt;id | @username | t.me/c/...&gt;</code>\n"
                    "Or open a channel in /menu → <b>Manage Groups</b> → <b>Scan Account Groups</b>.",
                    parse_mode=ParseMode.HTML,
                )
                return
            await self._add_group_from_ref(message, parts[1])

        @self.bot_client.on_message(admin_filter & filters.command("link"))
        async def _cmd_link(_c: Client, message: Message) -> None:
            parts = (message.text or "").split()
            if len(parts) != 3:
                await message.reply_text(
                    "Usage: <code>/link &lt;channel_id&gt; &lt;group_id&gt;</code>",
                    parse_mode=ParseMode.HTML,
                )
                return
            await self._link_command(message, parts[1], parts[2])

        @self.bot_client.on_message(admin_filter & filters.command("unlink"))
        async def _cmd_unlink(_c: Client, message: Message) -> None:
            parts = (message.text or "").split()
            if len(parts) != 3:
                await message.reply_text(
                    "Usage: <code>/unlink &lt;channel_id&gt; &lt;group_id&gt;</code>",
                    parse_mode=ParseMode.HTML,
                )
                return
            try:
                ch_id = int(parts[1])
                gr_id = int(parts[2])
            except ValueError:
                await message.reply_text("Both IDs must be numeric Telegram chat IDs.")
                return
            removed = self.db.unlink_route(ch_id, gr_id)
            await message.reply_text(
                "Unlinked route." if removed else "No matching route found."
            )

        @self.bot_client.on_message(admin_filter & filters.command("pause"))
        async def _cmd_pause(_c: Client, message: Message) -> None:
            self.db.set_paused(True)
            await message.reply_text("⏸ Forwarding is now <b>PAUSED</b>.", parse_mode=ParseMode.HTML)

        @self.bot_client.on_message(admin_filter & filters.command("resume"))
        async def _cmd_resume(_c: Client, message: Message) -> None:
            self.db.set_paused(False)
            await message.reply_text("▶️ Forwarding is now <b>ACTIVE</b>.", parse_mode=ParseMode.HTML)

        @self.bot_client.on_message(admin_filter & filters.command("delay"))
        async def _cmd_delay(_c: Client, message: Message) -> None:
            parts = (message.text or "").split(maxsplit=1)
            if len(parts) < 2:
                await message.reply_text(
                    f"Current delay between groups: <b>{self.db.get_delay_seconds()}s</b>\n"
                    "Usage: <code>/delay 1.5</code> (0 to 60 seconds)",
                    parse_mode=ParseMode.HTML,
                )
                return
            try:
                value = float(parts[1])
            except ValueError:
                await message.reply_text("Please pass a valid number, e.g. <code>/delay 2</code>.", parse_mode=ParseMode.HTML)
                return
            self.db.set_delay_seconds(value)
            await message.reply_text(
                f"⏱ Delay updated to <b>{self.db.get_delay_seconds()}s</b> between target groups.",
                parse_mode=ParseMode.HTML,
            )

        @self.bot_client.on_message(admin_filter & filters.command("status"))
        async def _cmd_status(_c: Client, message: Message) -> None:
            text, markup = self._render_status()
            await message.reply_text(
                text, parse_mode=ParseMode.HTML, reply_markup=markup, disable_web_page_preview=True
            )

        @self.bot_client.on_message(admin_filter & filters.command("test"))
        async def _cmd_test(_c: Client, message: Message) -> None:
            parts = (message.text or "").split(maxsplit=1)
            if len(parts) < 2:
                await message.reply_text(
                    "Usage: <code>/test &lt;channel_id&gt;</code>",
                    parse_mode=ParseMode.HTML,
                )
                return
            try:
                ch_id = int(parts[1])
            except ValueError:
                await message.reply_text("Channel ID must be numeric (e.g. <code>-1001234567890</code>).", parse_mode=ParseMode.HTML)
                return
            report = await self._check_channel_access(ch_id)
            await message.reply_text(report, parse_mode=ParseMode.HTML)

        @self.bot_client.on_message(admin_filter & filters.forwarded)
        async def _on_forwarded(_c: Client, message: Message) -> None:
            await self._handle_forwarded_chat(message)

        @self.bot_client.on_callback_query()
        async def _on_callback(_c: Client, query: CallbackQuery) -> None:
            if not self._is_admin(query.from_user.id if query.from_user else None):
                await query.answer("Unauthorized.", show_alert=True)
                return
            await self._handle_callback(query)

    # ------------------------------------------------------------------
    # Account dialog scanning
    # ------------------------------------------------------------------
    async def _scan_account_channels(self) -> list[tuple[int, str]]:
        items: list[tuple[int, str]] = []
        async for dialog in self.user_client.get_dialogs():
            chat = dialog.chat
            if chat and _is_channel_type(chat.type):
                items.append((chat.id, chat.title or str(chat.id)))
        items.sort(key=lambda pair: pair[1].lower())
        self._channel_cache = items
        return items

    async def _scan_account_groups(self) -> list[tuple[int, str]]:
        items: list[tuple[int, str]] = []
        async for dialog in self.user_client.get_dialogs():
            chat = dialog.chat
            if chat and _is_group_type(chat.type):
                items.append((chat.id, chat.title or str(chat.id)))
        items.sort(key=lambda pair: pair[1].lower())
        self._group_cache = items
        return items

    # ------------------------------------------------------------------
    # Command helpers
    # ------------------------------------------------------------------
    async def _add_channel_from_ref(self, message: Message, raw_ref: str) -> None:
        target = _parse_chat_ref(raw_ref)
        try:
            chat = await self.user_client.get_chat(target)
        except RPCError as exc:
            await message.reply_text(
                f"Could not access chat via your user account:\n<code>{_escape(type(exc).__name__ + ': ' + str(exc))}</code>\n\n"
                "Make sure your user account has joined the private channel, or use <b>Scan My Channels</b> in /menu.",
                parse_mode=ParseMode.HTML,
            )
            return

        if not _is_channel_type(chat.type):
            await message.reply_text(
                f"<code>{_escape(chat.title or str(chat.id))}</code> is a <b>{chat.type.name}</b>, not a channel.",
                parse_mode=ParseMode.HTML,
            )
            return

        title = chat.title or str(chat.id)
        is_new = self.db.upsert_channel(chat.id, title)
        text, markup = self._render_channel_detail(chat.id)
        prefix = "Added source channel." if is_new else "Updated existing source channel."
        await message.reply_text(
            f"{prefix}\n\n{text}",
            parse_mode=ParseMode.HTML,
            reply_markup=markup,
            disable_web_page_preview=True,
        )

    async def _add_group_from_ref(self, message: Message, raw_ref: str) -> None:
        target = _parse_chat_ref(raw_ref)
        try:
            chat = await self.user_client.get_chat(target)
        except RPCError as exc:
            await message.reply_text(
                f"Could not access group via your user account:\n<code>{_escape(type(exc).__name__ + ': ' + str(exc))}</code>\n\n"
                "Make sure your user account is a member of the group.",
                parse_mode=ParseMode.HTML,
            )
            return

        if not _is_group_type(chat.type):
            await message.reply_text(
                f"<code>{_escape(chat.title or str(chat.id))}</code> is a <b>{chat.type.name}</b>, not a group.",
                parse_mode=ParseMode.HTML,
            )
            return

        title = chat.title or str(chat.id)
        is_new = self.db.upsert_group(chat.id, title)
        label = "Added" if is_new else "Updated"
        await message.reply_text(
            f"{label} target group: <b>{_escape(title)}</b> (<code>{chat.id}</code>)\n"
            "Now open a channel in /menu → <b>Manage Groups</b> to link it.",
            parse_mode=ParseMode.HTML,
        )

    async def _link_command(self, message: Message, raw_ch: str, raw_gr: str) -> None:
        try:
            ch_id = int(raw_ch)
            gr_id = int(raw_gr)
        except ValueError:
            await message.reply_text("Both IDs must be numeric Telegram chat IDs.")
            return

        if not self.db.get_channel(ch_id):
            await message.reply_text(
                f"Channel <code>{ch_id}</code> is not added yet. Run <code>/addchannel {ch_id}</code> first.",
                parse_mode=ParseMode.HTML,
            )
            return
        if not self.db.get_group(gr_id):
            await message.reply_text(
                f"Group <code>{gr_id}</code> is not added yet. Run <code>/addgroup {gr_id}</code> first.",
                parse_mode=ParseMode.HTML,
            )
            return

        added = self.db.link_route(ch_id, gr_id)
        await message.reply_text(
            f"Linked channel <code>{ch_id}</code> → group <code>{gr_id}</code>."
            if added
            else "That route already exists.",
            parse_mode=ParseMode.HTML,
        )

    async def _handle_forwarded_chat(self, message: Message) -> None:
        origin = getattr(message, "forward_from_chat", None)
        if not origin:
            fwd_origin = getattr(message, "forward_origin", None)
            if fwd_origin is not None:
                origin = getattr(fwd_origin, "chat", None) or getattr(
                    fwd_origin, "sender_chat", None
                )
        if not origin:
            return
        title = origin.title or str(origin.id)
        if _is_channel_type(origin.type):
            markup = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            "➕ Add as Source Channel",
                            callback_data=f"c:add:{origin.id}",
                        )
                    ]
                ]
            )
            await message.reply_text(
                f"Detected channel: <b>{_escape(title)}</b>\nID: <code>{origin.id}</code>",
                parse_mode=ParseMode.HTML,
                reply_markup=markup,
            )
        elif _is_group_type(origin.type):
            markup = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            "➕ Add as Target Group",
                            callback_data=f"g:add:{origin.id}",
                        )
                    ]
                ]
            )
            await message.reply_text(
                f"Detected group: <b>{_escape(title)}</b>\nID: <code>{origin.id}</code>",
                parse_mode=ParseMode.HTML,
                reply_markup=markup,
            )

    async def _check_channel_access(self, channel_id: int) -> str:
        ch = self.db.get_channel(channel_id)
        if not ch:
            return f"Channel <code>{channel_id}</code> is not in the database."

        lines = [f"<b>Access Check:</b> {_escape(ch.title)} (<code>{ch.chat_id}</code>)"]
        try:
            src_chat = await self.user_client.get_chat(channel_id)
            protected = bool(getattr(src_chat, "has_protected_content", False))
            if protected:
                lines.append("⚠️ Source: Accessible, but <b>content protection is ON</b> (copying blocked by Telegram).")
            else:
                lines.append("✅ Source: Accessible and copyable.")
        except RPCError as exc:
            lines.append(f"❌ Source: {_escape(type(exc).__name__)}: {_escape(str(exc))}")

        routes = self.db.list_routes_for_channel(channel_id)
        if not routes:
            lines.append("\nNo target groups linked yet.")
            return "\n".join(lines)

        lines.append("\n<b>Linked Target Groups:</b>")
        for r in routes:
            try:
                member = await self.user_client.get_chat_member(r.group_id, "me")
                status = member.status
                if status in (ChatMemberStatus.BANNED, ChatMemberStatus.LEFT):
                    lines.append(f"❌ {_escape(r.group_title)}: {status.name}")
                elif status == ChatMemberStatus.RESTRICTED:
                    perms = getattr(member, "permissions", None)
                    can_send = getattr(perms, "can_send_messages", False) if perms else False
                    icon = "✅" if can_send else "⚠️"
                    note = "restricted (can send)" if can_send else "restricted (cannot send messages)"
                    lines.append(f"{icon} {_escape(r.group_title)}: {note}")
                else:
                    lines.append(f"✅ {_escape(r.group_title)}: {status.name}")
            except RPCError as exc:
                lines.append(f"❌ {_escape(r.group_title)}: {_escape(type(exc).__name__)}")

        return "\n".join(lines)

    # ------------------------------------------------------------------
    # Callback router
    # ------------------------------------------------------------------
    async def _edit_or_reply(
        self, query: CallbackQuery, text: str, markup: InlineKeyboardMarkup | None
    ) -> None:
        try:
            await query.message.edit_text(
                text,
                parse_mode=ParseMode.HTML,
                reply_markup=markup,
                disable_web_page_preview=True,
            )
        except RPCError as exc:
            if "MESSAGE_NOT_MODIFIED" not in str(exc):
                logger.debug("edit_text failed: %s", exc)

    async def _handle_callback(self, query: CallbackQuery) -> None:
        data = query.data or ""
        parts = data.split(":")

        try:
            if data == "m:home":
                text, markup = self._render_home()
                await self._edit_or_reply(query, text, markup)
                await query.answer()
                return

            if parts[:2] == ["m", "p"]:
                new_paused = not self.db.is_paused()
                self.db.set_paused(new_paused)
                text, markup = self._render_home()
                await self._edit_or_reply(query, text, markup)
                await query.answer("Paused" if new_paused else "Resumed")
                return

            if parts[:2] == ["m", "st"]:
                text, markup = self._render_status()
                await self._edit_or_reply(query, text, markup)
                await query.answer()
                return

            if parts[:2] == ["m", "dl"]:
                text, markup = self._render_delay_menu()
                await self._edit_or_reply(query, text, markup)
                await query.answer()
                return

            if parts[0] == "dl" and len(parts) == 2:
                self.db.set_delay_seconds(float(parts[1]))
                text, markup = self._render_delay_menu()
                await self._edit_or_reply(query, text, markup)
                await query.answer(f"Delay set to {self.db.get_delay_seconds()}s")
                return

            if parts[:2] == ["m", "ch"] and len(parts) == 3:
                text, markup = self._render_channels_list(int(parts[2]))
                await self._edit_or_reply(query, text, markup)
                await query.answer()
                return

            if parts[:2] == ["m", "gr"] and len(parts) == 3:
                text, markup = self._render_groups_list(int(parts[2]))
                await self._edit_or_reply(query, text, markup)
                await query.answer()
                return

            if parts[:2] == ["m", "sc"] and len(parts) == 4:
                refresh = parts[3] == "1"
                if refresh or not self._channel_cache:
                    await query.answer("Scanning channels…")
                    await self._scan_account_channels()
                else:
                    await query.answer()
                text, markup = self._render_scan_channels(int(parts[2]))
                await self._edit_or_reply(query, text, markup)
                return

            if parts[:2] == ["m", "sg"] and len(parts) == 5:
                ch_id = int(parts[2])
                page = int(parts[3])
                refresh = parts[4] == "1"
                if refresh or not self._group_cache:
                    await query.answer("Scanning groups…")
                    await self._scan_account_groups()
                else:
                    await query.answer()
                text, markup = self._render_scan_groups(ch_id, page)
                await self._edit_or_reply(query, text, markup)
                return

            if parts[:2] == ["c", "v"] and len(parts) == 3:
                text, markup = self._render_channel_detail(int(parts[2]))
                await self._edit_or_reply(query, text, markup)
                await query.answer()
                return

            if parts[:2] == ["c", "t"] and len(parts) == 3:
                ch_id = int(parts[2])
                state = self.db.toggle_channel(ch_id)
                text, markup = self._render_channel_detail(ch_id)
                await self._edit_or_reply(query, text, markup)
                await query.answer("Channel enabled" if state else "Channel disabled")
                return

            if parts[:2] == ["c", "l"] and len(parts) == 4:
                ch_id, page = int(parts[2]), int(parts[3])
                text, markup = self._render_channel_groups(ch_id, page)
                await self._edit_or_reply(query, text, markup)
                await query.answer()
                return

            if parts[:2] == ["c", "k"] and len(parts) == 3:
                ch_id = int(parts[2])
                await query.answer("Checking access…")
                report = await self._check_channel_access(ch_id)
                markup = InlineKeyboardMarkup(
                    [[InlineKeyboardButton("⬅️ Back to Channel", callback_data=f"c:v:{ch_id}")]]
                )
                await self._edit_or_reply(query, report, markup)
                return

            if parts[:2] == ["c", "d"] and len(parts) == 3:
                ch_id = int(parts[2])
                ch = self.db.get_channel(ch_id)
                if not ch:
                    await query.answer("Channel not found.", show_alert=True)
                    return
                markup = InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton("🗑 Yes, Remove", callback_data=f"c:dy:{ch_id}"),
                            InlineKeyboardButton("Cancel", callback_data=f"c:v:{ch_id}"),
                        ]
                    ]
                )
                await self._edit_or_reply(
                    query,
                    f"Remove source channel <b>{_escape(ch.title)}</b> and its group links?",
                    markup,
                )
                await query.answer()
                return

            if parts[:2] == ["c", "dy"] and len(parts) == 3:
                ch_id = int(parts[2])
                self.db.remove_channel(ch_id)
                text, markup = self._render_channels_list(0)
                await self._edit_or_reply(query, text, markup)
                await query.answer("Channel removed")
                return

            if parts[:2] == ["c", "add"] and len(parts) == 3:
                ch_id = int(parts[2])
                title = await self._resolve_title(ch_id, self._channel_cache)
                self.db.upsert_channel(ch_id, title)
                text, markup = self._render_channel_detail(ch_id)
                await self._edit_or_reply(query, text, markup)
                await query.answer("Channel added")
                return

            if parts[:2] == ["g", "add"] and len(parts) == 3:
                gr_id = int(parts[2])
                title = await self._resolve_title(gr_id, self._group_cache)
                self.db.upsert_group(gr_id, title)
                text, markup = self._render_groups_list(0)
                await self._edit_or_reply(query, text, markup)
                await query.answer("Group added")
                return

            if parts[:2] == ["g", "d"] and len(parts) == 3:
                gr_id = int(parts[2])
                gr = self.db.get_group(gr_id)
                if not gr:
                    await query.answer("Group not found.", show_alert=True)
                    return
                markup = InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton("🗑 Yes, Remove", callback_data=f"g:dy:{gr_id}"),
                            InlineKeyboardButton("Cancel", callback_data="m:gr:0"),
                        ]
                    ]
                )
                await self._edit_or_reply(
                    query,
                    f"Remove target group <b>{_escape(gr.title)}</b> from all channels?",
                    markup,
                )
                await query.answer()
                return

            if parts[:2] == ["g", "dy"] and len(parts) == 3:
                gr_id = int(parts[2])
                self.db.remove_group(gr_id)
                text, markup = self._render_groups_list(0)
                await self._edit_or_reply(query, text, markup)
                await query.answer("Group removed")
                return

            if parts[:2] == ["r", "t"] and len(parts) == 5:
                ch_id, gr_id, page = int(parts[2]), int(parts[3]), int(parts[4])
                if self.db.is_linked(ch_id, gr_id):
                    self.db.unlink_route(ch_id, gr_id)
                    await query.answer("Unlinked")
                else:
                    self.db.link_route(ch_id, gr_id)
                    await query.answer("Linked")
                text, markup = self._render_channel_groups(ch_id, page)
                await self._edit_or_reply(query, text, markup)
                return

            if parts[:2] == ["s", "r"] and len(parts) == 5:
                ch_id, gr_id, page = int(parts[2]), int(parts[3]), int(parts[4])
                if self.db.is_linked(ch_id, gr_id):
                    self.db.unlink_route(ch_id, gr_id)
                    await query.answer("Unlinked")
                else:
                    title = await self._resolve_title(gr_id, self._group_cache)
                    self.db.upsert_group(gr_id, title)
                    self.db.link_route(ch_id, gr_id)
                    await query.answer("Added & linked")
                text, markup = self._render_scan_groups(ch_id, page)
                await self._edit_or_reply(query, text, markup)
                return

            await query.answer("Unknown action.", show_alert=False)
        except RPCError as exc:
            logger.warning("Callback error (%s): %s", data, exc)
            await query.answer(f"Telegram error: {type(exc).__name__}", show_alert=True)

    async def _resolve_title(self, chat_id: int, cache: list[tuple[int, str]]) -> str:
        for cid, title in cache:
            if cid == chat_id:
                return title
        try:
            chat = await self.user_client.get_chat(chat_id)
            return chat.title or str(chat_id)
        except RPCError:
            return str(chat_id)

    # ------------------------------------------------------------------
    # Views / Keyboards
    # ------------------------------------------------------------------
    def _render_home(self) -> tuple[str, InlineKeyboardMarkup]:
        paused = self.db.is_paused()
        stats = self.db.get_summary_stats()
        delay = self.db.get_delay_seconds()
        state_badge = "⏸ PAUSED" if paused else "🟢 ACTIVE"

        text = (
            "<b>Channel → Group Copy Forwarder</b>\n\n"
            f"Status: <b>{state_badge}</b>\n"
            f"Channels: <b>{stats.enabled_channels}/{stats.total_channels}</b> active\n"
            f"Target Groups: <b>{stats.total_groups}</b> saved ({stats.enabled_routes} links)\n"
            f"Delay: <b>{delay}s</b> between groups · Queue: <b>{self.forwarder.queue_size}</b>\n"
            f"Copied: <b>{stats.total_sent}</b> · Failed: <b>{stats.total_failed}</b>\n\n"
            "<i>Tip: Forward any message from a channel or group to this bot to add it quickly.</i>"
        )
        markup = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("📢 Channels", callback_data="m:ch:0"),
                    InlineKeyboardButton("👥 Groups", callback_data="m:gr:0"),
                ],
                [
                    InlineKeyboardButton("➕ Scan My Channels", callback_data="m:sc:0:1"),
                ],
                [
                    InlineKeyboardButton(
                        "▶️ Resume" if paused else "⏸ Pause",
                        callback_data="m:p",
                    ),
                    InlineKeyboardButton("⏱ Delay", callback_data="m:dl"),
                ],
                [
                    InlineKeyboardButton("📊 Stats & Status", callback_data="m:st"),
                ],
            ]
        )
        return text, markup

    def _render_channels_list(self, page: int) -> tuple[str, InlineKeyboardMarkup]:
        channels = self.db.list_channels()
        if not channels:
            text = (
                "<b>Source Channels</b>\n\n"
                "No source channels added yet.\n"
                "Tap <b>Scan My Channels</b> or run <code>/addchannel &lt;id&gt;</code>."
            )
            markup = InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton("➕ Scan My Channels", callback_data="m:sc:0:1")],
                    [InlineKeyboardButton("⬅️ Menu", callback_data="m:home")],
                ]
            )
            return text, markup

        total_pages = max(1, (len(channels) + _PAGE_SIZE - 1) // _PAGE_SIZE)
        page = max(0, min(page, total_pages - 1))
        chunk = channels[page * _PAGE_SIZE : (page + 1) * _PAGE_SIZE]

        rows: list[list[InlineKeyboardButton]] = []
        for ch in chunk:
            icon = "🟢" if ch.enabled else "⚪"
            label = f"{icon} {_short_title(ch.title, 24)} ({ch.route_count})"
            rows.append([InlineKeyboardButton(label, callback_data=f"c:v:{ch.chat_id}")])

        nav: list[InlineKeyboardButton] = []
        if page > 0:
            nav.append(InlineKeyboardButton("◀ Prev", callback_data=f"m:ch:{page - 1}"))
        if page < total_pages - 1:
            nav.append(InlineKeyboardButton("Next ▶", callback_data=f"m:ch:{page + 1}"))
        if nav:
            rows.append(nav)

        rows.append([InlineKeyboardButton("➕ Scan My Channels", callback_data="m:sc:0:1")])
        rows.append([InlineKeyboardButton("⬅️ Menu", callback_data="m:home")])

        text = (
            f"<b>Source Channels</b> ({len(channels)} total · page {page + 1}/{total_pages})\n"
            "Tap a channel to manage its target groups."
        )
        return text, InlineKeyboardMarkup(rows)

    def _render_channel_detail(self, channel_id: int) -> tuple[str, InlineKeyboardMarkup]:
        ch = self.db.get_channel(channel_id)
        if not ch:
            return self._render_channels_list(0)

        routes = self.db.list_routes_for_channel(channel_id)
        status = "🟢 Enabled" if ch.enabled else "⚪ Disabled"
        lines = [
            f"<b>{_escape(ch.title)}</b>",
            f"ID: <code>{ch.chat_id}</code>",
            f"Status: <b>{status}</b>",
            f"Copied: <b>{ch.sent_count}</b> · Failed: <b>{ch.failed_count}</b>",
            "",
            f"<b>Linked Groups ({len(routes)}):</b>",
        ]
        if routes:
            for r in routes[:15]:
                err = f" (err: {_escape(r.last_error[:50])})" if r.last_error else ""
                lines.append(f"• {_escape(r.group_title)} — {r.sent_count} sent{err}")
            if len(routes) > 15:
                lines.append(f"…and {len(routes) - 15} more")
        else:
            lines.append("None yet. Tap <b>Manage Groups</b> to link target groups.")

        markup = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        f"👥 Manage Groups ({len(routes)})",
                        callback_data=f"c:l:{ch.chat_id}:0",
                    )
                ],
                [
                    InlineKeyboardButton(
                        "Disable" if ch.enabled else "Enable",
                        callback_data=f"c:t:{ch.chat_id}",
                    ),
                    InlineKeyboardButton("🩺 Check Access", callback_data=f"c:k:{ch.chat_id}"),
                ],
                [
                    InlineKeyboardButton("🗑 Remove", callback_data=f"c:d:{ch.chat_id}"),
                    InlineKeyboardButton("⬅️ Channels", callback_data="m:ch:0"),
                ],
            ]
        )
        return "\n".join(lines), markup

    def _render_channel_groups(
        self, channel_id: int, page: int
    ) -> tuple[str, InlineKeyboardMarkup]:
        ch = self.db.get_channel(channel_id)
        if not ch:
            return self._render_channels_list(0)

        groups = self.db.list_groups()
        linked_ids = {r.group_id for r in self.db.list_routes_for_channel(channel_id)}
        rows: list[list[InlineKeyboardButton]] = []

        if groups:
            total_pages = max(1, (len(groups) + _PAGE_SIZE - 1) // _PAGE_SIZE)
            page = max(0, min(page, total_pages - 1))
            chunk = groups[page * _PAGE_SIZE : (page + 1) * _PAGE_SIZE]
            for gr in chunk:
                mark = "✅" if gr.chat_id in linked_ids else "⬜"
                rows.append(
                    [
                        InlineKeyboardButton(
                            f"{mark} {_short_title(gr.title, 28)}",
                            callback_data=f"r:t:{channel_id}:{gr.chat_id}:{page}",
                        )
                    ]
                )
            nav: list[InlineKeyboardButton] = []
            if page > 0:
                nav.append(InlineKeyboardButton("◀ Prev", callback_data=f"c:l:{channel_id}:{page - 1}"))
            if page < total_pages - 1:
                nav.append(InlineKeyboardButton("Next ▶", callback_data=f"c:l:{channel_id}:{page + 1}"))
            if nav:
                rows.append(nav)
            header = (
                f"<b>Groups for {_escape(ch.title)}</b>\n"
                f"Tap a saved group to link/unlink (page {page + 1}/{total_pages})."
            )
        else:
            header = (
                f"<b>Groups for {_escape(ch.title)}</b>\n\n"
                "No groups saved yet. Tap <b>Scan Account Groups</b> below to pick directly from your Telegram account."
            )

        rows.append(
            [InlineKeyboardButton("🔍 Scan Account Groups", callback_data=f"m:sg:{channel_id}:0:1")]
        )
        rows.append([InlineKeyboardButton("⬅️ Back to Channel", callback_data=f"c:v:{channel_id}")])
        return header, InlineKeyboardMarkup(rows)

    def _render_groups_list(self, page: int) -> tuple[str, InlineKeyboardMarkup]:
        groups = self.db.list_groups()
        if not groups:
            text = (
                "<b>Saved Target Groups</b>\n\n"
                "No groups saved yet.\n"
                "Run <code>/addgroup &lt;id&gt;</code>, forward a group message here, or pick groups inside any channel's <b>Manage Groups</b> screen."
            )
            return text, InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Menu", callback_data="m:home")]])

        total_pages = max(1, (len(groups) + _PAGE_SIZE - 1) // _PAGE_SIZE)
        page = max(0, min(page, total_pages - 1))
        chunk = groups[page * _PAGE_SIZE : (page + 1) * _PAGE_SIZE]

        lines = [f"<b>Saved Target Groups</b> ({len(groups)} total · page {page + 1}/{total_pages})"]
        rows: list[list[InlineKeyboardButton]] = []
        for gr in chunk:
            lines.append(
                f"• <b>{_escape(gr.title)}</b> (<code>{gr.chat_id}</code>) — {gr.channel_count} ch"
            )
            rows.append(
                [
                    InlineKeyboardButton(
                        f"🗑 Remove {_short_title(gr.title, 22)}",
                        callback_data=f"g:d:{gr.chat_id}",
                    )
                ]
            )

        nav: list[InlineKeyboardButton] = []
        if page > 0:
            nav.append(InlineKeyboardButton("◀ Prev", callback_data=f"m:gr:{page - 1}"))
        if page < total_pages - 1:
            nav.append(InlineKeyboardButton("Next ▶", callback_data=f"m:gr:{page + 1}"))
        if nav:
            rows.append(nav)
        rows.append([InlineKeyboardButton("⬅️ Menu", callback_data="m:home")])
        return "\n".join(lines), InlineKeyboardMarkup(rows)

    def _render_scan_channels(self, page: int) -> tuple[str, InlineKeyboardMarkup]:
        existing = {c.chat_id for c in self.db.list_channels()}
        items = self._channel_cache
        if not items:
            text = "No channels found on your user account."
            markup = InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton("🔄 Rescan", callback_data="m:sc:0:1")],
                    [InlineKeyboardButton("⬅️ Menu", callback_data="m:home")],
                ]
            )
            return text, markup

        total_pages = max(1, (len(items) + _PAGE_SIZE - 1) // _PAGE_SIZE)
        page = max(0, min(page, total_pages - 1))
        chunk = items[page * _PAGE_SIZE : (page + 1) * _PAGE_SIZE]

        rows: list[list[InlineKeyboardButton]] = []
        for cid, title in chunk:
            prefix = "✅ " if cid in existing else "➕ "
            rows.append(
                [
                    InlineKeyboardButton(
                        f"{prefix}{_short_title(title, 28)}",
                        callback_data=f"c:add:{cid}",
                    )
                ]
            )

        nav: list[InlineKeyboardButton] = []
        if page > 0:
            nav.append(InlineKeyboardButton("◀ Prev", callback_data=f"m:sc:{page - 1}:0"))
        if page < total_pages - 1:
            nav.append(InlineKeyboardButton("Next ▶", callback_data=f"m:sc:{page + 1}:0"))
        if nav:
            rows.append(nav)
        rows.append([InlineKeyboardButton("🔄 Rescan", callback_data="m:sc:0:1")])
        rows.append([InlineKeyboardButton("⬅️ Channels", callback_data="m:ch:0")])

        text = (
            f"<b>Pick a Source Channel</b> (page {page + 1}/{total_pages})\n"
            "Tap any channel from your user account to add/open it."
        )
        return text, InlineKeyboardMarkup(rows)

    def _render_scan_groups(self, channel_id: int, page: int) -> tuple[str, InlineKeyboardMarkup]:
        ch = self.db.get_channel(channel_id)
        if not ch:
            return self._render_channels_list(0)

        linked = {r.group_id for r in self.db.list_routes_for_channel(channel_id)}
        items = self._group_cache
        if not items:
            text = "No groups found on your user account."
            markup = InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton("🔄 Rescan", callback_data=f"m:sg:{channel_id}:0:1")],
                    [InlineKeyboardButton("⬅️ Back to Channel", callback_data=f"c:v:{channel_id}")],
                ]
            )
            return text, markup

        total_pages = max(1, (len(items) + _PAGE_SIZE - 1) // _PAGE_SIZE)
        page = max(0, min(page, total_pages - 1))
        chunk = items[page * _PAGE_SIZE : (page + 1) * _PAGE_SIZE]

        rows: list[list[InlineKeyboardButton]] = []
        for gid, title in chunk:
            mark = "✅" if gid in linked else "⬜"
            rows.append(
                [
                    InlineKeyboardButton(
                        f"{mark} {_short_title(title, 28)}",
                        callback_data=f"s:r:{channel_id}:{gid}:{page}",
                    )
                ]
            )

        nav: list[InlineKeyboardButton] = []
        if page > 0:
            nav.append(InlineKeyboardButton("◀ Prev", callback_data=f"m:sg:{channel_id}:{page - 1}:0"))
        if page < total_pages - 1:
            nav.append(InlineKeyboardButton("Next ▶", callback_data=f"m:sg:{channel_id}:{page + 1}:0"))
        if nav:
            rows.append(nav)
        rows.append([InlineKeyboardButton("🔄 Rescan", callback_data=f"m:sg:{channel_id}:0:1")])
        rows.append([InlineKeyboardButton("⬅️ Done", callback_data=f"c:v:{channel_id}")])

        text = (
            f"<b>Link Groups to {_escape(ch.title)}</b> (page {page + 1}/{total_pages})\n"
            "Tap any group from your user account to toggle linking."
        )
        return text, InlineKeyboardMarkup(rows)

    def _render_delay_menu(self) -> tuple[str, InlineKeyboardMarkup]:
        current = self.db.get_delay_seconds()
        options = [0.5, 1, 1.5, 2, 3, 5]
        buttons: list[InlineKeyboardButton] = []
        for val in options:
            label = f"• {val}s •" if abs(val - current) < 0.01 else f"{val}s"
            buttons.append(InlineKeyboardButton(label, callback_data=f"dl:{val}"))
        markup = InlineKeyboardMarkup(
            [
                buttons[:3],
                buttons[3:],
                [InlineKeyboardButton("⬅️ Menu", callback_data="m:home")],
            ]
        )
        text = (
            "<b>Delay Between Target Groups</b>\n\n"
            f"Current: <b>{current}s</b>\n"
            "Pick a preset or run <code>/delay &lt;seconds&gt;</code>."
        )
        return text, markup

    def _render_status(self) -> tuple[str, InlineKeyboardMarkup]:
        stats = self.db.get_summary_stats()
        paused = self.db.is_paused()
        delay = self.db.get_delay_seconds()
        channels = self.db.list_channels()

        lines = [
            "<b>Forwarder Status</b>",
            f"State: <b>{'⏸ PAUSED' if paused else '🟢 ACTIVE'}</b>",
            f"Queue: <b>{self.forwarder.queue_size}</b> pending",
            f"Delay: <b>{delay}s</b>",
            f"Channels: <b>{stats.enabled_channels}/{stats.total_channels}</b> active",
            f"Saved Groups: <b>{stats.total_groups}</b> ({stats.enabled_routes}/{stats.total_routes} links active)",
            f"Total Copied: <b>{stats.total_sent}</b> · Failed: <b>{stats.total_failed}</b>",
        ]
        if channels:
            lines.append("\n<b>Per-Channel Summary:</b>")
            for ch in channels[:15]:
                icon = "🟢" if ch.enabled else "⚪"
                lines.append(
                    f"{icon} {_escape(ch.title)} → {ch.route_count} grp | "
                    f"{ch.sent_count} sent, {ch.failed_count} fail"
                )
            if len(channels) > 15:
                lines.append(f"…and {len(channels) - 15} more")

        markup = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("🔄 Refresh", callback_data="m:st"),
                    InlineKeyboardButton("⬅️ Menu", callback_data="m:home"),
                ]
            ]
        )
        return "\n".join(lines), markup
