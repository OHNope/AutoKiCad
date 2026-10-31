//! JSON parameter parsing for review requests.

use super::*;

pub(super) fn parse_f64(params: &Value, key: &str, default: f64) -> f64 {
    params.get(key).and_then(|v| v.as_f64()).unwrap_or(default)
}

pub(super) fn parse_str(params: &Value, key: &str, default: &str) -> String {
    params
        .get(key)
        .and_then(|v| v.as_str())
        .unwrap_or(default)
        .to_string()
}

pub(super) fn parse_bool(params: &Value, key: &str, default: bool) -> bool {
    params.get(key).and_then(|v| v.as_bool()).unwrap_or(default)
}

pub(super) fn parse_string_list_of_lists(params: &Value, key: &str) -> Vec<Vec<String>> {
    params
        .get(key)
        .and_then(|v| v.as_array())
        .map(|a| {
            a.iter()
                .map(|inner| {
                    inner
                        .as_array()
                        .map(|x| {
                            x.iter()
                                .filter_map(|y| y.as_str().map(String::from))
                                .collect()
                        })
                        .unwrap_or_default()
                })
                .collect()
        })
        .unwrap_or_default()
}

/// The request's board graph.
pub(super) fn parse_board_graph(params: &Value) -> Result<Value, String> {
    match params.get("board_graph") {
        Some(graph) if !graph.is_null() => Ok(graph.clone()),
        _ => Err("params.board_graph is required".to_string()),
    }
}
