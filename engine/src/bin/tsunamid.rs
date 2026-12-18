//! tsunamid: serves files over the tsunami-ng protocol. The file managers start it with
//! --managed, either on a server through SSH for downloads or locally for uploads; it can
//! also run on its own to share files with anyone who has the passphrase.

use std::collections::VecDeque;
use std::ffi::OsString;
use std::fs::File;
use std::io::{self, Write};
use std::net::{IpAddr, Ipv4Addr, Ipv6Addr, SocketAddr, TcpListener, TcpStream, UdpSocket};
#[cfg(unix)]
use std::os::fd::AsRawFd;
use std::path::PathBuf;
use std::sync::mpsc::{self, Receiver, RecvTimeoutError, TryRecvError};
use std::sync::Arc;
use std::thread;
use std::time::{Duration, Instant};

use ring::rand::SystemRandom;
use tsunami_ng_engine::crypto::{Cipher, Hello, Keys, HELLO_LEN, PREFIX_PUNCH};
use tsunami_ng_engine::frame::{closed, read_frame, write_frame, FrameReceiver, FrameSender};
use tsunami_ng_engine::msg::Msg;
use tsunami_ng_engine::net::{self, MAX_BURST};
use tsunami_ng_engine::ranges::Pending;
use tsunami_ng_engine::sys;
use tsunami_ng_engine::{
    block_count, block_len, human_rate, human_size, show, Header, BLOCK_SIZE, DEFAULT_PORT, HEADER_LEN, KIND_DATA,
    KIND_PROBE, KIND_PUNCH, KEEP_OPEN, MIN_BLOCK_SIZE, TAG_LEN, VERSION, opener, probe_sizes,
};

/// Rates in bytes per second.
const MIN_RATE: f64 = 125_000.0; // 1 Mbit/s
const START_RATE: f64 = 62_500_000.0; // 500 Mbit/s
const DEFAULT_MAX_RATE: f64 = 5e9; // 40 Gbit/s
/// How long to wait for a UDP hole punch.
const PUNCH_WAIT: Duration = Duration::from_secs(3);
const PUNCH_WAIT_LEAST: Duration = Duration::from_secs(1);
/// Stop sending when the receiver has been silent this long, and give up after the next.
const QUIET: Duration = Duration::from_secs(2);
const GIVE_UP: Duration = Duration::from_secs(60);
/// How far back the baseline loss is looked for, and the packets a rate decision needs.
const BASELINE_WINDOW: Duration = Duration::from_secs(10);
const MIN_SAMPLE: u64 = 300;
/// Nothing arriving for this long, when at least GAP_PACKETS should have, is a dropout: a
/// full path loses packets, but goes on delivering the rest.
const GAP: Duration = Duration::from_millis(60);
const GAP_PACKETS: f64 = 20.0;
/// Once this long passes without a decrease, the rate grows by time rather than by sample.
const SETTLED: Duration = Duration::from_secs(1);

#[derive(Default)]
struct Sample {
    interval_us: u64,
    bytes: u64,
    arrived: u64,
    lost: u64,
}

struct Config {
    port: u16,
    bind: Option<IpAddr>,
    v6: bool,
    managed: bool,
    punch: bool,
    /// Whether this side opens the path first; see wait_for_punch.
    punch_first: bool,
    receiver: Option<IpAddr>,
    managed_dir: Option<Vec<u8>>,
    files: Vec<Vec<u8>>,
    secret: Vec<u8>,
    max_rate: f64,
    verbose: bool,
}

const USAGE: &str = "\
Usage: tsunamid [options] FILE...

Shares the files named to tsunami-ng clients, which request them by the names given.

Options:
  --port=N             TCP port to listen on (default 46224; 0 picks a free one)
  --bind=ADDRESS       address to listen on (default: all; 127.0.0.1 with --managed)
  --v6                 listen on IPv6 (and IPv4 where the system allows)
  --max-rate=MBITS     never send faster than this many megabits per second
  --verbose            log each file's progress
  --managed            run for a file manager: print the port, listen on loopback
  --upload-receiver=IP send UDP to this address rather than the client's (managed)
  --punch              open the UDP path from both sides, through firewalls and NAT (managed)
  --punch-first        the same, when this side is the one that may be behind NAT (managed)
  --managed-dir=DIR    also serve the files in DIR (managed)
  --version, --help

The passphrase comes from the TSUNAMI_NG_PASSPHRASE environment variable. Without one,
anyone who can reach the port can download the shared files (still encrypted in transit).
";

fn fail(message: &str) -> ! {
    eprintln!("tsunamid: {message}");
    std::process::exit(2);
}

