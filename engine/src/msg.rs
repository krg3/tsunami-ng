//! Control messages, sent over TCP inside encrypted frames.

use std::fmt;

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Msg {
    /// Client: proof that it knows the passphrase.
    Confirm { proof: Vec<u8> },
    /// Server: its own proof, and the largest block size it sends in.
    Welcome { proof: Vec<u8>, block_size: u32 },
    /// Client: the UDP port it receives on, whether it can punch through NAT, and the
    /// most bytes per second it wants (0 for no limit).
    Hello { udp_port: u16, punch: bool, max_rate: u64 },
    /// Server: the UDP port to punch to, or 0 for none.
    Ready { punch_port: u16 },
    /// Server: where it will send, for diagnostics, and the largest of the path probes it
    /// sent just before, in UDP payload bytes.
    PunchResult { text: String, probe: u16 },
    /// Client: the block size to send in, from the largest probe that arrived.
    Path { block_size: u32 },
    List,
    Listing { entries: Vec<(Vec<u8>, u64)> },
    /// Client: send a file. With resume_size equal to the file's size, the server starts
    /// at the block holding resume_offset, the bytes the client already has.
    Get { file: u32, name: Vec<u8>, resume_offset: u64, resume_size: u64 },
    FileInfo { file: u32, size: u64, start_block: u64 },
    /// Server: this file cannot be sent; the session carries on.
    Refuse { file: u32, message: String },
    /// Client, every few tens of milliseconds: in interval_us microseconds, the bytes and
    /// packets that arrived and the blocks newly found lost; then ranges to send again.
    Feedback { file: u32, interval_us: u32, received_bytes: u64, arrived: u32, lost: u32, have: u64, ranges: Vec<(u64, u32)> },
    /// Server: every block was sent at least once; what is missing now was lost.
    EndOfData { file: u32 },
    /// Client: every block arrived.
    Complete { file: u32 },
    /// Client: stop sending this file.
    Abort { file: u32 },
    /// Server: done with a file, after Complete or Abort.
    Finished { file: u32, packets: u64, resent: u64 },
    /// Either side: the session cannot go on.
    Fail { message: String },
    Bye,
}

#[derive(Debug)]
pub struct DecodeError;

impl fmt::Display for DecodeError {
    fn fmt(&self, f: &mut fmt::Formatter) -> fmt::Result {
        f.write_str("malformed control message")
    }
}

struct Writer(Vec<u8>);

impl Writer {
    fn u8(&mut self, v: u8) -> &mut Self {
        self.0.push(v);
        self
    }
    fn u16(&mut self, v: u16) -> &mut Self {
        self.0.extend_from_slice(&v.to_be_bytes());
        self
    }
    fn u32(&mut self, v: u32) -> &mut Self {
        self.0.extend_from_slice(&v.to_be_bytes());
        self
    }
    fn u64(&mut self, v: u64) -> &mut Self {
        self.0.extend_from_slice(&v.to_be_bytes());
        self
    }
    fn bytes(&mut self, v: &[u8]) -> &mut Self {
        self.u32(v.len() as u32);
        self.0.extend_from_slice(v);
        self
    }
}

struct Reader<'a>(&'a [u8]);

impl<'a> Reader<'a> {
    fn take(&mut self, n: usize) -> Result<&'a [u8], DecodeError> {
        if self.0.len() < n {
            return Err(DecodeError);
        }
        let (head, rest) = self.0.split_at(n);
        self.0 = rest;
        Ok(head)
    }
    fn u8(&mut self) -> Result<u8, DecodeError> {
        Ok(self.take(1)?[0])
    }
    fn u16(&mut self) -> Result<u16, DecodeError> {
        Ok(u16::from_be_bytes(self.take(2)?.try_into().unwrap()))
    }
    fn u32(&mut self) -> Result<u32, DecodeError> {
        Ok(u32::from_be_bytes(self.take(4)?.try_into().unwrap()))
    }
    fn u64(&mut self) -> Result<u64, DecodeError> {
        Ok(u64::from_be_bytes(self.take(8)?.try_into().unwrap()))
    }
    fn bytes(&mut self) -> Result<Vec<u8>, DecodeError> {
        let n = self.u32()? as usize;
        Ok(self.take(n)?.to_vec())
    }
    fn text(&mut self) -> Result<String, DecodeError> {
        Ok(String::from_utf8_lossy(&self.bytes()?).into_owned())
    }
    /// A count of items each at least size bytes long, checked against what is left.
    fn count(&mut self, size: usize) -> Result<usize, DecodeError> {
        let n = self.u32()? as usize;
        if n.saturating_mul(size) > self.0.len() {
            return Err(DecodeError);
        }
        Ok(n)
    }
}

