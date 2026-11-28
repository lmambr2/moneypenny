// Copyright (c) 2026 Lane Ambrose
// SPDX-License-Identifier: MIT

//! Seed catalog + work-order helpers (rewrite Phase 8).
//! HTTP clients only — no HTML scrapers. Live UEX/sc-craft/sc-trade stay optional.

pub mod boxes;
pub mod catalog;
pub mod clients;
pub mod hangar;
pub mod live;
pub mod orders;
pub mod prefer;
pub mod sc_wiki;

pub use boxes::{calculate_boxes, largest_crate_that_fits, BoxBreakdown, STANDARD_CRATE_SCU};
pub use catalog::{
    find_method, find_ore, OreSpec, RefineMethod, Stability, CATALOG_AS_OF, CATALOG_DISCLAIMER,
    CATALOG_SOURCES, ORES, REFINE_METHODS,
};
pub use clients::{clients, score_blueprint_match, EconomyClients};
pub use hangar::{
    clean_ship_name, fuzzy_best_ship_match, generate_ship_list_markdown, parse_ship_list_markdown,
    ShipListEntry, ShipListExportRow, SEED_SHIP_NAMES,
};
pub use live::{craft_bom_lines, handle_craft, handle_econ_live, handle_trade};
pub use orders::{
    format_mine, format_refine, handle_econ, handle_mine, handle_refine, parse_economy_args,
    parse_workorder_args, WorkOrderArgs, WorkOrderSub,
};
pub use prefer::{prefer_snapshot, PricePick};
pub use sc_wiki::{
    format_wiki_snippet, normalize_search_payload, ScWikiClient, ScWikiSearchHit,
    SC_WIKI_ATTRIBUTION,
};

pub const MAX_OPEN_WORK_ORDERS: u32 = 100;
