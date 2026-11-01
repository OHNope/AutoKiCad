//! Line-delimited JSON-RPC over stdin/stdout: `{"id", "method", "params"}` in,
//! `{"id", "result"}` or `{"id", "error": {"code", "message"}}` out.  Boards stay loaded for the
//! life of the process (`load_board`), so one process serves many requests.

use routing_engine::proto::Engine;
use serde_json::{json, Value};
use std::io::{BufRead, Write};

fn main() {
    let mut engine = Engine::default();
    let stdin = std::io::stdin();
    let mut stdout = std::io::stdout();
    for line in stdin.lock().lines() {
        let Ok(line) = line else { break };
        if line.trim().is_empty() {
            continue;
        }
        let response = match serde_json::from_str::<Value>(&line) {
            Err(e) => {
                json!({"id": Value::Null, "error": {"code": -32700, "message": format!("parse error: {e}")}})
            }
            Ok(request) => {
                let id = request.get("id").cloned().unwrap_or(Value::Null);
                let method = request.get("method").and_then(Value::as_str).unwrap_or("");
                if method == "shutdown" {
                    let _ = writeln!(
                        stdout,
                        "{}",
                        json!({"id": id, "result": {"shutdown": true}})
                    );
                    break;
                }
                match engine.handle(method, request.get("params").unwrap_or(&Value::Null)) {
                    Ok(result) => json!({"id": id, "result": result}),
                    Err(error) => {
                        let (code, message) = routing_engine::proto::split_error(&error);
                        json!({"id": id, "error": {"code": -32000, "message": message,
                                                   "data": {"error_code": code}}})
                    }
                }
            }
        };
        if writeln!(stdout, "{response}")
            .and_then(|_| stdout.flush())
            .is_err()
        {
            break;
        }
    }
}
