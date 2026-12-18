//! UDP sockets with batched sends and receives: GSO where the kernel offers it (one call
//! sends up to 44 packets), sendmmsg otherwise, and recvmmsg to receive.
//!
//! Those calls are Linux's own. On macOS, which has none of them, packets go out one call
//! each and come in through recvmsg, as many as are waiting per call. Windows does the same
//! with the standard library's calls.

use std::io;
use std::net::{IpAddr, Ipv6Addr, SocketAddr, UdpSocket};
#[cfg(unix)]
use std::os::fd::AsRawFd;
use std::time::Duration;

use socket2::{Domain, Protocol, SockAddr, Socket, Type};

/// The most packets sent in one call; with 1440-byte packets (the largest) that is just
/// under 64 KiB, the most one GSO send may carry.
pub const MAX_BURST: usize = 44;

/// A UDP socket on any address and a free port: IPv6 taking IPv4 too where possible.
pub fn bind_udp() -> io::Result<UdpSocket> {
    bind_udp_port(0)
}

/// A UDP socket on port, or one of the 15 after it, so a firewall can be opened for a
/// known range; any free port if all are taken.
pub fn bind_udp_near(port: u16) -> io::Result<UdpSocket> {
    for candidate in (port..=port.saturating_add(15)).filter(|p| *p != 0) {
        if let Ok(socket) = bind_udp_port(candidate) {
            return Ok(socket);
        }
    }
    bind_udp()
}

fn bind_udp_port(port: u16) -> io::Result<UdpSocket> {
    if let Ok(socket) = Socket::new(Domain::IPV6, Type::DGRAM, Some(Protocol::UDP)) {
        if socket.set_only_v6(false).is_ok()
            && socket.bind(&SockAddr::from(SocketAddr::new(IpAddr::V6(Ipv6Addr::UNSPECIFIED), port))).is_ok()
        {
            return Ok(socket.into());
        }
    }
    let socket = Socket::new(Domain::IPV4, Type::DGRAM, Some(Protocol::UDP))?;
    socket.bind(&SockAddr::from(SocketAddr::from(([0, 0, 0, 0], port))))?;
    Ok(socket.into())
}

/// An address the socket can send to: IPv4 addresses mapped when the socket is IPv6.
pub fn reachable(socket: &UdpSocket, address: SocketAddr) -> SocketAddr {
    match (socket.local_addr(), address) {
        (Ok(SocketAddr::V6(_)), SocketAddr::V4(v4)) => SocketAddr::new(IpAddr::V6(v4.ip().to_ipv6_mapped()), v4.port()),
        _ => address,
    }
}

/// An address as people write it, without IPv4 mapping.
pub fn plain(address: SocketAddr) -> SocketAddr {
    match address {
        SocketAddr::V6(v6) => match v6.ip().to_ipv4_mapped() {
            Some(v4) => SocketAddr::new(IpAddr::V4(v4), v6.port()),
            None => address,
        },
        _ => address,
    }
}

/// Ask for large socket buffers; the kernel caps them at net.core.rmem_max and wmem_max.
/// Returns the receive buffer granted.
pub fn set_buffers(socket: &UdpSocket, receive: usize, send: usize) -> usize {
    let socket = socket2::SockRef::from(socket);
    let _ = socket.set_recv_buffer_size(receive);
    let _ = socket.set_send_buffer_size(send);
    socket.recv_buffer_size().unwrap_or(0)
}

pub fn set_timeout(socket: &UdpSocket, timeout: Duration) -> io::Result<()> {
    socket.set_read_timeout(Some(timeout))
}

