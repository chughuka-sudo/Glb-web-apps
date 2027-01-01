import os
import shutil
import logging
import aiosqlite

# Amvera's persistent Data storage is mounted at /data by default.
# Override DB_PATH locally when /data is not available.
DB_PATH = os.path.abspath(os.getenv("DB_PATH", "/data/bot.sqlite3"))
LEGACY_DB_PATH = os.path.abspath(os.getenv("LEGACY_DB_PATH", "data/bot.sqlite3"))


async def init_db():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)

    # One-time migration when an older deployment still has its database in ./data.
    if not os.path.exists(DB_PATH) and os.path.isfile(LEGACY_DB_PATH) and LEGACY_DB_PATH != DB_PATH:
        shutil.copy2(LEGACY_DB_PATH, DB_PATH)
        logging.info("Migrated legacy SQLite database from %s to %s", LEGACY_DB_PATH, DB_PATH)

    async with aiosqlite.connect(DB_PATH) as db:
        await db.executescript("""
        CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS rewards(id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE);
        CREATE TABLE IF NOT EXISTS admins(user_id INTEGER PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS winners(
            id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL, full_name TEXT NOT NULL, username TEXT,
            reward TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'Не выдано',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS photos(key TEXT PRIMARY KEY, file_id TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS panel_messages(user_id INTEGER PRIMARY KEY, chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS ignored_users(user_id INTEGER PRIMARY KEY);
        """)
        for key, value in {
            "enabled": "0",
            "chance": "1",
            "mode": "chance",
            "duel_timer_seconds": "120",
        }.items():
            await db.execute("INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)", (key, value))
        await db.commit()


async def get_setting(key, default=None):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT value FROM settings WHERE key=?", (key,))
        row = await cur.fetchone()
        return row[0] if row else default


async def set_setting(key, value):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO settings(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(value))
        )
        await db.commit()


async def is_admin(user_id, main_admin_id):
    if user_id == main_admin_id:
        return True
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT 1 FROM admins WHERE user_id=?", (user_id,))
        return await cur.fetchone() is not None


async def add_admin(user_id):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("INSERT OR IGNORE INTO admins(user_id) VALUES(?)", (user_id,))
        await db.commit()


async def remove_admin(user_id):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("DELETE FROM admins WHERE user_id=?", (user_id,))
        await db.commit()


async def list_admins(main_admin_id):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT user_id FROM admins ORDER BY user_id")
        rows = await cur.fetchall()
    return [main_admin_id] + [r[0] for r in rows if r[0] != main_admin_id]


async def add_reward(name):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("INSERT OR IGNORE INTO rewards(name) VALUES(?)", (name,))
        await db.commit()
        return cur.rowcount == 1


async def reset_statistics():
    """Clear raffle history while preserving rewards, admins, photos and settings."""
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("DELETE FROM winners")
        await db.execute("DELETE FROM panel_messages")
        await db.commit()
        return cur.rowcount


async def get_rewards():
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT name FROM rewards ORDER BY id")
        return [r[0] for r in await cur.fetchall()]


async def get_rewards_with_ids():
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT id, name FROM rewards ORDER BY id")
        return await cur.fetchall()


async def get_reward(reward_id):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT name FROM rewards WHERE id=?", (reward_id,))
        row = await cur.fetchone()
        return row[0] if row else None


async def delete_reward(reward_id):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("DELETE FROM rewards WHERE id=?", (reward_id,))
        await db.commit()
        return cur.rowcount == 1


async def add_winner(chat_id, user, reward):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "INSERT INTO winners(chat_id,user_id,full_name,username,reward) VALUES(?,?,?,?,?)",
            (chat_id, user.id, user.full_name, user.username, reward)
        )
        await db.commit()
        return cur.lastrowid


async def get_winners(page=0, page_size=5):
    offset = max(0, page) * page_size
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT id,chat_id,user_id,full_name,username,reward,status,created_at "
            "FROM winners ORDER BY id DESC LIMIT ? OFFSET ?", (page_size, offset)
        )
        rows = await cur.fetchall()
        count = await db.execute("SELECT COUNT(*) FROM winners")
        total = (await count.fetchone())[0]
    return rows, total


async def get_winner(winner_id):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT id,chat_id,user_id,full_name,username,reward,status,created_at "
            "FROM winners WHERE id=?", (winner_id,)
        )
        return await cur.fetchone()


async def mark_issued(winner_id):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE winners SET status='Выдано' WHERE id=?", (winner_id,))
        await db.commit()


async def delete_winner(winner_id):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("DELETE FROM winners WHERE id=?", (winner_id,))
        await db.commit()


async def set_photo(key, file_id):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO photos(key,file_id) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET file_id=excluded.file_id", (key, file_id)
        )
        await db.commit()


async def get_photo(key):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT file_id FROM photos WHERE key=?", (key,))
        row = await cur.fetchone()
        return row[0] if row else None


async def save_panel_message(user_id, chat_id, message_id):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO panel_messages(user_id,chat_id,message_id) VALUES(?,?,?) "
            "ON CONFLICT(user_id) DO UPDATE SET chat_id=excluded.chat_id,message_id=excluded.message_id",
            (user_id, chat_id, message_id)
        )
        await db.commit()


async def get_panel_messages():
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT user_id,chat_id,message_id FROM panel_messages")
        return await cur.fetchall()


async def remove_panel_message(user_id):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("DELETE FROM panel_messages WHERE user_id=?", (user_id,))
        await db.commit()



async def add_ignored(user_id):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("INSERT OR IGNORE INTO ignored_users(user_id) VALUES(?)", (user_id,))
        await db.commit()
        return cur.rowcount == 1


async def remove_ignored(user_id):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("DELETE FROM ignored_users WHERE user_id=?", (user_id,))
        await db.commit()
        return cur.rowcount == 1


async def is_ignored(user_id):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT 1 FROM ignored_users WHERE user_id=?", (user_id,))
        return await cur.fetchone() is not None


async def get_ignored_users():
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT user_id FROM ignored_users ORDER BY user_id")
        return [row[0] for row in await cur.fetchall()]
