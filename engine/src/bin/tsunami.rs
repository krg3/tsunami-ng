//! tsunami: receives files from a tsunamid over the tsunami-ng protocol, for the file
//! managers. Usage:
//!
//!   tsunami --list-files HOST PORT          NUL-separated names and sizes on stdout
//!   tsunami --probe HOST PORT               connect and authenticate, then exit
//!   tsunami --download-file HOST PORT REMOTE LOCAL
//!   tsunami --download-batch HOST PORT      files named on stdin, see run_batch
//!   tsunami --receive-batch HOST PORT       the same, each into place as for uploads
//!
//! The passphrase comes from TSUNAMI_NG_PASSPHRASE; TSUNAMI_NG_PROGRESS asks for progress
//! lines on stderr, and TSUNAMI_NG_PUNCH_HOST for a UDP hole punch to that host.

use std::ffi::OsString;
use std::fs::{File, OpenOptions};
use std::io::{self, BufRead, BufReader, Write};
use std::net::{SocketAddr, TcpStream, ToSocketAddrs, UdpSocket};
use std::os::unix::ffi::OsStringExt;
use std::os::unix::fs::{FileExt, OpenOptionsExt};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::mpsc::{self, Receiver, RecvTimeoutError, SyncSender, TryRecvError};
use std::sync::{Arc, Mutex};
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant};

use ring::rand::SystemRandom;
use tsunami_ng_engine::crypto::{Cipher, Hello, Keys, HELLO_LEN, PREFIX_PUNCH};
use tsunami_ng_engine::frame::{closed, read_frame, write_frame, FrameReceiver, FrameSender};
use tsunami_ng_engine::msg::Msg;
use tsunami_ng_engine::net::{self, RecvBatch};
use tsunami_ng_engine::ranges::{Bitmap, Written};
use tsunami_ng_engine::{
    block_count, block_len, human_rate, human_size, Header, BATCH_MARKER, DEFAULT_PORT, HEADER_LEN, KIND_DATA, KIND_PROBE,
    KEEP_OPEN, KIND_PUNCH, MAX_BLOCK_SIZE, MIN_BLOCK_SIZE, PROGRESS_MARKER, RESUMED_MARKER, SAVED_MARKER, TAG_LEN, VERSION,
    opener,
};

const FEEDBACK_EVERY: Duration = Duration::from_millis(20);
const PROGRESS_EVERY: Duration = Duration::from_millis(250);
const SAVED_EVERY: Duration = Duration::from_secs(2);
/// Give up when no packet arrives this long at the start, or later on.
const NO_DATA: Duration = Duration::from_secs(15);
const STALLED: Duration = Duration::from_secs(60);
/// Blocks this far behind the highest one seen may still be on their way.
const REORDER: u64 = 32;
/// The most missing ranges listed in one feedback message.
const MAX_RANGES: usize = 4096;
/// Writes of up to this many bytes of consecutive blocks.
const RUN_BYTES: usize = 1 << 20;

fn main() {
    let args: Vec<OsString> = std::env::args_os().collect();
    let mode = args.get(1).and_then(|a| a.to_str()).unwrap_or("");
    let expected = match mode {
        "--list-files" | "--probe" | "--download-batch" | "--receive-batch" => 4,
        "--download-file" => 6,
        "--version" => {
            println!("tsunami (tsunami-ng) {VERSION}");
            return;
        }
        _ => 0,
    };
    if expected == 0 || args.len() != expected {
        eprintln!(
            "Usage: tsunami --list-files|--probe|--download-batch|--receive-batch HOST PORT\n\
             \x20      tsunami --download-file HOST PORT REMOTE LOCAL\n\
             The passphrase comes from TSUNAMI_NG_PASSPHRASE."
        );
        std::process::exit(2);
    }
    let host = args[2].to_string_lossy().into_owned();
    let Some(port) = args[3].to_str().and_then(|p| p.parse::<u16>().ok()).filter(|p| *p > 0) else {
        eprintln!("The port must be a number from 1 to 65535");
        std::process::exit(2);
    };
    let code = match run(mode, &host, port, &args[4..]) {
        Ok(code) => code,
        Err(message) => {
            eprintln!("{message}");
            1
        }
    };
    std::process::exit(code);
}

fn run(mode: &str, host: &str, port: u16, rest: &[OsString]) -> Result<i32, String> {
    let secret = std::env::var_os("TSUNAMI_NG_PASSPHRASE").map(|s| s.into_vec()).unwrap_or_default();
    let set = |name: &str| std::env::var_os(name).filter(|v| !v.is_empty());
    let mut client = Client::connect(host, port, &secret)?;
    client.progress = set("TSUNAMI_NG_PROGRESS").is_some() && !matches!(mode, "--list-files" | "--probe");
    // For testing: drop this many packets in a million, or pass them through a simulated
    // link of this many megabits per second with a router queue that drops what overflows
    // ("100,10" alternates between two speeds, five seconds each).
    client.drop_ppm = std::env::var("TSUNAMI_NG_TEST_DROP").ok().and_then(|v| v.parse().ok()).unwrap_or(0);
    client.link_mbits = std::env::var("TSUNAMI_NG_TEST_LINK").ok().and_then(|v| {
        let (first, second) = v.split_once(',').unwrap_or((&v, &v));
        Some((first.parse().ok()?, second.parse().ok()?))
    });
    // Or lose everything for a while, again and again: "EVERY:FOR", both in milliseconds.
    client.outage = std::env::var("TSUNAMI_NG_TEST_OUTAGE").ok().and_then(|v| parse_outage(&v));
    let code = match mode {
        "--list-files" => {
            client.send(&Msg::List)?;
            let Msg::Listing { entries } = client.expect(Duration::from_secs(60))? else {
                return Err("The server answered the listing with something else".into());
            };
            let mut out = Vec::new();
            for (name, size) in entries {
                out.extend_from_slice(&name);
                out.push(0);
                out.extend_from_slice(size.to_string().as_bytes());
                out.push(0);
            }
            io::stdout().write_all(&out).and_then(|_| io::stdout().flush()).map_err(|e| e.to_string())?;
            0
        }
        "--probe" => 0,
        "--download-file" => {
            client.open_udp(set("TSUNAMI_NG_PUNCH_HOST").map(|h| h.to_string_lossy().into_owned()))?;
            let remote = rest[0].clone().into_vec();
            match client.receive(&remote, Path::new(&rest[1]), None, false) {
                Outcome::Done { details, .. } => {
                    println!("{details}");
                    0
                }
                Outcome::Refused(message) | Outcome::Failed(message) => {
                    eprintln!("{message}");
                    1
                }
            }
        }
        _ => {
            client.open_udp(set("TSUNAMI_NG_PUNCH_HOST").map(|h| h.to_string_lossy().into_owned()))?;
            run_batch(&mut client, mode == "--receive-batch")
        }
    };
    client.close();
    Ok(code)
}

