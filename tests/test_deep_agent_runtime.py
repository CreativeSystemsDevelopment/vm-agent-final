import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from deep_agent import DEEP_DEFAULT_MODEL, DeepAgentRuntime, DeepSessionStore


class _FakeAIMessage:
    type = "ai"

    def __init__(self, content: str):
        self.content = content


class _FakeGraph:
    def __init__(self, text: str):
        self.text = text
        self.calls = []

    async def ainvoke(self, payload, config=None):
        self.calls.append((payload, config))
        return {"messages": [_FakeAIMessage(self.text)]}


class DeepAgentRuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        root = Path(self.tempdir.name)
        self.session_store = DeepSessionStore(root / "deep_sessions.json")
        self.runtime = DeepAgentRuntime(self.session_store, root / "deep_agent.sqlite")
        await self.session_store.startup()
        await self.runtime.startup()

    async def asyncTearDown(self):
        await self.runtime.shutdown()
        await self.session_store.shutdown()
        self.tempdir.cleanup()

    async def test_list_memories_reads_framework_store(self):
        store = self.runtime._require_store()
        store.put(
            self.runtime._memory_namespace(),
            "prefs.md",
            {
                "content": "Prefers concise answers.",
                "created_at": "2026-03-17T00:00:00.000+0000",
                "modified_at": "2026-03-17T00:00:00.000+0000",
            },
        )

        items = await self.runtime.list_memories(limit=10)

        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["path"], "/memories/prefs.md")
        self.assertIn("Prefers concise answers.", items[0]["memory"])

    async def test_run_turn_uses_thread_id_and_persists_session_turn(self):
        session = await self.session_store.create_session("Deep session")
        fake_graph = _FakeGraph("deep agent ready")

        with patch("deep_agent.OPENROUTER_API_KEY", "test-key"):
            with patch.object(self.runtime, "_get_agent", AsyncMock(return_value=fake_graph)):
                with patch.object(self.runtime, "list_memories", AsyncMock(return_value=[])):
                    text, memories = await self.runtime.run_turn(session["id"], "Hello there")

        self.assertEqual(text, "deep agent ready")
        self.assertEqual(memories, [])
        self.assertEqual(len(fake_graph.calls), 1)
        payload, config = fake_graph.calls[0]
        self.assertEqual(payload["messages"][0]["content"], "Hello there")
        self.assertEqual(config["configurable"]["thread_id"], session["id"])

        stored = await self.session_store.get_session(session["id"])
        self.assertEqual(len(stored["turns"]), 1)
        self.assertEqual(stored["turns"][0]["assistantText"], "deep agent ready")
        self.assertEqual(stored["turns"][0]["model"], DEEP_DEFAULT_MODEL)


if __name__ == "__main__":
    unittest.main()
