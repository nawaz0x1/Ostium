//! Cryptography helpers: AES-256-GCM encryption for provider keys, Argon2id password hashing,
//! random API-key / session-token generation, and SHA-256 hashing.

use aes_gcm::aead::{Aead, KeyInit};
use aes_gcm::{Aes256Gcm, Key, Nonce};
use argon2::Argon2;
use argon2::password_hash::rand_core::OsRng;
use argon2::password_hash::{PasswordHash, PasswordHasher, PasswordVerifier, SaltString};
use base64::Engine;
use rand::RngCore;
use sha2::{Digest, Sha256};
use thiserror::Error;

const CIPHERTEXT_VERSION_V1: u8 = 0x01;
const NONCE_LEN: usize = 12;

#[derive(Debug, Error)]
pub enum CryptoError {
    #[error("invalid encryption key configuration: {0}")]
    InvalidKey(String),
    #[error("encryption failed")]
    EncryptFailed,
    #[error("decryption failed (wrong OSTIUM_ENCRYPTION_KEY or corrupted ciphertext)")]
    DecryptFailed,
    #[error("password hashing failed: {0}")]
    PasswordHash(String),
}

/// 32-byte master key (`OSTIUM_ENCRYPTION_KEY`) for encrypting upstream provider API keys at rest.
#[derive(Clone)]
pub struct EncryptionKey([u8; 32]);

impl EncryptionKey {
    pub const fn from_bytes(bytes: [u8; 32]) -> Self {
        Self(bytes)
    }

    /// Parses `OSTIUM_ENCRYPTION_KEY` from 64-char hex, 32-byte base64, or derives 32 bytes via SHA-256.
    pub fn from_secret_str(raw: &str) -> Result<Self, CryptoError> {
        let trimmed = raw.trim();
        if trimmed.is_empty() {
            return Err(CryptoError::InvalidKey(
                "OSTIUM_ENCRYPTION_KEY must not be empty".into(),
            ));
        }
        if trimmed.len() == 64
            && let Ok(decoded) = hex::decode(trimmed)
            && let Ok(arr) = <[u8; 32]>::try_from(decoded.as_slice())
        {
            return Ok(Self(arr));
        }
        if let Ok(decoded) = base64::engine::general_purpose::STANDARD.decode(trimmed)
            && let Ok(arr) = <[u8; 32]>::try_from(decoded.as_slice())
        {
            return Ok(Self(arr));
        }
        let mut h = Sha256::new();
        h.update(b"ostium-enc-key-v1:");
        h.update(trimmed.as_bytes());
        let digest = h.finalize();
        let mut arr = [0u8; 32];
        arr.copy_from_slice(&digest);
        Ok(Self(arr))
    }

    /// Loads the master key from `OSTIUM_ENCRYPTION_KEY` and fails closed when missing.
    ///
    /// Local development may explicitly opt into the generated dev fallback with
    /// `OSTIUM_ALLOW_INSECURE_DEV_KEY=1`; production must always supply a real 32-byte key.
    pub fn from_env_or_dev_default() -> Result<Self, CryptoError> {
        match std::env::var("OSTIUM_ENCRYPTION_KEY") {
            Ok(val) if !val.trim().is_empty() => Self::from_secret_str(&val),
            _ => {
                let allow_dev = std::env::var("OSTIUM_ALLOW_INSECURE_DEV_KEY")
                    .map(|v| {
                        matches!(
                            v.trim().to_ascii_lowercase().as_str(),
                            "1" | "true" | "yes" | "on"
                        )
                    })
                    .unwrap_or(false);
                if allow_dev {
                    tracing::warn!(
                        "OSTIUM_ENCRYPTION_KEY not set; using insecure dev fallback because OSTIUM_ALLOW_INSECURE_DEV_KEY is enabled"
                    );
                    Self::from_secret_str("ostium-dev-insecure-default-key-change-me")
                } else {
                    Err(CryptoError::InvalidKey(
                        "OSTIUM_ENCRYPTION_KEY is required (use `openssl rand -hex 32`); set OSTIUM_ALLOW_INSECURE_DEV_KEY=1 only for local development".into()
                    ))
                }
            }
        }
    }