/// Set the don't-fragment bit on every packet and never fragment locally, whatever the
/// kernel believes the path's MTU to be: a packet too big for the path is dropped rather
/// than split. Fragments are lost far more easily than packets (losing either half loses
/// both, and a receiver's reassembly space soon fills), so the sender probes for a size
/// that fits instead.
#[cfg(target_os = "linux")]
pub fn set_no_fragment(socket: &UdpSocket) {
    let fd = socket.as_raw_fd();
    let probe: libc::c_int = 3; // IP_PMTUDISC_PROBE and IPV6_PMTUDISC_PROBE
    for (level, name) in [(libc::IPPROTO_IP, libc::IP_MTU_DISCOVER), (libc::IPPROTO_IPV6, libc::IPV6_MTU_DISCOVER)] {
        // SAFETY: setsockopt with a pointer to a c_int and its size. The option a socket
        // does not have (IPv6 on an IPv4 socket) fails harmlessly.
        unsafe {
            libc::setsockopt(
                fd,
                level,
                name,
                &probe as *const libc::c_int as *const libc::c_void,
                std::mem::size_of::<libc::c_int>() as libc::socklen_t,
            );
        }
    }
}

#[cfg(target_os = "linux")]
const SOL_UDP: libc::c_int = 17;
#[cfg(target_os = "linux")]
const UDP_SEGMENT: libc::c_int = 103;

/// Have the kernel split each send into packets of size bytes; false if it cannot.
#[cfg(target_os = "linux")]
pub fn enable_gso(socket: &UdpSocket, size: usize) -> bool {
    set_segment(socket, size as libc::c_int)
}

#[cfg(target_os = "linux")]
pub fn disable_gso(socket: &UdpSocket) {
    set_segment(socket, 0);
}

#[cfg(target_os = "linux")]
fn set_segment(socket: &UdpSocket, size: libc::c_int) -> bool {
    // SAFETY: setsockopt with a pointer to a c_int and its size.
    unsafe {
        libc::setsockopt(
            socket.as_raw_fd(),
            SOL_UDP,
            UDP_SEGMENT,
            &size as *const libc::c_int as *const libc::c_void,
            std::mem::size_of::<libc::c_int>() as libc::socklen_t,
        ) == 0
    }
}

/// Send packets of equal length (the last may be shorter), laid out back to back in data.
/// With GSO on, data goes in one call; otherwise packet by packet through sendmmsg.
#[cfg(target_os = "linux")]
pub fn send_packets(socket: &UdpSocket, data: &[u8], packet: usize, gso: bool, to: SocketAddr) -> io::Result<()> {
    if gso || data.len() <= packet {
        let sent = socket.send_to(data, to)?;
        if sent != data.len() {
            return Err(io::Error::new(io::ErrorKind::WriteZero, "short UDP send"));
        }
        return Ok(());
    }
    let address = SockAddr::from(to);
    let mut iovecs: Vec<libc::iovec> = data
        .chunks(packet)
        .map(|chunk| libc::iovec { iov_base: chunk.as_ptr() as *mut libc::c_void, iov_len: chunk.len() })
        .collect();
    // SAFETY: zeroed mmsghdr structures are valid; each points at one iovec above and at
    // the address, all of which outlive the call.
    let mut headers: Vec<libc::mmsghdr> = iovecs
        .iter_mut()
        .map(|iovec| {
            let mut header: libc::mmsghdr = unsafe { std::mem::zeroed() };
            header.msg_hdr.msg_name = address.as_ptr() as *mut libc::c_void;
            header.msg_hdr.msg_namelen = address.len();
            header.msg_hdr.msg_iov = iovec;
            header.msg_hdr.msg_iovlen = 1;
            header
        })
        .collect();
    let mut done = 0;
    while done < headers.len() {
        // SAFETY: the headers from done onwards are initialised as above.
        let sent = unsafe {
            libc::sendmmsg(socket.as_raw_fd(), headers[done..].as_mut_ptr(), (headers.len() - done) as libc::c_uint, 0)
        };
        if sent < 0 {
            let error = io::Error::last_os_error();
            if error.kind() == io::ErrorKind::Interrupted {
                continue;
            }
            return Err(error);
        }
        done += sent as usize;
    }
    Ok(())
}

/// Buffers for receiving many packets in one call.
#[cfg(target_os = "linux")]
pub struct RecvBatch {
    data: Vec<u8>,
    slot: usize,
    lengths: Vec<usize>,
    iovecs: Vec<libc::iovec>,
    headers: Vec<libc::mmsghdr>,
}

