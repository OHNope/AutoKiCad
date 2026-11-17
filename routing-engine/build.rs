//! Embeds the git revision this binary is built from as `ROUTING_ENGINE_BUILD` and its source
//! fingerprint as `ROUTING_SOURCE_DIGEST`.

#[path = "../build-support/source_digest.rs"]
mod source_digest;

use std::process::Command;

fn main() {
    let revision = Command::new("git")
        .args(["rev-parse", "--short=12", "HEAD"])
        .output()
        .ok()
        .filter(|output| output.status.success())
        .map(|output| String::from_utf8_lossy(&output.stdout).trim().to_string())
        .unwrap_or_else(|| "unknown".to_string());
    let dirty = Command::new("git")
        .args(["status", "--porcelain", "--", "."])
        .output()
        .ok()
        .map(|output| !output.stdout.is_empty())
        .unwrap_or(false);
    println!("cargo:rustc-env=ROUTING_ENGINE_BUILD={revision}{}", if dirty { "-dirty" } else { "" });
    println!("cargo:rerun-if-changed=../.git/HEAD");
    source_digest::emit();
}