fn parse_args() -> Config {
    let mut config = Config {
        port: DEFAULT_PORT,
        bind: None,
        v6: false,
        managed: false,
        punch: false,
        punch_first: false,
        receiver: None,
        managed_dir: None,
        files: Vec::new(),
        secret: std::env::var_os("TSUNAMI_NG_PASSPHRASE").map(sys::os_bytes).unwrap_or_default(),
        max_rate: DEFAULT_MAX_RATE,
        verbose: false,
    };
    let mut args = std::env::args_os().skip(1);
    let mut options = true;
    while let Some(arg) = args.next() {
        let bytes = sys::os_bytes(arg.clone());
        let bytes = bytes.as_slice();
        if !options || !bytes.starts_with(b"--") {
            config.files.push(bytes.to_vec());
            continue;
        }
        if bytes == b"--" {
            options = false;
            continue;
        }
        let text = arg.to_string_lossy().into_owned();
        let (name, inline) = match text.split_once('=') {
            Some((name, value)) => (name.to_string(), Some(value.to_string())),
            None => (text.clone(), None),
        };
        let value = |args: &mut dyn Iterator<Item = OsString>| -> String {
            inline.clone().or_else(|| args.next().map(|v| v.to_string_lossy().into_owned())).unwrap_or_else(|| fail(&format!("{name} needs a value")))
        };
        match name.as_str() {
            "--port" => config.port = value(&mut args).parse().unwrap_or_else(|_| fail("--port needs a number from 0 to 65535")),
            "--bind" => config.bind = Some(value(&mut args).parse().unwrap_or_else(|_| fail("--bind needs an IP address"))),
            "--v6" => config.v6 = true,
            "--managed" => config.managed = true,
            "--punch" => config.punch = true,
            "--punch-first" => (config.punch, config.punch_first) = (true, true),
            "--verbose" => config.verbose = true,
            "--upload-receiver" => {
                config.receiver = Some(value(&mut args).parse().unwrap_or_else(|_| fail("--upload-receiver needs an IP address")))
            }
            "--managed-dir" => {
                let dir = value(&mut args).into_bytes();
                if !sys::bytes_path(&dir).is_absolute() {
                    fail("--managed-dir needs an absolute path");
                }
                let dir = match dir.split_last() {
                    Some((last, rest)) if sys::is_separator(*last) => rest.to_vec(),
                    _ => dir,
                };
                config.managed_dir = Some(dir);
            }
            "--max-rate" => {
                let mbits: f64 = value(&mut args).parse().unwrap_or_else(|_| fail("--max-rate needs megabits per second"));
                if !(mbits > 0.0) {
                    fail("--max-rate must be above 0");
                }
                config.max_rate = mbits * 125_000.0;
            }
            "--help" => {
                print!("{USAGE}");
                std::process::exit(0);
            }
            "--version" => {
                println!("tsunamid (tsunami-ng) {VERSION}");
                std::process::exit(0);
            }
            _ => fail(&format!("unknown option {name}; see --help")),
        }
    }
    if (config.receiver.is_some() || config.punch || config.managed_dir.is_some()) && !config.managed {
        fail("--upload-receiver, --punch and --managed-dir need --managed");
    }
    // The file managers make a random one for each session; a weak one would let anyone
    // who reaches the port guess their way to the files.
    if config.managed && config.secret.len() < 32 {
        fail("--managed needs a passphrase of at least 32 characters in TSUNAMI_NG_PASSPHRASE");
    }
    config
}

impl Config {
    /// The path to open for a requested name, and whether it must not be a link: only
    /// the files named on the command line, and plain names inside the managed folder.
    fn allowed(&self, name: &[u8]) -> Option<(PathBuf, bool)> {
        if self.files.iter().any(|file| file == name) {
            return Some((sys::bytes_path(name), false));
        }
        let dir = self.managed_dir.as_ref()?;
        let (separator, rest) = name.strip_prefix(dir.as_slice())?.split_first()?;
        if !sys::is_separator(*separator)
            || rest.is_empty()
            || rest.iter().any(|b| sys::is_separator(*b) || (cfg!(windows) && *b == b':'))
            || rest == b"."
            || rest == b".."
        {
            return None;
        }
        Some((sys::bytes_path(name), true))
    }
}

fn main() {
    let config = Arc::new(parse_args());
    let bind = config.bind.unwrap_or(if config.managed {
        IpAddr::V4(Ipv4Addr::LOCALHOST)
    } else if config.v6 {
        IpAddr::V6(Ipv6Addr::UNSPECIFIED)
    } else {
        IpAddr::V4(Ipv4Addr::UNSPECIFIED)
    });
    let listener = TcpListener::bind((bind, config.port))
        .unwrap_or_else(|e| fail(&format!("could not listen on TCP port {}: {e}", config.port)));
    let address = listener.local_addr().unwrap_or_else(|e| fail(&e.to_string()));
    if config.managed {
        // The file managers wait for this line before connecting.
        println!("{}", address.port());
        let _ = io::stdout().flush();
    }
    eprintln!("tsunamid {VERSION} listening on {address}");
    if config.secret.is_empty() && !config.managed {
        eprintln!("No passphrase set (TSUNAMI_NG_PASSPHRASE): anyone who can reach this port can download");
    }
    for stream in listener.incoming() {
        let stream = match stream {
            Ok(stream) => stream,
            Err(error) => {
                eprintln!("Could not accept a connection: {error}");
                thread::sleep(Duration::from_millis(100));
                continue;
            }
        };
        let config = Arc::clone(&config);
        thread::spawn(move || {
            let peer = stream.peer_addr().map(|a| a.to_string()).unwrap_or_else(|_| "client".into());
            match session(stream, &config) {
                Ok(()) => {
                    if config.verbose {
                        eprintln!("{peer}: session closed");
                    }
                }
                Err(error) => eprintln!("{peer}: {error}"),
            }
        });
    }
}

fn handshake(stream: &TcpStream, config: &Config) -> Result<(FrameSender, FrameReceiver, Keys, Duration), String> {
    let mut reader = stream.try_clone().map_err(|e| e.to_string())?;
    let mut writer = stream.try_clone().map_err(|e| e.to_string())?;
    let client_hello = read_frame(&mut reader, HELLO_LEN).map_err(|e| format!("handshake: {e}"))?;
    let ours = Hello::new(&SystemRandom::new())?;
    let server_hello = ours.bytes.clone();
    write_frame(&mut writer, &server_hello).map_err(|e| format!("handshake: {e}"))?;
    let sent = Instant::now();
    let keys = ours.finish(&client_hello, &config.secret, &client_hello, &server_hello)?;
    let mut receiver = FrameReceiver::new(reader, &keys.client_stream);
    receiver.set_limit(4096);
    let mut sender = FrameSender::new(writer, &keys.server_stream);
    let authentic = matches!(receiver.recv(), Ok(Msg::Confirm { proof }) if keys.check_client(&proof));
    receiver.set_limit(usize::MAX);
    let rtt = sent.elapsed();
    if !authentic {
        // Slow down guessing, and say nothing that would help.
        thread::sleep(Duration::from_secs(1));
        return Err("Client authentication failed (wrong passphrase?)".into());
    }
    sender
        .send(&Msg::Welcome { proof: keys.server_proof(), block_size: BLOCK_SIZE as u32 })
        .map_err(|e| e.to_string())?;
    Ok((sender, receiver, keys, rtt))
}

type Control = Receiver<Result<Msg, io::Error>>;