enum Outcome {
    Done { details: String, size: u64 },
    /// Only this file failed; the session carries on.
    Refused(String),
    /// The session is over.
    Failed(String),
}

struct Client {
    stream: TcpStream,
    tx: FrameSender,
    control: Receiver<Result<Msg, io::Error>>,
    keys: Keys,
    block_size: usize,
    rtt: Duration,
    socket: Option<UdpSocket>,
    next_file: u32,
    progress: bool,
    drop_ppm: u32,
    link_mbits: Option<(f64, f64)>,
    outage: Option<(u128, u128)>,
}

impl Client {
    fn connect(host: &str, port: u16, secret: &[u8]) -> Result<Client, String> {
        let addresses: Vec<SocketAddr> = (host, port)
            .to_socket_addrs()
            .map_err(|e| format!("Could not resolve {host}: {e}"))?
            .collect();
        let mut last = format!("Could not resolve {host}");
        let mut stream = None;
        for address in addresses {
            match TcpStream::connect_timeout(&address, Duration::from_secs(10)) {
                Ok(s) => {
                    stream = Some(s);
                    break;
                }
                Err(e) => last = format!("Could not connect to {address}: {e}"),
            }
        }
        let stream = stream.ok_or(last)?;
        let _ = stream.set_nodelay(true);
        let _ = stream.set_read_timeout(Some(Duration::from_secs(20)));
        let lost = |e: io::Error| {
            if closed(&e) {
                "The server closed the connection during the handshake. It may be an older Tsunami \
                 server, or the passphrase may be wrong."
                    .to_string()
            } else {
                format!("Handshake with the server failed: {e}")
            }
        };
        let mut reader = stream.try_clone().map_err(|e| e.to_string())?;
        let mut writer = stream.try_clone().map_err(|e| e.to_string())?;
        let ours = Hello::new(&SystemRandom::new())?;
        let client_hello = ours.bytes.clone();
        let began = Instant::now();
        write_frame(&mut writer, &client_hello).map_err(lost)?;
        let server_hello = read_frame(&mut reader, HELLO_LEN).map_err(lost)?;
        let rtt = began.elapsed();
        let keys = ours.finish(&server_hello, secret, &client_hello, &server_hello)?;
        let mut tx = FrameSender::new(writer, &keys.client_stream);
        let mut rx = FrameReceiver::new(reader, &keys.server_stream);
        tx.send(&Msg::Confirm { proof: keys.client_proof() }).map_err(lost)?;
        let block_size = match rx.recv() {
            Ok(Msg::Welcome { proof, block_size }) if keys.check_server(&proof) => block_size as usize,
            Ok(Msg::Welcome { .. }) => return Err("The server could not prove it knows the passphrase".into()),
            Ok(other) => return Err(format!("Unexpected answer from the server: {other:?}")),
            Err(e) if closed(&e) || e.kind() == io::ErrorKind::InvalidData => {
                return Err("Authentication failed: the server refused the passphrase".into())
            }
            Err(e) => return Err(lost(e)),
        };
        if !(64..=MAX_BLOCK_SIZE).contains(&block_size) {
            return Err(format!("The server asked for an unusable block size of {block_size}"));
        }
        let _ = stream.set_read_timeout(None);
        let (forward, control) = mpsc::channel();
        thread::spawn(move || loop {
            let result = rx.recv();
            let stop = result.is_err();
            if forward.send(result).is_err() || stop {
                break;
            }
        });
        Ok(Client {
            stream,
            tx,
            control,
            keys,
            block_size,
            rtt,
            socket: None,
            next_file: 0,
            progress: false,
            drop_ppm: 0,
            link_mbits: None,
            outage: None,
        })
    }

    fn send(&mut self, msg: &Msg) -> Result<(), String> {
        self.tx.send(msg).map_err(|e| format!("Lost the connection to the server: {e}"))
    }

    /// The next message, which must arrive within timeout.
    fn expect(&mut self, timeout: Duration) -> Result<Msg, String> {
        match self.control.recv_timeout(timeout) {
            Ok(Ok(Msg::Fail { message })) => Err(format!("The server gave up: {message}")),
            Ok(Ok(msg)) => Ok(msg),
            Ok(Err(e)) if closed(&e) => Err("The server closed the connection".into()),
            Ok(Err(e)) => Err(format!("Lost the connection to the server: {e}")),
            Err(RecvTimeoutError::Timeout) => Err("The server stopped answering".into()),
            Err(RecvTimeoutError::Disconnected) => Err("The server closed the connection".into()),
        }
    }

