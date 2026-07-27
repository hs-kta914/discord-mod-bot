import os
import re
import json
import time
import sqlite3
import datetime
from pathlib import Path
from collections import defaultdict, deque

import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv
from keep_alive import keep_alive


load_dotenv()
TOKEN = os.getenv("DISCORD_TOKEN")
LOG_CHANNEL_ID = int(os.getenv("LOG_CHANNEL_ID", "0"))

BASE_DIR = Path(__file__).parent
DATA_DIR = BASE_DIR / "data"
DATA_DIR.mkdir(exist_ok=True)
CONFIG_PATH = DATA_DIR / "config.json"
DB_PATH = DATA_DIR / "moderation.db"

DEFAULT_CONFIG = {
    "banned_words": [
        "시발", "씨발", "병신", "지랄", "개새끼",
        "좆", "죽어",
    ],
    "padrip_targets": [],
    "padrip_insults": [],
    "escalation": {
        "1": {"action": "warn", "timeout_seconds": 0},
        "2": {"action": "timeout", "timeout_seconds": 3},
        "3": {"action": "timeout", "timeout_seconds": 5},
        "4": {"action": "timeout", "timeout_seconds": 7},
        "5+": {"action": "timeout", "timeout_seconds": 10},
    },
    "delete_violating_message": True,
    "spam": {
        "enabled": True,
        "max_messages": 10000000000,
        "window_seconds": 5,
        "timeout_seconds": 10,
    },
}


def load_config() -> dict:
    if not CONFIG_PATH.exists():
        save_config(DEFAULT_CONFIG)
        return json.loads(json.dumps(DEFAULT_CONFIG))
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def save_config(cfg: dict) -> None:
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)


config = load_config()


def normalize(text: str) -> str:
    """공백/특수문자를 제거해서 우회 입력을 어느정도 걸러낸다."""
    text = text.lower()
    return re.sub(r"[^가-힣a-z0-9]", "", text)


def contains_banned_word(text: str) -> str | None:
    normalized = normalize(text)
    for word in config["banned_words"]:
        if normalize(word) in normalized:
            return word
    return None


def contains_padrip(text: str) -> bool:
    normalized_full = text.replace(" ", "")
    has_target = any(t.replace(" ", "") in normalized_full for t in config["padrip_targets"])
    if not has_target:
        return False
    return any(i in normalized_full for i in config["padrip_insults"])


class SpamTracker:
    """유저별 최근 메시지 타임스탬프를 추적해서 도배(연속 메시지)를 감지."""

    def __init__(self, max_messages: int, window_seconds: int):
        self.max_messages = max_messages
        self.window_seconds = window_seconds
        self._history: dict[int, deque] = defaultdict(deque)

    def check(self, user_id: int) -> bool:
        now = time.time()
        dq = self._history[user_id]
        dq.append(now)
        while dq and now - dq[0] > self.window_seconds:
            dq.popleft()
        return len(dq) >= self.max_messages

    def reset(self, user_id: int) -> None:
        self._history[user_id].clear()


spam_tracker = SpamTracker(
    max_messages=config["spam"]["max_messages"],
    window_seconds=config["spam"]["window_seconds"],
)