struct Session<'a> {
    config: &'a Config,
    peer: SocketAddr,
    keys: Keys,
    data: Cipher,
    tx: FrameSender,
    control: Control,
    socket: Option<UdpSocket>,
    destination: Option<SocketAddr>,
    gso: bool,
    max_rate: f64,
    rtt: Duration,
    /// File data in each packet: as much as the path carries without fragmenting.
    block_size: usize,
    /// Each data packet's number in the session; never repeats, so neither do nonces.
    seq: u64,
}

fn session(stream: TcpStream, config: &Config) -> Result<(), String> {
    let peer = stream.peer_addr().map_err(|e| e.to_string())?;
    let _ = stream.set_nodelay(true);
    let _ = stream.set_read_timeout(Some(Duration::from_secs(20)));
    let (tx, mut rx, keys, rtt) = handshake(&stream, config)?;
    let _ = stream.set_read_timeout(None);
    if config.verbose {
        eprintln!("{peer}: client authenticated");
    }
    let (forward, control) = mpsc::channel();
    let reader = thread::spawn(move || loop {
        let result = rx.recv();
        let stop = result.is_err();
        if forward.send(result).is_err() || stop {
            break;
        }
    });
    let data = Cipher::new(&keys.data);
    let mut session = Session {
        config,
        peer,
        keys,
        data,
        tx,
        control,
        socket: None,
        destination: None,
        gso: false,
        max_rate: config.max_rate,
        rtt,
        block_size: BLOCK_SIZE,
        seq: 0,
    };
    let result = session.run();
    if let Err(message) = &result {
        let _ = session.tx.send(&Msg::Fail { message: message.clone() });
    }
    let _ = stream.shutdown(std::net::Shutdown::Both);
    let _ = reader.join();
    result
}

/// Why a file transfer ended early.
enum Stop {
    /// Only this file: tell the client and carry on.
    Refuse(String),
    /// The session is over.
    End(String),
}

impl<'a> Session<'a> {
    fn run(&mut self) -> Result<(), String> {
        loop {
            match self.control.recv_timeout(KEEP_OPEN) {
                // Between files, for as long as the next one takes to be ready.
                Err(RecvTimeoutError::Timeout) => {
                    if let (Some(socket), Some(to)) = (&self.socket, self.destination) {
                        let _ = socket.send_to(&opener(), to);
                    }
                }
                Ok(Ok(Msg::Hello { udp_port, punch, max_rate })) => self.hello(udp_port, punch, max_rate)?,
                Ok(Ok(Msg::List)) => self.listing()?,
                Ok(Ok(Msg::Get { file, name, resume_offset, resume_size })) => {
                    match self.serve(file, &name, resume_offset, resume_size) {
                        Ok(()) => {}
                        Err(Stop::Refuse(message)) => {
                            eprintln!("{}: refused {}: {message}", self.peer, show(&name));
                            self.send(&Msg::Refuse { file, message })?;
                        }
                        Err(Stop::End(message)) => return Err(message),
                    }
                }
                Ok(Ok(Msg::Bye)) => return Ok(()),
                // Late messages about a file that already finished.
                Ok(Ok(Msg::Feedback { .. } | Msg::Complete { .. } | Msg::Abort { .. })) => {}
                Ok(Ok(Msg::Fail { message })) => return Err(format!("the client gave up: {message}")),
                Ok(Ok(other)) => return Err(format!("unexpected message from the client: {other:?}")),
                Ok(Err(error)) if closed(&error) => return Ok(()),
                Ok(Err(error)) => return Err(error.to_string()),
                Err(_) => return Ok(()),
            }
        }
    }

    fn send(&mut self, msg: &Msg) -> Result<(), String> {
        self.tx.send(msg).map_err(|e| format!("lost the connection to the client: {e}"))
    }

    fn listing(&mut self) -> Result<(), String> {
        let entries = self
            .config
            .files
            .iter()
            .filter_map(|name| {
                let metadata = std::fs::metadata(sys::bytes_path(name)).ok()?;
                metadata.is_file().then(|| (name.clone(), metadata.len()))
            })
            .collect();
        self.send(&Msg::Listing { entries })
    }

    /// Choose where UDP goes: where the client's punch came from, else the receiver
    /// address the file manager gave, else the client's own address.
    fn hello(&mut self, udp_port: u16, punch: bool, max_rate: u64) -> Result<(), String> {
        if self.socket.is_some() {
            return Err("the client said hello twice".into());
        }
        let socket = net::bind_udp().map_err(|e| format!("could not open a UDP socket: {e}"))?;
        net::set_buffers(&socket, 1 << 20, 8 << 20);
        net::set_no_fragment(&socket);
        if max_rate > 0 {
            self.max_rate = self.max_rate.min(max_rate as f64).max(MIN_RATE);
        }
        let fallback = SocketAddr::new(self.config.receiver.unwrap_or(self.peer.ip()), udp_port);
        let mut destination = None;
        if self.config.punch && punch {
            let port = socket.local_addr().map_err(|e| e.to_string())?.port();
            if self.config.punch_first {
                for _ in 0..3 {
                    let _ = socket.send_to(&opener(), net::reachable(&socket, fallback));
                }
            }
            self.send(&Msg::Ready { punch_port: port })?;
            destination = self.wait_for_punch(&socket, fallback);
        } else {
            self.send(&Msg::Ready { punch_port: 0 })?;
        }
        let text = match destination {
            Some(address) => format!("UDP hole punch received; sending to {}", net::plain(address)),
            None if self.config.punch && punch => {
                format!("No UDP hole punch arrived within {:.1} seconds; sending to {fallback}", self.punch_wait().as_secs_f64())
            }
            None => format!("Sending UDP to {fallback}"),
        };
        if self.config.verbose || self.config.punch {
            eprintln!("{}: {text}", self.peer);
        }
        let to = net::reachable(&socket, destination.unwrap_or(fallback));
        let sizes = probe_sizes();
        self.probe(&socket, to, &sizes);
        self.send(&Msg::PunchResult { text, probe: sizes[0] as u16 })?;
        let block_size = match self.control.recv_timeout(Duration::from_secs(30)) {
            Ok(Ok(Msg::Path { block_size })) => block_size as usize,
            Ok(Ok(Msg::Fail { message })) => return Err(format!("the client gave up: {message}")),
            Ok(Ok(other)) => return Err(format!("expected the path's block size, got {other:?}")),
            Ok(Err(error)) => return Err(error.to_string()),
            Err(_) => return Err("the client did not say what the path carries".into()),
        };
        if !(MIN_BLOCK_SIZE..=BLOCK_SIZE).contains(&block_size) {
            return Err(format!("the client asked for an unusable block size of {block_size}"));
        }
        if self.config.verbose || block_size < BLOCK_SIZE {
            eprintln!(
                "{}: the path carries {}-byte packets; sending {block_size}-byte blocks",
                self.peer,
                HEADER_LEN + block_size + TAG_LEN
            );
        }
        self.block_size = block_size;
        self.gso = net::enable_gso(&socket, HEADER_LEN + block_size + TAG_LEN);
        self.destination = Some(to);
        self.socket = Some(socket);
        Ok(())
    }

