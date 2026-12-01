//! Packet types and framing — mirrors `teamspeak-js/src/transport/packet.ts`

#![allow(non_upper_case_globals)]

#[repr(u8)]
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PacketType {
    Voice = 0,
    VoiceWhisper = 1,
    Command = 2,
    CommandLow = 3,
    Ping = 4,
    Pong = 5,
    Ack = 6,
    AckLow = 7,
    Init1 = 8,
}

pub struct PacketFlags;

impl PacketFlags {
    pub const Fragmented: u8 = 0x10;
    pub const NewProtocol: u8 = 0x20;
    pub const Compressed: u8 = 0x40;
    pub const Unencrypted: u8 = 0x80;
}

#[derive(Debug, Clone)]
pub struct Packet {
    pub type_flagged: u8,
    pub id: u16,
    pub client_id: u16,
    pub generation_id: u32,
    pub data: Vec<u8>,
    pub received_at: std::time::Instant,
}

/// Convert the low 4-bit type nibble to a `PacketType`, returning `None` for
/// undefined values (`9..=15`) so malformed UDP packets cannot trigger UB.
pub fn try_packet_type_u8(raw: u8) -> Option<PacketType> {
    match raw & 0x0f {
        0 => Some(PacketType::Voice),
        1 => Some(PacketType::VoiceWhisper),
        2 => Some(PacketType::Command),
        3 => Some(PacketType::CommandLow),
        4 => Some(PacketType::Ping),
        5 => Some(PacketType::Pong),
        6 => Some(PacketType::Ack),
        7 => Some(PacketType::AckLow),
        8 => Some(PacketType::Init1),
        _ => None,
    }
}

pub fn try_packet_type(p: &Packet) -> Option<PacketType> {
    try_packet_type_u8(p.type_flagged)
}

/// Extract a validated `PacketType` (callers on untrusted wire data must check
/// `try_packet_type` / `try_packet_type_u8` first).
pub fn packet_type(p: &Packet) -> PacketType {
    try_packet_type(p).expect("packet_type called on invalid packet type nibble")
}

pub fn packet_flags(p: &Packet) -> u8 {
    p.type_flagged & 0xf0
}

pub fn is_unencrypted(p: &Packet) -> bool {
    packet_flags(p) & PacketFlags::Unencrypted != 0
}

pub fn build_c2s_header(p: &Packet) -> Vec<u8> {
    let mut header = vec![0u8; 5];
    header[..2].copy_from_slice(&p.id.to_be_bytes());
    header[2..4].copy_from_slice(&p.client_id.to_be_bytes());
    header[4] = p.type_flagged;
    header
}

pub fn parse_s2c_header(raw: &[u8]) -> (u16, u8) {
    let id = u16::from_be_bytes([raw[0], raw[1]]);
    let type_flagged = raw[2];
    (id, type_flagged)
}

#[allow(dead_code)]
pub fn parse_c2s_header(raw: &[u8]) -> (u16, u16, u8) {
    let id = u16::from_be_bytes([raw[0], raw[1]]);
    let client_id = u16::from_be_bytes([raw[2], raw[3]]);
    let type_flagged = raw[4];
    (id, client_id, type_flagged)
}
