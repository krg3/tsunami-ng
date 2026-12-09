//! Length-prefixed frames over TCP; after the handshake each holds one encrypted message.

use std::io::{self, BufReader, Read, Write};
use std::net::TcpStream;

use crate::crypto::{Cipher, PREFIX_STREAM};
use crate::msg::Msg;
use crate::TAG_LEN;

/// The largest frame accepted, which bounds what a peer can make us allocate.
pub const MAX_FRAME: usize = 64 << 20;

pub fn write_frame(out: &mut impl Write, data: &[u8]) -> io::Result<()> {
    let mut frame = Vec::with_capacity(4 + data.len());
    frame.extend_from_slice(&(data.len() as u32).to_be_bytes());
    frame.extend_from_slice(data);
    out.write_all(&frame)?;
    out.flush()
}

pub fn read_frame(input: &mut impl Read, max: usize) -> io::Result<Vec<u8>> {
    let mut length = [0u8; 4];
    input.read_exact(&mut length)?;
    let length = u32::from_be_bytes(length) as usize;
    if length > max {
        return Err(io::Error::new(io::ErrorKind::InvalidData, "control frame too large"));
    }
    let mut data = vec![0u8; length];
    input.read_exact(&mut data)?;
    Ok(data)
}

/// Sends encrypted messages; counts them for the nonces.
pub struct FrameSender {
    stream: TcpStream,
    cipher: Cipher,
    counter: u64,
}

impl FrameSender {
    pub fn new(stream: TcpStream, key: &[u8; 32]) -> FrameSender {
        FrameSender { stream, cipher: Cipher::new(key), counter: 0 }
    }

    pub fn send(&mut self, msg: &Msg) -> io::Result<()> {
        let mut body = msg.encode();
        let tag = self.cipher.seal(PREFIX_STREAM, self.counter, &[], &mut body);
        self.counter += 1;
        body.extend_from_slice(&tag);
        write_frame(&mut self.stream, &body)
    }
}

/// Receives encrypted messages, in order: a dropped, replayed or reordered frame fails.
pub struct FrameReceiver {
    stream: BufReader<TcpStream>,
    cipher: Cipher,
    counter: u64,
    limit: usize,
}

impl FrameReceiver {
    pub fn new(stream: TcpStream, key: &[u8; 32]) -> FrameReceiver {
        FrameReceiver { stream: BufReader::with_capacity(1 << 16, stream), cipher: Cipher::new(key), counter: 0, limit: MAX_FRAME }
    }

    /// The largest frame to accept; small until the peer has authenticated, so a stranger
    /// cannot make us allocate much.
    pub fn set_limit(&mut self, limit: usize) {
        self.limit = limit.min(MAX_FRAME);
    }

    pub fn recv(&mut self) -> io::Result<Msg> {
        let mut frame = read_frame(&mut self.stream, self.limit)?;
        if frame.len() < TAG_LEN {
            return Err(io::Error::new(io::ErrorKind::InvalidData, "control frame too short"));
        }
        let plain = self
            .cipher
            .open(PREFIX_STREAM, self.counter, &[], &mut frame)
            .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidData, "a control message failed authentication"))?;
        self.counter += 1;
        Msg::decode(plain).map_err(|e| io::Error::new(io::ErrorKind::InvalidData, e.to_string()))
    }
}

/// Whether an error just means the other side closed the connection.
pub fn closed(error: &io::Error) -> bool {
    matches!(
        error.kind(),
        io::ErrorKind::UnexpectedEof | io::ErrorKind::ConnectionReset | io::ErrorKind::BrokenPipe | io::ErrorKind::ConnectionAborted
    )
}
