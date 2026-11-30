"""Opt-in community features. No Telegram sends or external API calls."""
import json
import re
import unicodedata

SCHEMA = """
CREATE TABLE IF NOT EXISTS community_ratings (
 user_id INTEGER NOT NULL, item_id INTEGER NOT NULL REFERENCES items(id),
 score INTEGER NOT NULL CHECK(score BETWEEN 1 AND 10),
 updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
 PRIMARY KEY(user_id,item_id)
);
CREATE INDEX IF NOT EXISTS idx_community_ratings_item ON community_ratings(item_id);
CREATE TABLE IF NOT EXISTS user_preferences (
 user_id INTEGER PRIMARY KEY,
 enabled INTEGER NOT NULL DEFAULT 0 CHECK(enabled IN (0,1)),
 preferences TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS notification_subscriptions (
 user_id INTEGER NOT NULL,
 category TEXT NOT NULL CHECK(category IN ('book','movie','series','place','club')),
 PRIMARY KEY(user_id,category)
);
CREATE TABLE IF NOT EXISTS club_polls (
 id INTEGER PRIMARY KEY,
 category TEXT NOT NULL CHECK(category IN ('book','movie','series','place','recipe')),
 title TEXT NOT NULL,
 closes_at TEXT NOT NULL,
 status TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open','closed')),
 created_by INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS club_options (
 poll_id INTEGER NOT NULL REFERENCES club_polls(id),
 item_id INTEGER NOT NULL REFERENCES items(id),
 PRIMARY KEY(poll_id,item_id)
);
CREATE TABLE IF NOT EXISTS club_votes (
 poll_id INTEGER NOT NULL REFERENCES club_polls(id),
 user_id INTEGER NOT NULL,
 item_id INTEGER NOT NULL REFERENCES items(id),
 PRIMARY KEY(poll_id,user_id),
 FOREIGN KEY(poll_id,item_id) REFERENCES club_options(poll_id,item_id)
);
"""


