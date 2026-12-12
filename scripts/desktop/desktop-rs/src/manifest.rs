//! Package discovery and SHA-256 verification of the shipped payloads.

use serde::Serialize;
use sha2::{Digest, Sha256};
use std::fs::File;
use std::io::Read;
use std::path::{Path, PathBuf};

/// File name of the optional WSL root filesystem image.
pub const ROOTFS_NAME: &str = "openscidesk-wsl-rootfs-x86_64.tar.gz";
const PAYLOAD_SUFFIX: &str = ".tar.gz";
const CHUNK: usize = 64 * 1024;

/// Facts about the packaged release next to the launcher.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct PackageFacts {
    pub version: String,
    pub payload_path: PathBuf,
    pub payload_name: String,
    pub payload_digest: String,
    /// Bundle directory name (payload name without `.tar.gz`).
    pub bundle_dir: String,
    pub rootfs_path: Option<PathBuf>,
    pub rootfs_digest: Option<String>,
}

/// Validate a release version string read from `VERSION`.
pub fn validate_version(version: &str) -> Result<(), String> {
    if version.is_empty() {
        return Err("VERSION is empty".into());
    }
    if version.contains('/') || version.contains('\\') || version.contains("..") {
        return Err(format!("VERSION contains path components: {version:?}"));
    }
    if !version
        .chars()
        .all(|c| c.is_ascii_alphanumeric() || matches!(c, '.' | '-' | '_' | '+'))
    {
        return Err(format!("VERSION contains unsupported characters: {version:?}"));
    }
    Ok(())
}

/// Exact payload file name for a release version.
pub fn payload_file_name(version: &str) -> String {
    format!("OpenSciDesk-{version}-linux-x86_64{PAYLOAD_SUFFIX}")
}

/// True when `text` is exactly 64 hexadecimal characters.
pub fn is_sha256_hex(text: &str) -> bool {
    text.len() == 64 && text.bytes().all(|b| b.is_ascii_hexdigit())
}

/// Parse the contents of a `.sha256` file (first whitespace token) into a
/// lowercase 64-char hex digest.
pub fn parse_digest_text(text: &str) -> Result<String, String> {
    let token = text
        .split_whitespace()
        .next()
        .ok_or_else(|| "digest file is empty".to_string())?;
    if !is_sha256_hex(token) {
        return Err(format!("digest is not 64 hex characters: {token:?}"));
    }
    Ok(token.to_ascii_lowercase())
}

/// Read and parse the `<file>.sha256` sidecar of `file`.
pub fn read_digest_file(file: &Path) -> Result<String, String> {
    let sidecar = sidecar_path(file);
    let text = std::fs::read_to_string(&sidecar)
        .map_err(|e| format!("cannot read {}: {e}", sidecar.display()))?;
    parse_digest_text(&text).map_err(|e| format!("{}: {e}", sidecar.display()))
}

fn sidecar_path(file: &Path) -> PathBuf {
    let mut name = file.as_os_str().to_os_string();
    name.push(".sha256");
    PathBuf::from(name)
}

/// Discover the packaged release under `app_dir`.
pub fn read_package_facts(app_dir: &Path) -> Result<PackageFacts, String> {
    let version_path = app_dir.join("VERSION");
    let version = std::fs::read_to_string(&version_path)
        .map_err(|e| format!("cannot read {}: {e}", version_path.display()))?
        .trim()
        .to_string();
    validate_version(&version)?;

    // Only the payload named after VERSION is acceptable; stale payloads that
    // happen to sit in the same directory must never be picked up.
    let payload_name = payload_file_name(&version);
    let payload_path = app_dir.join("payload").join(&payload_name);
    if !payload_path.is_file() {
        return Err(format!(
            "payload for version {version} not found: {}",
            payload_path.display()
        ));
    }
    let payload_digest = read_digest_file(&payload_path)?;
    let bundle_dir = payload_name
        .strip_suffix(PAYLOAD_SUFFIX)
        .unwrap_or(&payload_name)
        .to_string();

    let rootfs_candidate = app_dir.join("wsl").join(ROOTFS_NAME);
    let (rootfs_path, rootfs_digest) = if rootfs_candidate.is_file() {
        let digest = read_digest_file(&rootfs_candidate)?;
        (Some(rootfs_candidate), Some(digest))
    } else {
        (None, None)
    };

    Ok(PackageFacts {
        version,
        payload_path,
        payload_name,
        payload_digest,
        bundle_dir,
        rootfs_path,
        rootfs_digest,
    })
}