    /// Open the UDP socket to receive on. If the server offers to wait for it, punch toward
    /// punch_host, where the server is: that opens a firewall or NAT on this side to it.
    fn open_udp(&mut self, punch_host: Option<String>) -> Result<(), String> {
        // Port 46224 or just above, which firewalls can be opened for.
        let socket = net::bind_udp_near(DEFAULT_PORT).map_err(|e| format!("Could not open a UDP socket: {e}"))?;
        net::set_buffers(&socket, 64 << 20, 1 << 20);
        let port = socket.local_addr().map_err(|e| e.to_string())?.port();
        let max_rate = std::env::var("TSUNAMI_NG_MAX_RATE")
            .ok()
            .and_then(|v| v.parse::<f64>().ok())
            .filter(|v| *v > 0.0)
            .map(|mbits| (mbits * 125_000.0) as u64)
            .unwrap_or(0);
        self.send(&Msg::Hello { udp_port: port, punch: punch_host.is_some(), max_rate })?;
        let Msg::Ready { punch_port } = self.expect(Duration::from_secs(30))? else {
            return Err("The server answered hello with something else".into());
        };
        let stop = Arc::new(AtomicBool::new(false));
        // The server probes the path while it waits for the punch; listen from now on.
        let largest = Arc::new(AtomicUsize::new(0));
        let listening = Arc::new(AtomicBool::new(true));
        let listener = {
            let socket = socket.try_clone().map_err(|e| e.to_string())?;
            let cipher = Cipher::new(&self.keys.data);
            let (largest, listening) = (Arc::clone(&largest), Arc::clone(&listening));
            thread::spawn(move || listen_for_probes(socket, cipher, largest, listening))
        };
        let mut puncher = None;
        if let (true, Some(host)) = (punch_port != 0, punch_host) {
            match (host.as_str(), punch_port).to_socket_addrs().map(|mut a| a.next()) {
                Ok(Some(address)) => {
                    let socket = socket.try_clone().map_err(|e| e.to_string())?;
                    let cipher = Cipher::new(&self.keys.punch);
                    let stop = Arc::clone(&stop);
                    puncher = Some(thread::spawn(move || punch(socket, cipher, address, stop)));
                }
                _ => eprintln!("Could not resolve {host} for UDP hole punching"),
            }
        }
        let result = self.expect(Duration::from_secs(30));
        stop.store(true, Ordering::Relaxed);
        if let Some(puncher) = puncher {
            let _ = puncher.join();
        }
        let outcome = result.and_then(|msg| match msg {
            Msg::PunchResult { text, probe } => Ok((text, probe as usize)),
            _ => Err("The server did not say where it sends UDP".into()),
        });
        // Probes go out just before the answer, but may arrive a little after it.
        let grace = Instant::now() + self.rtt.max(Duration::from_millis(300));
        while outcome.as_ref().is_ok_and(|(_, top)| largest.load(Ordering::Relaxed) < *top) && Instant::now() < grace {
            thread::sleep(Duration::from_millis(5));
        }
        listening.store(false, Ordering::Relaxed);
        let source = listener.join().ok().flatten();
        let (text, _) = outcome?;
        eprintln!("{text}");
        let largest = largest.load(Ordering::Relaxed);
        // None arrived: UDP may not get through at all, which the transfer will report;
        // if some does, the smallest blocks give it the best chance.
        let block_size = largest.saturating_sub(HEADER_LEN + TAG_LEN).clamp(MIN_BLOCK_SIZE, self.block_size);
        if block_size < self.block_size {
            eprintln!(
                "The path carries {}-byte UDP packets; receiving {block_size}-byte blocks",
                HEADER_LEN + block_size + TAG_LEN
            );
        }
        self.send(&Msg::Path { block_size: block_size as u32 })?;
        self.block_size = block_size;
        if let (true, Some(to)) = (punch_port != 0, source) {
            // For the rest of the session, data only comes in; see KEEP_OPEN.
            let socket = socket.try_clone().map_err(|e| e.to_string())?;
            thread::spawn(move || loop {
                thread::sleep(KEEP_OPEN);
                let _ = socket.send_to(&opener(), to);
            });
        }
        net::set_timeout(&socket, Duration::from_millis(5)).map_err(|e| e.to_string())?;
        self.socket = Some(socket);
        Ok(())
    }

    fn close(&mut self) {
        let _ = self.tx.send(&Msg::Bye);
        let _ = self.stream.shutdown(std::net::Shutdown::Write);
    }

    /// Receive remote into local, written in place and never through a link. resume is
    /// (bytes, size): keep that much of local if the file is still size bytes long.
    fn receive(&mut self, remote: &[u8], local: &Path, resume: Option<(u64, u64)>, report_saved: bool) -> Outcome {
        match self.receive_inner(remote, local, resume, report_saved) {
            Ok(outcome) => outcome,
            Err(message) => Outcome::Failed(message),
        }
    }

