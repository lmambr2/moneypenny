// Copyright (c) 2026 Lane Ambrose
// SPDX-License-Identifier: MIT

//! Offline seed. No HTML scrapers. Live UEX/sc-craft/sc-trade remain optional HTTP.

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Stability {
    Stable,
    Volatile,
    Critical,
}

#[derive(Debug, Clone)]
pub struct OreSpec {
    pub id: &'static str,
    pub name: &'static str,
    pub aliases: &'static [&'static str],
    pub rarity: &'static str,
    pub value_tier: &'static str,
    pub stability: Stability,
    pub refine_within_min: Option<u32>,
    pub mode: &'static str,
    pub resistance: Option<f64>,
    pub instability: Option<f64>,
    pub optimal_window: Option<f64>,
    pub explosive: Option<f64>,
    pub value_scu_approx: Option<u64>,
    pub notes: &'static str,
    pub default_method: &'static str,
    pub locations_hint: &'static str,
}

#[derive(Debug, Clone)]
pub struct RefineMethod {
    pub id: &'static str,
    pub name: &'static str,
    pub aliases: &'static [&'static str],
    pub yield_rate: f64,
    pub time_mult: f64,
    pub cost_mult: f64,
    pub notes: &'static str,
}

pub const CATALOG_AS_OF: &str = "2026-07-08 one-shot seed (DataHub + UEX snapshot)";
pub const CATALOG_DISCLAIMER: &str =
    "Shopping-list estimates only. Refine % is by method (same for every ore); station can change it. Live prices: !econ prices · craft BOM: !craft · trade: !trade.";
pub const CATALOG_SOURCES: &[&str] = &[
    "SC DataHub mining ores/refining (one-shot seed; not runtime scrape)",
    "UEX Corp public API commodities (live optional)",
    "SC Craft Tools blueprints (live optional)",
    "SC Trade Tools routes (live optional; token for /api/tools/*)",
];

const LOC_HINT: &str =
    "Patch-dependent — put org routes in doctrine; use community maps as bookmarks only";

#[allow(clippy::too_many_arguments)]
const fn ore(
    id: &'static str,
    name: &'static str,
    aliases: &'static [&'static str],
    rarity: &'static str,
    value_tier: &'static str,
    stability: Stability,
    refine_within_min: Option<u32>,
    mode: &'static str,
    resistance: Option<f64>,
    instability: Option<f64>,
    optimal_window: Option<f64>,
    explosive: Option<f64>,
    value_scu_approx: Option<u64>,
    notes: &'static str,
    default_method: &'static str,
) -> OreSpec {
    OreSpec {
        id,
        name,
        aliases,
        rarity,
        value_tier,
        stability,
        refine_within_min,
        mode,
        resistance,
        instability,
        optimal_window,
        explosive,
        value_scu_approx,
        notes,
        default_method,
        locations_hint: LOC_HINT,
    }
}

