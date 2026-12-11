fn main() {
    tauri_build::build();
    #[cfg(feature = "embedded-sidecar")]
    embed_sidecar();
}

#[cfg(feature = "embedded-sidecar")]
fn embed_sidecar() {
    use sha2::{Digest, Sha256};
    use std::fmt::Write as _;
    use std::fs::File;
    use std::io::{BufReader, Read};
    use std::path::PathBuf;

    let manifest_dir = PathBuf::from(
        std::env::var("CARGO_MANIFEST_DIR").expect("CARGO_MANIFEST_DIR is always set by Cargo"),
    );
    let target = std::env::var("TARGET").expect("TARGET is always set by Cargo");
    let suffix = if target.contains("windows") { ".exe" } else { "" };
    let sidecar_path = manifest_dir
        .join("binaries")
        .join(format!("watchmadar-core-{target}{suffix}"));

    println!("cargo:rerun-if-changed={}", sidecar_path.display());

    let file = File::open(&sidecar_path).unwrap_or_else(|err| {
        panic!(
            "embedded-sidecar build requires {} ({err}). Build it first with:\n  python packaging/sidecar/build_sidecar.py",
            sidecar_path.display()
        )
    });
    let len = file
        .metadata()
        .expect("could not read sidecar metadata")
        .len();
    assert!(
        len > 0,
        "sidecar binary {} is empty; rebuild it with: python packaging/sidecar/build_sidecar.py",
        sidecar_path.display()
    );

    let mut reader = BufReader::new(file);
    let mut hasher = Sha256::new();
    let mut buf = [0u8; 64 * 1024];
    loop {
        let n = reader.read(&mut buf).expect("could not read sidecar binary");
        if n == 0 {
            break;
        }
        hasher.update(&buf[..n]);
    }
    let digest = hasher.finalize();
    let mut sha256_hex = String::with_capacity(digest.len() * 2);
    for byte in digest {
        let _ = write!(&mut sha256_hex, "{byte:02x}");
    }

    let out_dir = PathBuf::from(std::env::var("OUT_DIR").expect("OUT_DIR is always set by Cargo"));
    let generated = format!(
        "pub const SIDECAR_BYTES: &[u8] = include_bytes!({:?});\n\
         pub const SIDECAR_SHA256: &str = {:?};\n\
         pub const SIDECAR_LEN: u64 = {len}_u64;\n",
        sidecar_path.to_string_lossy(),
        sha256_hex,
    );
    std::fs::write(out_dir.join("embedded_sidecar.rs"), generated)
        .expect("could not write embedded_sidecar.rs");
}
