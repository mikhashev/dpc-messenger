# dpc-client/core/dpc_client_core/file_server.py

import asyncio
import logging
from pathlib import Path
from http.server import SimpleHTTPRequestHandler
from socketserver import TCPServer
import threading
from urllib.parse import unquote
import mimetypes

from .action_ledger import default_action_ledger, format_action_line

logger = logging.getLogger(__name__)


class FileServerHandler(SimpleHTTPRequestHandler):
    """HTTP handler for serving conversation files to browser."""

    def __init__(self, *args, dpc_home_dir: Path = None, **kwargs):
        self.dpc_home_dir = dpc_home_dir
        super().__init__(*args, **kwargs)

    def _remote_addr(self) -> str:
        addr = getattr(self, "client_address", None)
        if isinstance(addr, (tuple, list)) and len(addr) >= 2:
            return f"{addr[0]}:{addr[1]}"
        return str(self.address_string())

    def _record_http_refusal(self, status: int, code: str, remote: str) -> None:
        clean_path = str(getattr(self, "path", "")).split("?", 1)[0]
        row = default_action_ledger().record(
            who=f"http:{remote}",
            surface="http_file_server",
            action=f"{getattr(self, 'command', 'GET')} {clean_path}",
            target=clean_path,
            outcome="denied",
            reason=f"{status} {code}",
            meta={"status_code": status, "remote": remote},
        )
        if row is not None:
            logger.warning("%s", format_action_line(row))

    def do_GET(self):
        """Handle GET requests for files."""
        remote = self._remote_addr()
        # Parse path: /files/{peer_id}/{filename}
        path_parts = unquote(self.path).strip('/').split('/')

        if len(path_parts) != 3 or path_parts[0] != 'files':
            logger.info("File server 404 (invalid path) from %s: %r", remote, self.path)
            self.send_error(404, "Invalid path format. Use /files/{peer_id}/{filename}")
            return

        _, peer_id, filename = path_parts

        # One folder name and one file name, nothing that is a path. The old
        # check compared strings by prefix after `resolve()`, so on Windows
        # `/files/<id>/..\history.json` read any conversation's history and
        # `..\conversations_old` passed as being "under" conversations/; the
        # server answers with `Access-Control-Allow-Origin: *`, so any web page
        # open in a browser on this machine could ask.
        from .conversation_paths import is_safe_conversation_id
        if not is_safe_conversation_id(peer_id) or not is_safe_conversation_id(filename):
            logger.warning("Refused file server path from %s: %r", remote, self.path)
            self._record_http_refusal(403, "unsafe_path", remote)
            self.send_error(403, "Access denied")
            return

        # Construct file path
        files_dir = self.dpc_home_dir / "conversations" / peer_id / "files"
        file_path = files_dir / filename

        # Security: Verify path is within allowed directory
        try:
            file_path = file_path.resolve()
            if files_dir.resolve() not in file_path.parents:
                logger.warning("Path traversal attempt blocked from %s: %s", remote, file_path)
                self._record_http_refusal(403, "path_traversal", remote)
                self.send_error(403, "Access denied")
                return
        except Exception as e:
            logger.error("Path resolution error from %s: %s", remote, e)
            self._record_http_refusal(400, "path_resolution_error", remote)
            self.send_error(400, "Invalid path")
            return

        # Check if file exists
        if not file_path.exists():
            logger.info("File not found (404) for %s: %s/%s", remote, peer_id, filename)
            self.send_error(404, "File not found")
            return

        # Serve file
        try:
            # Determine MIME type
            mime_type, _ = mimetypes.guess_type(str(file_path))
            if mime_type is None:
                mime_type = 'application/octet-stream'

            # Read file
            with open(file_path, 'rb') as f:
                content = f.read()

            # Send response
            self.send_response(200)
            self.send_header('Content-Type', mime_type)
            self.send_header('Content-Length', len(content))
            self.send_header('Access-Control-Allow-Origin', '*')  # Allow CORS for local dev
            self.send_header('Cache-Control', 'public, max-age=31536000')  # Cache for 1 year
            self.end_headers()
            self.wfile.write(content)

            logger.info("Served file to %s: %s/%s (%d bytes, %s)", remote, peer_id, filename, len(content), mime_type)

        except Exception as e:
            logger.error(f"Error serving file {file_path}: {e}")
            self.send_error(500, f"Error serving file: {e}")

    def log_message(self, format, *args):
        """Override to use our logger instead of stderr."""
        logger.debug(f"{self.address_string()} - {format % args}")


class FileServer:
    """Simple HTTP server for serving conversation files to browser."""

    def __init__(self, dpc_home_dir: Path, host: str = "127.0.0.1", port: int = 9998):
        self.dpc_home_dir = dpc_home_dir
        self.host = host
        self.port = port
        self.server = None
        self.server_thread = None

    def start(self):
        """Start the file server in a background thread."""
        def handler(*args, **kwargs):
            return FileServerHandler(*args, dpc_home_dir=self.dpc_home_dir, **kwargs)

        try:
            self.server = TCPServer((self.host, self.port), handler)
            self.server_thread = threading.Thread(target=self.server.serve_forever, daemon=True)
            self.server_thread.start()
            logger.info(f"File server started on http://{self.host}:{self.port}")
        except Exception as e:
            logger.error(f"Failed to start file server: {e}")
            raise

    def stop(self):
        """Stop the file server."""
        if self.server:
            logger.info("Stopping file server...")
            self.server.shutdown()
            self.server.server_close()
            if self.server_thread:
                self.server_thread.join(timeout=5)
            logger.info("File server stopped")
