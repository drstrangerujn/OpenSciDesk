//! Embeds the Windows icon and version resources. No-op for other targets.

fn main() {
    println!("cargo:rerun-if-changed=build.rs");
    println!("cargo:rerun-if-env-changed=OPENSCIDESK_ICON_PATH");
    println!("cargo:rerun-if-env-changed=OPENSCIDESK_VERSION");
    if std::env::var("CARGO_CFG_TARGET_OS").as_deref() != Ok("windows") {
        return;
    }
    windows_resources();
}

/// Turn `0.4.0` / `0.4.0-rc1` into the packed `u64` VERSIONINFO format.
#[allow(dead_code)]
fn pack_version(version: &str) -> u64 {
    let mut parts = version
        .split(|c: char| !c.is_ascii_digit())
        .filter(|p| !p.is_empty())
        .map(|p| p.parse::<u64>().unwrap_or(0).min(0xFFFF));
    let mut packed = 0u64;
    for shift in [48, 32, 16, 0] {
        packed |= parts.next().unwrap_or(0) << shift;
    }
    packed
}

// The `winresource` build-dependency is only available on Windows hosts, which
// is where release builds of the Windows launcher are produced.
#[cfg(windows)]
fn windows_resources() {
    let version = std::env::var("OPENSCIDESK_VERSION")
        .ok()
        .map(|v| v.trim().to_string())
        .filter(|v| !v.is_empty())
        .unwrap_or_else(|| std::env::var("CARGO_PKG_VERSION").unwrap_or_default());
    let mut res = winresource::WindowsResource::new();
    if let Ok(icon) = std::env::var("OPENSCIDESK_ICON_PATH") {
        let icon = icon.trim().to_string();
        if !icon.is_empty() && std::path::Path::new(&icon).is_file() {
            println!("cargo:rerun-if-changed={icon}");
            res.set_icon(&icon);
        } else if !icon.is_empty() {
            println!("cargo:warning=OPENSCIDESK_ICON_PATH does not exist: {icon}");
        }
    }
    let packed = pack_version(&version);
    res.set("FileDescription", "OpenSciDesk")
        .set("ProductName", "OpenSciDesk")
        .set("InternalName", "OpenSciDesk")
        .set("OriginalFilename", "OpenSciDesk.exe")
        .set("FileVersion", &version)
        .set("ProductVersion", &version)
        .set_version_info(winresource::VersionInfo::FILEVERSION, packed)
        .set_version_info(winresource::VersionInfo::PRODUCTVERSION, packed);
    if let Err(err) = res.compile() {
        println!("cargo:warning=failed to embed Windows resources: {err}");
    }
}

#[cfg(not(windows))]
fn windows_resources() {
    println!(
        "cargo:warning=cross-compiling for Windows from a non-Windows host: icon/version resources are not embedded"
    );
}