    /// Send a packet of each size in sizes, three times over, for the client to say which
    /// arrive. Nothing fragments them (see set_no_fragment), so those too big are lost.
    fn probe(&mut self, socket: &UdpSocket, to: SocketAddr, sizes: &[usize]) {
        let mut packet = vec![0u8; sizes[0]];
        for round in 0..3 {
            if round > 0 {
                thread::sleep(Duration::from_millis(15));
            }
            for &size in sizes {
                let packet = &mut packet[..size];
                packet.fill(0);
                let header = Header { kind: KIND_PROBE, file: 0, seq: self.seq, block: size as u64 };
                self.seq += 1;
                let (head, rest) = packet.split_at_mut(HEADER_LEN);
                header.write(head);
                let (body, tag) = rest.split_at_mut(size - HEADER_LEN - TAG_LEN);
                tag.copy_from_slice(&self.data.seal(0, header.seq, head, body));
                // Too big for this machine's own link: EMSGSIZE, which is an answer too.
                let _ = socket.send_to(packet, to);
            }
        }
    }

    /// A punch takes a round trip to arrive; allow for a few, as packets get lost.
    fn punch_wait(&self) -> Duration {
        (self.rtt * 4).clamp(PUNCH_WAIT_LEAST, PUNCH_WAIT)
    }

    /// Where the client's punch comes from. Packets go out toward it meanwhile: a firewall
    /// on this side lets the punch in only once something went out to the same address.
    ///
    /// The side that may be behind NAT, the one that SSH came from, must be first to send.
    /// A NAT that has seen a packet come in for a port it has not given out yet may take the
    /// port for its own, and give the machine behind it another, which the far side neither
    /// knows nor lets in. So unless this side is first, give the client's punch the time to
    /// get out; if nothing here blocks it, it arrives by then and nothing needs to be sent.
    fn wait_for_punch(&self, socket: &UdpSocket, toward: SocketAddr) -> Option<SocketAddr> {
        let cipher = Cipher::new(&self.keys.punch);
        let deadline = Instant::now() + self.punch_wait();
        let toward = net::reachable(socket, toward);
        let head_start = if self.config.punch_first { Duration::ZERO } else { self.rtt * 3 / 2 + Duration::from_millis(50) };
        let mut next = Instant::now() + head_start.min(self.punch_wait() / 2);
        let mut buffer = [0u8; 256];
        let _ = net::set_timeout(socket, Duration::from_millis(20));
        while Instant::now() < deadline {
            if Instant::now() >= next {
                let _ = socket.send_to(&opener(), toward);
                next = Instant::now() + Duration::from_millis(20);
            }
            let Ok((length, from)) = socket.recv_from(&mut buffer) else { continue };
            let packet = &mut buffer[..length];
            let Some(header) = Header::read(packet) else { continue };
            if header.kind != KIND_PUNCH {
                continue;
            }
            let (head, body) = packet.split_at_mut(HEADER_LEN);
            if cipher.open(PREFIX_PUNCH, header.seq, head, body).is_some_and(|plain| plain == b"punch") {
                return Some(from);
            }
        }
        None
    }

    fn serve(&mut self, file_id: u32, name: &[u8], resume_offset: u64, resume_size: u64) -> Result<(), Stop> {
        let (Some(destination), Some(socket)) = (self.destination, self.socket.take()) else {
            return Err(Stop::End("the client asked for a file before saying hello".into()));
        };
        let result = self.serve_with(file_id, name, resume_offset, resume_size, &socket, destination);
        self.socket = Some(socket);
        result
    }

    fn serve_with(
        &mut self,
        file_id: u32,
        name: &[u8],
        resume_offset: u64,
        resume_size: u64,
        socket: &UdpSocket,
        destination: SocketAddr,
    ) -> Result<(), Stop> {
        let Some((path, no_links)) = self.config.allowed(name) else {
            return Err(Stop::Refuse(format!("{} is not shared by this server", show(name))));
        };
        let file = sys::open_read(&path, no_links)
            .map_err(|e| Stop::Refuse(format!("Could not open {}: {e}", path.display())))?;
        let metadata = file.metadata().map_err(|e| Stop::Refuse(e.to_string()))?;
        if !metadata.is_file() {
            return Err(Stop::Refuse(format!("{} is not a regular file", path.display())));
        }
        let size = metadata.len();
        let block_size = self.block_size;
        let blocks = block_count(size, block_size);
        let start = if resume_size == size && resume_offset > 0 && resume_offset <= size {
            resume_offset / block_size as u64
        } else {
            0
        };
        // macOS has no posix_fadvise, and reads ahead on its own.
        // SAFETY: advice about an open descriptor.
        #[cfg(target_os = "linux")]
        unsafe { libc::posix_fadvise(file.as_raw_fd(), 0, 0, libc::POSIX_FADV_SEQUENTIAL) };
        self.send(&Msg::FileInfo { file: file_id, size, start_block: start }).map_err(Stop::End)?;
        if self.config.verbose {
            eprintln!("{}: sending {} ({})", self.peer, path.display(), human_size(size as f64));
        }
        let mut blaster = Blaster::new(file_id, size, blocks, block_size, start, self.max_rate, self.rtt);
        let began = Instant::now();
        let outcome = blaster.run(self, &file, socket, destination);
        let elapsed = began.elapsed().as_secs_f64().max(1e-6);
        if let Ok(aborted) = &outcome {
            self.send(&Msg::Finished { file: file_id, packets: blaster.packets, resent: blaster.resent })
                .map_err(Stop::End)?;
            if self.config.verbose || *aborted {
                let sent = (size - (start * block_size as u64).min(size)) as f64;
                eprintln!(
                    "{}: {} {} in {:.1}s ({}), {} blocks resent{}",
                    self.peer,
                    if *aborted { "stopped" } else { "sent" },
                    path.display(),
                    elapsed,
                    human_rate(sent / elapsed),
                    blaster.resent,
                    if *aborted { " (the receiver stopped it)" } else { "" }
                );
            }
        }
        outcome.map(|_| ())
    }
}

