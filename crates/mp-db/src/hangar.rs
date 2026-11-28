// Copyright (c) 2026 Lane Ambrose
// SPDX-License-Identifier: MIT

//! Personal hangars. Same tables as Node `user-ships.ts` / `hangar.ts`.

use crate::{Database, Result};

pub fn uid_owner_key(uid: &str) -> String {
    format!("uid:{uid}")
}

pub fn callsign_owner_key(code: &str) -> String {
    format!("cs:{}", code.trim().to_ascii_uppercase())
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct HangarProfile {
    pub owner_key: String,
    pub uid: Option<String>,
    pub callsign: Option<String>,
    pub display_name: Option<String>,
    pub updated_at: i64,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct UserShipRow {
    pub owner_key: String,
    pub ship_id: String,
    pub ship_name: String,
    pub qty: i64,
    pub notes: Option<String>,
    pub catalog_matched: bool,
    pub updated_at: i64,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ShipWithProfile {
    pub owner_key: String,
    pub ship_id: String,
    pub ship_name: String,
    pub qty: i64,
    pub notes: Option<String>,
    pub catalog_matched: bool,
    pub profile_uid: Option<String>,
    pub profile_callsign: Option<String>,
    pub profile_display: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct OwnerShipMatch {
    pub owner_key: String,
    pub uid: Option<String>,
    pub callsign: Option<String>,
    pub display_name: Option<String>,
    pub matched_ship_name: String,
    pub ship_qty: i64,
}

pub fn ship_id_from_name(name: &str) -> String {
    let mut out = String::new();
    let mut dash = false;
    for c in name.trim().to_lowercase().chars() {
        if c.is_ascii_alphanumeric() {
            out.push(c);
            dash = false;
        } else if !dash && !out.is_empty() {
            out.push('-');
            dash = true;
        }
        if out.len() >= 120 {
            break;
        }
    }
    out.trim_matches('-').to_string()
}

/// `Prospector x2, Vulture` / `3x MSR`.
pub fn parse_ship_specs(rest: &str) -> Vec<(String, i64)> {
    let mut out = Vec::new();
    for chunk in rest.split(',') {
        let chunk = chunk.trim();
        if chunk.is_empty() {
            continue;
        }
        let parts: Vec<&str> = chunk.split_whitespace().collect();
        let (name, qty) = if parts.len() >= 2 {
            let last = parts[parts.len() - 1];
            let qty_token = last
                .trim_start_matches(['x', 'X', '×'])
                .parse::<i64>()
                .ok()
                .filter(|n| *n >= 1);
            if last.starts_with(['x', 'X', '×'])
                || (qty_token.is_some() && last.chars().all(|c| c.is_ascii_digit()))
            {
                let name = parts[..parts.len() - 1].join(" ");
                (name, qty_token.unwrap_or(1))
            } else if let Ok(n) = parts[0].trim_end_matches(['x', 'X', '×']).parse::<i64>() {
                if parts[0].ends_with(['x', 'X', '×'])
                    || parts.get(1).is_some_and(|p| *p == "x" || *p == "×")
                {
                    let name = if parts.get(1).is_some_and(|p| *p == "x" || *p == "×") {
                        parts[2..].join(" ")
                    } else {
                        parts[1..].join(" ")
                    };
                    (name, n.max(1))
                } else {
                    (chunk.to_string(), 1)
                }
            } else {
                (chunk.to_string(), 1)
            }
        } else {
            (chunk.to_string(), 1)
        };
        if !name.is_empty() {
            out.push((name, qty.max(1)));
        }
    }
    out
}

pub struct HangarStore<'a> {
    db: &'a Database,
}

impl HangarStore<'_> {
    pub fn new(db: &Database) -> HangarStore<'_> {
        HangarStore { db }
    }

    pub fn ensure_uid_profile(&self, uid: &str, display_name: Option<&str>) -> Result<HangarProfile> {
        let owner_key = uid_owner_key(uid);
        let now = now_ms();
        let clean_display = display_name
            .map(str::trim)
            .filter(|s| !s.is_empty());
        self.db.with_conn(|conn| {
            conn.execute(
                "INSERT INTO hangar_profiles (owner_key, uid, callsign, display_name, updated_at)
                 VALUES (?1, ?2, NULL, ?3, ?4)
                 ON CONFLICT(owner_key) DO UPDATE SET
                   uid = COALESCE(hangar_profiles.uid, excluded.uid),
                   display_name = COALESCE(excluded.display_name, hangar_profiles.display_name),
                   updated_at = excluded.updated_at",
                rusqlite::params![owner_key, uid, clean_display, now],
            )?;
            Ok(())
        })?;
        Ok(self
            .get_profile(&owner_key)?
            .unwrap_or(HangarProfile {
                owner_key,
                uid: Some(uid.to_string()),
                callsign: None,
                display_name: clean_display.map(str::to_string),
                updated_at: now,
            }))
    }

    pub fn ensure_callsign_profile(&self, code: &str) -> Result<HangarProfile> {
        let cs = code.trim().to_ascii_uppercase();
        if let Some(existing) = self.get_profile_by_callsign(&cs)? {
            return Ok(existing);
        }
        let owner_key = callsign_owner_key(&cs);
        let now = now_ms();
        self.db.with_conn(|conn| {
            conn.execute(
                "INSERT INTO hangar_profiles (owner_key, uid, callsign, display_name, updated_at)
                 VALUES (?1, NULL, ?2, NULL, ?3)
                 ON CONFLICT(owner_key) DO UPDATE SET
                   callsign = COALESCE(hangar_profiles.callsign, excluded.callsign),
                   updated_at = excluded.updated_at",
                rusqlite::params![owner_key, cs, now],
            )?;
            Ok(())
        })?;
        Ok(self
            .get_profile(&owner_key)?
            .unwrap_or(HangarProfile {
                owner_key,
                uid: None,
                callsign: Some(cs),
                display_name: None,
                updated_at: now,
            }))
    }

    pub fn upsert_profile(
        &self,
        owner_key: &str,
        uid: Option<&str>,
        callsign: Option<&str>,
        display_name: Option<&str>,
    ) -> Result<()> {
        let now = now_ms();
        let cs = callsign
            .map(|c| c.trim().to_ascii_uppercase())
            .filter(|c| !c.is_empty());
        let disp = display_name.map(str::trim).filter(|s| !s.is_empty());
        self.db.with_conn(|conn| {
            conn.execute(
                "INSERT INTO hangar_profiles (owner_key, uid, callsign, display_name, updated_at)
                 VALUES (?1, ?2, ?3, ?4, ?5)
                 ON CONFLICT(owner_key) DO UPDATE SET
                   uid = COALESCE(excluded.uid, hangar_profiles.uid),
                   callsign = COALESCE(excluded.callsign, hangar_profiles.callsign),
                   display_name = COALESCE(excluded.display_name, hangar_profiles.display_name),
                   updated_at = excluded.updated_at",
                rusqlite::params![owner_key, uid, cs, disp, now],
            )?;
            Ok(())
        })
    }

    pub fn get_profile(&self, owner_key: &str) -> Result<Option<HangarProfile>> {
        self.db.with_conn(|conn| {
            let mut stmt = conn.prepare(
                "SELECT owner_key, uid, callsign, display_name, updated_at
                 FROM hangar_profiles WHERE owner_key = ?1",
            )?;
            let mut rows = stmt.query_map(rusqlite::params![owner_key], map_profile)?;
            match rows.next() {
                Some(r) => Ok(Some(r?)),
                None => Ok(None),
            }
        })
    }

    pub fn get_profile_by_uid(&self, uid: &str) -> Result<Option<HangarProfile>> {
        self.db.with_conn(|conn| {
            let mut stmt = conn.prepare(
                "SELECT owner_key, uid, callsign, display_name, updated_at
                 FROM hangar_profiles WHERE uid = ?1 LIMIT 1",
            )?;
            let mut rows = stmt.query_map(rusqlite::params![uid], map_profile)?;
            match rows.next() {
                Some(r) => Ok(Some(r?)),
                None => Ok(None),
            }
        })
    }

    pub fn get_profile_by_callsign(&self, code: &str) -> Result<Option<HangarProfile>> {
        let cs = code.trim().to_ascii_uppercase();
        if cs.is_empty() {
            return Ok(None);
        }
        let cs_key = callsign_owner_key(&cs);
        self.db.with_conn(|conn| {
            // Prefer a claimed uid: profile over an unclaimed cs: bucket when both exist.
            let mut stmt = conn.prepare(
                "SELECT owner_key, uid, callsign, display_name, updated_at
                 FROM hangar_profiles
                 WHERE UPPER(COALESCE(callsign, '')) = ?1 OR owner_key = ?2
                 ORDER BY CASE WHEN uid IS NOT NULL THEN 0 ELSE 1 END, updated_at DESC
                 LIMIT 1",
            )?;
            let mut rows = stmt.query_map(rusqlite::params![cs, cs_key], map_profile)?;
            match rows.next() {
                Some(r) => Ok(Some(r?)),
                None => Ok(None),
            }
        })
    }

    pub fn list_profiles(&self) -> Result<Vec<HangarProfile>> {
        self.db.with_conn(|conn| {
            let mut stmt = conn.prepare(
                "SELECT owner_key, uid, callsign, display_name, updated_at
                 FROM hangar_profiles
                 ORDER BY COALESCE(callsign, display_name, owner_key) COLLATE NOCASE",
            )?;
            let rows = stmt
                .query_map([], map_profile)?
                .collect::<std::result::Result<Vec<_>, _>>()?;
            Ok(rows)
        })
    }

    pub fn list_ships_detailed(&self, owner_key: &str) -> Result<Vec<UserShipRow>> {
        self.db.with_conn(|conn| {
            let mut stmt = conn.prepare(
                "SELECT owner_key, ship_id, ship_name, qty, notes, catalog_matched, updated_at
                 FROM user_ships
                 WHERE owner_key = ?1
                 ORDER BY ship_name COLLATE NOCASE",
            )?;
            let rows = stmt
                .query_map(rusqlite::params![owner_key], |r| {
                    Ok(UserShipRow {
                        owner_key: r.get(0)?,
                        ship_id: r.get(1)?,
                        ship_name: r.get(2)?,
                        qty: r.get(3)?,
                        notes: r.get(4)?,
                        catalog_matched: r.get::<_, i64>(5)? != 0,
                        updated_at: r.get(6)?,
                    })
                })?
                .collect::<std::result::Result<Vec<_>, _>>()?;
            Ok(rows)
        })
    }

    pub fn known_ship_names(&self) -> Result<Vec<String>> {
        self.db.with_conn(|conn| {
            let mut stmt = conn.prepare(
                "SELECT DISTINCT ship_name FROM user_ships ORDER BY ship_name COLLATE NOCASE",
            )?;
            let rows = stmt
                .query_map([], |r| r.get::<_, String>(0))?
                .collect::<std::result::Result<Vec<_>, _>>()?;
            Ok(rows)
        })
    }

    /// Add `qty` of a resolved ship to `owner_key`, returning the updated quantity.
    pub fn add_ship_detailed(
        &self,
        owner_key: &str,
        ship_id: &str,
        ship_name: &str,
        qty: i64,
        notes: Option<&str>,
        catalog_matched: bool,
    ) -> Result<i64> {
        let add_qty = qty.max(1);
        let existing = self.qty(owner_key, ship_id)?;
        let next = existing + add_qty;
        let now = now_ms();
        let matched_i = i64::from(catalog_matched);
        self.db.with_conn(|conn| {
            conn.execute(
                "INSERT INTO user_ships (owner_key, ship_id, ship_name, qty, notes, catalog_matched, updated_at)
                 VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7)
                 ON CONFLICT(owner_key, ship_id) DO UPDATE SET
                   ship_name = excluded.ship_name,
                   qty = excluded.qty,
                   notes = COALESCE(excluded.notes, user_ships.notes),
                   catalog_matched = MAX(user_ships.catalog_matched, excluded.catalog_matched),
                   updated_at = excluded.updated_at",
                rusqlite::params![owner_key, ship_id, ship_name, next, notes, matched_i, now],
            )?;
            Ok(())
        })?;
        Ok(next)
    }

    /// Subtract `qty` of `ship_id` from `owner_key`. Returns `None` if the ship wasn't owned,
    /// `Some(0)` if deleted, or `Some(remaining)` if decremented.
    pub fn remove_ship_qty(&self, owner_key: &str, ship_id: &str, qty: i64) -> Result<Option<i64>> {
        let existing = self.qty(owner_key, ship_id)?;
        if existing == 0 {
            return Ok(None);
        }
        let next = existing - qty.max(1);
        if next <= 0 {
            self.db.with_conn(|conn| {
                conn.execute(
                    "DELETE FROM user_ships WHERE owner_key = ?1 AND ship_id = ?2",
                    rusqlite::params![owner_key, ship_id],
                )?;
                Ok(())
            })?;
            Ok(Some(0))
        } else {
            let now = now_ms();
            self.db.with_conn(|conn| {
                conn.execute(
                    "UPDATE user_ships SET qty = ?1, updated_at = ?2 WHERE owner_key = ?3 AND ship_id = ?4",
                    rusqlite::params![next, now, owner_key, ship_id],
                )?;
                Ok(())
            })?;
            Ok(Some(next))
        }
    }

    pub fn clear_ships(&self, owner_key: &str) -> Result<i64> {
        self.clear(owner_key)
    }

    /// Merge all ships from `from_key` (e.g. `cs:GCV`) into `to_key` (e.g. `uid:...`)
    /// and remove the old `from_key` profile + rows. Returns number of ship types moved.
    pub fn rekey_owner(&self, from_key: &str, to_key: &str) -> Result<usize> {
        if from_key == to_key {
            return Ok(0);
        }
        let rows = self.list_ships_detailed(from_key)?;
        let now = now_ms();
        self.db.with_conn(|conn| {
            let tx = conn.unchecked_transaction()?;
            for row in &rows {
                let existing: i64 = tx
                    .query_row(
                        "SELECT COALESCE(qty, 0) FROM user_ships WHERE owner_key = ?1 AND ship_id = ?2",
                        rusqlite::params![to_key, row.ship_id],
                        |r| r.get(0),
                    )
                    .unwrap_or(0);
                let next = existing + row.qty;
                tx.execute(
                    "INSERT INTO user_ships (owner_key, ship_id, ship_name, qty, notes, catalog_matched, updated_at)
                     VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7)
                     ON CONFLICT(owner_key, ship_id) DO UPDATE SET
                       qty = excluded.qty,
                       notes = COALESCE(user_ships.notes, excluded.notes),
                       catalog_matched = MAX(user_ships.catalog_matched, excluded.catalog_matched),
                       updated_at = excluded.updated_at",
                    rusqlite::params![
                        to_key,
                        row.ship_id,
                        row.ship_name,
                        next,
                        row.notes,
                        i64::from(row.catalog_matched),
                        now
                    ],
                )?;
            }
            tx.execute(
                "DELETE FROM user_ships WHERE owner_key = ?1",
                rusqlite::params![from_key],
            )?;
            tx.execute(
                "DELETE FROM hangar_profiles WHERE owner_key = ?1",
                rusqlite::params![from_key],
            )?;
            tx.commit()?;
            Ok(())
        })?;
        Ok(rows.len())
    }

    pub fn owners_with_ship(&self, query: &str) -> Result<Vec<OwnerShipMatch>> {
        let q = query.trim();
        if q.is_empty() {
            return Ok(Vec::new());
        }
        let like = format!("%{}%", q.to_lowercase());
        self.db.with_conn(|conn| {
            let mut stmt = conn.prepare(
                "SELECT s.owner_key, p.uid, p.callsign, p.display_name, s.ship_name, s.qty
                 FROM user_ships s
                 LEFT JOIN hangar_profiles p ON p.owner_key = s.owner_key
                 WHERE LOWER(s.ship_name) LIKE ?1 OR LOWER(s.ship_id) LIKE ?1
                 ORDER BY s.qty DESC, COALESCE(p.callsign, p.display_name, s.owner_key) COLLATE NOCASE",
            )?;
            let rows = stmt
                .query_map(rusqlite::params![like], |r| {
                    Ok(OwnerShipMatch {
                        owner_key: r.get(0)?,
                        uid: r.get(1)?,
                        callsign: r.get(2)?,
                        display_name: r.get(3)?,
                        matched_ship_name: r.get(4)?,
                        ship_qty: r.get(5)?,
                    })
                })?
                .collect::<std::result::Result<Vec<_>, _>>()?;
            Ok(rows)
        })
    }

    pub fn all_ships_with_profiles(&self) -> Result<Vec<ShipWithProfile>> {
        self.db.with_conn(|conn| {
            let mut stmt = conn.prepare(
                "SELECT s.owner_key, s.ship_id, s.ship_name, s.qty, s.notes, s.catalog_matched,
                        p.uid, p.callsign, p.display_name
                 FROM user_ships s
                 LEFT JOIN hangar_profiles p ON p.owner_key = s.owner_key
                 ORDER BY COALESCE(p.callsign, p.display_name, s.owner_key) COLLATE NOCASE,
                          s.ship_name COLLATE NOCASE",
            )?;
            let rows = stmt
                .query_map([], |r| {
                    Ok(ShipWithProfile {
                        owner_key: r.get(0)?,
                        ship_id: r.get(1)?,
                        ship_name: r.get(2)?,
                        qty: r.get(3)?,
                        notes: r.get(4)?,
                        catalog_matched: r.get::<_, i64>(5)? != 0,
                        profile_uid: r.get(6)?,
                        profile_callsign: r.get(7)?,
                        profile_display: r.get(8)?,
                    })
                })?
                .collect::<std::result::Result<Vec<_>, _>>()?;
            Ok(rows)
        })
    }

    pub fn handle(&self, args: &str, uid: &str, org_ok: bool) -> Result<String> {
        let raw = args.trim();
        if raw.is_empty() || raw.eq_ignore_ascii_case("help") {
            return Ok(HELP.into());
        }
        let parts: Vec<&str> = raw.split_whitespace().collect();
        let head = parts.first().copied().unwrap_or("").to_ascii_lowercase();
        if head == "org" {
            if !org_ok {
                return Ok("○ That needs Colonel or Chairman (ships.org).".into());
            }
            return self.org_summary();
        }
        if head == "import" || head == "export" {
            if !org_ok {
                return Ok("○ That needs Colonel or Chairman (ships.org).".into());
            }
            return Ok(
                "Ship_List.md import/export needs the doctrine directory on disk. Hangar rows are unchanged."
                    .into(),
            );
        }
        if uid.trim().is_empty() {
            return Ok("Couldn't identify you — nothing saved.".into());
        }
        let key = uid_owner_key(uid);
        self.ensure_profile(&key, uid)?;
        match head.as_str() {
            "list" | "ls" | "mine" | "hangar" => self.format(&key, "Your hangar"),
            "clear" => {
                let n = self.clear(&key)?;
                Ok(if n > 0 {
                    format!("Cleared your hangar ({n} hull type(s)).")
                } else {
                    "Your hangar was already empty.".into()
                })
            }
            "add" => self.add(&key, &parts[1..].join(" ")),
            "remove" | "rm" | "del" => self.remove(&key, &parts[1..].join(" ")),
            "have" | "has" => self.have(&key, &parts[1..].join(" ")),
            "link" => {
                let code = parts.get(1).copied().unwrap_or("").trim();
                if code.is_empty() {
                    return Ok("Usage: !ships link <CALLSIGN>".into());
                }
                self.set_callsign(&key, code)?;
                Ok(format!(
                    "Linked callsign **{}** to your hangar.",
                    code.to_uppercase()
                ))
            }
            _ if parts.len() == 1 => self.have(&key, parts[0]),
            _ => Ok(HELP.into()),
        }
    }

    fn ensure_profile(&self, owner_key: &str, uid: &str) -> Result<()> {
        let now = now_ms();
        self.db.with_conn(|conn| {
            conn.execute(
                "INSERT INTO hangar_profiles (owner_key, uid, callsign, display_name, updated_at)
                 VALUES (?1, ?2, NULL, NULL, ?3)
                 ON CONFLICT(owner_key) DO NOTHING",
                rusqlite::params![owner_key, uid, now],
            )?;
            Ok(())
        })
    }

    fn set_callsign(&self, owner_key: &str, code: &str) -> Result<()> {
        let now = now_ms();
        self.db.with_conn(|conn| {
            conn.execute(
                "UPDATE hangar_profiles SET callsign=?1, updated_at=?2 WHERE owner_key=?3",
                rusqlite::params![code.to_uppercase(), now, owner_key],
            )?;
            Ok(())
        })
    }

    fn add(&self, owner_key: &str, rest: &str) -> Result<String> {
        let specs = parse_ship_specs(rest);
        if specs.is_empty() {
            return Ok("Usage: !ships add <name> [x2][, name…]".into());
        }
        let mut added = Vec::new();
        for (name, qty) in specs {
            let id = ship_id_from_name(&name);
            let next = self.add_ship_detailed(owner_key, &id, &name, qty, None, false)?;
            added.push(format!("{name} ×{next}"));
        }
        Ok(format!("Updated your hangar: {}.", added.join(", ")))
    }

    fn remove(&self, owner_key: &str, rest: &str) -> Result<String> {
        let specs = parse_ship_specs(rest);
        if specs.is_empty() {
            return Ok("Usage: !ships remove <name> [x2]".into());
        }
        let mut notes = Vec::new();
        for (name, qty) in specs {
            let id = ship_id_from_name(&name);
            match self.remove_ship_qty(owner_key, &id, qty)? {
                None => notes.push(format!("no {name}")),
                Some(0) => notes.push(format!("removed {name}")),
                Some(next) => notes.push(format!("{name} now ×{next}")),
            }
        }
        Ok(format!(
            "Updated your hangar: {}.",
            if notes.is_empty() {
                "nothing changed".into()
            } else {
                notes.join("; ")
            }
        ))
    }

    fn have(&self, owner_key: &str, query: &str) -> Result<String> {
        let q = query.trim();
        if q.is_empty() {
            return Ok("Usage: !ships have <name>".into());
        }
        let rows = self.list(owner_key)?;
        if rows.is_empty() {
            return Ok("Hangar empty.".into());
        }
        let needle = q.to_lowercase();
        if let Some((name, qty)) = rows
            .iter()
            .find(|(n, _)| n.to_lowercase().contains(&needle))
        {
            return Ok(format!("Yes — **{name}** ×{qty} (uncatalogued)."));
        }
        Ok(format!("No — nothing matching '{q}' in hangar."))
    }

    fn format(&self, owner_key: &str, title: &str) -> Result<String> {
        let rows = self.list(owner_key)?;
        if rows.is_empty() {
            return Ok(format!("{title}: empty. Use !ships add <name>."));
        }
        let total: i64 = rows.iter().map(|(_, q)| q).sum();
        let lines: Vec<String> = rows.iter().map(|(n, q)| format!("• {n} ×{q}")).collect();
        Ok(format!("{title} — {total} hull(s):\n{}", lines.join("\n")))
    }

    fn org_summary(&self) -> Result<String> {
        let rows = self.all_ships_with_profiles()?;
        if rows.is_empty() {
            return Ok("Org hangars empty. Try !ships import from Ship_List.md.".into());
        }
        let mut members = std::collections::BTreeSet::new();
        let mut total = 0i64;
        let mut by_name: std::collections::BTreeMap<String, i64> =
            std::collections::BTreeMap::new();
        for r in &rows {
            members.insert(r.owner_key.clone());
            total += r.qty;
            *by_name.entry(r.ship_name.clone()).or_default() += r.qty;
        }
        let types = by_name.len();
        let mut top: Vec<_> = by_name.into_iter().collect();
        top.sort_by(|a, b| b.1.cmp(&a.1).then_with(|| a.0.cmp(&b.0)));
        let top_s = top
            .into_iter()
            .take(8)
            .map(|(n, c)| format!("{n} ({c})"))
            .collect::<Vec<_>>()
            .join(", ");
        Ok(format!(
            "Org hangars: **{}** members · **{total}** hulls · **{types}** types\nTop: {top_s}\nCommands: !ships org who|of|list · !ships import · !ships export",
            members.len()
        ))
    }

    fn list(&self, owner_key: &str) -> Result<Vec<(String, i64)>> {
        self.db.with_conn(|conn| {
            let mut stmt = conn.prepare(
                "SELECT ship_name, qty FROM user_ships WHERE owner_key=?1 ORDER BY ship_name COLLATE NOCASE",
            )?;
            let rows = stmt
                .query_map(rusqlite::params![owner_key], |r| Ok((r.get(0)?, r.get(1)?)))?
                .collect::<std::result::Result<Vec<_>, _>>()?;
            Ok(rows)
        })
    }

    fn qty(&self, owner_key: &str, ship_id: &str) -> Result<i64> {
        self.db.with_conn(|conn| {
            let n: i64 = conn
                .query_row(
                    "SELECT COALESCE(qty, 0) FROM user_ships WHERE owner_key=?1 AND ship_id=?2",
                    rusqlite::params![owner_key, ship_id],
                    |r| r.get(0),
                )
                .unwrap_or(0);
            Ok(n)
        })
    }

    fn clear(&self, owner_key: &str) -> Result<i64> {
        self.db.with_conn(|conn| {
            let n = conn.execute(
                "DELETE FROM user_ships WHERE owner_key=?1",
                rusqlite::params![owner_key],
            )?;
            Ok(n as i64)
        })
    }
}