    fn receive_inner(&mut self, remote: &[u8], local: &Path, resume: Option<(u64, u64)>, report_saved: bool) -> Result<Outcome, String> {
        let file_id = self.next_file;
        self.next_file += 1;
        // A kept part counts only if it is a plain file at least as long as what was saved.
        let existing = match std::fs::symlink_metadata(local) {
            Ok(m) if m.file_type().is_file() => m.len(),
            Ok(_) => return Ok(Outcome::Refused(format!("{} is not a regular file", local.display()))),
            Err(e) if e.kind() == io::ErrorKind::NotFound => 0,
            Err(e) => return Ok(Outcome::Refused(format!("Could not check {}: {e}", local.display()))),
        };
        let (resume_offset, resume_size) = match resume {
            Some((bytes, size)) if bytes > 0 && bytes <= existing => (bytes, size),
            _ => (0, 0),
        };
        self.send(&Msg::Get { file: file_id, name: remote.to_vec(), resume_offset, resume_size })?;
        let (size, start_block) = loop {
            match self.expect(Duration::from_secs(120))? {
                Msg::FileInfo { file, size, start_block } if file == file_id => break (size, start_block),
                Msg::Refuse { file, message } if file == file_id => return Ok(Outcome::Refused(message)),
                Msg::Finished { .. } | Msg::EndOfData { .. } | Msg::Refuse { .. } => continue,
                other => return Err(format!("Unexpected answer from the server: {other:?}")),
            }
        };
        // Opened only now, so a refused file leaves nothing behind; packets wait meanwhile
        // in the socket's buffer.
        let file = match OpenOptions::new()
            .read(true)
            .write(true)
            .create(true)
            .custom_flags(libc::O_NOFOLLOW | libc::O_CLOEXEC)
            .open(local)
        {
            Ok(file) => file,
            Err(e) => {
                self.abort(file_id);
                return Ok(Outcome::Refused(format!("Could not open {}: {e}", local.display())));
            }
        };
        let blocks = block_count(size, self.block_size);
        let start = start_block.min(blocks);
        let start_offset = (start * self.block_size as u64).min(size);
        if start == 0 {
            if let Err(e) = file.set_len(0) {
                self.abort(file_id);
                return Ok(Outcome::Refused(format!("Could not write {}: {e}", local.display())));
            }
        } else {
            eprintln!("{RESUMED_MARKER} {start_offset}");
        }
        let writer = DiskWriter::start(file, start_offset, size, report_saved);
        let socket = self.socket.take().ok_or("No UDP socket")?;
        let result = self.blocks(&socket, &writer, file_id, size, start);
        self.socket = Some(socket);
        let finished = writer.finish();
        let stats = match result {
            Ok(stats) => stats,
            Err(outcome) => return Ok(outcome),
        };
        if let Err(e) = finished {
            return Ok(Outcome::Refused(format!("Could not write {}: {e}", local.display())));
        }
        if self.progress {
            eprintln!("{PROGRESS_MARKER} {size} {size}");
        }
        Ok(Outcome::Done { details: stats, size })
    }

    /// Ask the server to stop a file, and wait until it has.
    fn abort(&mut self, file_id: u32) {
        if self.send(&Msg::Abort { file: file_id }).is_ok() {
            self.wait_finished(file_id);
        }
    }

    fn wait_finished(&mut self, file_id: u32) -> Option<(u64, u64)> {
        let deadline = Instant::now() + Duration::from_secs(30);
        while let Some(left) = deadline.checked_duration_since(Instant::now()) {
            match self.expect(left) {
                Ok(Msg::Finished { file, packets, resent }) if file == file_id => return Some((packets, resent)),
                Ok(_) => continue,
                Err(_) => return None,
            }
        }
        None
    }

