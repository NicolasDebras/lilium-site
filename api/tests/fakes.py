"""Doubles en mémoire de la base et de Discord — aucune vraie connexion."""
from datetime import datetime, timedelta, UTC

from app.discord_rest import DiscordUnavailable
from app.settings import Settings

GUILD = 111
OTHER_GUILD = 222
STAFF_ROLE = 999

MEMBER_ID = 1   # profil + sur le serveur, sans rôle
STAFF_ID = 2    # profil + rôle staff
ADMIN_ID = 3    # profil + /webadmin (sans rôle staff)
GHOST_ID = 4    # profil mais a quitté le serveur
STRANGER_ID = 5 # aucun profil


def make_settings(**overrides) -> Settings:
    values = dict(
        database_url="postgresql://fake", discord_token="bot-token",
        discord_client_id="client-id", discord_client_secret="client-secret",
        discord_redirect_uri="http://localhost:4200/api/auth/callback",
        session_secret="test-secret", frontend_url="http://localhost:4200",
    )
    values.update(overrides)
    return Settings(**values)


class FakeDB:
    def __init__(self):
        self.profiles = {(GUILD, uid) for uid in (MEMBER_ID, STAFF_ID, ADMIN_ID, GHOST_ID)}
        self.staff_roles = {GUILD: STAFF_ROLE}
        self.admins = {(GUILD, ADMIN_ID)}
        self.admin_table_exists = True
        self.bal = {(GUILD, MEMBER_ID): 1_500_000}
        self.builds: dict[int, dict] = {}
        self.templates: dict[int, dict[str, dict]] = {}
        self._next_id = 1
        self.access_queries = 0
        t0 = datetime(2026, 10, 1, 18, 0, tzinfo=UTC)
        # Lignes du bal_log « à plat » (une par joueur et par opération), plus récentes en dernier
        self.bal_ops = [
            {"guild_id": GUILD, "uid": str(MEMBER_ID), "ts": t0 + timedelta(hours=i), "action": a,
             "template": "ZvZ" if a == "finacti" else "", "by_user": "Officier", "delta": d, "total": 1_000_000 + i}
            for i, (a, d) in enumerate([("finacti", 300_000)] * 30 + [("retirebal", -200_000)] * 5)
        ] + [
            {"guild_id": GUILD, "uid": str(STAFF_ID), "ts": t0, "action": "finacti", "template": "=SECRET()",
             "by_user": "x", "delta": 999, "total": 999},
            {"guild_id": OTHER_GUILD, "uid": str(MEMBER_ID), "ts": t0, "action": "finacti", "template": "",
             "by_user": "x", "delta": 777, "total": 777},
        ]
        self.errors = [
            {"id": i, "guild_id": GUILD if i % 3 else OTHER_GUILD, "ts": t0 + timedelta(minutes=i),
             "command": "acti" if i % 2 else "finacti", "user_id": "1",
             "error_type": "TimeoutError" if i % 5 == 0 else "KeyError",
             "error_message": f"boom {i}", "is_fixed": False, "github_issue": None, "traceback": f"Traceback {i}"}
            for i in range(1, 61)
        ]

    async def ping(self):
        return True

    async def get_user_guild_ids(self, user_id):
        return sorted(g for g, u in self.profiles if u == user_id)

    async def get_access_info(self, guild_id, user_id):
        self.access_queries += 1
        return {
            "has_profile":   (guild_id, user_id) in self.profiles,
            "staff_role_id": self.staff_roles.get(guild_id),
            "is_admin":      self.admin_table_exists and (guild_id, user_id) in self.admins,
        }

    async def get_profile(self, guild_id, user_id):
        return {"ig_name": f"Joueur{user_id}"} if (guild_id, user_id) in self.profiles else None

    async def get_bal(self, guild_id, user_id):
        return self.bal.get((guild_id, user_id), 0)

    # ── Payouts (lignes bal_log finacti/paybal + ajustbal) ───────────────────
    payout_rows: list  # posé par les tests : [{id, guild_id, ts, action, by_user, entries, template}]
    adjust_rows: list  # écrites par apply_payout_adjustment : [{guild_id, ref_id, entries, by_user}]

    async def get_payouts(self, guild_id, since, until, log_id=None):
        rows = [r for r in getattr(self, "payout_rows", []) if r["guild_id"] == guild_id
                and since <= r["ts"] < until and (log_id is None or r["id"] == log_id)]
        adj = getattr(self, "adjust_rows", [])
        return [{**r, "adjustments": [a["entries"] for a in adj if a["guild_id"] == guild_id and a["ref_id"] == r["id"]]}
                for r in sorted(rows, key=lambda r: r["ts"], reverse=True)]

    async def apply_payout_adjustment(self, guild_id, ref_id, template, by_user, changes, by_id=None, seen=0):
        from app.payouts import PayoutChanged
        done = [a for a in getattr(self, "adjust_rows", []) if a["guild_id"] == guild_id and a["ref_id"] == ref_id]
        if len(done) != seen:
            raise PayoutChanged
        applied = []
        for uid, name, delta in changes:
            before = self.bal.get((guild_id, int(uid)), 0)
            after = max(0, before + delta)
            self.bal[(guild_id, int(uid))] = after
            applied.append({"uid": uid, "name": name, "delta": after - before, "total": after, "before": before})
        self.adjust_rows = getattr(self, "adjust_rows", []) + [{
            "guild_id": guild_id, "ref_id": ref_id, "template": template, "by_user": by_user, "by_id": by_id,
            "entries": [{k: e[k] for k in ("uid", "name", "delta", "total")} for e in applied]}]
        return applied

    async def get_builds(self, guild_id, role=None, type_acti=None):
        return [
            b for b in self.builds.values()
            if b["guild_id"] == guild_id and (not role or b["role"] == role)
            and (not type_acti or b["type_acti"] == type_acti)
        ]

    async def get_build(self, guild_id, build_id):
        b = self.builds.get(build_id)
        return b if b and b["guild_id"] == guild_id else None

    async def add_build(self, guild_id, data, created_by, created_by_name):
        build_id = self._next_id
        self._next_id += 1
        self.builds[build_id] = {"id": build_id, "guild_id": guild_id, **data,
                                 "created_by": created_by, "created_by_name": created_by_name}
        return build_id

    async def update_build(self, guild_id, build_id, data):
        if not await self.get_build(guild_id, build_id):
            return False
        self.builds[build_id].update(data)
        return True

    async def delete_build(self, guild_id, build_id):
        if not await self.get_build(guild_id, build_id):
            return False
        del self.builds[build_id]
        return True

    async def get_custom_templates(self, guild_id):
        return dict(self.templates.get(guild_id, {}))

    async def save_custom_template(self, guild_id, name, data):
        self.templates.setdefault(guild_id, {})[name] = data

    async def rename_custom_template(self, guild_id, old, new, data):
        templates = self.templates.setdefault(guild_id, {})
        del templates[old]
        templates[new] = data

    async def delete_custom_template(self, guild_id, name):
        return self.templates.get(guild_id, {}).pop(name, None) is not None

    async def get_admin_overview(self, guild_id):
        return {"builds": len(await self.get_builds(guild_id)), "compos": len(self.templates.get(guild_id, {})),
                "profiles": sum(1 for g, _ in self.profiles if g == guild_id), "total_bal": 1_500_000}

    async def get_bal_events(self, guild_id, since):
        self.bal_events_since = since
        return [e for e in getattr(self, "bal_events", []) if e["guild_id"] == guild_id and e["ts"] >= since]

    # ── Bibliothèque (public_compos) ──
    async def add_public_compo(self, name, description, type_acti, image, data, source_guild_id, author_id, author_name):
        self.public = getattr(self, "public", {})
        pid = len(self.public) + 1
        self.public[pid] = {"id": pid, "name": name, "description": description, "type_acti": type_acti,
                            "image": image, "data": data, "source_guild_id": source_guild_id, "author_id": author_id,
                            "author_name": author_name, "created_at": datetime(2026, 10, 8, tzinfo=UTC),
                            "imports": 0}
        return pid

    async def count_public_compos(self, source_guild_id):
        return sum(1 for r in getattr(self, "public", {}).values() if r["source_guild_id"] == source_guild_id)

    async def list_public_compos(self, q, type_acti, limit, offset):
        rows = [r for r in getattr(self, "public", {}).values()
                if q.lower() in (r["name"] + r["description"]).lower() and (type_acti is None or r["type_acti"] == type_acti)]
        return rows[offset:offset + limit], len(rows)

    async def get_public_compo(self, public_id):
        return getattr(self, "public", {}).get(public_id)

    async def delete_public_compo(self, public_id):
        return getattr(self, "public", {}).pop(public_id, None) is not None

    async def count_public_import(self, public_id):
        self.public[public_id]["imports"] += 1

    async def get_activity_log(self, guild_id, since):
        self.activity_since = since
        return [r for r in getattr(self, "activity", []) if r["guild_id"] == guild_id and r["ended_at"] >= since]

    async def get_player_names(self, guild_id):
        return {str(u): f"Joueur{u}" for g, u in self.profiles if g == guild_id}

    async def get_bal_players(self, guild_id):
        uids = {r["uid"] for r in self.bal_ops if r["guild_id"] == guild_id}
        uids |= {str(u) for (g, u) in self.bal if g == guild_id}
        players = [{"uid": u, "name": f"Joueur{u}", "amount": self.bal.get((guild_id, int(u)), 0)} for u in uids]
        return sorted(players, key=lambda p: (-p["amount"], p["name"]))

    async def get_my_bal_events(self, guild_id, user_id, since):
        self.my_events_query = (guild_id, user_id)
        return []

    async def get_bal_rank(self, guild_id, user_id):
        amount = self.bal.get((guild_id, user_id), 0)
        players = sum(1 for (g, _), a in self.bal.items() if g == guild_id and a > 0)
        rank = 1 + sum(1 for (g, _), a in self.bal.items() if g == guild_id and a > amount) if amount > 0 else None
        return {"amount": amount, "rank": rank, "players": players}

    async def get_bal_balances(self, guild_id):
        return [{"uid": str(u), "name": f"Joueur{u}", "amount": a}
                for (g, u), a in self.bal.items() if g == guild_id and a > 0]

    async def get_bal_operations(self, guild_id, user_id, action, limit=None, offset=0):
        rows = [r for r in self.bal_ops if r["guild_id"] == guild_id and r["uid"] == str(user_id)
                and (action is None or r["action"] == action)]
        rows.sort(key=lambda r: r["ts"], reverse=True)
        page = rows[offset:] if limit is None else rows[offset:offset + limit]
        return page, len(rows)

    async def get_error_logs(self, guild_id, command, limit, offset, hide_fixed=False):
        rows = [{k: v for k, v in e.items() if k not in ("traceback", "guild_id")} for e in self.errors
                if e["guild_id"] == guild_id and (command is None or e["command"] == command)
                and not (hide_fixed and e["is_fixed"])]
        rows.sort(key=lambda e: e["ts"], reverse=True)
        commands = sorted({e["command"] for e in self.errors if e["guild_id"] == guild_id})
        return rows[offset:offset + limit], len(rows), commands

    async def get_error_log(self, guild_id, error_id):
        e = next((e for e in self.errors if e["id"] == error_id and e["guild_id"] == guild_id), None)
        return {k: v for k, v in e.items() if k != "guild_id"} if e else None

    async def set_error_fixed(self, guild_id, error_id, fixed):
        ref = next((e for e in self.errors if e["id"] == error_id and e["guild_id"] == guild_id), None)
        if not ref:
            return 0
        same = [e for e in self.errors if e["guild_id"] == guild_id
                and (e["command"], e["error_type"]) == (ref["command"], ref["error_type"])]
        for e in same:
            e["is_fixed"] = fixed
        return len(same)


