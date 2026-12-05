"""Accès PostgreSQL (asyncpg) — même base que le bot.

Le bot reste propriétaire du schéma (il crée/migre les tables via son init_db) :
ici on ne fait que lire/écrire dans des tables existantes. Requêtes reprises de
botDiscord/db.py.
"""
import json

import asyncpg

from app.payouts import PayoutChanged


def _jloads(value):
    return json.loads(value) if isinstance(value, str) else value


def _build_row(row) -> dict:
    build = dict(row)
    build["items"] = _jloads(build.get("items")) or {}
    build["spells"] = _jloads(build.get("spells")) or {}
    return build


class Database:
    def __init__(self, dsn: str):
        self._dsn = dsn
        self._pool: asyncpg.Pool | None = None

    async def connect(self) -> None:
        # min_size=3 : connexions ouvertes dès le démarrage. En local la base
        # Railway est loin (~300 ms par aller-retour) et ouvrir une connexion
        # à la volée (TLS) coûte bien plus cher qu'une requête.
        self._pool = await asyncpg.create_pool(self._dsn, min_size=3, max_size=10)

    async def close(self) -> None:
        if self._pool:
            await self._pool.close()

    async def ping(self) -> bool:
        async with self._pool.acquire() as conn:
            return await conn.fetchval("SELECT 1") == 1

    # ── Profils (/register) ──────────────────────────────────────────────────
    async def get_user_guild_ids(self, user_id: int) -> list[int]:
        """Serveurs où l'utilisateur a un profil (créé par /register ou la candidature)."""
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT guild_id FROM player_profiles WHERE user_id = $1 ORDER BY guild_id", str(user_id)
            )
        return [r["guild_id"] for r in rows]

    async def get_profile(self, guild_id: int, user_id: int) -> dict | None:
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT ig_name FROM player_profiles WHERE user_id = $1 AND guild_id = $2", str(user_id), guild_id
            )
        return dict(row) if row else None

    # ── Rôle staff / admins du site ──────────────────────────────────────────
    async def get_access_info(self, guild_id: int, user_id: int) -> dict:
        """Tout ce qu'il faut pour calculer le niveau d'accès, en UN aller-retour
        (profil /register, rôle staff du serveur, admin /webadmin)."""
        base = """
            SELECT EXISTS (SELECT 1 FROM player_profiles WHERE user_id = $1 AND guild_id = $2) AS has_profile,
                   (SELECT staff_role_id FROM web_staff_config WHERE guild_id = $2)          AS staff_role_id,
                   {admin}                                                                    AS is_admin
        """
        with_admin = "EXISTS (SELECT 1 FROM web_admins WHERE guild_id = $2 AND user_id = $3)"
        async with self._pool.acquire() as conn:
            try:
                row = await conn.fetchrow(base.format(admin=with_admin), str(user_id), guild_id, user_id)
            except asyncpg.UndefinedTableError:  # bot pas encore redéployé avec web_admins
                row = await conn.fetchrow(base.format(admin="FALSE"), str(user_id), guild_id)
        return dict(row)

    # ── BAL ──────────────────────────────────────────────────────────────────
    async def get_bal(self, guild_id: int, user_id: int) -> int:
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT amount FROM bal WHERE user_id = $1 AND guild_id = $2", str(user_id), guild_id
            )
        return row["amount"] if row else 0

    # ── Payouts de la semaine (panel Admin) ──────────────────────────────────
    async def get_payouts(self, guild_id: int, since, until, log_id: int | None = None) -> list[dict]:
        """Lignes finacti/paybal du bal_log sur [since, until[ (ou la seule `log_id`), plus récentes
        d'abord, chacune avec ses ajustements : row["adjustments"] = [entries, ...]."""
        async with self._pool.acquire() as conn:
            rows = await conn.fetch("""
                SELECT id, ts, action, by_user, entries, COALESCE(template, '') AS template
                FROM bal_log
                WHERE guild_id = $1 AND action IN ('finacti', 'paybal') AND ts >= $2 AND ts < $3
                  AND ($4::int IS NULL OR id = $4)
                ORDER BY ts DESC, id DESC
            """, guild_id, since, until, log_id)
            adjustments = await conn.fetch("""
                SELECT ref_id, entries FROM bal_log
                WHERE guild_id = $1 AND action = 'ajustbal' AND ref_id = ANY($2::int[])
                ORDER BY id
            """, guild_id, [r["id"] for r in rows])
        by_ref: dict[int, list] = {}
        for a in adjustments:
            by_ref.setdefault(a["ref_id"], []).append(_jloads(a["entries"]) or [])
        return [{**dict(r), "entries": _jloads(r["entries"]) or [], "adjustments": by_ref.get(r["id"], [])}
                for r in rows]

    async def apply_payout_adjustment(self, guild_id: int, ref_id: int, template: str, by_user: str,
                                      changes: list[tuple[str, str, int]], by_id: int | None = None,
                                      seen: int = 0) -> list[dict]:
        """Applique [(uid, nom, delta)] aux soldes (jamais sous 0) et écrit la ligne `ajustbal` liée au
        payout, le tout dans une transaction. Renvoie les entrées réellement appliquées
        [{uid, name, delta, total, before}] (`before` = solde avant, pour le MP).
        `seen` = nombre de corrections déjà connues quand les écarts ont été calculés : la ligne du
        payout est verrouillée et, si une autre correction est passée entre-temps, PayoutChanged
        (sinon deux envois simultanés appliqueraient deux fois le même écart)."""
        applied: list[dict] = []
        async with self._pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute("SELECT 1 FROM bal_log WHERE id = $1 AND guild_id = $2 FOR UPDATE", ref_id, guild_id)
                done = await conn.fetchval(
                    "SELECT COUNT(*) FROM bal_log WHERE guild_id = $1 AND action = 'ajustbal' AND ref_id = $2",
                    guild_id, ref_id,
                )
                if done != seen:
                    raise PayoutChanged
                for uid, name, delta in changes:
                    before = await conn.fetchval(
                        "SELECT amount FROM bal WHERE user_id = $1 AND guild_id = $2 FOR UPDATE", uid, guild_id
                    ) or 0
                    after = max(0, int(before) + delta)
                    await conn.execute("""
                        INSERT INTO bal (user_id, guild_id, amount) VALUES ($1, $2, $3)
                        ON CONFLICT (user_id, guild_id) DO UPDATE SET amount = EXCLUDED.amount
                    """, uid, guild_id, after)
                    applied.append({"uid": uid, "name": name, "delta": after - int(before), "total": after,
                                    "before": int(before)})
                entries = [{k: e[k] for k in ("uid", "name", "delta", "total")} for e in applied]
                await conn.execute("""
                    INSERT INTO bal_log (ts, action, by_user, entries, template, guild_id, ref_id, by_user_id)
                    VALUES (NOW(), 'ajustbal', $1, $2::jsonb, $3, $4, $5, $6)
                """, by_user, json.dumps(entries), template, guild_id, ref_id, by_id)
        return applied

    # ── Builds ───────────────────────────────────────────────────────────────
    async def get_builds(self, guild_id: int, role: str | None = None, type_acti: str | None = None) -> list[dict]:
        query, params = "SELECT * FROM builds WHERE guild_id = $1", [guild_id]
        if role:
            params.append(role)
            query += f" AND role = ${len(params)}"
        if type_acti:
            params.append(type_acti)
            query += f" AND type_acti = ${len(params)}"
        query += " ORDER BY role, name"
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(query, *params)
        return [_build_row(r) for r in rows]

    async def get_build(self, guild_id: int, build_id: int) -> dict | None:
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow("SELECT * FROM builds WHERE id = $1 AND guild_id = $2", build_id, guild_id)
        return _build_row(row) if row else None

    async def add_build(self, guild_id: int, data: dict, created_by: str, created_by_name: str) -> int:
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow("""
                INSERT INTO builds (guild_id, name, role, type_acti, weapon, items, spells, created_by, created_by_name)
                VALUES ($1, $2, $3, $4, $5, $6::jsonb, $7::jsonb, $8, $9)
                RETURNING id
            """, guild_id, data["name"], data["role"], data["type_acti"], data["weapon"],
                json.dumps(data["items"]), json.dumps(data.get("spells") or {}), created_by, created_by_name)
        return row["id"]

    async def update_build(self, guild_id: int, build_id: int, data: dict) -> bool:
        async with self._pool.acquire() as conn:
            result = await conn.execute("""
                UPDATE builds SET name = $3, role = $4, type_acti = $5, weapon = $6, notes = '', image = '',
                                  items = $7::jsonb, spells = $8::jsonb
                WHERE id = $1 AND guild_id = $2
            """, build_id, guild_id, data["name"], data["role"], data["type_acti"], data["weapon"],
                json.dumps(data["items"]), json.dumps(data.get("spells") or {}))
        return result != "UPDATE 0"

    async def delete_build(self, guild_id: int, build_id: int) -> bool:
        async with self._pool.acquire() as conn:
            result = await conn.execute("DELETE FROM builds WHERE id = $1 AND guild_id = $2", build_id, guild_id)
        return result != "DELETE 0"

    # ── Compos (templates custom, même table que /addtemplate) ───────────────
    async def get_custom_templates(self, guild_id: int) -> dict[str, dict]:
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT name, data FROM custom_templates WHERE guild_id = $1 ORDER BY name", guild_id
            )
        return {r["name"]: _jloads(r["data"]) for r in rows}

    async def save_custom_template(self, guild_id: int, name: str, data: dict) -> None:
        async with self._pool.acquire() as conn:
            await conn.execute("""
                INSERT INTO custom_templates (name, guild_id, data) VALUES ($1, $2, $3::jsonb)
                ON CONFLICT (name, guild_id) DO UPDATE SET data = EXCLUDED.data
            """, name, guild_id, json.dumps(data, ensure_ascii=False))

    async def rename_custom_template(self, guild_id: int, old: str, new: str, data: dict) -> None:
        """Renomme une compo (et ses réglages /setimage, /setdesc du bot, clés « img:/desc:guild:nom »)."""
        async with self._pool.acquire() as conn, conn.transaction():
            await conn.execute(
                "UPDATE custom_templates SET name = $3, data = $4::jsonb WHERE name = $1 AND guild_id = $2",
                old, guild_id, new, json.dumps(data, ensure_ascii=False),
            )
            for prefix in ("img", "desc"):
                await conn.execute("DELETE FROM settings WHERE key = $1", f"{prefix}:{guild_id}:{new}")
                await conn.execute("UPDATE settings SET key = $2 WHERE key = $1",
                                   f"{prefix}:{guild_id}:{old}", f"{prefix}:{guild_id}:{new}")

    async def delete_custom_template(self, guild_id: int, name: str) -> bool:
        async with self._pool.acquire() as conn:
            result = await conn.execute(
                "DELETE FROM custom_templates WHERE name = $1 AND guild_id = $2", name, guild_id
            )
        return result != "DELETE 0"

    # ── Admin ────────────────────────────────────────────────────────────────
    async def get_admin_overview(self, guild_id: int) -> dict:
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow("""
                SELECT (SELECT COUNT(*) FROM builds           WHERE guild_id = $1)                AS builds,
                       (SELECT COUNT(*) FROM custom_templates WHERE guild_id = $1)                AS compos,
                       (SELECT COUNT(*) FROM player_profiles  WHERE guild_id = $1)                AS profiles,
                       (SELECT COALESCE(SUM(amount), 0) FROM bal WHERE guild_id = $1 AND amount > 0) AS total_bal
            """, guild_id)
        return {k: int(v) for k, v in dict(row).items()}

    # by_id : id Discord de l'auteur (NULL avant que le bot l'enregistre) ; by_ig : son pseudo IG (/register)
    _BAL_EVENTS_SQL = """
        SELECT l.id, l.ts, l.action, COALESCE(l.template, '') AS template, l.by_user,
               l.by_user_id::text AS by_id, NULLIF(p.ig_name, '') AS by_ig,
               elem->>'uid' AS uid, elem->>'name' AS name, (elem->>'delta')::bigint AS delta
        FROM bal_log l
        CROSS JOIN LATERAL jsonb_array_elements(l.entries) AS elem
        LEFT JOIN player_profiles p ON p.guild_id = l.guild_id AND p.user_id = l.by_user_id::text
        WHERE l.guild_id = $1 AND l.ts >= $2 {extra}
        ORDER BY l.ts
    """

    async def get_bal_events(self, guild_id: int, since) -> list[dict]:
        """Mouvements de BAL depuis `since` : une ligne par joueur et par opération du bal_log."""
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(self._BAL_EVENTS_SQL.format(extra=""), guild_id, since)
        return [dict(r) for r in rows]

    async def get_my_bal_events(self, guild_id: int, user_id: int, since) -> list[dict]:
        """Mouvements de BAL d'UN joueur depuis `since` (page « Ma BAL »)."""
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                self._BAL_EVENTS_SQL.format(extra="AND elem->>'uid' = $3"), guild_id, since, str(user_id)
            )
        return [dict(r) for r in rows]

    async def get_bal_rank(self, guild_id: int, user_id: int) -> dict:
        """Solde du joueur, son rang parmi les BAL > 0 du serveur (None s'il n'a rien) et ce nombre de joueurs."""
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow("""
                SELECT COALESCE((SELECT amount FROM bal WHERE guild_id = $1 AND user_id = $2), 0) AS amount,
                       (SELECT COUNT(*) FROM bal WHERE guild_id = $1 AND amount > 0)             AS players
            """, guild_id, str(user_id))
            amount, players = int(row["amount"]), int(row["players"])
            rank = None
            if amount > 0:
                rank = 1 + await conn.fetchval(
                    "SELECT COUNT(*) FROM bal WHERE guild_id = $1 AND amount > $2", guild_id, amount
                )
        return {"amount": amount, "rank": rank, "players": players}

    async def get_bal_balances(self, guild_id: int) -> list[dict]:
        """Soldes > 0 avec le meilleur nom connu : pseudo IG (/register), sinon dernier nom du bal_log."""
        async with self._pool.acquire() as conn:
            rows = await conn.fetch("""
                WITH names AS (
                    SELECT DISTINCT ON (elem->>'uid') elem->>'uid' AS uid, elem->>'name' AS name
                    FROM bal_log l, jsonb_array_elements(l.entries) AS elem
                    WHERE l.guild_id = $1
                    ORDER BY elem->>'uid', l.id DESC
                )
                SELECT b.user_id AS uid, b.amount, COALESCE(NULLIF(p.ig_name, ''), n.name, b.user_id) AS name
                FROM bal b
                LEFT JOIN player_profiles p ON p.user_id = b.user_id AND p.guild_id = b.guild_id
                LEFT JOIN names n ON n.uid = b.user_id
                WHERE b.guild_id = $1 AND b.amount > 0
                ORDER BY b.amount DESC
            """, guild_id)
        return [dict(r) for r in rows]

    # ── Historique BAL complet d'un joueur (« Ma BAL », Admin → BAL par joueur) ─
    _MY_OPS_FROM = """
        FROM bal_log l, jsonb_array_elements(l.entries) AS elem
        WHERE l.guild_id = $1 AND elem->>'uid' = $2 AND ($3::text IS NULL OR l.action = $3)
    """

    async def get_bal_players(self, guild_id: int) -> list[dict]:
        """Tous les joueurs ayant une BAL ou une ligne au bal_log (soldes à 0 compris), avec le
        meilleur nom connu : pseudo IG (/register), sinon dernier nom du bal_log, sinon l'id."""
        async with self._pool.acquire() as conn:
            rows = await conn.fetch("""
                WITH names AS (
                    SELECT DISTINCT ON (elem->>'uid') elem->>'uid' AS uid, elem->>'name' AS name
                    FROM bal_log l, jsonb_array_elements(l.entries) AS elem
                    WHERE l.guild_id = $1
                    ORDER BY elem->>'uid', l.id DESC
                ),
                ids AS (SELECT uid FROM names UNION SELECT user_id FROM bal WHERE guild_id = $1)
                SELECT ids.uid, COALESCE(b.amount, 0) AS amount,
                       COALESCE(NULLIF(p.ig_name, ''), n.name, ids.uid) AS name
                FROM ids
                LEFT JOIN bal b ON b.user_id = ids.uid AND b.guild_id = $1
                LEFT JOIN player_profiles p ON p.user_id = ids.uid AND p.guild_id = $1
                LEFT JOIN names n ON n.uid = ids.uid
                ORDER BY amount DESC, name
            """, guild_id)
        return [dict(r) for r in rows]

    async def get_bal_operations(self, guild_id: int, user_id: int, action: str | None,
                                 limit: int | None = None, offset: int = 0) -> tuple[list[dict], int]:
        """Opérations BAL d'UN joueur (plus récentes d'abord) + leur nombre total. `limit=None` = toutes."""
        async with self._pool.acquire() as conn:
            total = await conn.fetchval(f"SELECT COUNT(*) {self._MY_OPS_FROM}", guild_id, str(user_id), action)
            rows = await conn.fetch(f"""
                SELECT l.ts, l.action, COALESCE(l.template, '') AS template, l.by_user,
                       (elem->>'delta')::bigint AS delta, (elem->>'total')::bigint AS total
                {self._MY_OPS_FROM}
                ORDER BY l.ts DESC, l.id DESC
                LIMIT $4 OFFSET $5
            """, guild_id, str(user_id), action, limit, offset)
        return [dict(r) for r in rows], int(total)

    # ── Erreurs du bot (table error_log, écrite par le bot) ────────────────────
    async def get_error_logs(self, guild_id: int, command: str | None, limit: int, offset: int,
                             hide_fixed: bool = False) -> tuple[list[dict], int, list[str]]:
        """Erreurs du serveur (sans traceback), plus récentes d'abord + nombre total + commandes concernées."""
        where = "WHERE guild_id = $1 AND ($2::text IS NULL OR command = $2) AND NOT ($3::bool AND is_fixed)"
        async with self._pool.acquire() as conn:
            total = await conn.fetchval(f"SELECT COUNT(*) FROM error_log {where}", guild_id, command, hide_fixed)
            rows = await conn.fetch(f"""
                SELECT id, ts, command, user_id, error_type, error_message, is_fixed, github_issue
                FROM error_log {where}
                ORDER BY ts DESC, id DESC
                LIMIT $4 OFFSET $5
            """, guild_id, command, hide_fixed, limit, offset)
            commands = await conn.fetch(
                "SELECT DISTINCT command FROM error_log WHERE guild_id = $1 ORDER BY command", guild_id
            )
        return [dict(r) for r in rows], int(total), [r["command"] for r in commands]

    async def get_error_log(self, guild_id: int, error_id: int) -> dict | None:
        """Une erreur avec son traceback — seulement si elle appartient à ce serveur."""
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT id, ts, command, user_id, error_type, error_message, is_fixed, github_issue, traceback "
                "FROM error_log WHERE id = $1 AND guild_id = $2", error_id, guild_id
            )
        return dict(row) if row else None

    async def set_error_fixed(self, guild_id: int, error_id: int, fixed: bool) -> int:
        """(Dé)marque corrigées toutes les erreurs du serveur de même commande et même type que
        celle-ci. Renvoie le nombre de lignes (0 = erreur absente de ce serveur)."""
        async with self._pool.acquire() as conn:
            status = await conn.execute("""
                UPDATE error_log e SET is_fixed = $3
                FROM error_log ref
                WHERE ref.id = $2 AND ref.guild_id = $1
                  AND e.guild_id = $1 AND e.command = ref.command AND e.error_type = ref.error_type
            """, guild_id, error_id, fixed)
        return int(status.split()[-1])

    # ── Bibliothèque : modèles de compos publics (table public_compos, créée par le bot) ─
    def _public_row(self, row) -> dict:
        out = dict(row)
        if "data" in out:
            out["data"] = _jloads(out["data"]) or {}
        return out

    async def add_public_compo(self, name: str, description: str, type_acti: str, image: str, data: dict,
                               source_guild_id: int, author_id: str, author_name: str) -> int:
        async with self._pool.acquire() as conn:
            return await conn.fetchval("""
                INSERT INTO public_compos (name, description, type_acti, image, data, source_guild_id, author_id, author_name)
                VALUES ($1, $2, $3, $4, $5::jsonb, $6, $7, $8) RETURNING id
            """, name, description, type_acti, image, json.dumps(data, ensure_ascii=False),
                source_guild_id, author_id, author_name)

    async def count_public_compos(self, source_guild_id: int) -> int:
        async with self._pool.acquire() as conn:
            return await conn.fetchval(
                "SELECT COUNT(*) FROM public_compos WHERE source_guild_id = $1", source_guild_id
            )

    async def list_public_compos(self, q: str, type_acti: str | None, limit: int, offset: int) -> tuple[list[dict], int]:
        """Modèles publics, les plus importés puis les plus récents d'abord. `q` cherche dans le nom et la description."""
        where = "WHERE ($1 = '' OR name ILIKE '%' || $1 || '%' OR description ILIKE '%' || $1 || '%') " \
                "AND ($2::text IS NULL OR type_acti = $2)"
        async with self._pool.acquire() as conn:
            total = await conn.fetchval(f"SELECT COUNT(*) FROM public_compos {where}", q, type_acti)
            rows = await conn.fetch(f"""
                SELECT * FROM public_compos {where}
                ORDER BY imports DESC, created_at DESC, id DESC LIMIT $3 OFFSET $4
            """, q, type_acti, limit, offset)
        return [self._public_row(r) for r in rows], int(total)

    async def get_public_compo(self, public_id: int) -> dict | None:
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow("SELECT * FROM public_compos WHERE id = $1", public_id)
        return self._public_row(row) if row else None

    async def delete_public_compo(self, public_id: int) -> bool:
        async with self._pool.acquire() as conn:
            result = await conn.execute("DELETE FROM public_compos WHERE id = $1", public_id)
        return result.endswith(" 1")

    async def count_public_import(self, public_id: int) -> None:
        async with self._pool.acquire() as conn:
            await conn.execute("UPDATE public_compos SET imports = imports + 1 WHERE id = $1", public_id)

    # ── Stats d'activité (table activity_log, écrite par le bot) ──────────────
    async def get_activity_log(self, guild_id: int, since) -> list[dict]:
        async with self._pool.acquire() as conn:
            rows = await conn.fetch("""
                SELECT ended_at, template, creator_id, slots, capacity, outcome
                FROM activity_log WHERE guild_id = $1 AND ended_at >= $2 ORDER BY ended_at
            """, guild_id, since)
        return [{**dict(r), "slots": _jloads(r["slots"]) or {}, "capacity": _jloads(r["capacity"]) or {}} for r in rows]

    async def get_player_names(self, guild_id: int) -> dict[str, str]:
        """{id Discord: pseudo IG} des profils /register du serveur."""
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT user_id, ig_name FROM player_profiles WHERE guild_id = $1 AND ig_name <> ''", guild_id
            )
        return {str(r["user_id"]): r["ig_name"] for r in rows}