pub const ORES: &[OreSpec] = &[
    ore("agricium", "Agricium", &["agri"], "uncommon", "mid", Stability::Stable, None, "ship", Some(0.5), Some(350.0), Some(2.0), Some(4.0), Some(9657), "Ship Mining. Res 0.5. Inst 350. Win 2. Expl 4. ~9,657 aUEC/SCU (DataHub snapshot).", "cormack"),
    ore("aluminum", "Aluminum", &["aluminium", "al"], "common", "low", Stability::Stable, None, "ship", Some(-0.4), Some(0.0), Some(-0.5), Some(-36.0), Some(3680), "Ship Mining. Res -0.4. Inst 0. Win -0.5. Expl -36. ~3,680 aUEC/SCU (DataHub snapshot).", "cormack"),
    ore("aphorite", "Aphorite", &[], "epic", "premium", Stability::Stable, None, "fps", Some(0.0), Some(0.0), Some(0.0), Some(0.0), Some(101421), "FPS Mining. Res 0. Inst 0. Win 0. Expl 0. ~101,421 aUEC/SCU (DataHub snapshot).", "ferron"),
    ore("aslarite", "Aslarite", &["asla"], "common", "low", Stability::Stable, None, "ship", Some(0.5), Some(700.0), Some(0.6), Some(240.0), Some(5095), "Ship Mining. Res 0.5. Inst 700. Win 0.6. Expl 240. ~5,095 aUEC/SCU (DataHub snapshot).", "cormack"),
    ore("beryl", "Beryl", &[], "uncommon", "mid", Stability::Stable, None, "ship", Some(0.65), Some(350.0), Some(1.5), Some(20.0), Some(19887), "Ship Mining. Res 0.65. Inst 350. Win 1.5. Expl 20. ~19,887 aUEC/SCU (DataHub snapshot).", "ferron"),
    ore("bexalite", "Bexalite", &["bex"], "rare", "high", Stability::Stable, None, "ship", Some(0.6), Some(600.0), Some(0.4), Some(100.0), Some(28907), "Ship Mining. Res 0.6. Inst 600. Win 0.4. Expl 100. ~28,907 aUEC/SCU (DataHub snapshot).", "ferron"),
    ore("borase", "Borase", &[], "rare", "high", Stability::Stable, None, "ship", Some(0.3), Some(40.0), Some(0.5), Some(120.0), Some(27376), "Ship Mining. Res 0.3. Inst 40. Win 0.5. Expl 120. ~27,376 aUEC/SCU (DataHub snapshot).", "ferron"),
    ore("carinite", "Carinite", &[], "uncommon", "low", Stability::Stable, None, "fps", Some(0.5), Some(300.0), Some(10.0), Some(0.5), None, "FPS Mining. Res 0.5. Inst 300. Win 10. Expl 0.5.", "cormack"),
    ore("carinite-pure", "Carinite Pure", &[], "uncommon", "low", Stability::Stable, None, "fps", Some(0.5), Some(300.0), Some(10.0), Some(0.5), None, "FPS Mining. Res 0.5. Inst 300. Win 10. Expl 0.5.", "cormack"),
    ore("copper", "Copper", &["cu"], "common", "low", Stability::Stable, None, "ship", Some(-0.7), Some(50.0), Some(-0.9), Some(-20.0), Some(3733), "Ship Mining. Res -0.7. Inst 50. Win -0.9. Expl -20. ~3,733 aUEC/SCU (DataHub snapshot).", "cormack"),
    ore("corundum", "Corundum", &["coru"], "common", "low", Stability::Stable, None, "ship", Some(0.1), Some(50.0), Some(0.5), Some(-36.0), Some(3662), "Ship Mining. Res 0.1. Inst 50. Win 0.5. Expl -36. ~3,662 aUEC/SCU (DataHub snapshot).", "cormack"),
    ore("diamond", "Diamond", &[], "uncommon", "mid", Stability::Stable, None, "ship", Some(-0.07), Some(0.063), Some(0.25), Some(8.0), Some(7488), "Ship Mining. Res -0.07. Inst 0.063. Win 0.25. Expl 8. ~7,488 aUEC/SCU (DataHub snapshot).", "cormack"),
    ore("dolivine", "Dolivine", &[], "epic", "premium", Stability::Stable, None, "fps", Some(0.1), Some(0.0), Some(0.0), Some(0.0), Some(146082), "FPS Mining. Res 0.1. Inst 0. Win 0. Expl 0. ~146,082 aUEC/SCU (DataHub snapshot).", "ferron"),
    ore("flowstone", "Flowstone", &[], "rare", "high", Stability::Stable, None, "fps", Some(-1.0), Some(0.0), Some(0.0), Some(-1000.0), Some(98750), "FPS Mining. Res -1. Inst 0. Win 0. Expl -1000. ~98,750 aUEC/SCU (DataHub snapshot).", "ferron"),
    ore("gold", "Gold", &["au"], "rare", "high", Stability::Stable, None, "ship", Some(0.5), Some(550.0), Some(2.1), Some(100.0), Some(29808), "Ship Mining. Res 0.5. Inst 550. Win 2.1. Expl 100. ~29,808 aUEC/SCU (DataHub snapshot).", "ferron"),
    ore("hadanite", "Hadanite", &["hada"], "legendary", "premium", Stability::Stable, None, "fps", Some(0.0), Some(200.0), Some(0.0), Some(1.0), Some(545419), "FPS Mining. Res 0. Inst 200. Win 0. Expl 1. ~545,419 aUEC/SCU (DataHub snapshot).", "ferron"),
    ore("hephaestanite", "Hephaestanite", &["heph", "hepha"], "common", "low", Stability::Stable, None, "ship", Some(-0.3), Some(400.0), Some(0.5), Some(120.0), Some(4655), "Ship Mining. Res -0.3. Inst 400. Win 0.5. Expl 120. ~4,655 aUEC/SCU (DataHub snapshot).", "cormack"),
    ore("ice", "Ice", &[], "common", "low", Stability::Stable, None, "ship", Some(-0.5), Some(0.0), Some(0.5), Some(-20.0), None, "Ship Mining. Res -0.5. Inst 0. Win 0.5. Expl -20.", "cormack"),
    ore("iron", "Iron", &["fe"], "common", "low", Stability::Stable, None, "ship", Some(-0.4), Some(50.0), Some(-0.9), Some(20.0), Some(3346), "Ship Mining. Res -0.4. Inst 50. Win -0.9. Expl 20. ~3,346 aUEC/SCU (DataHub snapshot).", "cormack"),
    ore("jaclium", "Jaclium", &[], "uncommon", "low", Stability::Stable, None, "fps", Some(0.5), Some(100.0), Some(3.0), Some(1.0), None, "FPS Mining. Res 0.5. Inst 100. Win 3. Expl 1.", "cormack"),
    ore("janalite", "Janalite", &["jana"], "legendary", "premium", Stability::Stable, None, "fps", Some(0.3), Some(300.0), Some(10.0), Some(1.0), Some(4326260), "FPS Mining. Res 0.3. Inst 300. Win 10. Expl 1. ~4,326,260 aUEC/SCU (DataHub snapshot).", "ferron"),
    ore("laranite", "Laranite", &["lara"], "uncommon", "mid", Stability::Stable, None, "ship", Some(0.5), Some(400.0), Some(0.5), Some(200.0), Some(8667), "Ship Mining. Res 0.5. Inst 400. Win 0.5. Expl 200. ~8,667 aUEC/SCU (DataHub snapshot).", "cormack"),
    ore("lindinium", "Lindinium", &["lindi"], "epic", "high", Stability::Volatile, Some(45), "ship", Some(0.95), Some(1000.0), Some(0.23), Some(260.0), Some(46925), "Ship Mining. Res 0.95. Inst 1000. Win 0.23. Expl 260. ~46,925 aUEC/SCU (DataHub snapshot).", "ferron"),
    ore("ouratite", "Ouratite", &["oura"], "rare", "high", Stability::Stable, None, "ship", Some(0.6), Some(600.0), Some(0.6), Some(240.0), Some(38205), "Ship Mining. Res 0.6. Inst 600. Win 0.6. Expl 240. ~38,205 aUEC/SCU (DataHub snapshot).", "ferron"),
    ore("quantainium", "Quantainium", &["quantanium", "quanta", "q", "qt"], "legendary", "premium", Stability::Critical, Some(20), "ship", Some(0.95), Some(1000.0), Some(2.3), Some(260.0), Some(151782), "Ship Mining. Res 0.95. Inst 1000. Win 2.3. Expl 260. ~151,782 aUEC/SCU (DataHub snapshot). Sours if left raw — refine ASAP.", "dinyx"),
    ore("quartz", "Quartz", &[], "common", "low", Stability::Stable, None, "ship", Some(-0.7), Some(50.0), Some(0.5), Some(-20.0), Some(4343), "Ship Mining. Res -0.7. Inst 50. Win 0.5. Expl -20. ~4,343 aUEC/SCU (DataHub snapshot).", "cormack"),
    ore("riccite", "Riccite", &["ricc"], "epic", "high", Stability::Volatile, Some(60), "ship", Some(0.95), Some(850.0), Some(2.3), Some(260.0), Some(68973), "Ship Mining. Res 0.95. Inst 850. Win 2.3. Expl 260. ~68,973 aUEC/SCU (DataHub snapshot).", "ferron"),
    ore("sadaryx", "Sadaryx", &[], "legendary", "premium", Stability::Stable, None, "fps", Some(0.0), Some(200.0), Some(0.0), Some(1.0), Some(500000), "FPS Mining. Res 0. Inst 200. Win 0. Expl 1. ~500,000 aUEC/SCU (DataHub snapshot).", "ferron"),
    ore("saldynium", "Saldynium", &[], "uncommon", "low", Stability::Stable, None, "fps", Some(0.0), Some(100.0), Some(5.0), Some(1.0), None, "FPS Mining. Res 0. Inst 100. Win 5. Expl 1.", "cormack"),
    ore("savrilium", "Savrilium", &["savril"], "legendary", "premium", Stability::Volatile, Some(45), "ship", Some(0.95), Some(1000.0), Some(2.3), Some(260.0), Some(126429), "Ship Mining. Res 0.95. Inst 1000. Win 2.3. Expl 260. ~126,429 aUEC/SCU (DataHub snapshot).", "ferron"),
    ore("silicon", "Silicon", &["si"], "common", "low", Stability::Stable, None, "ship", Some(-0.2), Some(50.0), Some(0.5), Some(80.0), Some(2431), "Ship Mining. Res -0.2. Inst 50. Win 0.5. Expl 80. ~2,431 aUEC/SCU (DataHub snapshot).", "cormack"),
    ore("stileron", "Stileron", &["stil"], "legendary", "premium", Stability::Volatile, Some(60), "ship", Some(0.6), Some(870.0), Some(0.6), Some(260.0), Some(136581), "Ship Mining. Res 0.6. Inst 870. Win 0.6. Expl 260. ~136,581 aUEC/SCU (DataHub snapshot).", "ferron"),
    ore("taranite", "Taranite", &["tara"], "rare", "high", Stability::Stable, None, "ship", Some(0.5), Some(700.0), Some(0.6), Some(240.0), Some(25854), "Ship Mining. Res 0.5. Inst 700. Win 0.6. Expl 240. ~25,854 aUEC/SCU (DataHub snapshot).", "ferron"),
    ore("tin", "Tin", &["sn"], "common", "low", Stability::Stable, None, "ship", Some(-0.2), Some(0.0), Some(0.5), Some(-36.0), Some(3954), "Ship Mining. Res -0.2. Inst 0. Win 0.5. Expl -36. ~3,954 aUEC/SCU (DataHub snapshot).", "cormack"),
    ore("titanium", "Titanium", &["ti"], "uncommon", "mid", Stability::Stable, None, "ship", Some(0.1), Some(0.0), Some(-0.7), Some(20.0), Some(8023), "Ship Mining. Res 0.1. Inst 0. Win -0.7. Expl 20. ~8,023 aUEC/SCU (DataHub snapshot).", "cormack"),
    ore("torite", "Torite", &[], "uncommon", "mid", Stability::Stable, None, "ship", Some(0.25), Some(550.0), Some(2.1), Some(100.0), Some(7583), "Ship Mining. Res 0.25. Inst 550. Win 2.1. Expl 100. ~7,583 aUEC/SCU (DataHub snapshot).", "cormack"),
    ore("tungsten", "Tungsten", &["w"], "uncommon", "mid", Stability::Stable, None, "ship", Some(-0.4), Some(0.0), Some(-0.7), Some(80.0), Some(10222), "Ship Mining. Res -0.4. Inst 0. Win -0.7. Expl 80. ~10,222 aUEC/SCU (DataHub snapshot).", "cormack"),
    ore("vlklimpet", "Vlklimpet", &[], "uncommon", "mid", Stability::Stable, None, "fps", Some(0.5), Some(350.0), Some(2.0), Some(4.0), Some(9657), "FPS Mining. Res 0.5. Inst 350. Win 2. Expl 4. ~9,657 aUEC/SCU (DataHub snapshot).", "cormack"),
];