class Community:
    def __init__(self, db):
        self.db = db

    async def initialize(self):
        await self.db.executescript(SCHEMA)
        await self.db.commit()

    async def rate(self, user_id, item_id, score):
        if type(score) is not int or not 1 <= score <= 10:
            raise ValueError("Score must be integer 1..10")
        async with self.db.execute("SELECT 1 FROM items WHERE id=?", (item_id,)) as cursor:
            if not await cursor.fetchone():
                raise ValueError("Unknown item")
        await self.db.execute(
            """INSERT INTO community_ratings(user_id,item_id,score) VALUES(?,?,?)
            ON CONFLICT(user_id,item_id) DO UPDATE SET score=excluded.score,
            updated_at=CURRENT_TIMESTAMP""", (user_id,item_id,score))
        await self.db.commit()

    async def rating(self, item_id):
        async with self.db.execute(
            "SELECT COUNT(*) AS votes, AVG(score) AS average FROM community_ratings WHERE item_id=?",
            (item_id,)) as cursor:
            row = await cursor.fetchone()
        return {"votes": row["votes"], "average": round(row["average"], 2) if row["average"] is not None else None}

    async def top(self, category, minimum_votes=1, limit=10):
        if category not in ("book","movie","series","place"):
            raise ValueError("Unknown category")
        async with self.db.execute(
            """SELECT i.id,i.title,COUNT(r.score) votes,ROUND(AVG(r.score),2) average
            FROM items i JOIN community_ratings r ON r.item_id=i.id
            WHERE i.category=? GROUP BY i.id HAVING COUNT(r.score)>=?
            ORDER BY average DESC,votes DESC,i.id DESC LIMIT ?""",
            (category, max(1,minimum_votes), max(1,min(limit,100)))) as cursor:
            return [dict(row) for row in await cursor.fetchall()]

    async def set_preferences(self, user_id, preferences, enabled=True):
        if not isinstance(preferences, dict) or len(json.dumps(preferences,ensure_ascii=False)) > 4096:
            raise ValueError("Invalid preferences")
        await self.db.execute(
            """INSERT INTO user_preferences(user_id,enabled,preferences) VALUES(?,?,?)
            ON CONFLICT(user_id) DO UPDATE SET enabled=excluded.enabled,
            preferences=excluded.preferences""",
            (user_id,int(enabled),json.dumps(preferences,ensure_ascii=False)))
        await self.db.commit()

    async def preferences(self, user_id):
        async with self.db.execute(
            "SELECT enabled,preferences FROM user_preferences WHERE user_id=?", (user_id,)
        ) as cursor:
            row=await cursor.fetchone()
        return json.loads(row["preferences"]) if row and row["enabled"] else {}

    async def subscribe(self, user_id, category, enabled=True):
        if category not in ("book","movie","series","place","club"):
            raise ValueError("Unknown category")
        if enabled:
            await self.db.execute(
                "INSERT OR IGNORE INTO notification_subscriptions(user_id,category) VALUES(?,?)",
                (user_id,category))
        else:
            await self.db.execute(
                "DELETE FROM notification_subscriptions WHERE user_id=? AND category=?",
                (user_id,category))
        await self.db.commit()

    async def subscribers(self, category):
        async with self.db.execute(
            "SELECT user_id FROM notification_subscriptions WHERE category=?", (category,)
        ) as cursor:
            return [row["user_id"] for row in await cursor.fetchall()]

    async def forget(self, user_id):
        for table in ("community_ratings","user_preferences","notification_subscriptions","club_votes"):
            await self.db.execute(f"DELETE FROM {table} WHERE user_id=?", (user_id,))
        await self.db.commit()

    async def create_poll(self, category, title, closes_at, item_ids, actor_id):
        if category not in ("book","movie","series","place","recipe") or not title.strip() or not 2 <= len(set(item_ids)) <= 10:
            raise ValueError("Invalid poll")
        placeholders=",".join("?" for _ in set(item_ids))
        async with self.db.execute(
            f"SELECT id FROM items WHERE category=? AND id IN ({placeholders})",
            (category,*set(item_ids))) as cursor:
            found={row["id"] for row in await cursor.fetchall()}
        if found != set(item_ids):
            raise ValueError("Poll options must be existing items of the selected category")
        cursor=await self.db.execute(
            "INSERT INTO club_polls(category,title,closes_at,created_by) VALUES(?,?,?,?)",
            (category,title.strip()[:200],closes_at,actor_id))
        for item_id in found:
            await self.db.execute(
                "INSERT INTO club_options(poll_id,item_id) VALUES(?,?)",
                (cursor.lastrowid,item_id))
        await self.db.commit()
        return cursor.lastrowid

    async def vote(self, poll_id, user_id, item_id):
        cursor=await self.db.execute(
            """SELECT 1 FROM club_polls p JOIN club_options o ON o.poll_id=p.id
            WHERE p.id=? AND o.item_id=? AND p.status='open'
            AND p.closes_at > datetime('now')""", (poll_id,item_id))
        async with cursor:
            if not await cursor.fetchone():
                raise ValueError("Poll closed or option invalid")
        await self.db.execute(
            """INSERT INTO club_votes(poll_id,user_id,item_id) VALUES(?,?,?)
            ON CONFLICT(poll_id,user_id) DO UPDATE SET item_id=excluded.item_id""",
            (poll_id,user_id,item_id))
        await self.db.commit()

    async def poll_results(self, poll_id):
        async with self.db.execute(
            """SELECT o.item_id, i.title,COUNT(v.user_id) votes
            FROM club_options o JOIN items i ON i.id=o.item_id
            LEFT JOIN club_votes v ON v.poll_id=o.poll_id AND v.item_id=o.item_id
            WHERE o.poll_id=? GROUP BY o.item_id ORDER BY votes DESC,o.item_id""",
            (poll_id,)) as cursor:
            return [dict(row) for row in await cursor.fetchall()]


def normalize(text):
    return " ".join(unicodedata.normalize("NFKC", str(text)).casefold().split())


def search_items(items, query="", category=None, genre=None, year_min=None, year_max=None, limit=20):
    """Pure local filtering; metadata is optional and never invented."""
    words = normalize(query).split()
    matches=[]
    for item in items:
        if category and item["category"] != category:
            continue
        payload = json.loads(item["payload"]) if isinstance(item["payload"], str) else item["payload"]
        searchable = normalize(" ".join(str(payload.get(k,"")) for k in ("title","author","genres","description","country")))
        if not all(word in searchable for word in words):
            continue
        if genre and normalize(genre) not in normalize(str(payload.get("genres",""))):
            continue
        try:
            year=int(str(payload.get("year",""))[:4])
        except ValueError:
            year=None
        if year_min is not None and (year is None or year < year_min):
            continue
        if year_max is not None and (year is None or year > year_max):
            continue
        matches.append(item)
    return matches[:max(0,min(limit,100))]


MOODS = {
 "relax": ("комедия","уют","семейный","природа"),
 "adventure": ("приключения","фэнтези","путешествия"),
 "mystery": ("детектив","триллер","мистика"),
 "romance": ("романтика","мелодрама"),
 "think": ("драма","научная фантастика","документальный"),
}


def recommend_by_mood(items, mood, seen_ids=()):
    if mood not in MOODS:
        raise ValueError("Unknown mood")
    seen=set(seen_ids)
    result=[]
    for item in items:
        if item["id"] in seen:
            continue
        payload=json.loads(item["payload"]) if isinstance(item["payload"],str) else item["payload"]
        tags=normalize(" ".join(str(payload.get(k,"")) for k in ("genres","type","description")))
        if any(tag in tags for tag in MOODS[mood]):
            result.append(item)
    return result
