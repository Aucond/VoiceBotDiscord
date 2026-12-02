import asyncio
import json
import logging
import sqlite3

import discord


LOG = logging.getLogger("voice_bot.custom")
KICK_PAGE_SIZE = 25
OWNER_REQUIRED = "Эта кнопка доступна владельцу, пока он находится в комнате."


class CustomRooms:
    def __init__(self, database: sqlite3.Connection):
        self.database = database
        self.locks: dict[int, asyncio.Lock] = {}
        self.view: CustomControls | None = None
        with database:
            database.execute("""CREATE TABLE IF NOT EXISTS custom_rooms (
                channel_id INTEGER PRIMARY KEY,
                message_id INTEGER,
                displayed_owner INTEGER,
                displayed_locked INTEGER,
                lock_state TEXT
            )""")
            database.execute("""CREATE TABLE IF NOT EXISTS custom_participants (
                position INTEGER PRIMARY KEY AUTOINCREMENT,
                channel_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                UNIQUE(channel_id, user_id)
            )""")

    def start(self, client: discord.Client):
        self.view = CustomControls(self)
        client.add_view(self.view)

    def register(self, room_id: int, owner_id: int):
        self.database.execute("INSERT INTO custom_rooms (channel_id) VALUES (?)", (room_id,))
        self.database.execute(
            "INSERT INTO custom_participants (channel_id, user_id) VALUES (?, ?)", (room_id, owner_id)
        )

    def forget(self, room_id: int):
        self.database.execute("DELETE FROM custom_rooms WHERE channel_id = ?", (room_id,))
        self.database.execute("DELETE FROM custom_participants WHERE channel_id = ?", (room_id,))
        self.locks.pop(room_id, None)

    def update_owner(self, room_id: int) -> bool:
        first = self.database.execute(
            "SELECT user_id FROM custom_participants WHERE channel_id = ? ORDER BY position LIMIT 1", (room_id,)
        ).fetchone()
        owner_id = first[0] if first else None
        return bool(self.database.execute(
            "UPDATE rooms SET owner_id = ? WHERE channel_id = ? AND owner_id IS NOT ?", (owner_id, room_id, owner_id)
        ).rowcount)

    def record_voice_change(self, member: discord.Member, before, after) -> list[discord.VoiceChannel]:
        if member.bot:
            return []

        owner_changes = []
        with self.database:
            for room, joined in ((before, False), (after, True)):
                if not isinstance(room, discord.VoiceChannel) or not self.database.execute(
                    "SELECT 1 FROM custom_rooms WHERE channel_id = ?", (room.id,)
                ).fetchone():
                    continue
                if joined:
                    self.database.execute(
                        "INSERT OR IGNORE INTO custom_participants (channel_id, user_id) VALUES (?, ?)",
                        (room.id, member.id),
                    )
                else:
                    self.database.execute(
                        "DELETE FROM custom_participants WHERE channel_id = ? AND user_id = ?", (room.id, member.id)
                    )
                if self.update_owner(room.id):
                    owner_changes.append(room)
        return owner_changes

    async def reconcile(self, room: discord.VoiceChannel):
        if not self.database.execute("SELECT 1 FROM custom_rooms WHERE channel_id = ?", (room.id,)).fetchone():
            return
        known = {
            user_id for (user_id,) in self.database.execute(
                "SELECT user_id FROM custom_participants WHERE channel_id = ?", (room.id,)
            )
        }
        with self.database:
            self.database.executemany(
                "DELETE FROM custom_participants WHERE channel_id = ? AND user_id = ?",
                ((room.id, user_id) for user_id in known.difference(room.voice_states)),
            )
            self.database.executemany(
                "INSERT OR IGNORE INTO custom_participants (channel_id, user_id) VALUES (?, ?)",
                ((room.id, member.id) for member in room.members if not member.bot and member.id not in known),
            )
            self.update_owner(room.id)
        await self.refresh(room)

    def state(self, room_id: int):
        return self.database.execute(
            """SELECT rooms.owner_id, custom_rooms.message_id, custom_rooms.displayed_owner,
                      custom_rooms.displayed_locked, custom_rooms.lock_state
               FROM custom_rooms JOIN rooms USING (channel_id) WHERE channel_id = ?""",
            (room_id,),
        ).fetchone()

    def owner_room(self, interaction: discord.Interaction) -> discord.VoiceChannel | None:
        member = interaction.user
        room = member.voice.channel if isinstance(member, discord.Member) and member.voice else None
        if not isinstance(room, discord.VoiceChannel) or room.id != interaction.channel_id:
            return None
        state = self.state(room.id)
        return room if state and state[0] == member.id else None

    async def refresh(self, room: discord.VoiceChannel):
        async with self.locks.setdefault(room.id, asyncio.Lock()):
            state = self.state(room.id)
            if not state:
                return
            owner_id, message_id, shown_owner, shown_locked, lock_data = state
            lock = json.loads(lock_data) if lock_data else None
            if lock and (lock["phase"] != "locked" or lock.get("owner_id") != owner_id):
                try:
                    current = await room.guild.fetch_channel(room.id)
                    latest = self.state(room.id)
                    if latest is None:
                        return
                    owner_id = latest[0]
                    if lock["phase"] != "unlocking" and lock.get("owner_id") != owner_id:
                        if lock["phase"] == "locked":
                            lock["phase"] = "transferring"
                        self.assign_lock_owner(current, lock, owner_id)
                        self.save_lock(room.id, lock)
                    await self.apply_lock(current, lock)
                except (discord.HTTPException, OSError) as error:
                    LOG.warning("Не удалось восстановить состояние входа в комнату %s: %s", room.id, error)
                    return
                lock = lock if lock["phase"] == "locked" else None
            if owner_id is None or self.view is None:
                return

            locked = lock is not None
            if message_id and shown_owner == owner_id and shown_locked == locked:
                return

            access = "закрыт" if locked else "открыт"
            content = f"**Управление комнатой Custom**\nВладелец — <@{owner_id}>\nВход — **{access}**"
            mentions = discord.AllowedMentions.none()
            try:
                if message_id:
                    try:
                        await room.get_partial_message(message_id).edit(content=content, allowed_mentions=mentions)
                    except discord.NotFound:
                        message_id = None
                if not message_id:
                    message = await room.send(content, view=self.view, allowed_mentions=mentions)
                    message_id = message.id
                with self.database:
                    self.database.execute(
                        "UPDATE custom_rooms SET message_id = ?, displayed_owner = ?, displayed_locked = ? WHERE channel_id = ?",
                        (message_id, owner_id, locked, room.id),
                    )
            except discord.HTTPException as error:
                LOG.warning("Не удалось обновить кнопки комнаты %s: %s", room.id, error)

    def save_lock(self, room_id: int, lock: dict | None):
        with self.database:
            self.database.execute(
                "UPDATE custom_rooms SET lock_state = ? WHERE channel_id = ?",
                (json.dumps(lock) if lock else None, room_id),
            )

    @staticmethod
    def lock_plan(room: discord.VoiceChannel) -> dict:
        overwrites = room.overwrites
        everyone = room.guild.default_role
        bot = room.guild.me
        targets = {everyone, bot}
        targets.update(target for target, overwrite in overwrites.items() if overwrite.connect is True)
        changes = []
        for target in targets:
            original = overwrites.get(target)
            old_connect = original.connect if original is not None else None
            new_connect = target.id == bot.id
            if old_connect is new_connect:
                continue
            is_role = isinstance(target, discord.Role) or getattr(target, "type", None) is discord.Role
            changes.append((target.id, is_role, original is not None, old_connect, new_connect))
        return {"phase": "locking", "changes": changes}

    @staticmethod
    def assign_lock_owner(room: discord.VoiceChannel, lock: dict, owner_id: int | None):
        previous_owner_id = lock.get("owner_id")
        if previous_owner_id == owner_id:
            return

        changes = {entry[0]: list(entry) for entry in lock["changes"]}
        previous = changes.get(previous_owner_id)
        if previous is not None:
            previous[4] = False if previous[3] is True else previous[3]

        if owner_id is not None:
            if owner_id not in changes:
                original = next((overwrite for target, overwrite in room.overwrites.items() if target.id == owner_id), None)
                original_connect = original.connect if original is not None else None
                changes[owner_id] = [owner_id, False, original is not None, original_connect, True]
            changes[owner_id][4] = True

        lock["changes"] = list(changes.values())
        lock["owner_id"] = owner_id

    async def apply_lock(self, room: discord.VoiceChannel, lock: dict):
        overwrites = room.overwrites
        targets = {target.id: target for target in overwrites}
        locking = lock["phase"] != "unlocking"
        for target_id, is_role, existed, old_connect, new_connect in lock["changes"]:
            target = targets.get(target_id)
            if target is None:
                target = room.guild.get_role(target_id) if is_role else room.guild.get_member(target_id)
                if target is None:
                    # A deleted role or departed member no longer has an overwrite to restore.
                    continue
            overwrite = overwrites.get(target, discord.PermissionOverwrite())
            overwrite.connect = new_connect if locking else old_connect
            if existed or not overwrite.is_empty():
                overwrites[target] = overwrite
            else:
                overwrites.pop(target, None)

        await room.edit(overwrites=overwrites, reason="Изменение доступа к временной комнате Custom")
        if locking:
            lock["phase"] = "locked"
            lock["changes"] = [entry for entry in lock["changes"] if entry[3] != entry[4] or entry[0] == lock.get("owner_id")]
        self.save_lock(room.id, lock if locking else None)

    async def toggle_lock(self, interaction: discord.Interaction):
        room = self.owner_room(interaction)
        if room is None:
            await interaction.response.send_message(OWNER_REQUIRED, ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)

        async with self.locks.setdefault(room.id, asyncio.Lock()):
            room = self.owner_room(interaction)
            if room is None:
                await interaction.followup.send(OWNER_REQUIRED, ephemeral=True)
                return
            previous = None
            changed = False
            try:
                current = await room.guild.fetch_channel(room.id)
                current_state = self.state(room.id)
                if self.owner_room(interaction) is None or current_state is None:
                    await interaction.followup.send(OWNER_REQUIRED, ephemeral=True)
                    return
                previous = json.loads(current_state[4]) if current_state[4] else None
                if previous is None:
                    lock = self.lock_plan(current)
                elif previous["phase"] in ("locked", "transferring"):
                    lock = {**previous, "phase": "unlocking"}
                else:
                    lock = dict(previous)
                if lock["phase"] == "locking":
                    self.assign_lock_owner(current, lock, current_state[0])
                self.save_lock(room.id, lock)
                changed = True
                await self.apply_lock(current, lock)
            except discord.Forbidden as error:
                if changed:
                    self.save_lock(room.id, previous)
                LOG.warning("Discord отказал в изменении входа в комнату %s: %s", room.id, error)
                message = "Боту нужны права «Управлять каналами» и «Управлять правами» в категории Custom."
            except discord.HTTPException as error:
                if changed and error.status < 500:
                    self.save_lock(room.id, previous)
                LOG.warning("Не удалось переключить вход в комнату %s: %s", room.id, error)
                message = "Discord не подтвердил изменение входа. Проверь статус в панели комнаты."
            except OSError as error:
                LOG.warning("Связь прервалась при переключении входа в комнату %s: %s", room.id, error)
                message = "Связь с Discord прервалась. Бот проверит состояние входа."
            else:
                message = "Вход закрыт." if lock["phase"] == "locked" else "Вход открыт."
        await interaction.followup.send(message, ephemeral=True)
        await self.refresh(room)


