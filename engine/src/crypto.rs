//! The handshake and the ciphers it yields.
//!
//! Each side sends a hello: magic, version, an ephemeral X25519 public key and 32 random
//! bytes. Keys come from HKDF-SHA256 over the X25519 result and a hash of the passphrase,
//! salted with the hash of both hellos, so they are fresh for every session and an
//! eavesdropper learns nothing even when the passphrase is empty. The client then proves
//! it knows the passphrase with an HMAC of the hellos; the server checks it before
//! answering with its own, so someone posing as a client gets nothing to guess offline.

use ring::aead::{Aad, LessSafeKey, Nonce, UnboundKey, AES_256_GCM};
use ring::rand::{SecureRandom, SystemRandom};
use ring::{agreement, digest, hkdf, hmac};

pub const MAGIC: &[u8; 4] = b"TSNG";
pub const PROTOCOL: u16 = 2;
pub const HELLO_LEN: usize = 4 + 2 + 32 + 32;

/// Nonce prefixes; the counter after one never repeats under a key.
pub const PREFIX_STREAM: u32 = 0;
pub const PREFIX_PUNCH: u32 = 0xffff_ffff;

/// AES-256-GCM under one key, with nonces from a 32-bit prefix and a 64-bit counter.
pub struct Cipher(LessSafeKey);

impl Cipher {
    pub fn new(key: &[u8; 32]) -> Cipher {
        Cipher(LessSafeKey::new(UnboundKey::new(&AES_256_GCM, key).expect("AES-256 key")))
    }

    fn nonce(prefix: u32, counter: u64) -> Nonce {
        let mut bytes = [0u8; 12];
        bytes[..4].copy_from_slice(&prefix.to_be_bytes());
        bytes[4..].copy_from_slice(&counter.to_be_bytes());
        Nonce::assume_unique_for_key(bytes)
    }

    /// Encrypt data in place and return its tag. Each (prefix, counter) must be used once.
    pub fn seal(&self, prefix: u32, counter: u64, aad: &[u8], data: &mut [u8]) -> [u8; 16] {
        let tag = self
            .0
            .seal_in_place_separate_tag(Self::nonce(prefix, counter), Aad::from(aad), data)
            .expect("AES-GCM seal");
        let mut out = [0u8; 16];
        out.copy_from_slice(tag.as_ref());
        out
    }

    /// Decrypt data (ending with its tag) in place; the plaintext, or None if forged.
    pub fn open<'a>(&self, prefix: u32, counter: u64, aad: &[u8], data: &'a mut [u8]) -> Option<&'a mut [u8]> {
        self.0.open_in_place(Self::nonce(prefix, counter), Aad::from(aad), data).ok()
    }
}

/// What a handshake yields.
pub struct Keys {
    /// Control messages from the client, and from the server.
    pub client_stream: [u8; 32],
    pub server_stream: [u8; 32],
    /// UDP data from the sender (always the server).
    pub data: [u8; 32],
    /// UDP hole punches from the client.
    pub punch: [u8; 32],
    client_confirm: hmac::Key,
    server_confirm: hmac::Key,
    transcript: [u8; 32],
}

impl Keys {
    pub fn client_proof(&self) -> Vec<u8> {
        hmac::sign(&self.client_confirm, &self.transcript).as_ref().to_vec()
    }

    pub fn server_proof(&self) -> Vec<u8> {
        hmac::sign(&self.server_confirm, &self.transcript).as_ref().to_vec()
    }

    /// Constant-time checks of the other side's proof.
    pub fn check_client(&self, proof: &[u8]) -> bool {
        hmac::verify(&self.client_confirm, &self.transcript, proof).is_ok()
    }

    pub fn check_server(&self, proof: &[u8]) -> bool {
        hmac::verify(&self.server_confirm, &self.transcript, proof).is_ok()
    }
}

/// Our half of a handshake: the hello to send, and the key to finish with.
pub struct Hello {
    pub bytes: Vec<u8>,
    private: agreement::EphemeralPrivateKey,
}

impl Hello {
    pub fn new(rng: &SystemRandom) -> Result<Hello, String> {
        let private = agreement::EphemeralPrivateKey::generate(&agreement::X25519, rng)
            .map_err(|_| "Could not make a key".to_string())?;
        let public = private.compute_public_key().map_err(|_| "Could not make a key".to_string())?;
        let mut random = [0u8; 32];
        rng.fill(&mut random).map_err(|_| "Could not read random bytes".to_string())?;
        let mut bytes = Vec::with_capacity(HELLO_LEN);
        bytes.extend_from_slice(MAGIC);
        bytes.extend_from_slice(&PROTOCOL.to_be_bytes());
        bytes.extend_from_slice(public.as_ref());
        bytes.extend_from_slice(&random);
        Ok(Hello { bytes, private })
    }