/// Sends one file's blocks at a paced rate, resending what the receiver reports missing.
struct Blaster {
    file_id: u32,
    size: u64,
    blocks: u64,
    block_size: usize,
    start: u64,
    /// The next block never sent.
    next: u64,
    /// Blocks to send again.
    queue: Pending,
    rate: f64,
    max_rate: f64,
    /// Doubling the rate quickly until the first loss.
    startup: bool,
    /// When the next burst may go.
    due: Instant,
    /// After a decrease: feedback before this time is ignored, as it shows packets sent
    /// before the decrease; the first sample after it measures the drained path.
    drain: Option<Instant>,
    drain_for: Duration,
    /// Whether the rate held sending back since the last feedback.
    limited: bool,
    /// Feedback gathered toward the next rate decision.
    sample: Sample,
    /// Loss measured on the drained path, which is random loss (a lossy link) rather than
    /// a full path, and the baseline taken from it.
    drained: VecDeque<(Instant, f64)>,
    baseline: f64,
    /// The loss that led to the last decrease, and whether it was itself measured on the
    /// drained path: loss that stays about that high after a decrease is the link's own.
    trigger: Option<f64>,
    chained: bool,
    /// Whether startup was under way before the decreases that loss led to, to go back to
    /// when the loss turns out to be the link's own.
    startup_before: bool,
    /// What the path carried in recent samples (delivered, plus its usual random loss),
    /// over a couple of round trips: increases never go far past it.
    carried: VecDeque<(Instant, f64)>,
    carried_for: Duration,
    /// The rate the path last sustained. After a dropout or a sample that looked far worse
    /// than the path is, the rate climbs back to about this quickly.
    known: f64,
    /// How long the receiver has reported nothing arriving, since something last did.
    silent: Duration,
    heard: bool,
    /// When the rate was last cut.
    cut: Instant,
    debug: bool,
    /// TSUNAMI_NG_DEBUG=all: log every rate decision, not five a second.
    every: bool,
    debug_at: Instant,
    began: Instant,
    sent_bytes: u64,
    since: Instant,
    last_feedback: Instant,
    end_sent: bool,
    packets: u64,
    resent: u64,
    buffer: Vec<u8>,
    chosen: Vec<u64>,
}

impl Blaster {
    fn new(file_id: u32, size: u64, blocks: u64, block_size: usize, start: u64, max_rate: f64, rtt: Duration) -> Blaster {
        let now = Instant::now();
        Blaster {
            file_id,
            size,
            blocks,
            block_size,
            start,
            next: start,
            queue: Pending::default(),
            rate: START_RATE.min(max_rate),
            max_rate,
            startup: true,
            due: now,
            drain: None,
            drain_for: (rtt * 2).max(Duration::from_millis(40)),
            limited: false,
            sample: Sample::default(),
            drained: VecDeque::new(),
            baseline: 0.0,
            trigger: None,
            chained: false,
            startup_before: true,
            carried: VecDeque::new(),
            carried_for: (rtt * 2).max(Duration::from_millis(100)),
            known: 0.0,
            silent: Duration::ZERO,
            heard: false,
            cut: now,
            debug: std::env::var_os("TSUNAMI_NG_DEBUG").is_some(),
            every: std::env::var_os("TSUNAMI_NG_DEBUG").is_some_and(|v| v == "all"),
            debug_at: now,
            began: now,
            sent_bytes: 0,
            since: now,
            last_feedback: now,
            end_sent: false,
            packets: 0,
            resent: 0,
            buffer: vec![0u8; MAX_BURST * (HEADER_LEN + block_size + TAG_LEN)],
            chosen: Vec::with_capacity(MAX_BURST),
        }
    }

    /// Ok(true) if the receiver stopped the file, Ok(false) once it has every block.
    fn run(&mut self, session: &mut Session, file: &File, socket: &UdpSocket, destination: SocketAddr) -> Result<bool, Stop> {
        loop {
            loop {
                match session.control.try_recv() {
                    Ok(message) => {
                        if let Some(done) = self.handle(message)? {
                            return Ok(done);
                        }
                    }
                    Err(TryRecvError::Empty) => break,
                    Err(TryRecvError::Disconnected) => return Err(Stop::End("lost the connection to the client".into())),
                }
            }
            let quiet = self.last_feedback.elapsed();
            if quiet > GIVE_UP {
                return Err(Stop::End("the receiver stopped responding".into()));
            }
            if quiet > QUIET || !self.choose() {
                if !self.end_sent && self.next >= self.blocks && quiet <= QUIET {
                    session.send(&Msg::EndOfData { file: self.file_id }).map_err(Stop::End)?;
                    self.end_sent = true;
                }
                match session.control.recv_timeout(Duration::from_millis(10)) {
                    Ok(message) => {
                        if let Some(done) = self.handle(message)? {
                            return Ok(done);
                        }
                    }
                    Err(RecvTimeoutError::Timeout) => {}
                    Err(RecvTimeoutError::Disconnected) => return Err(Stop::End("lost the connection to the client".into())),
                }
                self.due = self.due.max(Instant::now());
                continue;
            }
            self.limited = true;
            let length = self.fill(session, file)?;
            self.transmit(session, socket, destination, length)?;
            self.pace(length);
        }
    }

