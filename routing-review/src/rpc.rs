//! Line-delimited JSON-RPC server loop over stdin/stdout, shared by both binaries.

use serde_json::{json, Value};
use std::io::{BufRead, Write};

/// Serve requests from stdin until EOF or a `shutdown` request, answering each with
/// `handler(method, params)`.
pub fn serve(handler: fn(&str, &Value) -> Result<Value, String>) {
    let stdin = std::io::stdin();
    let mut stdout = std::io::stdout();
    for line in stdin.lock().lines() {
        let line = match line {
            Ok(l) => l,
            Err(_) => break,
        };
        let trimmed = line.trim();
        if trimmed.is_empty() {
            continue;
        }
        let request: Value = match serde_json::from_str(trimmed) {
            Ok(v) => v,
            Err(e) => {
                let resp = json!({"id": Value::Null, "error": {"code": -32700, "message": format!("parse error: {}", e)}});
                let _ = writeln!(stdout, "{}", resp);
                let _ = stdout.flush();
                continue;
            }
        };
        let id = request.get("id").cloned().unwrap_or(Value::Null);
        let method = request.get("method").and_then(|m| m.as_str()).unwrap_or("");
        if method == "shutdown" {
            let resp = json!({"id": id, "result": {"shutdown": true}});
            let _ = writeln!(stdout, "{}", resp);
            let _ = stdout.flush();
            break;
        }
        let response = match handler(method, request.get("params").unwrap_or(&Value::Null)) {
            Ok(result) => json!({"id": id, "result": result}),
            Err(message) => json!({"id": id, "error": {"code": -32000, "message": message}}),
        };
        if writeln!(stdout, "{}", response).is_err() {
            break;
        }
        if stdout.flush().is_err() {
            break;
        }
    }
}