fn map_profile(r: &rusqlite::Row<'_>) -> rusqlite::Result<HangarProfile> {
    Ok(HangarProfile {
        owner_key: r.get(0)?,
        uid: r.get(1)?,
        callsign: r.get(2)?,
        display_name: r.get(3)?,
        updated_at: r.get(4)?,
    })
}

const HELP: &str = "\
!ships / !ships list — your hangar
!ships add <name> [xN][, name…] — add (catalog fuzzy match)
!ships remove <name> [xN] — remove qty
!ships set <name>, … — replace your hangar
!ships clear — empty your hangar
!ships have <name> — do you own it?
!ships lookup <ship> — SC Wiki lookup
!ships claim <CODE> — claim a Ship_List callsign hangar
!ships link <CODE> — set your callsign
Colonel / Chairman (ships.org):
  !ships org [who <ship> | of <nick|CODE|uid> | list]
  !ships add|remove|set|clear for <target> …
  !ships import / !ships export (Ship_List.md)";

fn now_ms() -> i64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_millis() as i64)
        .unwrap_or(0)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::Database;

    #[test]
    fn specs_parse_qty() {
        assert_eq!(
            parse_ship_specs("Prospector x2, Vulture"),
            vec![("Prospector".into(), 2), ("Vulture".into(), 1)]
        );
    }

    #[test]
    fn add_list_have_clear_and_org_gate() {
        let db = Database::open_in_memory().unwrap();
        let h = db.hangar();
        let denied = h.handle("org", "uid-1", false).unwrap();
        assert!(denied.contains("ships.org"), "{denied}");
        let added = h.handle("add Prospector x2", "uid-1", false).unwrap();
        assert!(added.contains("Prospector"), "{added}");
        assert!(added.contains('2'), "{added}");
        let listed = h.handle("list", "uid-1", false).unwrap();
        assert!(listed.contains("Prospector"), "{listed}");
        let yes = h.handle("have Prospector", "uid-1", false).unwrap();
        assert!(yes.starts_with("Yes"), "{yes}");
        let org = h.handle("org", "uid-1", true).unwrap();
        assert!(
            org.contains("1** members") || org.contains("**1** members"),
            "{org}"
        );
        let cleared = h.handle("clear", "uid-1", false).unwrap();
        assert!(cleared.contains("Cleared"), "{cleared}");
    }

    #[test]
    fn callsign_bucket_claim_merges_ships_and_supports_org_queries() {
        let db = Database::open_in_memory().unwrap();
        let h = db.hangar();
        let cs = h.ensure_callsign_profile("gcv").unwrap();
        assert_eq!(cs.owner_key, "cs:GCV");
        h.add_ship_detailed(&cs.owner_key, "polaris", "Polaris", 1, Some("LTI"), true)
            .unwrap();
        h.add_ship_detailed(&cs.owner_key, "prospector", "Prospector", 2, None, true)
            .unwrap();

        let self_p = h.ensure_uid_profile("uid-lane", Some("Lane")).unwrap();
        h.add_ship_detailed(&self_p.owner_key, "prospector", "Prospector", 1, None, true)
            .unwrap();

        let moved = h.rekey_owner(&cs.owner_key, &self_p.owner_key).unwrap();
        assert_eq!(moved, 2);
        h.upsert_profile(&self_p.owner_key, Some("uid-lane"), Some("GCV"), Some("Lane"))
            .unwrap();

        assert!(h.list_ships_detailed("cs:GCV").unwrap().is_empty());
        let mine = h.list_ships_detailed(&self_p.owner_key).unwrap();
        assert_eq!(mine.len(), 2);
        let prosp = mine.iter().find(|s| s.ship_id == "prospector").unwrap();
        assert_eq!(prosp.qty, 3);
        let pol = mine.iter().find(|s| s.ship_id == "polaris").unwrap();
        assert_eq!(pol.notes.as_deref(), Some("LTI"));

        let matches = h.owners_with_ship("polaris").unwrap();
        assert_eq!(matches.len(), 1);
        assert_eq!(matches[0].callsign.as_deref(), Some("GCV"));
        assert_eq!(matches[0].display_name.as_deref(), Some("Lane"));
    }
}