    fn handle(&mut self, message: Result<Msg, io::Error>) -> Result<Option<bool>, Stop> {
        match message {
            Ok(Msg::Feedback { file, interval_us, received_bytes, arrived, lost, ranges, .. }) if file == self.file_id => {
                self.feedback(interval_us, received_bytes, arrived, lost, &ranges);
                Ok(None)
            }
            Ok(Msg::Complete { file }) if file == self.file_id => Ok(Some(false)),
            Ok(Msg::Abort { file }) if file == self.file_id => Ok(Some(true)),
            Ok(Msg::Feedback { .. } | Msg::Complete { .. } | Msg::Abort { .. }) => Ok(None),
            Ok(Msg::Fail { message }) => Err(Stop::End(format!("the client gave up: {message}"))),
            Ok(Msg::Bye) => Err(Stop::End("the client left mid-file".into())),
            Ok(other) => Err(Stop::End(format!("unexpected message during a transfer: {other:?}"))),
            Err(error) if closed(&error) => Err(Stop::End("the client closed the connection mid-file".into())),
            Err(error) => Err(Stop::End(error.to_string())),
        }
    }

    fn feedback(&mut self, interval_us: u32, received_bytes: u64, arrived: u32, lost: u32, ranges: &[(u64, u32)]) {
        let now = Instant::now();
        self.last_feedback = now;
        for &(start, count) in ranges {
            // Only blocks already sent can be sent again.
            let end = start.saturating_add(count as u64).min(self.next);
            let start = start.max(self.start);
            if start < end {
                self.queue.insert(start, end);
            }
        }
        if received_bytes == 0 && arrived == 0 {
            // Before the first packet the path's own delay is silence too.
            if self.heard {
                self.silent += Duration::from_micros(interval_us as u64);
            }
        } else {
            self.heard = true;
            let silent = std::mem::take(&mut self.silent);
            let expected = self.rate * silent.as_secs_f64() / (HEADER_LEN + self.block_size + TAG_LEN) as f64;
            if silent >= GAP && expected >= GAP_PACKETS {
                self.resume(now, silent, lost);
                return;
            }
        }
        if self.drain.is_some_and(|until| now < until) {
            self.sample = Sample::default();
            self.sent_bytes = 0;
            self.since = now;
            self.limited = false;
            return;
        }
        let sample = &mut self.sample;
        sample.interval_us += interval_us as u64;
        sample.bytes += received_bytes;
        sample.arrived += arrived as u64;
        sample.lost += lost as u64;
        // Judge loss over enough packets that chance does not decide.
        if sample.arrived + sample.lost >= MIN_SAMPLE || (sample.interval_us >= 1_000_000 && sample.arrived > 0) {
            let sample = std::mem::take(&mut self.sample);
            self.adjust(now, sample);
        }
    }

    /// Packets arrive again after a dropout. What was lost in it, and how little arrived,
    /// say nothing about what the path carries, so drop the sample. The path may have come
    /// back slower: carry on at half the rate, from which it soon climbs back if not.
    fn resume(&mut self, now: Instant, silent: Duration, lost: u32) {
        self.sample = Sample::default();
        self.sent_bytes = 0;
        self.since = now;
        self.limited = false;
        self.carried.clear();
        if lost > 0 {
            self.rate = (self.rate * 0.5).max(MIN_RATE);
            (self.drain, self.trigger, self.chained) = (None, None, false);
        }
        if self.debug {
            eprintln!(
                "{:7.3} rate {:.0} Mbit/s after a dropout of {} ms, {} lost",
                self.began.elapsed().as_secs_f64(), self.rate * 8e-6, silent.as_millis(), lost
            );
        }
    }