    /// Finish with the other side's hello. client_hello and server_hello are both
    /// hellos in order, ours among them.
    pub fn finish(self, theirs: &[u8], secret: &[u8], client_hello: &[u8], server_hello: &[u8]) -> Result<Keys, String> {
        let public = parse_hello(theirs)?;
        let peer = agreement::UnparsedPublicKey::new(&agreement::X25519, public);
        let mut transcript_input = Vec::with_capacity(2 * HELLO_LEN);
        transcript_input.extend_from_slice(client_hello);
        transcript_input.extend_from_slice(server_hello);
        let mut transcript = [0u8; 32];
        transcript.copy_from_slice(digest::digest(&digest::SHA256, &transcript_input).as_ref());
        agreement::agree_ephemeral(self.private, &peer, |shared| derive(shared, secret, transcript))
            .map_err(|_| "The key exchange failed".to_string())
    }
}

/// The public key in a hello, after checking its magic and version.
pub fn parse_hello(hello: &[u8]) -> Result<[u8; 32], String> {
    if hello.len() != HELLO_LEN || &hello[..4] != MAGIC {
        return Err("The other side is not a tsunami-ng 2 program (an older Tsunami?)".into());
    }
    let version = u16::from_be_bytes([hello[4], hello[5]]);
    if version != PROTOCOL {
        return Err(format!(
            "The other side speaks protocol version {version} and this program speaks {PROTOCOL}; \
             install the same tsunami-ng version on both"
        ));
    }
    Ok(hello[6..38].try_into().unwrap())
}

struct Len(usize);

impl hkdf::KeyType for Len {
    fn len(&self) -> usize {
        self.0
    }
}

fn derive(shared: &[u8], secret: &[u8], transcript: [u8; 32]) -> Keys {
    let mut psk_input = b"tsunami-ng passphrase\0".to_vec();
    psk_input.extend_from_slice(secret);
    let psk = digest::digest(&digest::SHA256, &psk_input);
    let mut ikm = shared.to_vec();
    ikm.extend_from_slice(psk.as_ref());
    let prk = hkdf::Salt::new(hkdf::HKDF_SHA256, &transcript).extract(&ikm);
    let key = |label: &[u8]| -> [u8; 32] {
        let info = [label];
        let okm = prk.expand(&info, Len(32)).expect("HKDF length");
        let mut out = [0u8; 32];
        okm.fill(&mut out).expect("HKDF fill");
        out
    };
    Keys {
        client_stream: key(b"tsunami-ng client stream"),
        server_stream: key(b"tsunami-ng server stream"),
        data: key(b"tsunami-ng data"),
        punch: key(b"tsunami-ng punch"),
        client_confirm: hmac::Key::new(hmac::HMAC_SHA256, &key(b"tsunami-ng client confirm")),
        server_confirm: hmac::Key::new(hmac::HMAC_SHA256, &key(b"tsunami-ng server confirm")),
        transcript,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn pair(client_secret: &[u8], server_secret: &[u8]) -> (Keys, Keys) {
        let rng = SystemRandom::new();
        let client = Hello::new(&rng).unwrap();
        let server = Hello::new(&rng).unwrap();
        let (c, s) = (client.bytes.clone(), server.bytes.clone());
        let client_keys = client.finish(&s, client_secret, &c, &s).unwrap();
        let server_keys = server.finish(&c, server_secret, &c, &s).unwrap();
        (client_keys, server_keys)
    }

    #[test]
    fn same_passphrase_agrees() {
        let (client, server) = pair(b"secret", b"secret");
        assert_eq!(client.data, server.data);
        assert!(server.check_client(&client.client_proof()));
        assert!(client.check_server(&server.server_proof()));
        assert_ne!(client.client_stream, client.server_stream);
    }

    #[test]
    fn different_passphrase_fails() {
        let (client, server) = pair(b"secret", b"other");
        assert_ne!(client.data, server.data);
        assert!(!server.check_client(&client.client_proof()));
    }

    #[test]
    fn seal_and_open() {
        let cipher = Cipher::new(&[7u8; 32]);
        let mut data = b"hello world".to_vec();
        let tag = cipher.seal(1, 2, b"aad", &mut data);
        data.extend_from_slice(&tag);
        let mut forged = data.clone();
        assert_eq!(cipher.open(1, 2, b"aad", &mut data).unwrap(), b"hello world");
        forged[0] ^= 1;
        assert!(cipher.open(1, 2, b"aad", &mut forged).is_none());
    }

    #[test]
    fn rejects_other_versions() {
        let mut hello = Hello::new(&SystemRandom::new()).unwrap().bytes;
        hello[5] = 9;
        assert!(parse_hello(&hello).unwrap_err().contains("version 9"));
        assert!(parse_hello(b"nonsense").is_err());
    }
}
