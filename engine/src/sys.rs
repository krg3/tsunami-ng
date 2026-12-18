//! What differs between Unix (Linux, macOS) and Windows: file names as bytes, opening files
//! without following links, and reading and writing at an offset.
//!
//! File names travel in the protocol as bytes. On Unix they are the name's own bytes; on
//! Windows, whose names are UTF-16, they are UTF-8.

use std::ffi::OsString;
use std::fs::{File, OpenOptions};
use std::io;
use std::path::PathBuf;

/// The bytes of a name from the command line or the environment.
#[cfg(unix)]
pub fn os_bytes(value: OsString) -> Vec<u8> {
    use std::os::unix::ffi::OsStringExt;
    value.into_vec()
}

#[cfg(windows)]
pub fn os_bytes(value: OsString) -> Vec<u8> {
    value.to_string_lossy().into_owned().into_bytes()
}

/// The path that bytes from the protocol name.
#[cfg(unix)]
pub fn bytes_path(bytes: &[u8]) -> PathBuf {
    use std::os::unix::ffi::OsStringExt;
    PathBuf::from(OsString::from_vec(bytes.to_vec()))
}

#[cfg(windows)]
pub fn bytes_path(bytes: &[u8]) -> PathBuf {
    PathBuf::from(String::from_utf8_lossy(bytes).into_owned())
}

/// Whether byte is a folder separator in names: / everywhere, \ too on Windows.
pub fn is_separator(byte: u8) -> bool {
    byte == b'/' || (cfg!(windows) && byte == b'\\')
}

/// Open for reading; if no_links, refuse a symbolic link rather than follow it.
#[cfg(unix)]
pub fn open_read(path: &PathBuf, no_links: bool) -> io::Result<File> {
    use std::os::unix::fs::OpenOptionsExt;
    let flags = libc::O_CLOEXEC | if no_links { libc::O_NOFOLLOW } else { 0 };
    OpenOptions::new().read(true).custom_flags(flags).open(path)
}

#[cfg(windows)]
pub fn open_read(path: &PathBuf, no_links: bool) -> io::Result<File> {
    let mut options = OpenOptions::new();
    options.read(true);
    if no_links {
        no_follow(&mut options);
    }
    let file = options.open(path)?;
    if no_links {
        refuse_link(&file)?;
    }
    Ok(file)
}

/// Open for reading and writing, creating the file, never through a symbolic link.
#[cfg(unix)]
pub fn open_write(path: &PathBuf) -> io::Result<File> {
    use std::os::unix::fs::OpenOptionsExt;
    OpenOptions::new()
        .read(true)
        .write(true)
        .create(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_CLOEXEC)
        .open(path)
}

#[cfg(windows)]
pub fn open_write(path: &PathBuf) -> io::Result<File> {
    let mut options = OpenOptions::new();
    options.read(true).write(true).create(true);
    no_follow(&mut options);
    let file = options.open(path)?;
    refuse_link(&file)?;
    Ok(file)
}

/// Open a reparse point (a symbolic link or junction) itself rather than what it points at,
/// so refuse_link can see it.
#[cfg(windows)]
fn no_follow(options: &mut OpenOptions) {
    use std::os::windows::fs::OpenOptionsExt;
    const FILE_FLAG_OPEN_REPARSE_POINT: u32 = 0x0020_0000;
    options.custom_flags(FILE_FLAG_OPEN_REPARSE_POINT);
}

#[cfg(windows)]
fn refuse_link(file: &File) -> io::Result<()> {
    use std::os::windows::fs::MetadataExt;
    const FILE_ATTRIBUTE_REPARSE_POINT: u32 = 0x400;
    if file.metadata()?.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT != 0 {
        return Err(io::Error::new(io::ErrorKind::InvalidInput, "is a symbolic link"));
    }
    Ok(())
}

/// Read into buf at offset; how many bytes were read (0 at the end of the file).
#[cfg(unix)]
pub fn read_at(file: &File, buf: &mut [u8], offset: u64) -> io::Result<usize> {
    use std::os::unix::fs::FileExt;
    file.read_at(buf, offset)
}

#[cfg(windows)]
pub fn read_at(file: &File, buf: &mut [u8], offset: u64) -> io::Result<usize> {
    use std::os::windows::fs::FileExt;
    file.seek_read(buf, offset)
}

/// Write all of data at offset.
#[cfg(unix)]
pub fn write_all_at(file: &File, data: &[u8], offset: u64) -> io::Result<()> {
    use std::os::unix::fs::FileExt;
    file.write_all_at(data, offset)
}

#[cfg(windows)]
pub fn write_all_at(file: &File, mut data: &[u8], mut offset: u64) -> io::Result<()> {
    use std::os::windows::fs::FileExt;
    while !data.is_empty() {
        match file.seek_write(data, offset) {
            Ok(0) => return Err(io::Error::new(io::ErrorKind::WriteZero, "failed to write whole buffer")),
            Ok(written) => {
                data = &data[written..];
                offset += written as u64;
            }
            Err(error) if error.kind() == io::ErrorKind::Interrupted => {}
            Err(error) => return Err(error),
        }
    }
    Ok(())
}

/// A send failed because the socket's buffer is full for now, or an ICMP error from an
/// earlier send came back: worth trying again shortly.
pub fn send_should_retry(error: &io::Error) -> bool {
    #[cfg(unix)]
    let codes = [libc::ENOBUFS, libc::EAGAIN, libc::ECONNREFUSED];
    // WSAENOBUFS, WSAEWOULDBLOCK, WSAECONNREFUSED, WSAECONNRESET
    #[cfg(windows)]
    let codes = [10055, 10035, 10061, 10054];
    error.raw_os_error().is_some_and(|code| codes.contains(&code))
}

/// A GSO send failed because the path cannot segment after all.
pub fn gso_unsupported(error: &io::Error) -> bool {
    #[cfg(unix)]
    return matches!(error.raw_os_error(), Some(libc::EIO) | Some(libc::EINVAL));
    #[cfg(windows)]
    return {
        let _ = error;
        false
    };
}
