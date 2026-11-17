//! Embeds the source fingerprint as `ROUTING_SOURCE_DIGEST`.

#[path = "../build-support/source_digest.rs"]
mod source_digest;

fn main() {
    source_digest::emit();
}