pub const REFINE_METHODS: &[RefineMethod] = &[
    RefineMethod {
        id: "dinyx",
        name: "Dinyx Solventation",
        aliases: &["din", "solventation"],
        yield_rate: 0.45,
        time_mult: 1.6,
        cost_mult: 0.7,
        notes: "~45% all ores (method rate).",
    },
    RefineMethod {
        id: "thermonatic",
        name: "Thermonatic Deposition",
        aliases: &["thermo", "thermonatic", "deposition"],
        yield_rate: 0.4,
        time_mult: 1.25,
        cost_mult: 0.85,
        notes: "Method rate; all ores.",
    },
    RefineMethod {
        id: "ferron",
        name: "Ferron Exchange",
        aliases: &["fx", "exchange"],
        yield_rate: 0.42,
        time_mult: 1.15,
        cost_mult: 1.0,
        notes: "Method rate; all ores.",
    },
    RefineMethod {
        id: "electrostarolysis",
        name: "Electrostarolysis",
        aliases: &["electro", "starolysis"],
        yield_rate: 0.38,
        time_mult: 1.0,
        cost_mult: 1.05,
        notes: "Method rate; all ores.",
    },
    RefineMethod {
        id: "cormack",
        name: "Cormack Method",
        aliases: &["corm"],
        yield_rate: 0.3,
        time_mult: 0.65,
        cost_mult: 1.0,
        notes: "Faster / lower yield band. Method rate; all ores.",
    },
    RefineMethod {
        id: "pyrometric",
        name: "Pyrometric Chromalysis",
        aliases: &["pyro", "chromalysis"],
        yield_rate: 0.43,
        time_mult: 1.45,
        cost_mult: 1.35,
        notes: "Method rate; all ores.",
    },
];