    /// Take a file's packets until every block is in; returns a summary of the transfer.
    fn blocks(&mut self, socket: &UdpSocket, writer: &DiskWriter, file_id: u32, size: u64, start: u64) -> Result<String, Outcome> {
        let block_size = self.block_size;
        let blocks = block_count(size, block_size);
        let cipher = Cipher::new(&self.keys.data);
        let mut have = Bitmap::new(blocks);
        have.set_prefix(start);
        let mut batch = RecvBatch::new(64, HEADER_LEN + block_size + TAG_LEN + 64);
        let mut run = Run::new(block_size);
        let mut nack = Nack::new(start, self.rtt, block_size);
        let mut highest: Option<u64> = None;
        let mut end_seen = false;
        let began = Instant::now();
        let mut last_packet = began;
        let mut any = false;
        let mut last_feedback = began;
        let mut last_progress = began;
        // Bytes that arrived since the last feedback.
        let mut bytes = 0u64;
        // Loss, from the session sequence number each packet carries: of the numbers sent
        // after the highest seen at the last feedback (seq_base), how many arrived. Unlike
        // gaps in block numbers this counts resends too, and as soon as they are lost.
        let (mut seq_base, mut seq_high, mut seq_arrived): (Option<u64>, u64, u64) = (None, 0, 0);
        let mut forged = 0u64;
        let mut random = Random::new();
        let mut link = self.link_mbits.map(Link::new);
        let fail = |client: &mut Client, message: String| -> Outcome {
            client.abort(file_id);
            Outcome::Failed(message)
        };
        while !have.complete() {
            loop {
                match self.control.try_recv() {
                    Ok(Ok(Msg::EndOfData { file })) if file == file_id => end_seen = true,
                    Ok(Ok(Msg::Refuse { file, message })) if file == file_id => return Err(Outcome::Refused(message)),
                    Ok(Ok(Msg::Fail { message })) => return Err(Outcome::Failed(format!("The server gave up: {message}"))),
                    Ok(Ok(_)) => {}
                    Ok(Err(e)) => return Err(Outcome::Failed(format!("Lost the connection to the server: {e}"))),
                    Err(TryRecvError::Empty) => break,
                    Err(TryRecvError::Disconnected) => return Err(Outcome::Failed("The server closed the connection".into())),
                }
            }
            if let Some(error) = writer.error() {
                self.abort(file_id);
                return Err(Outcome::Refused(format!("Could not write the file: {error}")));
            }
            let count = match batch.recv(socket) {
                Ok(count) => count,
                Err(e) => return Err(fail(self, format!("Could not receive UDP: {e}"))),
            };
            for index in 0..count {
                let packet = batch.packet(index);
                if self.outage.is_some_and(|(every, lasts)| {
                    let at = began.elapsed().as_millis();
                    at >= every && at % every < lasts
                }) {
                    continue;
                }
                if self.drop_ppm > 0 && random.below(1_000_000) < self.drop_ppm {
                    continue;
                }
                if let Some(link) = &mut link {
                    if !link.admit(packet.len()) {
                        continue;
                    }
                }
                let Some(header) = Header::read(packet) else { continue };
                if header.kind != KIND_DATA || header.file != file_id || header.block >= blocks {
                    continue;
                }
                let length = block_len(header.block, size, block_size);
                if packet.len() != HEADER_LEN + length + TAG_LEN {
                    continue;
                }
                if seq_base.is_some_and(|base| header.seq > base) {
                    seq_arrived += 1;
                }
                if have.get(header.block) {
                    bytes += packet.len() as u64;
                    // Its number counts too, or loss among repeated blocks would go unseen.
                    let (head, body) = packet.split_at_mut(HEADER_LEN);
                    if header.seq > seq_high && cipher.open(file_id, header.seq, head, body).is_some() {
                        seq_high = header.seq;
                    }
                    continue;
                }
                let (head, body) = packet.split_at_mut(HEADER_LEN);
                let Some(plain) = cipher.open(file_id, header.seq, head, body) else {
                    forged += 1;
                    continue;
                };
                if seq_base.is_none() {
                    // The first packet of this file; earlier numbers went to other files.
                    seq_base = Some(header.seq - 1);
                    seq_arrived = 1;
                }
                // Only authentic numbers move the mark, so forged packets cannot fake loss.
                seq_high = seq_high.max(header.seq);
                have.set(header.block);
                run.push(header.block, plain, writer);
                bytes += (HEADER_LEN + length + TAG_LEN) as u64;
                any = true;
                highest = Some(highest.map_or(header.block, |h| h.max(header.block)));
            }
            let now = Instant::now();
            if count > 0 && any {
                last_packet = now;
            }
            if have.complete() {
                break;
            }
            if now - last_feedback >= FEEDBACK_EVERY {
                run.flush(writer);
                let limit = if end_seen { blocks } else { highest.map_or(start, |h| (h + 1).saturating_sub(REORDER)) };
                let interval = now - last_feedback;
                let mut ranges = Vec::new();
                nack.collect(&have, limit, bytes, interval, now, &mut ranges);
                let lost = seq_base.map_or(0, |base| seq_high.saturating_sub(base).saturating_sub(seq_arrived));
                let arrived = seq_arrived;
                if seq_base.is_some() {
                    (seq_base, seq_arrived) = (Some(seq_high), 0);
                }
                let feedback = Msg::Feedback {
                    file: file_id,
                    interval_us: interval.as_micros().min(u32::MAX as u128) as u32,
                    received_bytes: bytes,
                    arrived: arrived.min(u32::MAX as u64) as u32,
                    lost: lost.min(u32::MAX as u64) as u32,
                    have: have.count(),
                    ranges,
                };
                if let Err(e) = self.send(&feedback) {
                    return Err(Outcome::Failed(e));
                }
                bytes = 0;
                last_feedback = now;
            }
            if self.progress && now - last_progress >= PROGRESS_EVERY {
                let done = (have.count() * block_size as u64).min(size);
                eprintln!("{PROGRESS_MARKER} {done} {size}");
                last_progress = now;
            }
            if !any && now - began > NO_DATA {
                return Err(fail(self, "No Tsunami UDP packets received from the server. A firewall or NAT \
                                       may be blocking UDP to this machine."
                    .into()));
            }
            if any && now - last_packet > STALLED {
                return Err(fail(self, format!("No data from the server for {} seconds", STALLED.as_secs())));
            }
        }
        run.flush(writer);
        if let Err(e) = self.send(&Msg::Complete { file: file_id }) {
            return Err(Outcome::Failed(e));
        }
        let (_, resent) = self.wait_finished(file_id).unwrap_or((0, 0));
        let elapsed = began.elapsed().as_secs_f64().max(1e-6);
        let received = size - (start * block_size as u64).min(size);
        let mut details = format!(
            "Received {} in {:.1} s ({})",
            human_size(received as f64),
            elapsed,
            human_rate(received as f64 / elapsed)
        );
        let fresh = blocks - start;
        if resent > 0 && fresh > 0 {
            details += &format!(", {:.1}% resent", resent as f64 * 100.0 / fresh as f64);
        }
        if forged > 0 {
            details += &format!(", {forged} forged packets dropped");
        }
        Ok(details)
    }
}

/// Note the largest authentic path probe that arrives, until told to stop. Returns where
/// they came from.
fn listen_for_probes(socket: UdpSocket, cipher: Cipher, largest: Arc<AtomicUsize>, listening: Arc<AtomicBool>) -> Option<SocketAddr> {
    let _ = net::set_timeout(&socket, Duration::from_millis(5));
    let mut buffer = vec![0u8; HEADER_LEN + MAX_BLOCK_SIZE + TAG_LEN];
    let mut source = None;
    while listening.load(Ordering::Relaxed) {
        let Ok((length, from)) = socket.recv_from(&mut buffer) else { continue };
        let packet = &mut buffer[..length];
        let Some(header) = Header::read(packet) else { continue };
        if header.kind != KIND_PROBE || header.file != 0 || header.block != length as u64 {
            continue;
        }
        let (head, body) = packet.split_at_mut(HEADER_LEN);
        if cipher.open(0, header.seq, head, body).is_some() {
            largest.fetch_max(length, Ordering::Relaxed);
            source = Some(from);
        }
    }
    source
}

