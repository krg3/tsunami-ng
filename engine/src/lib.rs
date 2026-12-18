//! The tsunami-ng transfer engine: files sent over UDP at the speed the path allows, with
//! control messages over TCP. Everything on the wire after the handshake is encrypted and
//! authenticated with keys from an X25519 exchange mixed with the passphrase.
//!
//! The sender (`tsunamid`) blasts numbered blocks over UDP at a paced rate. The receiver
//! (`tsunami`) writes them where they belong, and over TCP reports what it received, what
//! is missing, and how much was lost, from which the sender sets its rate.

pub mod crypto;
pub mod frame;
pub mod msg;
pub mod net;
pub mod ranges;
pub mod sys;

/// The TCP port a server listens on unless told otherwise.
pub const DEFAULT_PORT: u16 = 46224;
/// The most file data in one UDP packet. With the header and tag a packet is then 1440
/// bytes, which fits a 1500-byte path over IPv4 or IPv6. Paths through tunnels (WireGuard,
/// IPsec, PPPoE) carry less, so each session probes the path and may use smaller blocks.
pub const BLOCK_SIZE: usize = 1400;
/// The least file data in one packet: a 576-byte packet, which every IPv4 path carries.
pub const MIN_BLOCK_SIZE: usize = 576 - 28 - HEADER_LEN - TAG_LEN;
/// The cleartext header before each packet's encrypted data; it is authenticated too.
pub const HEADER_LEN: usize = 24;
/// The authentication tag after each packet's encrypted data.
pub const TAG_LEN: usize = 16;
/// The largest block size a receiver accepts from a server.
pub const MAX_BLOCK_SIZE: usize = 16384;

/// Packet kinds, the first header byte.
pub const KIND_DATA: u8 = 1;
pub const KIND_PUNCH: u8 = 2;

/// How often both sides send a packet that only keeps the UDP path open. Firewalls and NAT
/// forget a quiet path after as little as 30 seconds, and some count outgoing packets only.
pub const KEEP_OPEN: std::time::Duration = std::time::Duration::from_secs(10);

/// A packet that says nothing, to open the sending side's own firewall or NAT to what comes
/// back from the same address. It carries no proof, so whoever receives it ignores it.
pub fn opener() -> [u8; HEADER_LEN] {
    let mut packet = [0u8; HEADER_LEN];
    Header { kind: KIND_PUNCH, file: 0, seq: 0, block: 0 }.write(&mut packet);
    packet
}
pub const KIND_PROBE: u8 = 3;

/// Lines for the file managers, which read them from the receiver's standard error.
pub const PROGRESS_MARKER: &str = "TSUNAMI-NG-PROGRESS";
pub const BATCH_MARKER: &str = "TSUNAMI-NG-BATCH";
pub const SAVED_MARKER: &str = "TSUNAMI-NG-SAVED";
pub const RESUMED_MARKER: &str = "TSUNAMI-NG-RESUMED";

pub const VERSION: &str = env!("CARGO_PKG_VERSION");

/// A packet header: kind, flags (none yet), two reserved bytes, the file's number in the
/// session, the packet's sequence number in the session, and the block number.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Header {
    pub kind: u8,
    pub file: u32,
    pub seq: u64,
    pub block: u64,
}

impl Header {
    pub fn write(&self, out: &mut [u8]) {
        out[0] = self.kind;
        out[1..4].fill(0);
        out[4..8].copy_from_slice(&self.file.to_be_bytes());
        out[8..16].copy_from_slice(&self.seq.to_be_bytes());
        out[16..24].copy_from_slice(&self.block.to_be_bytes());
    }

    pub fn read(packet: &[u8]) -> Option<Header> {
        if packet.len() < HEADER_LEN + TAG_LEN || packet[1..4] != [0, 0, 0] {
            return None;
        }
        Some(Header {
            kind: packet[0],
            file: u32::from_be_bytes(packet[4..8].try_into().unwrap()),
            seq: u64::from_be_bytes(packet[8..16].try_into().unwrap()),
            block: u64::from_be_bytes(packet[16..24].try_into().unwrap()),
        })
    }
}

