from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]


class SessionContractTests(unittest.TestCase):
    def test_client_sends_session_id_for_chat_and_reset(self) -> None:
        app_js = (ROOT / "static" / "app.js").read_text()
        self.assertIn('session_id: currentSessionId || undefined', app_js)

    def test_server_seeds_session_from_websocket_query(self) -> None:
        server_py = (ROOT / "server.py").read_text()
        self.assertIn('ws.query_params.get("session_id")', server_py)
        self.assertIn("attach_live_session(current_session_id, ws)", server_py)


if __name__ == "__main__":
    unittest.main()