/// Send authenticated punch packets toward the server until told to stop, so a firewall or
/// NAT in front of this machine lets the server's packets back in.
fn punch(socket: UdpSocket, cipher: Cipher, to: SocketAddr, stop: Arc<AtomicBool>) {
    let to = net::reachable(&socket, to);
    let deadline = Instant::now() + Duration::from_secs(5);
    let mut counter = 0u64;
    while !stop.load(Ordering::Relaxed) && Instant::now() < deadline {
        let mut packet = vec![0u8; HEADER_LEN];
        Header { kind: KIND_PUNCH, file: 0, seq: counter, block: 0 }.write(&mut packet);
        let mut body = b"punch".to_vec();
        let tag = cipher.seal(PREFIX_PUNCH, counter, &packet, &mut body);
        packet.extend_from_slice(&body);
        packet.extend_from_slice(&tag);
        let _ = socket.send_to(&packet, to);
        counter += 1;
        thread::sleep(Duration::from_millis(20));
    }
}

/// Decides which missing blocks to ask for. New gaps are asked for once as soon as they
/// are seen; then every so often a sweep asks again for everything still missing that
/// was asked for before the previous sweep, so nothing is asked for twice too soon.
struct Nack {
    /// Blocks below this were asked for at least once.
    frontier: u64,
    /// The sweep under way: from where, and up to where.
    sweep: Option<(u64, u64)>,
    /// What the next sweep covers, and when it may start.
    ripe: u64,
    next_sweep: Instant,
    rtt: Duration,
    /// Bytes per second arriving, smoothed, and the recent best, which fades slowly: how
    /// long resends take to come. The best counts, so that when a burst of resends is lost
    /// and nothing arrives, the wait for them does not grow as the measured rate falls.
    rate: f64,
    peak: f64,
    /// Since when nothing has arrived, if nothing has.
    idle_since: Option<Instant>,
    /// Blocks asked for since the last sweep began.
    asked: u64,
    /// Bytes each resent block takes on the wire.
    packet: f64,
}

impl Nack {
    fn new(start: u64, rtt: Duration, block_size: usize) -> Nack {
        Nack {
            frontier: start,
            sweep: None,
            ripe: start,
            next_sweep: Instant::now(),
            rtt: rtt.max(Duration::from_millis(2)),
            rate: 1e6,
            peak: 1e6,
            idle_since: None,
            asked: 0,
            packet: (HEADER_LEN + block_size + TAG_LEN) as f64,
        }
    }

    /// Add ranges to ask for to out.
    fn collect(&mut self, have: &Bitmap, limit: u64, bytes: u64, interval: Duration, now: Instant, out: &mut Vec<(u64, u32)>) {
        if interval.as_secs_f64() > 0.0 {
            let measured = bytes as f64 / interval.as_secs_f64();
            self.rate = (0.75 * self.rate + 0.25 * measured).max(125_000.0);
            self.peak = self.rate.max(self.peak * 0.995);
        }
        // Nothing arriving for a few round trips while blocks are missing: what was asked for
        // again was lost too, so ask for it all once more now rather than at the next sweep.
        if bytes > 0 {
            self.idle_since = None;
        } else if self.idle_since.is_none() {
            self.idle_since = Some(now);
        } else if self.idle_since.is_some_and(|since| now - since >= (self.rtt * 3).max(Duration::from_millis(300))) {
            self.idle_since = Some(now);
            if self.sweep.is_none() {
                self.next_sweep = now;
            }
        }
        if limit > self.frontier {
            let (reached, listed) = have.missing(self.frontier, limit, MAX_RANGES, out);
            self.frontier = reached;
            self.asked += listed;
        }
        if self.sweep.is_none() && now >= self.next_sweep {
            if self.ripe > have.lowest_missing() {
                self.sweep = Some((have.lowest_missing(), self.ripe));
            } else {
                // Nothing old enough to ask again; what was asked for until now will be.
                self.rearm(now);
            }
        }
        if let Some((from, to)) = self.sweep {
            let before = out.len();
            let (reached, _) = have.missing(from, to, MAX_RANGES, out);
            self.asked += out[before..].iter().map(|r| r.1 as u64).sum::<u64>();
            if reached >= to {
                self.sweep = None;
                self.rearm(now);
            } else {
                self.sweep = Some((reached, to));
            }
        }
    }

    /// The next sweep covers what was asked for until now, once the server has had time
    /// to send it all: a few round trips, plus the time the backlog takes at this rate.
    fn rearm(&mut self, now: Instant) {
        self.ripe = self.frontier;
        let backlog = Duration::from_secs_f64((self.asked as f64 * self.packet / self.peak).min(5.0));
        self.next_sweep = now + (self.rtt * 3).max(Duration::from_millis(60)) + backlog;
        self.asked = 0;
    }
}

/// Consecutive blocks gathered for one write.
struct Run {
    start: u64,
    count: u64,
    block_size: usize,
    buffer: Vec<u8>,
}

impl Run {
    fn new(block_size: usize) -> Run {
        Run { start: 0, count: 0, block_size, buffer: Vec::with_capacity(RUN_BYTES) }
    }

    fn push(&mut self, block: u64, data: &[u8], writer: &DiskWriter) {
        if self.count > 0 && (block != self.start + self.count || self.buffer.len() + data.len() > RUN_BYTES) {
            self.flush(writer);
        }
        if self.count == 0 {
            self.start = block;
        }
        self.buffer.extend_from_slice(data);
        self.count += 1;
    }