/// The UDP payload sizes the sender probes the path with, largest first: the full packet,
/// then what fits common links and tunnels (each an MTU less 28 bytes of IPv4 and UDP
/// headers, or 48 for IPv6), down to the smallest packet there is.
pub fn probe_sizes() -> Vec<usize> {
    let full = HEADER_LEN + BLOCK_SIZE + TAG_LEN;
    let mut sizes = vec![full];
    for mtu in [1500usize, 1492, 1480, 1460, 1440, 1420, 1400, 1380, 1360, 1340, 1300, 1280, 1240, 1200, 1100, 1000, 576] {
        for overhead in [28, 48] {
            let size = mtu - overhead;
            if size < full && size >= HEADER_LEN + MIN_BLOCK_SIZE + TAG_LEN && !sizes.contains(&size) {
                sizes.push(size);
            }
        }
    }
    sizes.sort_unstable_by(|a, b| b.cmp(a));
    sizes
}

/// The number of blocks of block_size a file of size bytes takes.
pub fn block_count(size: u64, block_size: usize) -> u64 {
    size.div_ceil(block_size as u64)
}

/// The length of block number block of a file of size bytes.
pub fn block_len(block: u64, size: u64, block_size: usize) -> usize {
    let start = block * block_size as u64;
    (size.saturating_sub(start)).min(block_size as u64) as usize
}

/// Text for a name that may not be UTF-8.
pub fn show(name: &[u8]) -> String {
    String::from_utf8_lossy(name).into_owned()
}

/// A size like 1.5 GiB.
pub fn human_size(bytes: f64) -> String {
    let units = ["B", "KiB", "MiB", "GiB", "TiB", "PiB"];
    let mut value = bytes;
    let mut unit = 0;
    while value >= 1024.0 && unit + 1 < units.len() {
        value /= 1024.0;
        unit += 1;
    }
    if unit == 0 {
        format!("{value:.0} B")
    } else {
        format!("{value:.1} {}", units[unit])
    }
}

/// A rate like 2.35 Gbit/s, from bytes per second.
pub fn human_rate(bytes_per_second: f64) -> String {
    let bits = bytes_per_second * 8.0;
    if bits >= 1e9 {
        format!("{:.2} Gbit/s", bits / 1e9)
    } else if bits >= 1e6 {
        format!("{:.1} Mbit/s", bits / 1e6)
    } else {
        format!("{:.0} kbit/s", bits / 1e3)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn probe_sizes_cover_common_paths() {
        let sizes = probe_sizes();
        assert_eq!(sizes[0], HEADER_LEN + BLOCK_SIZE + TAG_LEN);
        assert!(sizes.windows(2).all(|w| w[0] > w[1]), "largest first, no repeats");
        // WireGuard (MTU 1420) over IPv4 and IPv6, and the IPv6 minimum (1280).
        for size in [1392, 1372, 1232] {
            assert!(sizes.contains(&size), "{size}");
        }
        assert_eq!(*sizes.last().unwrap(), HEADER_LEN + MIN_BLOCK_SIZE + TAG_LEN);
    }

    #[test]
    fn header_round_trip() {
        let header = Header { kind: KIND_DATA, file: 7, seq: 1 << 40, block: 123_456_789 };
        let mut packet = [0u8; HEADER_LEN + TAG_LEN];
        header.write(&mut packet);
        assert_eq!(Header::read(&packet), Some(header));
        assert_eq!(Header::read(&packet[..HEADER_LEN]), None);
    }

    #[test]
    fn blocks() {
        assert_eq!(block_count(0, 1400), 0);
        assert_eq!(block_count(1400, 1400), 1);
        assert_eq!(block_count(1401, 1400), 2);
        assert_eq!(block_len(1, 1401, 1400), 1);
        assert_eq!(block_len(0, 1401, 1400), 1400);
    }
}