#[cfg(target_os = "linux")]
impl RecvBatch {
    pub fn new(count: usize, slot: usize) -> RecvBatch {
        let mut data = vec![0u8; count * slot];
        let mut iovecs: Vec<libc::iovec> = (0..count)
            .map(|i| libc::iovec { iov_base: data[i * slot..].as_mut_ptr() as *mut libc::c_void, iov_len: slot })
            .collect();
        let headers = iovecs
            .iter_mut()
            .map(|iovec| {
                // SAFETY: a zeroed mmsghdr is valid; it points at its iovec, which lives
                // in this struct and is never moved or resized.
                let mut header: libc::mmsghdr = unsafe { std::mem::zeroed() };
                header.msg_hdr.msg_iov = iovec;
                header.msg_hdr.msg_iovlen = 1;
                header
            })
            .collect();
        RecvBatch { data, slot, lengths: vec![0; count], iovecs, headers }
    }

    /// Wait for packets, up to the socket's read timeout; how many arrived (0 on timeout).
    pub fn recv(&mut self, socket: &UdpSocket) -> io::Result<usize> {
        for header in &mut self.headers {
            header.msg_len = 0;
            header.msg_hdr.msg_flags = 0;
        }
        debug_assert_eq!(self.iovecs.len(), self.headers.len());
        // SAFETY: the headers point at iovecs over self.data, all owned by self.
        let count = unsafe {
            libc::recvmmsg(
                socket.as_raw_fd(),
                self.headers.as_mut_ptr(),
                self.headers.len() as libc::c_uint,
                libc::MSG_WAITFORONE,
                std::ptr::null_mut(),
            )
        };
        if count < 0 {
            let error = io::Error::last_os_error();
            return match error.kind() {
                io::ErrorKind::WouldBlock | io::ErrorKind::TimedOut | io::ErrorKind::Interrupted => Ok(0),
                // An ICMP error from an earlier send; nothing to do with receiving.
                io::ErrorKind::ConnectionRefused => Ok(0),
                _ => Err(error),
            };
        }
        for (i, header) in self.headers.iter().take(count as usize).enumerate() {
            let truncated = header.msg_hdr.msg_flags & libc::MSG_TRUNC != 0;
            self.lengths[i] = if truncated { 0 } else { header.msg_len as usize };
        }
        Ok(count as usize)
    }

    pub fn packet(&mut self, index: usize) -> &mut [u8] {
        let start = index * self.slot;
        &mut self.data[start..start + self.lengths[index]]
    }
}

// macOS: the same interface without Linux's batch calls.

/// Set the don't-fragment bit on every packet and never fragment locally, as on Linux.
#[cfg(target_os = "macos")]
pub fn set_no_fragment(socket: &UdpSocket) {
    let fd = socket.as_raw_fd();
    let on: libc::c_int = 1;
    for (level, name) in [(libc::IPPROTO_IP, libc::IP_DONTFRAG), (libc::IPPROTO_IPV6, libc::IPV6_DONTFRAG)] {
        // SAFETY: setsockopt with a pointer to a c_int and its size. The option a socket
        // does not have (IPv6 on an IPv4 socket) fails harmlessly.
        unsafe {
            libc::setsockopt(
                fd,
                level,
                name,
                &on as *const libc::c_int as *const libc::c_void,
                std::mem::size_of::<libc::c_int>() as libc::socklen_t,
            );
        }
    }
}

/// macOS cannot segment sends.
#[cfg(target_os = "macos")]
pub fn enable_gso(_socket: &UdpSocket, _size: usize) -> bool {
    false
}

#[cfg(target_os = "macos")]
pub fn disable_gso(_socket: &UdpSocket) {}

/// Send packets of equal length (the last may be shorter), laid out back to back in data,
/// one call each. Once some are out, a full send buffer is waited out here rather than
/// returned, so a caller that retries the whole burst never sends a packet twice.
#[cfg(target_os = "macos")]
pub fn send_packets(socket: &UdpSocket, data: &[u8], packet: usize, _gso: bool, to: SocketAddr) -> io::Result<()> {
    for (index, chunk) in data.chunks(packet).enumerate() {
        let mut waits = 0;
        loop {
            match socket.send_to(chunk, to) {
                Ok(sent) if sent == chunk.len() => break,
                Ok(_) => return Err(io::Error::new(io::ErrorKind::WriteZero, "short UDP send")),
                Err(error) if error.kind() == io::ErrorKind::Interrupted => {}
                Err(error)
                    if index > 0
                        && waits < 1000
                        && matches!(error.raw_os_error(), Some(libc::ENOBUFS) | Some(libc::EAGAIN)) =>
                {
                    waits += 1;
                    std::thread::sleep(Duration::from_micros(500));
                }
                Err(error) => return Err(error),
            }
        }
    }
    Ok(())
}