class CustomControls(discord.ui.View):
    def __init__(self, rooms: CustomRooms):
        super().__init__(timeout=None)
        self.rooms = rooms

    @discord.ui.button(label="Закрыть / открыть вход", emoji="🔒", style=discord.ButtonStyle.primary,
                       custom_id="custom:toggle-entrance")
    async def toggle(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.rooms.toggle_lock(interaction)

    @discord.ui.button(label="Выгнать участника", emoji="👢", style=discord.ButtonStyle.danger,
                       custom_id="custom:disconnect-member")
    async def show_members(self, interaction: discord.Interaction, button: discord.ui.Button):
        room = self.rooms.owner_room(interaction)
        if room is None:
            await interaction.response.send_message(OWNER_REQUIRED, ephemeral=True)
            return
        candidates = kick_candidates(room, interaction.user.id)
        if not candidates:
            await interaction.response.send_message("В комнате больше никого нет.", ephemeral=True)
            return
        await interaction.response.send_message(
            "Выбери, кого отключить от голосовой комнаты.",
            view=KickMenu(self.rooms, candidates), ephemeral=True,
        )


def kick_candidates(room: discord.VoiceChannel, owner_id: int) -> list[discord.Member]:
    return [member for member in room.members if member.id != owner_id]


class KickMenu(discord.ui.View):
    def __init__(self, rooms: CustomRooms, candidates: list[discord.Member], page: int = 0):
        super().__init__(timeout=60)
        self.rooms = rooms
        self.page = page
        start = page * KICK_PAGE_SIZE
        options = [
            discord.SelectOption(label=member.display_name[:100], description=f"@{member.name}"[:100], value=str(member.id))
            for member in candidates[start:start + KICK_PAGE_SIZE]
        ]
        select = discord.ui.Select(placeholder="Участники в комнате", options=options, row=0)
        select.callback = self.disconnect_member
        self.select = select
        self.add_item(select)
        self.previous.disabled = page == 0
        self.next.disabled = start + KICK_PAGE_SIZE >= len(candidates)
        if self.previous.disabled and self.next.disabled:
            self.remove_item(self.previous)
            self.remove_item(self.next)

    @discord.ui.button(label="Назад", style=discord.ButtonStyle.secondary, row=1)
    async def previous(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.change_page(interaction, self.page - 1)

    @discord.ui.button(label="Дальше", style=discord.ButtonStyle.secondary, row=1)
    async def next(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.change_page(interaction, self.page + 1)

    async def change_page(self, interaction: discord.Interaction, page: int):
        room = self.rooms.owner_room(interaction)
        if room is None:
            await interaction.response.edit_message(content=OWNER_REQUIRED, view=None)
            return
        candidates = kick_candidates(room, interaction.user.id)
        if not candidates:
            await interaction.response.edit_message(content="В комнате больше никого нет.", view=None)
            return
        last_page = (len(candidates) - 1) // KICK_PAGE_SIZE
        await interaction.response.edit_message(view=KickMenu(self.rooms, candidates, min(page, last_page)))
        self.stop()

    async def disconnect_member(self, interaction: discord.Interaction):
        await interaction.response.defer()
        room = self.rooms.owner_room(interaction)
        if room is None:
            await interaction.edit_original_response(content=OWNER_REQUIRED, view=None)
            return
        target_id = int(self.select.values[0])
        target = next((member for member in kick_candidates(room, interaction.user.id) if member.id == target_id), None)
        if target is None or not target.voice or target.voice.channel != room:
            message = "Этот участник уже вышел из комнаты."
        else:
            try:
                await target.move_to(None, reason=f"Отключение из Custom по запросу владельца {interaction.user.id}")
            except discord.HTTPException as error:
                LOG.warning("Не удалось отключить участника %s из комнаты %s: %s", target_id, room.id, error)
                message = "Не удалось отключить участника. Проверь право бота «Перемещать участников»."
            else:
                message = "Участник отключён от комнаты."
        await interaction.edit_original_response(content=message, view=None)
        self.stop()