    /// Set the rate from a sample of feedback. Loss clearly above the baseline means the
    /// path is full. The baseline is loss that stays when the rate drops below what the
    /// path carries (a lossy link rather than a full one): the median of the samples taken
    /// just after decreases, once the path has drained, over the last few seconds; at most
    /// 30%. A drained sample with too much loss leads to another decrease, and counts only
    /// if its loss outlasts that one too. Loss while overfull, startup's included, never
    /// counts toward it.
    fn adjust(&mut self, now: Instant, sample: Sample) {
        let elapsed = self.since.elapsed().as_secs_f64();
        let sent_rate = if elapsed > 0.0 { self.sent_bytes as f64 / elapsed } else { 0.0 };
        let limited = std::mem::replace(&mut self.limited, false);
        self.sent_bytes = 0;
        self.since = now;
        let packets = (sample.arrived + sample.lost) as f64;
        let loss = sample.lost as f64 / packets;
        let delivered = sample.bytes as f64 * 1e6 / sample.interval_us.max(1) as f64;
        // Three standard errors of a sample this size, so noise is not taken for a change.
        let noise = |baseline: f64| 3.0 * (baseline.max(0.001) * (1.0 - baseline) / packets).sqrt();
        let too_high = |baseline: f64| loss > baseline + 0.015 + noise(baseline);
        let drained = self.drain.take().is_some();
        if drained {
            let (trigger, chained) = (self.trigger.take(), std::mem::take(&mut self.chained));
            // Loss that hardly fell with the rate: the decreases were for nothing.
            let false_alarm = if !too_high(self.baseline) {
                self.drained.push_back((now, loss));
                trigger.is_some_and(|before| loss >= 0.5 * before)
            } else if chained && trigger.is_some_and(|before| loss >= 0.7 * before) {
                // Still too high after a second decrease, so the rate cannot be the cause.
                self.drained.push_back((now, loss));
                true
            } else {
                // Perhaps the rate is still past the path: decrease again, below.
                false
            };
            if false_alarm {
                self.startup = self.startup_before;
            }
        }
        while self.drained.len() > 1 && self.drained.front().is_some_and(|(t, _)| now - *t > BASELINE_WINDOW) {
            self.drained.pop_front();
        }
        if !self.drained.is_empty() {
            let mut recent: Vec<f64> = self.drained.iter().map(|(_, l)| *l).collect();
            recent.sort_by(|a, b| a.total_cmp(b));
            self.baseline = recent[recent.len() / 2].min(0.3);
        }
        let baseline = self.baseline;
        let noise = noise(baseline);
        let carried = delivered / (1.0 - baseline);
        self.carried.push_back((now, carried));
        while self.carried.front().is_some_and(|(t, _)| now - *t > self.carried_for) {
            self.carried.pop_front();
        }
        if too_high(baseline) {
            if !drained {
                self.startup_before = self.startup;
            }
            self.trigger = Some(loss);
            self.chained = drained;
            // Just under what the path carried, so its queue drains. One bad sample may be
            // chance or a hiccup, so never below half for that; a lot of loss in startup, or
            // again after a decrease, means the rate is far past the path: go straight down.
            let target = 0.95 * carried;
            let straight = loss > baseline + 0.2 && (self.startup || drained);
            let floor = if straight { 0.0 } else { self.rate * 0.5 };
            if straight || target >= floor {
                self.known = carried;
            }
            self.startup = false;
            self.cut = now;
            self.rate = (self.rate * 0.97).min(target.max(floor)).max(MIN_RATE);
            self.drain = Some(now + self.drain_for);
        } else if loss <= baseline + 0.01 + noise && limited {
            // In startup the rate may double each round trip: what arrives now was sent a
            // round trip ago, and twice that is the cap. After it, only a little past what
            // the path is seen to carry. And never far ahead of what actually went out, as
            // when the disk is the limit. Neither may pull the rate down far at once: a
            // moment's delay looks the same.
            let goal = 0.95 * self.known;
            let recovering = !self.startup && self.rate < 0.9 * self.known;
            let (factor, headroom) = if self.startup {
                (1.5, 2.0)
            } else if recovering {
                ((goal / self.rate).min(1.5), 2.0)
            } else if now - self.cut > SETTLED && carried >= 0.95 * sent_rate {
                // Samples take longer the lower the rate. Without this a low rate would
                // grow slowest, and take minutes to find that the path has got faster.
                let steps = sample.interval_us as f64 / 40_000.0;
                let factor = 1.02f64.powf(steps).clamp(1.02, 1.25);
                (factor, factor.max(1.1))
            } else {
                (1.02, 1.1)
            };
            let seen = self.carried.iter().map(|(_, c)| *c).fold(0.0, f64::max);
            if !self.startup {
                self.known = self.known.max(carried.min(self.rate));
            }
            self.rate = (self.rate * factor)
                .min(seen * headroom)
                .min(sent_rate * 2.0)
                .max(self.rate * 0.8)
                .min(self.max_rate)
                .max(MIN_RATE);
        }
        if self.debug && (self.every || now - self.debug_at > Duration::from_millis(200)) {
            self.debug_at = now;
            eprintln!(
                "{:7.3} rate {:.0} Mbit/s, sent {:.0}, delivered {:.0}, loss {:.3} of {} (baseline {:.3}), queue {} ranges, next {}/{}{}",
                self.began.elapsed().as_secs_f64(), self.rate * 8e-6, sent_rate * 8e-6, delivered * 8e-6, loss, packets, baseline, self.queue.len(), self.next, self.blocks, if self.drain.is_some() { ", draining" } else { "" }
            );
        }
    }

    /// Pick the next burst of blocks: resends first, then new ones. False if none.
    fn choose(&mut self) -> bool {
        self.chosen.clear();
        let burst = ((self.rate * 0.0005) as usize / (HEADER_LEN + self.block_size + TAG_LEN)).clamp(1, MAX_BURST);
        while self.chosen.len() < burst {
            let block = if let Some(block) = self.queue.pop() {
                self.resent += 1;
                block
            } else if self.next < self.blocks {
                self.next += 1;
                self.next - 1
            } else {
                break;
            };
            self.chosen.push(block);
            // Packets in one send must be the same length, so a short last block ends it.
            if block_len(block, self.size, self.block_size) < self.block_size {
                break;
            }
        }
        !self.chosen.is_empty()
    }

    /// Read the chosen blocks into packets and encrypt them; returns the bytes to send.
    fn fill(&mut self, session: &mut Session, file: &File) -> Result<usize, Stop> {
        let slot = HEADER_LEN + self.block_size + TAG_LEN;
        let mut index = 0;
        while index < self.chosen.len() {
            // Read each run of consecutive blocks with one call, straight into the packets.
            let mut end = index + 1;
            while end < self.chosen.len() && self.chosen[end] == self.chosen[end - 1] + 1 {
                end += 1;
            }
            #[cfg(unix)]
            {
                let mut iovecs: Vec<libc::iovec> = (index..end)
                    .map(|i| {
                        let length = block_len(self.chosen[i], self.size, self.block_size);
                        libc::iovec {
                            iov_base: self.buffer[i * slot + HEADER_LEN..].as_mut_ptr() as *mut libc::c_void,
                            iov_len: length,
                        }
                    })
                    .collect();
                let wanted: usize = iovecs.iter().map(|v| v.iov_len).sum();
                let offset = self.chosen[index] * self.block_size as u64;
                let mut got = 0usize;
                while got < wanted {
                    // Skip what earlier reads filled.
                    let mut skip = got;
                    let mut first = 0;
                    while skip >= iovecs[first].iov_len {
                        skip -= iovecs[first].iov_len;
                        first += 1;
                    }
                    iovecs[first].iov_base = unsafe { (iovecs[first].iov_base as *mut u8).add(skip) } as *mut libc::c_void;
                    iovecs[first].iov_len -= skip;
                    // SAFETY: the iovecs point into self.buffer, within each packet's slot.
                    let read = unsafe {
                        libc::preadv(
                            file.as_raw_fd(),
                            iovecs[first..].as_ptr(),
                            (iovecs.len() - first) as libc::c_int,
                            (offset + got as u64) as libc::off_t,
                        )
                    };
                    if read < 0 {
                        let error = io::Error::last_os_error();
                        if error.kind() == io::ErrorKind::Interrupted {
                            continue;
                        }
                        return Err(Stop::Refuse(format!("Could not read the file: {error}")));
                    }
                    if read == 0 {
                        return Err(Stop::Refuse("The file shrank while it was being sent".into()));
                    }
                    got += read as usize;
                    // Put the adjusted iovec back to its packet's start for the next round.
                    iovecs[first].iov_len += skip;
                    iovecs[first].iov_base = unsafe { (iovecs[first].iov_base as *mut u8).sub(skip) } as *mut libc::c_void;
                }
            }
            // Windows has no preadv: read each block of the run into its packet.
            #[cfg(windows)]
            for i in index..end {
                let length = block_len(self.chosen[i], self.size, self.block_size);
                let target = &mut self.buffer[i * slot + HEADER_LEN..i * slot + HEADER_LEN + length];
                let offset = self.chosen[i] * self.block_size as u64;
                let mut got = 0;
                while got < length {
                    match sys::read_at(file, &mut target[got..], offset + got as u64) {
                        Ok(0) => return Err(Stop::Refuse("The file shrank while it was being sent".into())),
                        Ok(read) => got += read,
                        Err(error) if error.kind() == io::ErrorKind::Interrupted => {}
                        Err(error) => return Err(Stop::Refuse(format!("Could not read the file: {error}"))),
                    }
                }
            }
            index = end;
        }
        let mut length = 0;
        for (i, &block) in self.chosen.iter().enumerate() {
            let payload = block_len(block, self.size, self.block_size);
            let packet = &mut self.buffer[i * slot..i * slot + HEADER_LEN + payload + TAG_LEN];
            let header = Header { kind: KIND_DATA, file: self.file_id, seq: session.seq, block };
            session.seq += 1;
            let (head, rest) = packet.split_at_mut(HEADER_LEN);
            header.write(head);
            let (body, tag) = rest.split_at_mut(payload);
            tag.copy_from_slice(&session.data.seal(self.file_id, header.seq, head, body));
            length = i * slot + HEADER_LEN + payload + TAG_LEN;
        }
        Ok(length)
    }