    fn flush(&mut self, writer: &DiskWriter) {
        if self.count == 0 {
            return;
        }
        let full = std::mem::replace(&mut self.buffer, writer.buffer());
        writer.write(self.start * self.block_size as u64, full);
        self.count = 0;
    }
}

enum DiskJob {
    Data(u64, Vec<u8>),
    Finish,
}

/// Writes runs of blocks on its own thread, so a slow disk does not hold up receiving.
/// Every SAVED_EVERY it syncs the file and, if asked, reports how much of it from the
/// start is safely written, which is what a later attempt can resume from.
struct DiskWriter {
    queue: SyncSender<DiskJob>,
    spare: Mutex<Receiver<Vec<u8>>>,
    error: Arc<Mutex<Option<String>>>,
    thread: Option<JoinHandle<io::Result<()>>>,
}

impl DiskWriter {
    fn start(file: File, start: u64, size: u64, report_saved: bool) -> DiskWriter {
        let (queue, jobs) = mpsc::sync_channel::<DiskJob>(64);
        let (give_back, spare) = mpsc::channel::<Vec<u8>>();
        let error = Arc::new(Mutex::new(None));
        let failed = Arc::clone(&error);
        let thread = thread::spawn(move || -> io::Result<()> {
            let mut written = Written::new(start);
            let mut saved = start;
            let mut last_sync = Instant::now();
            let mut broken: Option<io::Error> = None;
            loop {
                match jobs.recv_timeout(Duration::from_millis(500)) {
                    Ok(DiskJob::Data(offset, mut data)) => {
                        if broken.is_none() {
                            match file.write_all_at(&data, offset) {
                                Ok(()) => written.insert(offset, offset + data.len() as u64),
                                Err(e) => {
                                    *failed.lock().unwrap() = Some(e.to_string());
                                    broken = Some(e);
                                }
                            }
                        }
                        data.clear();
                        let _ = give_back.send(data);
                    }
                    Ok(DiskJob::Finish) => break,
                    Err(RecvTimeoutError::Timeout) => {}
                    Err(RecvTimeoutError::Disconnected) => break,
                }
                if report_saved && broken.is_none() && last_sync.elapsed() >= SAVED_EVERY {
                    let gapless = written.gapless();
                    if gapless > saved && file.sync_data().is_ok() {
                        eprintln!("{SAVED_MARKER} {gapless}");
                        saved = gapless;
                    }
                    last_sync = Instant::now();
                }
            }
            if let Some(e) = broken {
                return Err(e);
            }
            if written.gapless() >= size {
                file.set_len(size)?;
            }
            Ok(())
        });
        DiskWriter { queue, spare: Mutex::new(spare), error, thread: Some(thread) }
    }

    fn buffer(&self) -> Vec<u8> {
        self.spare.lock().unwrap().try_recv().unwrap_or_else(|_| Vec::with_capacity(RUN_BYTES))
    }

    fn write(&self, offset: u64, data: Vec<u8>) {
        let _ = self.queue.send(DiskJob::Data(offset, data));
    }

    fn error(&self) -> Option<String> {
        self.error.lock().unwrap().clone()
    }

    fn finish(mut self) -> io::Result<()> {
        let _ = self.queue.send(DiskJob::Finish);
        match self.thread.take().map(|t| t.join()) {
            Some(Ok(result)) => result,
            _ => Err(io::Error::other("the disk writer stopped")),
        }
    }
}

/// A simulated bottleneck for testing: a queue drained at a fixed rate, which drops
/// packets that do not fit, as a router does.
struct Link {
    rates: (f64, f64),
    queue: f64,
    began: Instant,
    at: Instant,
}

impl Link {
    fn new(mbits: (f64, f64)) -> Link {
        let now = Instant::now();
        Link { rates: (mbits.0 * 125_000.0, mbits.1 * 125_000.0), queue: 0.0, began: now, at: now }
    }

    fn admit(&mut self, bytes: usize) -> bool {
        let now = Instant::now();
        let rate = if (now - self.began).as_secs() / 5 % 2 == 0 { self.rates.0 } else { self.rates.1 };
        self.queue = (self.queue - (now - self.at).as_secs_f64() * rate).max(0.0);
        self.at = now;
        // A queue of 20 ms at the link rate, at least 64 KiB.
        if self.queue + bytes as f64 > (rate * 0.02).max(65536.0) {
            return false;
        }
        self.queue += bytes as f64;
        true
    }
}

/// "EVERY:FOR" in milliseconds, for the test option that simulates dropouts.
fn parse_outage(text: &str) -> Option<(u128, u128)> {
    let (every, lasts) = text.split_once(':')?;
    Some((every.parse().ok().filter(|n| *n > 0)?, lasts.parse().ok()?))
}

/// xorshift, for the test option that drops packets.
struct Random(u64);

impl Random {
    fn new() -> Random {
        let seed = Instant::now().elapsed().as_nanos() as u64 ^ std::process::id() as u64;
        Random(seed | 1)
    }

    fn below(&mut self, n: u32) -> u32 {
        self.0 ^= self.0 << 13;
        self.0 ^= self.0 >> 7;
        self.0 ^= self.0 << 17;
        (self.0 % n as u64) as u32
    }
}

