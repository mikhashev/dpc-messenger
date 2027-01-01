// Prevents additional console window on Windows in release, DO NOT REMOVE!!
#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

// --- THE DEFINITIVE FIX ---
// Import the `Manager` trait to bring its methods into scope.
use tauri::Manager;

// Audio recording module (Linux workaround for getUserMedia)
mod audio_recorder;

// Linux: render the webview on the CPU when the display adapter calls for it
mod webview_rendering;

// Linux: keep WebKit off the accessibility bus when no screen reader is on
mod accessibility_bus;

// Linux: load the page again when the process that draws it ends
mod page_process;

// File metadata helper for dynamic timeout calculation (v0.11.2+)
#[tauri::command]
fn get_file_metadata(path: String) -> Result<FileMetadata, String> {
    let metadata = std::fs::metadata(&path)
        .map_err(|e| format!("Failed to get file metadata: {}", e))?;

    Ok(FileMetadata {
        size: metadata.len(),
        is_file: metadata.is_file(),
    })
}

// Get home directory path (v0.15.0+)
#[tauri::command]
fn get_home_directory() -> Result<String, String> {
    Ok(std::env::var("HOME")
        .or_else(|_| std::env::var("USERPROFILE"))
        .unwrap_or_else(|_| ".".to_string()))
}

// Read the local API auth token written by the backend at startup.
// The backend generates a fresh 256-bit token on every run and writes it
// to ~/.dpc/.ws_token. The frontend must present this token as the first
// message on the WebSocket connection — see local_api.py:_authenticate.
#[tauri::command]
fn get_ws_token() -> Result<String, String> {
    let home = std::env::var("HOME")
        .or_else(|_| std::env::var("USERPROFILE"))
        .map_err(|e| format!("No HOME/USERPROFILE: {}", e))?;
    let token_path = std::path::PathBuf::from(home).join(".dpc").join(".ws_token");
    std::fs::read_to_string(&token_path)
        .map(|s| s.trim().to_string())
        .map_err(|e| format!("Failed to read {}: {}", token_path.display(), e))
}

#[derive(serde::Serialize)]
struct FileMetadata {
    size: u64,
    is_file: bool,
}

fn main() {
    // Before any thread and before the webview exists; nothing off Linux.
    webview_rendering::apply();
    accessibility_bus::apply();

    tauri::Builder::default()
        .plugin(tauri_plugin_opener::init())
        .plugin(tauri_plugin_dialog::init())
        .plugin(tauri_plugin_notification::init())
        .plugin(tauri_plugin_fs::init())
        .invoke_handler(tauri::generate_handler![
            get_file_metadata,
            get_home_directory,
            get_ws_token,
            page_process::take_page_notice,
            audio_recorder::tauri_start_recording,
            audio_recorder::tauri_stop_recording,
            audio_recorder::tauri_get_recording_status,
        ])
        .setup(|app| {
            #[cfg(debug_assertions)]
            {
                // Now that the `Manager` trait is in scope, this call will work.
                if let Some(window) = app.get_webview_window("main") {
                    window.open_devtools();
                }
            }
            #[cfg(target_os = "linux")]
            if let Some(window) = app.get_webview_window("main") {
                page_process::watch(&window)?;
            }
            Ok(())
        })
        .run(tauri::generate_context!())
        .expect("error while running tauri application");
}