    fn transmit(&mut self, session: &mut Session, socket: &UdpSocket, destination: SocketAddr, length: usize) -> Result<(), Stop> {
        let slot = HEADER_LEN + self.block_size + TAG_LEN;
        let data = &self.buffer[..length];
        let mut attempts = 0;
        loop {
            match net::send_packets(socket, data, slot, session.gso, destination) {
                Ok(()) => break,
                Err(error) if session.gso && sys::gso_unsupported(&error) => {
                    // The path cannot segment for us after all; send packet by packet.
                    net::disable_gso(socket);
                    session.gso = false;
                }
                Err(error)
                    if attempts < 1000 && sys::send_should_retry(&error) =>
                {
                    attempts += 1;
                    thread::sleep(Duration::from_micros(500));
                }
                Err(error) => return Err(Stop::End(format!("could not send UDP to {destination}: {error}"))),
            }
        }
        self.packets += self.chosen.len() as u64;
        self.sent_bytes += length as u64;
        Ok(())
    }

    fn pace(&mut self, length: usize) {
        self.due += Duration::from_secs_f64(length as f64 / self.rate);
        let now = Instant::now();
        if self.due > now {
            let wait = self.due - now;
            if wait > Duration::from_micros(300) {
                thread::sleep(wait - Duration::from_micros(100));
            }
            while Instant::now() < self.due {
                std::hint::spin_loop();
            }
        } else if now - self.due > Duration::from_millis(5) {
            // Behind (a slow disk, say): carry on from now rather than burst to catch up.
            self.due = now;
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const MBIT: f64 = 125_000.0;

    /// A sender past startup, at this many megabits per second on a path that carries that.
    fn settled(mbits: f64) -> Blaster {
        let mut blaster = Blaster::new(1, 1 << 40, 1 << 30, 1400, 0, DEFAULT_MAX_RATE, Duration::from_millis(1));
        (blaster.startup, blaster.heard) = (false, true);
        (blaster.rate, blaster.known) = (mbits * MBIT, mbits * MBIT);
        blaster
    }

    /// One report of 400 packets sent at the current rate, of which lost were lost.
    fn report(blaster: &mut Blaster, lost: u32) {
        blaster.drain = blaster.drain.map(|_| Instant::now());
        let interval = 400.0 * 1440.0 / blaster.rate;
        (blaster.limited, blaster.sent_bytes) = (true, 1 << 30);
        let arrived = 400 - lost;
        blaster.feedback((interval * 1e6) as u32, arrived as u64 * 1440, arrived, lost, &[]);
    }

    #[test]
    fn dropout_costs_little() {
        let mut blaster = settled(100.0);
        for _ in 0..15 {
            blaster.feedback(20_000, 0, 0, 0, &[]);
        }
        // Everything sent in those 300 ms is reported lost once packets arrive again.
        blaster.feedback(20_000, 1440, 1, 2600, &[]);
        assert!(blaster.rate >= 49.0 * MBIT, "{}", blaster.rate / MBIT);
        for _ in 0..4 {
            report(&mut blaster, 0);
        }
        assert!(blaster.rate >= 90.0 * MBIT, "{}", blaster.rate / MBIT);
    }

    #[test]
    fn stall_without_loss_keeps_the_rate() {
        let mut blaster = settled(100.0);
        for _ in 0..15 {
            blaster.feedback(20_000, 0, 0, 0, &[]);
        }
        blaster.feedback(20_000, 400 * 1440, 400, 0, &[]);
        assert_eq!(blaster.rate, 100.0 * MBIT);
    }

    #[test]
    fn one_bad_sample_at_most_halves_the_rate() {
        let mut blaster = settled(100.0);
        report(&mut blaster, 380);
        assert_eq!(blaster.rate, 50.0 * MBIT);
    }

    #[test]
    fn slower_path_is_followed_down() {
        let mut blaster = settled(100.0);
        for _ in 0..4 {
            let carried = (10.0 * MBIT / blaster.rate).min(1.0);
            report(&mut blaster, (400.0 * (1.0 - carried)) as u32);
        }
        assert!(blaster.rate < 12.0 * MBIT, "{}", blaster.rate / MBIT);
        assert!(blaster.known < 12.0 * MBIT, "{}", blaster.known / MBIT);
    }
}