def init_db() -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS violations (
                guild_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                count INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (guild_id, user_id)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS violation_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                reason TEXT NOT NULL,
                content TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        conn.commit()


def increment_violation(guild_id: int, user_id: int) -> int:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT INTO violations (guild_id, user_id, count)
            VALUES (?, ?, 1)
            ON CONFLICT(guild_id, user_id)
            DO UPDATE SET count = count + 1
            """,
            (guild_id, user_id),
        )
        conn.commit()
        cur = conn.execute(
            "SELECT count FROM violations WHERE guild_id = ? AND user_id = ?",
            (guild_id, user_id),
        )
        row = cur.fetchone()
        return row[0] if row else 1


def get_violation_count(guild_id: int, user_id: int) -> int:
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.execute(
            "SELECT count FROM violations WHERE guild_id = ? AND user_id = ?",
            (guild_id, user_id),
        )
        row = cur.fetchone()
        return row[0] if row else 0


def reset_violation(guild_id: int, user_id: int) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "DELETE FROM violations WHERE guild_id = ? AND user_id = ?",
            (guild_id, user_id),
        )
        conn.commit()


def log_violation(guild_id: int, user_id: int, reason: str, content: str) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "INSERT INTO violation_log (guild_id, user_id, reason, content) VALUES (?, ?, ?, ?)",
            (guild_id, user_id, reason, content),
        )
        conn.commit()


intents = discord.Intents.default()
intents.message_content = True
intents.members = True

bot = commands.Bot(command_prefix="!", intents=intents)


def get_escalation_step(count: int) -> dict:
    key = str(count) if str(count) in config["escalation"] else "5+"
    return config["escalation"].get(key, config["escalation"]["5+"])


async def send_log(guild: discord.Guild, message: str) -> None:
    channel = guild.get_channel(LOG_CHANNEL_ID)
    if channel:
        await channel.send(message)
    else:
        print(f"[로그 채널 미설정] {message}")


async def apply_punishment(message: discord.Message, reason: str) -> None:
    guild = message.guild
    member = message.author

    if config["delete_violating_message"]:
        try:
            await message.delete()
        except discord.Forbidden:
            pass

    count = increment_violation(guild.id, member.id)
    log_violation(guild.id, member.id, reason, message.content)
    step = get_escalation_step(count)

    log_msg = (
        f"🚨 **{member.mention}** 님이 규칙을 위반했습니다.\n"
        f"사유: `{reason}` | 누적 위반: **{count}회** | 조치: `{step['action']}`"
    )

    if step["action"] == "timeout" and step["timeout_seconds"] > 0:
        try:
            # 초 단위로 타임아웃을 걸기 위해 seconds= 사용 (기존에는 minutes=로 잘못되어 있었음)
            duration = datetime.timedelta(seconds=step["timeout_seconds"])
            await member.timeout(duration, reason=f"{reason} (누적 {count}회)")
            log_msg += f" ({step['timeout_seconds']}초 타임아웃)"
        except discord.Forbidden:
            log_msg += " ⚠️ 권한 부족으로 타임아웃 실패 (봇 역할 순서 확인 필요)"

    try:
        await message.channel.send(
            f"{member.mention} 경고: 부적절한 언어 사용이 감지되었습니다. (누적 {count}회)",
            delete_after=8,
        )
    except discord.Forbidden:
        pass

    await send_log(guild, log_msg)


@bot.event
async def on_ready():
    init_db()
    try:
        synced = await bot.tree.sync()
        print(f"슬래시 명령어 {len(synced)}개 동기화 완료")
    except Exception as e:
        print(f"명령어 동기화 실패: {e}")
    print(f"✅ {bot.user} 로 로그인 완료 — 모니터링 시작")


@bot.event
async def on_message(message: discord.Message):
    if message.author.bot or not message.guild:
        return

    content = message.content

    banned = contains_banned_word(content)
    if banned:
        await apply_punishment(message, "금지어 사용")
        return

    if contains_padrip(content):
        await apply_punishment(message, "패드립(부모 모욕)")
        return

    if config["spam"]["enabled"] and spam_tracker.check(message.author.id):
        try:
            # 도배 타임아웃도 초 단위로 통일
            duration = datetime.timedelta(seconds=config["spam"]["timeout_seconds"])
            await message.author.timeout(duration, reason="도배(연속 메시지) 감지")
            spam_tracker.reset(message.author.id)
            await send_log(
                message.guild,
                f"🚨 **{message.author.mention}** 님이 도배로 감지되어 "
                f"{config['spam']['timeout_seconds']}초 타임아웃 처리되었습니다.",
            )
        except discord.Forbidden:
            pass
        return

    await bot.process_commands(message)


def is_admin():
    async def predicate(interaction: discord.Interaction) -> bool:
        return interaction.user.guild_permissions.administrator
    return app_commands.check(predicate)


@bot.tree.command(name="금지어추가", description="새로운 금지어를 추가합니다.")
@is_admin()
async def add_banned_word(interaction: discord.Interaction, word: str):
    if word in config["banned_words"]:
        await interaction.response.send_message(f"`{word}` 는 이미 등록되어 있습니다.", ephemeral=True)
        return
    config["banned_words"].append(word)
    save_config(config)
    await interaction.response.send_message(f"✅ `{word}` 를 금지어 목록에 추가했습니다.", ephemeral=True)


@bot.tree.command(name="금지어목록", description="현재 금지어 목록을 확인합니다.")
@is_admin()
async def list_banned_words(interaction: discord.Interaction):
    words = ", ".join(config["banned_words"])
    await interaction.response.send_message(f"현재 금지어 목록:\n{words}", ephemeral=True)


@bot.tree.command(name="위반기록확인", description="특정 유저의 누적 위반 횟수를 확인합니다.")
@is_admin()
async def check_violations(interaction: discord.Interaction, member: discord.Member):
    count = get_violation_count(interaction.guild.id, member.id)
    await interaction.response.send_message(
        f"{member.mention} 님의 누적 위반 횟수: **{count}회**", ephemeral=True
    )


@bot.tree.command(name="위반기록초기화", description="특정 유저의 위반 기록을 초기화합니다.")
@is_admin()
async def reset_violations(interaction: discord.Interaction, member: discord.Member):
    reset_violation(interaction.guild.id, member.id)
    await interaction.response.send_message(
        f"✅ {member.mention} 님의 위반 기록을 초기화했습니다.", ephemeral=True
    )


@add_banned_word.error
@list_banned_words.error
@check_violations.error
@reset_violations.error
async def on_admin_command_error(interaction: discord.Interaction, error: Exception):
    if isinstance(error, app_commands.CheckFailure):
        await interaction.response.send_message("이 명령어는 관리자만 사용할 수 있습니다.", ephemeral=True)
    else:
        await interaction.response.send_message(f"오류가 발생했습니다: {error}", ephemeral=True)


if __name__ == "__main__":
    if not TOKEN:
        raise RuntimeError(".env 파일(또는 Replit Secrets)에 DISCORD_TOKEN 이 설정되어 있지 않습니다.")
    keep_alive()
    bot.run(TOKEN)