/// Buffers for receiving many packets in one call.
#[cfg(target_os = "macos")]
pub struct RecvBatch {
    data: Vec<u8>,
    slot: usize,
    lengths: Vec<usize>,
}

#[cfg(target_os = "macos")]
impl RecvBatch {
    pub fn new(count: usize, slot: usize) -> RecvBatch {
        RecvBatch { data: vec![0u8; count * slot], slot, lengths: vec![0; count] }
    }

    /// Wait for packets, up to the socket's read timeout, then take any others already
    /// waiting; how many arrived (0 on timeout).
    pub fn recv(&mut self, socket: &UdpSocket) -> io::Result<usize> {
        let mut count = 0;
        while count < self.lengths.len() {
            let flags = if count == 0 { 0 } else { libc::MSG_DONTWAIT };
            let mut iovec =
                libc::iovec { iov_base: self.data[count * self.slot..].as_mut_ptr() as *mut libc::c_void, iov_len: self.slot };
            // SAFETY: a zeroed msghdr is valid; it points at the iovec above, over this
            // packet's slot in self.data, all of which outlive the call.
            let mut header: libc::msghdr = unsafe { std::mem::zeroed() };
            header.msg_iov = &mut iovec;
            header.msg_iovlen = 1;
            let received = unsafe { libc::recvmsg(socket.as_raw_fd(), &mut header, flags) };
            if received < 0 {
                let error = io::Error::last_os_error();
                return match error.kind() {
                    io::ErrorKind::Interrupted if count == 0 => continue,
                    io::ErrorKind::WouldBlock | io::ErrorKind::TimedOut | io::ErrorKind::Interrupted => Ok(count),
                    // An ICMP error from an earlier send; nothing to do with receiving.
                    io::ErrorKind::ConnectionRefused => Ok(count),
                    _ if count > 0 => Ok(count),
                    _ => Err(error),
                };
            }
            let truncated = header.msg_flags & libc::MSG_TRUNC != 0;
            self.lengths[count] = if truncated { 0 } else { received as usize };
            count += 1;
        }
        Ok(count)
    }

    pub fn packet(&mut self, index: usize) -> &mut [u8] {
        let start = index * self.slot;
        &mut self.data[start..start + self.lengths[index]]
    }
}

// Windows: one call per packet, as on macOS.

/// Set the don't-fragment bit on every packet, as on Linux and macOS. Windows has no option
/// for IPv6 (which never fragments in transit) and sets it for IPv4, mapped addresses too.
#[cfg(windows)]
pub fn set_no_fragment(socket: &UdpSocket) {
    use std::os::windows::io::AsRawSocket;
    use windows_sys::Win32::Networking::WinSock::{setsockopt, IPPROTO_IP, IP_DONTFRAGMENT, SOCKET};
    let on: i32 = 1;
    // SAFETY: setsockopt with a pointer to an i32 and its size; failure is harmless.
    unsafe {
        setsockopt(
            socket.as_raw_socket() as SOCKET,
            IPPROTO_IP,
            IP_DONTFRAGMENT,
            &on as *const i32 as *const u8,
            std::mem::size_of::<i32>() as i32,
        );
    }
}

/// Windows cannot segment sends this way.
#[cfg(windows)]
pub fn enable_gso(_socket: &UdpSocket, _size: usize) -> bool {
    false
}

#[cfg(windows)]
pub fn disable_gso(_socket: &UdpSocket) {}