    /// Encrypts plaintext into `[0x01, 12-byte random nonce, AES-256-GCM ciphertext+tag]`.
    pub fn encrypt(&self, plaintext: &str) -> Result<Vec<u8>, CryptoError> {
        let cipher = Aes256Gcm::new(Key::<Aes256Gcm>::from_slice(&self.0));
        let mut nonce_bytes = [0u8; NONCE_LEN];
        rand::thread_rng().fill_bytes(&mut nonce_bytes);
        let nonce = Nonce::from_slice(&nonce_bytes);
        let ct = cipher
            .encrypt(nonce, plaintext.as_bytes())
            .map_err(|_| CryptoError::EncryptFailed)?;
        let mut out = Vec::with_capacity(1 + NONCE_LEN + ct.len());
        out.push(CIPHERTEXT_VERSION_V1);
        out.extend_from_slice(&nonce_bytes);
        out.extend_from_slice(&ct);
        Ok(out)
    }

    pub fn decrypt(&self, blob: &[u8]) -> Result<String, CryptoError> {
        if blob.len() < 1 + NONCE_LEN + 16 || blob[0] != CIPHERTEXT_VERSION_V1 {
            return Err(CryptoError::DecryptFailed);
        }
        let cipher = Aes256Gcm::new(Key::<Aes256Gcm>::from_slice(&self.0));
        let nonce = Nonce::from_slice(&blob[1..1 + NONCE_LEN]);
        let pt = cipher
            .decrypt(nonce, &blob[1 + NONCE_LEN..])
            .map_err(|_| CryptoError::DecryptFailed)?;
        String::from_utf8(pt).map_err(|_| CryptoError::DecryptFailed)
    }
}

pub fn sha256_hex(input: &str) -> String {
    let mut h = Sha256::new();
    h.update(input.as_bytes());
    hex::encode(h.finalize())
}

pub fn hash_password(password: &str) -> Result<String, CryptoError> {
    let salt = SaltString::generate(&mut OsRng);
    Argon2::default()
        .hash_password(password.as_bytes(), &salt)
        .map(|h| h.to_string())
        .map_err(|e| CryptoError::PasswordHash(e.to_string()))
}

pub fn verify_password(password: &str, password_hash: &str) -> bool {
    let Ok(parsed) = PasswordHash::new(password_hash) else {
        return false;
    };
    Argon2::default()
        .verify_password(password.as_bytes(), &parsed)
        .is_ok()
}

/// Generates a new user API key: `(raw_secret, key_prefix, key_sha256_hex)`.
///
/// Format: `sk-ost-<48 random hex chars>`. Prefix stored for UI identification: `sk-ost-a1b2c3`.
pub fn generate_api_key() -> (String, String, String) {
    let mut raw = [0u8; 24];
    rand::thread_rng().fill_bytes(&mut raw);
    let hex_part = hex::encode(raw);
    let full = format!("sk-ost-{hex_part}");
    let prefix = format!("sk-ost-{}", &hex_part[..6]);
    let hash = sha256_hex(&full);
    (full, prefix, hash)
}

/// Generates a random 256-bit token: `(raw_hex, sha256_hex)`.
pub fn generate_random_token() -> (String, String) {
    let mut bytes = [0u8; 32];
    rand::thread_rng().fill_bytes(&mut bytes);
    let raw = hex::encode(bytes);
    let hash = sha256_hex(&raw);
    (raw, hash)
}

/// Generates a compact request identifier (`req_<24 hex chars>`).
pub fn generate_request_id() -> String {
    let mut bytes = [0u8; 12];
    rand::thread_rng().fill_bytes(&mut bytes);
    format!("req_{}", hex::encode(bytes))
}

/// Masks a secret for safe display (e.g. `"sk-abc...7890"`), never revealing full credentials.
pub fn mask_secret(secret: &str) -> String {
    let chars: Vec<char> = secret.chars().collect();
    if chars.len() <= 8 {
        return "••••••••".to_string();
    }
    let head: String = chars[..4].iter().collect();
    let tail: String = chars[chars.len() - 4..].iter().collect();
    format!("{head}••••{tail}")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn aes_gcm_roundtrip_and_wrong_key_rejection() {
        let key1 = EncryptionKey::from_secret_str("secret-master-key-1").unwrap();
        let key2 = EncryptionKey::from_secret_str("secret-master-key-2").unwrap();
        let ct = key1.encrypt("sk-upstream-relace-secret").unwrap();
        assert_ne!(ct, b"sk-upstream-relace-secret");
        assert_eq!(key1.decrypt(&ct).unwrap(), "sk-upstream-relace-secret");
        assert!(key2.decrypt(&ct).is_err());
    }

    #[test]
    fn argon2_password_roundtrip() {
        let hash = hash_password("correct-horse-battery-staple").unwrap();
        assert!(verify_password("correct-horse-battery-staple", &hash));
        assert!(!verify_password("wrong-password", &hash));
    }
}