class FakeDiscord:
    def __init__(self):
        self.members = {
            (GUILD, MEMBER_ID): {"roles": []},
            (GUILD, STAFF_ID):  {"roles": [str(STAFF_ROLE)]},
            (GUILD, ADMIN_ID):  {"roles": []},
        }
        self.down = False

    async def get_member(self, guild_id, user_id):
        if self.down:
            raise DiscordUnavailable("down")
        return self.members.get((guild_id, user_id))

    async def get_guild(self, guild_id):
        return {"id": str(guild_id), "name": "Lilium", "icon": None}

    async def send_dm(self, user_id, content):
        self.dms = getattr(self, "dms", []) + [(str(user_id), content)]
        return str(user_id) not in getattr(self, "closed_dms", set())


class FakeOAuth:
    async def exchange_code(self, settings, code):
        return f"token-for-{code}"

    async def fetch_discord_user(self, access_token):
        return {"id": str(MEMBER_ID), "username": "membre", "global_name": "Membre", "avatar": None}


class LocalIconFetcher:
    """Remplace l'IconFetcher de la lib d'images (app.images.fetcher) : icônes embarquées
    dans la lib, ou rien si local=False — jamais de requête vers le CDN d'Albion."""

    def __init__(self, local: bool = True):
        self.local = local

    async def fetch(self, ids):
        from app.images import local_icon
        return {i: local_icon(i) if self.local else None for i in ids}