/// Compute the lowercase hex SHA-256 of a file, streamed in 64 KiB chunks.
pub fn file_sha256(path: &Path) -> Result<String, String> {
    let mut file =
        File::open(path).map_err(|e| format!("cannot open {}: {e}", path.display()))?;
    let mut hasher = Sha256::new();
    let mut buf = vec![0u8; CHUNK];
    loop {
        let n = file
            .read(&mut buf)
            .map_err(|e| format!("cannot read {}: {e}", path.display()))?;
        if n == 0 {
            break;
        }
        hasher.update(&buf[..n]);
    }
    Ok(hex::encode(hasher.finalize()))
}

/// Verify that `path` hashes to `expected_hex` (case-insensitive).
pub fn verify_file_sha256(path: &Path, expected_hex: &str) -> Result<(), String> {
    let expected = expected_hex.trim();
    if !is_sha256_hex(expected) {
        return Err(format!(
            "expected digest for {} is not 64 hex characters",
            path.display()
        ));
    }
    let actual = file_sha256(path)?;
    if actual.eq_ignore_ascii_case(expected) {
        Ok(())
    } else {
        Err(format!(
            "SHA-256 mismatch for {}: expected {}, got {actual}",
            path.display(),
            expected.to_ascii_lowercase()
        ))
    }
}

#[cfg(test)]
pub(crate) mod test_support {
    use std::path::{Path, PathBuf};
    use std::sync::atomic::{AtomicUsize, Ordering};

    static COUNTER: AtomicUsize = AtomicUsize::new(0);

    /// Unique temporary directory removed on drop.
    pub struct TempDir(pub PathBuf);

    impl TempDir {
        pub fn new(tag: &str) -> Self {
            let n = COUNTER.fetch_add(1, Ordering::SeqCst);
            let dir = std::env::temp_dir().join(format!(
                "openscidesk-test-{tag}-{}-{n}",
                std::process::id()
            ));
            let _ = std::fs::remove_dir_all(&dir);
            std::fs::create_dir_all(&dir).unwrap();
            Self(dir)
        }
        pub fn path(&self) -> &Path {
            &self.0
        }
    }

    impl Drop for TempDir {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.0);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::test_support::TempDir;
    use super::*;
    use std::fs;

    // sha256("hello world")
    const HELLO_SHA: &str = "b94d27b9934d3e08a52e52d7da7dabfac484efe37a5380ee9088f7ace2efcde9";

    fn write(path: &Path, content: &[u8]) {
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        fs::write(path, content).unwrap();
    }

    fn make_package(dir: &Path, version: &str) -> PathBuf {
        write(&dir.join("VERSION"), format!("{version}\n").as_bytes());
        let payload = dir.join("payload").join(payload_file_name(version));
        write(&payload, b"hello world");
        write(
            &sidecar_path(&payload),
            format!("{HELLO_SHA}  {}\n", payload_file_name(version)).as_bytes(),
        );
        payload
    }

    #[test]
    fn reads_exact_versioned_payload() {
        let tmp = TempDir::new("facts");
        let payload = make_package(tmp.path(), "0.4.0");
        let facts = read_package_facts(tmp.path()).unwrap();
        assert_eq!(facts.version, "0.4.0");
        assert_eq!(facts.payload_path, payload);
        assert_eq!(facts.payload_name, "OpenSciDesk-0.4.0-linux-x86_64.tar.gz");
        assert_eq!(facts.payload_digest, HELLO_SHA);
        assert_eq!(facts.bundle_dir, "OpenSciDesk-0.4.0-linux-x86_64");
        assert_eq!(facts.rootfs_path, None);
        assert_eq!(facts.rootfs_digest, None);
    }

    #[test]
    fn rejects_stale_payload_when_versioned_one_is_missing() {
        let tmp = TempDir::new("stale");
        make_package(tmp.path(), "0.3.9");
        // VERSION now says 0.4.0 but only the 0.3.9 payload (and a random tarball) exist.
        write(&tmp.path().join("VERSION"), b"0.4.0");
        write(&tmp.path().join("payload").join("other.tar.gz"), b"x");
        let err = read_package_facts(tmp.path()).unwrap_err();
        assert!(err.contains("OpenSciDesk-0.4.0-linux-x86_64.tar.gz"), "{err}");
    }

