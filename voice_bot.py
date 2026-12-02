import argparse
import asyncio
import getpass
import logging
import os
import sqlite3
import time
from contextlib import closing
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import tasks

from custom_rooms import CustomRooms


LOG = logging.getLogger("voice_bot")
DATABASE = Path(__file__).with_name("rooms.sqlite3")
ROOM_PREFIX = "Citadelka"
EMPTY_GRACE_SECONDS = 1
PENDING_GRACE_SECONDS = 300


class VoiceBot(discord.Client):
    def __init__(self, creator_id: int, database: sqlite3.Connection, custom_id: int | None = None):
        intents = discord.Intents.none()
        intents.guilds = True
        intents.voice_states = True
        super().__init__(intents=intents)
        self.creator_id = creator_id
        self.custom_id = custom_id
        self.database = database
        self.online = False
        self.creating: dict[int, tuple[int, int]] = {}
        self.deleting: set[int] = set()
        self.empty_since: dict[int, float] = {}
        self.tree = app_commands.CommandTree(self)
        self.synced_guild_ids: set[int] = set()
        with self.database:
            self.database.execute(
                """CREATE TABLE IF NOT EXISTS rooms (
                    name TEXT PRIMARY KEY,
                    creator_id INTEGER NOT NULL,
                    guild_id INTEGER NOT NULL,
                    channel_id INTEGER UNIQUE,
                    requested_at REAL NOT NULL,
                    room_number INTEGER,
                    owner_id INTEGER
                )"""
            )
            columns = {column[1] for column in self.database.execute("PRAGMA table_info(rooms)")}
            if "room_number" not in columns:
                self.database.execute("ALTER TABLE rooms ADD COLUMN room_number INTEGER")
            if "owner_id" not in columns:
                self.database.execute("ALTER TABLE rooms ADD COLUMN owner_id INTEGER")
        self.custom_rooms = CustomRooms(database) if custom_id is not None else None

    async def setup_hook(self):
        if self.custom_rooms is not None:
            self.custom_rooms.start(self)
        self.cleanup_rooms.start()

    async def close(self):
        self.online = False
        cleanup_task = self.cleanup_rooms.get_task()
        if cleanup_task is not None and not cleanup_task.done():
            self.cleanup_rooms.cancel()
            await asyncio.gather(cleanup_task, return_exceptions=True)
        await super().close()

    async def on_ready(self):
        self.online = True
        for creator_id in (self.creator_id, self.custom_id):
            if creator_id is None:
                continue
            creator = self.get_channel(creator_id)
            if not isinstance(creator, discord.VoiceChannel):
                LOG.error("Входной войс %s недоступен. Проверь ID и права бота.", creator_id)
                continue

            LOG.info("%s готов. Входной войс: %s (%s)", self.user, creator.name, creator.id)
            for member in creator.members:
                await self.create_room(member, creator)
            await self.sync_commands(creator.guild)

    async def sync_commands(self, guild: discord.Guild):
        if guild.id in self.synced_guild_ids:
            return
        self.tree.add_command(
            app_commands.Command(
                name="название",
                description="Переименовать свою временную голосовую комнату",
                callback=self.rename_room,
            ),
            guild=guild,
            override=True,
        )
        try:
            await self.tree.sync(guild=guild)
        except discord.HTTPException as error:
            LOG.warning("Не удалось зарегистрировать команду /название: %s", error)
        else:
            self.synced_guild_ids.add(guild.id)

    async def on_disconnect(self):
        self.online = False
        self.empty_since.clear()

    async def on_resumed(self):
        self.online = True

    async def on_voice_state_update(self, member, before, after):
        channel = after.channel
        if channel == before.channel:
            return
        if channel is not None:
            self.empty_since.pop(channel.id, None)
        tasks = [self.cleanup_after_exit(before.channel)]
        if self.custom_rooms is not None and self.online:
            for room in self.custom_rooms.record_voice_change(member, before.channel, channel):
                tasks.append(self.custom_rooms.refresh(room))
        if isinstance(channel, discord.VoiceChannel) and channel.id in (self.creator_id, self.custom_id):
            tasks.append(self.create_room(member, channel))
        await asyncio.gather(*tasks)

    def room_name(self, creator_id: int, number: int) -> str:
        if creator_id == self.custom_id:
            return "Custom" if number == 1 else f"Custom {number}"
        return f"{ROOM_PREFIX} {number}"

    def next_room_number(self, creator: discord.VoiceChannel) -> int:
        reserved_numbers = {number for creator_id, number in self.creating.values() if creator_id == creator.id}
        reserved_numbers.update(
            number for (number,) in self.database.execute(
                "SELECT room_number FROM rooms WHERE creator_id = ? AND room_number IS NOT NULL",
                (creator.id,),
            )
        )
        occupied_names = {channel.name.casefold() for channel in creator.guild.voice_channels if channel.id != creator.id}
        number = 1
        while number in reserved_numbers or self.room_name(creator.id, number).casefold() in occupied_names:
            number += 1
        return number

    async def create_room(self, member: discord.Member, creator: discord.VoiceChannel):
        if member.bot or member.id in self.creating or not self.online:
            return
        if member.voice is None or member.voice.channel != creator:
            return

        room = None
        saved = False
        custom = self.custom_rooms if creator.id == self.custom_id else None
        try:
            number = self.next_room_number(creator)
            self.creating[member.id] = (creator.id, number)
            room = await creator.guild.create_voice_channel(
                self.room_name(creator.id, number),
                category=creator.category,
                reason="Вход в канал создания временных комнат",
            )
            with self.database:
                self.database.execute(
                    """INSERT INTO rooms (name, creator_id, guild_id, channel_id, requested_at, room_number, owner_id)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (str(room.id), creator.id, creator.guild.id, room.id, time.time(), number, member.id),
                )
                if custom is not None:
                    custom.register(room.id, member.id)
            saved = True

            if self.online and member.voice is not None and member.voice.channel == creator:
                await member.move_to(room, reason="Перенос во временный голосовой канал")
                LOG.info("Создан войс %s для %s", room.id, member.id)
                if custom is not None:
                    await custom.refresh(room)
        except discord.HTTPException as error:
            LOG.warning("Не удалось создать комнату или переместить участника %s: %s", member.id, error)
        except sqlite3.Error:
            LOG.exception("Не удалось записать комнату в SQLite")
            if room is not None and not saved and not room.voice_states:
                try:
                    await room.delete(reason="Не удалось сохранить временную комнату")
                except discord.HTTPException:
                    LOG.exception("Не удалось удалить несохранённую комнату %s", room.id)
        finally:
            self.creating.pop(member.id, None)

    @app_commands.rename(name="имя")
    @app_commands.describe(name="Как будет называться твоя комната")
    async def rename_room(self, interaction: discord.Interaction, name: str):
        member = interaction.user
        room = member.voice.channel if isinstance(member, discord.Member) and member.voice else None
        if not isinstance(room, discord.VoiceChannel):
            await interaction.response.send_message("Сначала зайди в свою временную комнату.", ephemeral=True)
            return
        row = self.database.execute(
            "SELECT owner_id FROM rooms WHERE creator_id IN (?, ?) AND channel_id = ?",
            (self.creator_id, self.custom_id, room.id),
        ).fetchone()
        if row is None or row[0] != member.id:
            await interaction.response.send_message("Переименовать комнату может её создатель.", ephemeral=True)
            return

        name = name.strip()
        if not 1 <= len(name) <= 100:
            await interaction.response.send_message("Введи название от 1 до 100 символов.", ephemeral=True)
            return
        if name == room.name:
            await interaction.response.send_message("У комнаты уже такое название.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            await room.edit(name=name, reason=f"Переименование комнаты создателем {member.id}")
        except discord.NotFound:
            message = "Комната уже удалена."
        except discord.HTTPException as error:
            LOG.warning("Не удалось переименовать войс %s: %s", room.id, error)
            message = "Discord не принял новое название. Проверь название и попробуй позже."
        else:
            message = "Готово. Название комнаты обновлено."
        await interaction.followup.send(message, ephemeral=True)

    async def cleanup_after_exit(self, room):
        if not self.online or not isinstance(room, discord.VoiceChannel) or room.voice_states:
            return
        row = self.database.execute(
            "SELECT name, creator_id, room_number FROM rooms WHERE creator_id IN (?, ?) AND channel_id = ?",
            (self.creator_id, self.custom_id, room.id),
        ).fetchone()
        if row is None:
            return

        self.empty_since.setdefault(room.id, time.monotonic())
        await asyncio.sleep(EMPTY_GRACE_SECONDS)
        await self.delete_if_empty(room, *row)

    def forget_room(self, name: str, channel_id: int | None):
        with self.database:
            self.database.execute("DELETE FROM rooms WHERE name = ?", (name,))
            if channel_id is not None and self.custom_rooms is not None:
                self.custom_rooms.forget(channel_id)
        if channel_id is not None:
            self.empty_since.pop(channel_id, None)

    @tasks.loop(seconds=5)
    async def cleanup_rooms(self):
        if not self.online or not self.is_ready():
            return

        rows = self.database.execute(
            """SELECT name, guild_id, channel_id, requested_at, creator_id, room_number
               FROM rooms WHERE creator_id IN (?, ?)""",
            (self.creator_id, self.custom_id),
        ).fetchall()
        for name, guild_id, channel_id, requested_at, creator_id, room_number in rows:
            if not self.online:
                break
            guild = self.get_guild(guild_id)
            if guild is None or guild.unavailable:
                continue
            try:
                await self.cleanup_room(guild, name, channel_id, requested_at, creator_id, room_number)
            except discord.HTTPException as error:
                LOG.warning("Не удалось проверить или удалить войс %s: %s", channel_id or name, error)

    async def cleanup_room(
        self, guild: discord.Guild, name: str, channel_id: int | None, requested_at: float,
        creator_id: int, room_number: int | None,
    ):
        if channel_id is None:
            room = discord.utils.get(guild.voice_channels, name=name)
            if room is None:
                if time.time() - requested_at >= PENDING_GRACE_SECONDS:
                    self.forget_room(name, None)
                return
            channel_id = room.id
            with self.database:
                self.database.execute("UPDATE rooms SET channel_id = ? WHERE name = ?", (channel_id, name))
        else:
            room = guild.get_channel(channel_id)
            if room is None:
                try:
                    room = await guild.fetch_channel(channel_id)
                except discord.NotFound:
                    self.forget_room(name, channel_id)
                    return

        if not isinstance(room, discord.VoiceChannel) or room.id in (self.creator_id, self.custom_id):
            self.forget_room(name, channel_id)
            return
        if self.custom_rooms is not None and creator_id == self.custom_id and room.voice_states:
            if (creator_id, room_number) not in self.creating.values():
                await self.custom_rooms.reconcile(room)
        await self.delete_if_empty(room, name, creator_id, room_number)

    async def delete_if_empty(self, room: discord.VoiceChannel, name: str, creator_id: int, room_number: int | None):
        channel_id = room.id
        if (
            not self.online or not self.is_ready() or room.guild.unavailable
            or channel_id in (self.creator_id, self.custom_id) or channel_id in self.deleting
            or (creator_id, room_number) in self.creating.values()
        ):
            return
        if room.voice_states:
            self.empty_since.pop(channel_id, None)
            return

        now = time.monotonic()
        empty_since = self.empty_since.setdefault(channel_id, now)
        if now - empty_since < EMPTY_GRACE_SECONDS:
            return

        self.deleting.add(channel_id)
        try:
            try:
                await room.delete(reason="Временный голосовой канал опустел")
            except discord.NotFound:
                pass
            self.forget_room(name, channel_id)
            LOG.info("Удалён пустой войс %s", channel_id)
        except discord.HTTPException as error:
            LOG.warning("Не удалось удалить пустой войс %s: %s", channel_id, error)
        finally:
            self.deleting.discard(channel_id)


def main():
    parser = argparse.ArgumentParser(description="Бот временных голосовых каналов Discord")
    parser.add_argument("creator_channel_id", type=int, help="ID входного голосового канала")
    parser.add_argument("custom_channel_id", type=int, nargs="?", help="ID второго входного канала Custom")
    args = parser.parse_args()
    if not 0 < args.creator_channel_id < 2**63:
        parser.error("Укажи корректный ID голосового канала")
    if args.custom_channel_id is not None and (
        not 0 < args.custom_channel_id < 2**63 or args.custom_channel_id == args.creator_channel_id
    ):
        parser.error("Для Custom укажи ID другого голосового канала")

    token = (os.environ.get("DISCORD_TOKEN") or getpass.getpass("Токен бота Discord: ")).strip()
    if not token:
        parser.exit(2, "Токен бота не указан.\n")

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    with closing(sqlite3.connect(DATABASE)) as database:
        bot = VoiceBot(args.creator_channel_id, database, args.custom_channel_id)
        try:
            bot.run(token, log_handler=None)
        except discord.LoginFailure:
            parser.exit(2, "Discord отклонил токен. Проверь токен на вкладке Bot.\n")


if __name__ == "__main__":
    main()