fn norm(s: &str) -> String {
    s.trim().to_ascii_lowercase().replace(['_', ' '], "-")
}

pub fn find_ore(query: &str) -> Option<&'static OreSpec> {
    let q = norm(query);
    if q.is_empty() {
        return None;
    }
    ORES.iter().find(|o| {
        o.id == q
            || norm(o.name) == q
            || o.aliases.iter().any(|a| norm(a) == q)
            || o.name.to_ascii_lowercase().starts_with(&q)
            || o.id.starts_with(&q)
    })
}

pub fn find_method(query: &str) -> Option<&'static RefineMethod> {
    let q = norm(query);
    if q.is_empty() {
        return None;
    }
    REFINE_METHODS.iter().find(|m| {
        m.id == q || norm(m.name) == q || m.aliases.iter().any(|a| norm(a) == q) || m.id.starts_with(&q)
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn has_full_38_ore_seed_with_metadata() {
        assert_eq!(ORES.len(), 38);
        let q = find_ore("quantanium").unwrap();
        assert_eq!(q.id, "quantainium");
        assert_eq!(q.stability, Stability::Critical);
        assert_eq!(q.mode, "ship");
        assert_eq!(q.value_scu_approx, Some(151782));
        let j = find_ore("jana").unwrap();
        assert_eq!(j.id, "janalite");
        assert_eq!(j.mode, "fps");
        let l = find_ore("lindi").unwrap();
        assert_eq!(l.stability, Stability::Volatile);
        assert_eq!(l.refine_within_min, Some(45));
    }

    #[test]
    fn finds_dinyx_with_multipliers() {
        let m = find_method("din").unwrap();
        assert_eq!(m.id, "dinyx");
        assert!((m.time_mult - 1.6).abs() < 1e-6);
        assert!((m.cost_mult - 0.7).abs() < 1e-6);
        assert!(!m.notes.is_empty());
    }
}