    #[test]
    fn picks_matching_payload_among_several() {
        let tmp = TempDir::new("several");
        make_package(tmp.path(), "0.3.9");
        let wanted = make_package(tmp.path(), "0.4.0");
        let facts = read_package_facts(tmp.path()).unwrap();
        assert_eq!(facts.payload_path, wanted);
    }

    #[test]
    fn rejects_bad_versions() {
        for bad in ["", "../0.4.0", "0.4/0", "0.4\\0", "a..b", "0.4 0"] {
            assert!(validate_version(bad).is_err(), "{bad:?}");
        }
        assert!(validate_version("0.4.0-rc.1+build_7").is_ok());

        let tmp = TempDir::new("badver");
        write(&tmp.path().join("VERSION"), b"  \n");
        assert!(read_package_facts(tmp.path()).unwrap_err().contains("empty"));
        write(&tmp.path().join("VERSION"), b"../../etc");
        assert!(read_package_facts(tmp.path()).is_err());
    }

    #[test]
    fn rejects_missing_or_malformed_digest() {
        let tmp = TempDir::new("digest");
        let payload = make_package(tmp.path(), "0.4.0");
        write(&sidecar_path(&payload), b"deadbeef  file\n");
        assert!(read_package_facts(tmp.path()).unwrap_err().contains("64 hex"));
        fs::remove_file(sidecar_path(&payload)).unwrap();
        assert!(read_package_facts(tmp.path()).is_err());
    }

    #[test]
    fn digest_text_parsing() {
        assert_eq!(
            parse_digest_text(&format!("{}  x.tar.gz", HELLO_SHA.to_uppercase())).unwrap(),
            HELLO_SHA
        );
        assert!(parse_digest_text("").is_err());
        assert!(parse_digest_text(&format!("{HELLO_SHA}0")).is_err());
        assert!(parse_digest_text(&"g".repeat(64)).is_err());
    }

    #[test]
    fn rootfs_requires_valid_sidecar() {
        let tmp = TempDir::new("rootfs");
        make_package(tmp.path(), "0.4.0");
        let rootfs = tmp.path().join("wsl").join(ROOTFS_NAME);
        write(&rootfs, b"hello world");
        assert!(read_package_facts(tmp.path()).unwrap_err().contains(".sha256"));
        write(&sidecar_path(&rootfs), b"not-a-digest");
        assert!(read_package_facts(tmp.path()).is_err());
        write(&sidecar_path(&rootfs), HELLO_SHA.as_bytes());
        let facts = read_package_facts(tmp.path()).unwrap();
        assert_eq!(facts.rootfs_path.as_deref(), Some(rootfs.as_path()));
        assert_eq!(facts.rootfs_digest.as_deref(), Some(HELLO_SHA));
    }

    #[test]
    fn sha256_verification_pass_and_mismatch() {
        let tmp = TempDir::new("sha");
        let file = tmp.path().join("f.bin");
        write(&file, b"hello world");
        assert!(verify_file_sha256(&file, HELLO_SHA).is_ok());
        assert!(verify_file_sha256(&file, &HELLO_SHA.to_uppercase()).is_ok());
        let wrong = "0".repeat(64);
        let err = verify_file_sha256(&file, &wrong).unwrap_err();
        assert!(err.contains("mismatch"), "{err}");
        assert!(verify_file_sha256(&file, "abc").unwrap_err().contains("64 hex"));
        assert!(verify_file_sha256(&tmp.path().join("missing"), HELLO_SHA)
            .unwrap_err()
            .contains("cannot open"));
    }

    #[test]
    fn sha256_streams_multi_chunk_files() {
        let tmp = TempDir::new("big");
        let file = tmp.path().join("big.bin");
        let data: Vec<u8> = (0..(CHUNK * 3 + 17)).map(|i| (i % 251) as u8).collect();
        write(&file, &data);
        let expected = hex::encode(Sha256::digest(&data));
        assert_eq!(file_sha256(&file).unwrap(), expected);
    }
}