/// Batch transfers for the file managers: after connecting once, read triples of
/// NUL-terminated fields from stdin (remote name, local name, and a resume request,
/// "BYTES:SIZE" or empty) and fetch each over the same session. Each file is reported on
/// stderr as BATCH_MARKER START, then DONE, REFUSED (this file failed; the next may
/// follow) or FAILED (the session is over), with its number counting from 0.
///
/// With install (uploads, run on the receiving side), each local name is the final
/// destination: it must not exist, missing folders are created, and the file arrives in
/// a partial file beside it, kept for resuming if the transfer stops, and is linked into
/// place once complete.
fn run_batch(client: &mut Client, install: bool) -> i32 {
    let mut input = BufReader::new(io::stdin().lock());
    let mut index = 0u32;
    loop {
        let remote = match read_field(&mut input) {
            Ok(Some(field)) => field,
            Ok(None) => return 0,
            Err(()) => {
                eprintln!("{BATCH_MARKER} FAILED {index}");
                return 1;
            }
        };
        let (Ok(Some(local)), Ok(Some(resume))) = (read_field(&mut input), read_field(&mut input)) else {
            eprintln!("{BATCH_MARKER} FAILED {index}");
            return 1;
        };
        if remote.is_empty() || local.is_empty() || remote.iter().any(|b| *b == b'\r' || *b == b'\n') {
            eprintln!("{BATCH_MARKER} FAILED {index}");
            return 1;
        }
        let resume = parse_resume(&resume);
        eprintln!("{BATCH_MARKER} START {index}");
        let destination = PathBuf::from(OsString::from_vec(local));
        let target = if install {
            match prepare_stage(&destination) {
                Ok(partial) => partial,
                Err(message) => {
                    eprintln!("{message}");
                    eprintln!("{BATCH_MARKER} REFUSED {index}");
                    index += 1;
                    continue;
                }
            }
        } else {
            destination.clone()
        };
        match client.receive(&remote, &target, resume, true) {
            Outcome::Done { details, size } => {
                if install {
                    if let Err(message) = install_stage(&target, &destination, size) {
                        eprintln!("{message}");
                        eprintln!("{BATCH_MARKER} REFUSED {index}");
                        index += 1;
                        continue;
                    }
                }
                eprintln!("{details}");
                eprintln!("{BATCH_MARKER} DONE {index}");
            }
            Outcome::Refused(message) => {
                eprintln!("{message}");
                eprintln!("{BATCH_MARKER} REFUSED {index}");
            }
            Outcome::Failed(message) => {
                eprintln!("{message}");
                eprintln!("{BATCH_MARKER} FAILED {index}");
                return 1;
            }
        }
        index += 1;
    }
}

/// The next NUL-terminated field: None at a clean end of input, Err if cut short.
fn read_field(input: &mut impl BufRead) -> Result<Option<Vec<u8>>, ()> {
    let mut field = Vec::new();
    match input.read_until(0, &mut field) {
        Ok(0) => Ok(None),
        Ok(_) if field.last() == Some(&0) => {
            field.pop();
            Ok(Some(field))
        }
        _ => Err(()),
    }
}

fn parse_resume(text: &[u8]) -> Option<(u64, u64)> {
    let text = std::str::from_utf8(text).ok()?;
    let (bytes, size) = text.split_once(':')?;
    let (bytes, size) = (bytes.parse::<u64>().ok()?, size.parse::<u64>().ok()?);
    (bytes > 0 && bytes <= size).then_some((bytes, size))
}

/// ".NAME.tsunami-ng-part" beside a destination.
fn partial_name(destination: &Path) -> Option<PathBuf> {
    let name = destination.file_name()?;
    let mut partial = OsString::from(".");
    partial.push(name);
    partial.push(".tsunami-ng-part");
    Some(destination.with_file_name(partial))
}

/// For uploads: refuse an existing destination, create missing folders, and name the
/// partial file beside it, so the finished file can be linked into place in one step.
fn prepare_stage(destination: &Path) -> Result<PathBuf, String> {
    match std::fs::symlink_metadata(destination) {
        Ok(_) => return Err(format!("Remote destination already exists: {}", destination.display())),
        Err(e) if e.kind() == io::ErrorKind::NotFound => {}
        Err(e) => return Err(format!("Could not check {}: {e}", destination.display())),
    }
    if let Some(parent) = destination.parent().filter(|p| !p.as_os_str().is_empty()) {
        std::fs::create_dir_all(parent).map_err(|e| format!("Could not create folder {}: {e}", parent.display()))?;
    }
    partial_name(destination).ok_or_else(|| format!("Destination name is not usable: {}", destination.display()))
}

/// Move a fully received upload into place; never replaces a file that appeared meanwhile.
fn install_stage(partial: &Path, destination: &Path, size: u64) -> Result<(), String> {
    let result = match std::fs::symlink_metadata(partial) {
        Err(e) => Err(format!("Received file is missing: {e}")),
        Ok(m) if m.len() != size => Err("Received size differs from the size the sender reported".into()),
        Ok(_) => std::fs::hard_link(partial, destination)
            .map_err(|e| format!("Could not move the file into place at {}: {e}", destination.display())),
    };
    if result.is_ok() || destination.exists() {
        let _ = std::fs::remove_file(partial);
    }
    result
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn resume_requests() {
        assert_eq!(parse_resume(b"10:20"), Some((10, 20)));
        assert_eq!(parse_resume(b""), None);
        assert_eq!(parse_resume(b"30:20"), None);
        assert_eq!(parse_resume(b"0:20"), None);
    }

    #[test]
    fn outages() {
        assert_eq!(parse_outage("5000:300"), Some((5000, 300)));
        assert_eq!(parse_outage("0:300"), None);
        assert_eq!(parse_outage("300"), None);
    }

    #[test]
    fn partial_names() {
        assert_eq!(partial_name(Path::new("/a/b.iso")).unwrap(), PathBuf::from("/a/.b.iso.tsunami-ng-part"));
        assert_eq!(partial_name(Path::new("b")).unwrap(), PathBuf::from(".b.tsunami-ng-part"));
    }
}
