//! Line-delimited JSON-RPC server loop over stdin/stdout, shared by both binaries.

use serde_json::{json, Value};
use std::io::{BufRead, Write};

/// Separates a stable error code from its message inside an `Err(String)`.
const CODE_SEPARATOR: char = '\u{1f}';

/// An `Err` message carrying a stable error code, which the RPC answer reports as
/// `error.data.error_code`; an uncoded message reports `invalid_request`.
pub fn coded(code: &str, message: impl Into<String>) -> String {
    format!("{code}{CODE_SEPARATOR}{}", message.into())
}

fn split_error(error: &str) -> (&str, &str) {
    error.split_once(CODE_SEPARATOR).unwrap_or(("invalid_request", error))
}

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
            Err(error) => {
                let (code, message) = split_error(&error);
                json!({"id": id, "error": {"code": -32000, "message": message,
                                           "data": {"error_code": code}}})
            }
        };
        if writeln!(stdout, "{}", response).is_err() {
            break;
        }
        if stdout.flush().is_err() {
            break;
        }
    }
}