/// Send packets of equal length (the last may be shorter), laid out back to back in data,
/// one call each; a full send buffer is waited out once some are out, as on macOS.
#[cfg(windows)]
pub fn send_packets(socket: &UdpSocket, data: &[u8], packet: usize, _gso: bool, to: SocketAddr) -> io::Result<()> {
    for (index, chunk) in data.chunks(packet).enumerate() {
        let mut waits = 0;
        loop {
            match socket.send_to(chunk, to) {
                Ok(sent) if sent == chunk.len() => break,
                Ok(_) => return Err(io::Error::new(io::ErrorKind::WriteZero, "short UDP send")),
                Err(error) if error.kind() == io::ErrorKind::Interrupted => {}
                // WSAENOBUFS and WSAEWOULDBLOCK
                Err(error) if index > 0 && waits < 1000 && matches!(error.raw_os_error(), Some(10055) | Some(10035)) => {
                    waits += 1;
                    std::thread::sleep(Duration::from_micros(500));
                }
                Err(error) => return Err(error),
            }
        }
    }
    Ok(())
}

/// Buffers for receiving many packets: the first waited for, then those already waiting.
#[cfg(windows)]
pub struct RecvBatch {
    data: Vec<u8>,
    slot: usize,
    lengths: Vec<usize>,
}

#[cfg(windows)]
impl RecvBatch {
    pub fn new(count: usize, slot: usize) -> RecvBatch {
        RecvBatch { data: vec![0u8; count * slot], slot, lengths: vec![0; count] }
    }

    /// Wait for packets, up to the socket's read timeout, then take any others already
    /// waiting; how many arrived (0 on timeout).
    pub fn recv(&mut self, socket: &UdpSocket) -> io::Result<usize> {
        let mut count = 0;
        while count < self.lengths.len() {
            if count == 1 {
                socket.set_nonblocking(true)?;
            }
            let slot = &mut self.data[count * self.slot..(count + 1) * self.slot];
            match socket.recv_from(slot) {
                Ok((received, _)) => {
                    self.lengths[count] = received;
                    count += 1;
                }
                // WSAEMSGSIZE: a packet larger than a slot, dropped like a truncated one.
                Err(error) if error.raw_os_error() == Some(10040) => {
                    self.lengths[count] = 0;
                    count += 1;
                }
                Err(error) => {
                    let result = match error.kind() {
                        io::ErrorKind::Interrupted if count == 0 => continue,
                        io::ErrorKind::WouldBlock | io::ErrorKind::TimedOut | io::ErrorKind::Interrupted => Ok(count),
                        // An ICMP error from an earlier send; nothing to do with receiving.
                        io::ErrorKind::ConnectionReset | io::ErrorKind::ConnectionRefused if count == 0 => continue,
                        _ if count > 0 => Ok(count),
                        _ => Err(error),
                    };
                    if count > 0 {
                        socket.set_nonblocking(false)?;
                    }
                    return result;
                }
            }
        }
        if count > 1 {
            socket.set_nonblocking(false)?;
        }
        Ok(count)
    }

    pub fn packet(&mut self, index: usize) -> &mut [u8] {
        let start = index * self.slot;
        &mut self.data[start..start + self.lengths[index]]
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn sends_and_receives_batches() {
        let receiver = UdpSocket::bind("127.0.0.1:0").unwrap();
        set_timeout(&receiver, Duration::from_millis(500)).unwrap();
        let sender = bind_udp().unwrap();
        let to = reachable(&sender, receiver.local_addr().unwrap());
        let mut data = Vec::new();
        for i in 0..5u8 {
            data.extend(std::iter::repeat(i).take(if i == 4 { 10 } else { 100 }));
        }
        for gso in [false, enable_gso(&sender, 100)] {
            send_packets(&sender, &data, 100, gso, to).unwrap();
            let mut batch = RecvBatch::new(8, 2048);
            let mut got = Vec::new();
            while got.len() < 5 {
                let n = batch.recv(&receiver).unwrap();
                assert!(n > 0);
                for i in 0..n {
                    got.push(batch.packet(i).to_vec());
                }
            }
            assert_eq!(got.len(), 5);
            assert_eq!(got[4], vec![4u8; 10]);
            assert_eq!(got[1], vec![1u8; 100]);
        }
    }
}