impl Msg {
    pub fn encode(&self) -> Vec<u8> {
        let mut w = Writer(Vec::with_capacity(64));
        match self {
            Msg::Confirm { proof } => w.u8(1).bytes(proof),
            Msg::Welcome { proof, block_size } => w.u8(2).bytes(proof).u32(*block_size),
            Msg::Hello { udp_port, punch, max_rate } => w.u8(3).u16(*udp_port).u8(*punch as u8).u64(*max_rate),
            Msg::Ready { punch_port } => w.u8(4).u16(*punch_port),
            Msg::PunchResult { text, probe } => w.u8(5).bytes(text.as_bytes()).u16(*probe),
            Msg::List => w.u8(6),
            Msg::Listing { entries } => {
                w.u8(7).u32(entries.len() as u32);
                for (name, size) in entries {
                    w.bytes(name).u64(*size);
                }
                &mut w
            }
            Msg::Get { file, name, resume_offset, resume_size } => {
                w.u8(8).u32(*file).bytes(name).u64(*resume_offset).u64(*resume_size)
            }
            Msg::FileInfo { file, size, start_block } => w.u8(9).u32(*file).u64(*size).u64(*start_block),
            Msg::Refuse { file, message } => w.u8(10).u32(*file).bytes(message.as_bytes()),
            Msg::Feedback { file, interval_us, received_bytes, arrived, lost, have, ranges } => {
                w.u8(11).u32(*file).u32(*interval_us).u64(*received_bytes).u32(*arrived).u32(*lost).u64(*have);
                w.u32(ranges.len() as u32);
                for (start, count) in ranges {
                    w.u64(*start).u32(*count);
                }
                &mut w
            }
            Msg::EndOfData { file } => w.u8(12).u32(*file),
            Msg::Complete { file } => w.u8(13).u32(*file),
            Msg::Abort { file } => w.u8(14).u32(*file),
            Msg::Finished { file, packets, resent } => w.u8(15).u32(*file).u64(*packets).u64(*resent),
            Msg::Fail { message } => w.u8(16).bytes(message.as_bytes()),
            Msg::Bye => w.u8(17),
            Msg::Path { block_size } => w.u8(18).u32(*block_size),
        };
        w.0
    }

    pub fn decode(data: &[u8]) -> Result<Msg, DecodeError> {
        let mut r = Reader(data);
        let msg = match r.u8()? {
            1 => Msg::Confirm { proof: r.bytes()? },
            2 => Msg::Welcome { proof: r.bytes()?, block_size: r.u32()? },
            3 => Msg::Hello { udp_port: r.u16()?, punch: r.u8()? != 0, max_rate: r.u64()? },
            4 => Msg::Ready { punch_port: r.u16()? },
            5 => Msg::PunchResult { text: r.text()?, probe: r.u16()? },
            6 => Msg::List,
            7 => {
                let n = r.count(12)?;
                let mut entries = Vec::with_capacity(n);
                for _ in 0..n {
                    entries.push((r.bytes()?, r.u64()?));
                }
                Msg::Listing { entries }
            }
            8 => Msg::Get { file: r.u32()?, name: r.bytes()?, resume_offset: r.u64()?, resume_size: r.u64()? },
            9 => Msg::FileInfo { file: r.u32()?, size: r.u64()?, start_block: r.u64()? },
            10 => Msg::Refuse { file: r.u32()?, message: r.text()? },
            11 => {
                let (file, interval_us, received_bytes, arrived, lost, have) =
                    (r.u32()?, r.u32()?, r.u64()?, r.u32()?, r.u32()?, r.u64()?);
                let n = r.count(12)?;
                let mut ranges = Vec::with_capacity(n);
                for _ in 0..n {
                    ranges.push((r.u64()?, r.u32()?));
                }
                Msg::Feedback { file, interval_us, received_bytes, arrived, lost, have, ranges }
            }
            12 => Msg::EndOfData { file: r.u32()? },
            13 => Msg::Complete { file: r.u32()? },
            14 => Msg::Abort { file: r.u32()? },
            15 => Msg::Finished { file: r.u32()?, packets: r.u64()?, resent: r.u64()? },
            16 => Msg::Fail { message: r.text()? },
            17 => Msg::Bye,
            18 => Msg::Path { block_size: r.u32()? },
            _ => return Err(DecodeError),
        };
        if !r.0.is_empty() {
            return Err(DecodeError);
        }
        Ok(msg)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn round_trips() {
        let all = vec![
            Msg::Confirm { proof: vec![1, 2, 3] },
            Msg::Welcome { proof: vec![9; 32], block_size: 1400 },
            Msg::Hello { udp_port: 5000, punch: true, max_rate: 12345 },
            Msg::Ready { punch_port: 7 },
            Msg::PunchResult { text: "sending to x".into(), probe: 1440 },
            Msg::Path { block_size: 1352 },
            Msg::List,
            Msg::Listing { entries: vec![(b"a".to_vec(), 1), (vec![0xff, 0], 2)] },
            Msg::Get { file: 3, name: b"/x/y".to_vec(), resume_offset: 10, resume_size: 20 },
            Msg::FileInfo { file: 3, size: 99, start_block: 1 },
            Msg::Refuse { file: 3, message: "no".into() },
            Msg::Feedback { file: 1, interval_us: 20000, received_bytes: 5, arrived: 6, lost: 1, have: 7, ranges: vec![(1, 2), (5, 9)] },
            Msg::EndOfData { file: 1 },
            Msg::Complete { file: 1 },
            Msg::Abort { file: 1 },
            Msg::Finished { file: 1, packets: 2, resent: 3 },
            Msg::Fail { message: "bad".into() },
            Msg::Bye,
        ];
        for msg in all {
            assert_eq!(Msg::decode(&msg.encode()).unwrap(), msg);
        }
    }

    #[test]
    fn rejects_garbage() {
        assert!(Msg::decode(&[]).is_err());
        assert!(Msg::decode(&[99]).is_err());
        assert!(Msg::decode(&[7, 0xff, 0xff, 0xff, 0xff]).is_err());
        let mut extra = Msg::Bye.encode();
        extra.push(0);
        assert!(Msg::decode(&extra).is_err());
    }
}
