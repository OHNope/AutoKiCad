//! The source fingerprint both routing binaries embed (`ROUTING_SOURCE_DIGEST`) and report from
//! `ping`, so the MCP can refuse a binary built from sources other than its workspace's
//! (`kicad_auto_mcp/pcb/pcb_routing_engine.py::workspace_source_digest` computes the same digest).
//!
//! Digest: `sha256:` + SHA-256 over `"<path>\n<sha256 hex of the file>\n"` for every file in
//! path order, paths relative to the workspace root with `/` separators. The files: the root
//! `Cargo.toml` and `Cargo.lock`, this file, and the crate's `Cargo.toml`, `build.rs` and
//! `src/**/*.rs`.

use std::path::{Path, PathBuf};

fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

fn rust_files(dir: &Path, out: &mut Vec<PathBuf>) {
    for entry in std::fs::read_dir(dir).expect("read src") {
        let path = entry.expect("read src entry").path();
        if path.is_dir() {
            rust_files(&path, out);
        } else if path.extension().is_some_and(|ext| ext == "rs") {
            out.push(path);
        }
    }
}

/// Embed the digest and declare every hashed file, so `cargo build` refreshes it.
pub fn emit() {
    let crate_dir = PathBuf::from(std::env::var("CARGO_MANIFEST_DIR").expect("CARGO_MANIFEST_DIR"));
    let root = crate_dir.parent().expect("workspace root").to_path_buf();
    let mut files = vec![
        root.join("Cargo.toml"),
        root.join("Cargo.lock"),
        root.join("build-support/source_digest.rs"),
        crate_dir.join("Cargo.toml"),
        crate_dir.join("build.rs"),
    ];
    rust_files(&crate_dir.join("src"), &mut files);
    let mut entries: Vec<(String, PathBuf)> = files
        .into_iter()
        .map(|path| {
            let relative = path.strip_prefix(&root).expect("under the workspace root");
            let key = relative.components().map(|c| c.as_os_str().to_string_lossy()).collect::<Vec<_>>().join("/");
            (key, path)
        })
        .collect();
    entries.sort();
    let mut digest = hmac_sha256::Hash::new();
    for (key, path) in &entries {
        let bytes = std::fs::read(path).expect("read hashed source");
        digest.update(format!("{key}\n{}\n", hex(&hmac_sha256::Hash::hash(&bytes))).as_bytes());
    }
    println!("cargo:rustc-env=ROUTING_SOURCE_DIGEST=sha256:{}", hex(&digest.finalize()));
    for path in [root.join("Cargo.toml"), root.join("Cargo.lock"), root.join("build-support/source_digest.rs"),
                 crate_dir.join("Cargo.toml"), crate_dir.join("build.rs"), crate_dir.join("src")] {
        println!("cargo:rerun-if-changed={}", path.display());
    }
}
