"""Offline tests: no Telegram, OpenRouter or Tavily. Run with: python -m unittest discover tests"""
import asyncio
import json
import logging
import sys
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from telegram import Update  # noqa: E402
from telegram.ext import ApplicationBuilder  # noqa: E402
from telegram.request import BaseRequest  # noqa: E402

import agent  # noqa: E402
import main  # noqa: E402
import search_web  # noqa: E402

logging.disable(logging.CRITICAL)


class FakeTelegram(BaseRequest):
    """Answers the Bot API calls and keeps what the bot sent and deleted."""

    def __init__(self):
        self.sent = []     # (chat_id, text)
        self.deleted = 0

    @property
    def read_timeout(self):
        return 5

    async def initialize(self):
        pass

    async def shutdown(self):
        pass

    async def do_request(self, url, method, request_data=None, **_):
        params = request_data.parameters if request_data else {}
        result = True
        if url.endswith("/getMe"):
            result = {"id": 1, "is_bot": True, "first_name": "FURIOSO", "username": "furioso_bot"}
        elif url.endswith("/sendMessage"):
            self.sent.append((params["chat_id"], params["text"]))
            result = {"message_id": len(self.sent), "date": 0, "chat": {"id": params["chat_id"], "type": "private"}, "text": params["text"]}
        elif url.endswith("/deleteMessage"):
            self.deleted += 1
        return 200, json.dumps({"ok": True, "result": result}).encode()

    def texts(self, chat_id):
        return [text for chat, text in self.sent if chat == chat_id]


class BotTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.telegram = FakeTelegram()
        self.app = main.montar_app(
            ApplicationBuilder().token("1:test").request(self.telegram).get_updates_request(FakeTelegram()))
        await self.app.initialize()
        await self.app.start()
        self.count = 0

    async def asyncTearDown(self):
        await self.app.stop()
        await self.app.shutdown()

    async def say(self, user, text):
        self.count += 1
        message = {
            "message_id": 1000 + self.count, "date": 0, "text": text,
            "chat": {"id": user, "type": "private"}, "from": {"id": user, "is_bot": False, "first_name": "Fã"},
        }
        if text.startswith("/"):
            message["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text)}]
        await self.app.update_queue.put(Update.de_json({"update_id": self.count, "message": message}, self.app.bot))

    async def wait_for(self, condition):
        for _ in range(150):
            if condition():
                return
            await asyncio.sleep(0.02)
        self.fail(f"não aconteceu; enviados: {self.telegram.sent}")

    async def test_a_slow_question_does_not_hold_up_other_people(self):
        release = threading.Event()

        def answer(text):
            if text == "lenta":
                release.wait(5)
            return f"resposta {text}"

        with patch.object(main, "responder_mensagem", answer):
            try:
                await self.say(1, "lenta")
                await self.wait_for(lambda: self.telegram.texts(1))
                await self.say(2, "rápida")
                await self.say(3, "/resenha")
                await self.wait_for(lambda: "resposta rápida" in self.telegram.texts(2) and self.telegram.texts(3))
                self.assertNotIn("resposta lenta", self.telegram.texts(1))
            finally:
                release.set()
            await self.wait_for(lambda: "resposta lenta" in self.telegram.texts(1))

    async def test_one_question_at_a_time_per_person(self):
        release, calls = threading.Event(), []

        def answer(text):
            calls.append(text)
            release.wait(5)
            return "ok"

        with patch.object(main, "responder_mensagem", answer):
            try:
                await self.say(1, "a")
                await self.wait_for(lambda: calls)
                for _ in range(5):
                    await self.say(1, "b")
                await self.wait_for(lambda: sum("Uma de cada vez" in t for t in self.telegram.texts(1)) == 5)
                self.assertEqual(calls, ["a"])
            finally:
                release.set()
            await self.wait_for(lambda: "ok" in self.telegram.texts(1) and self.telegram.deleted == 1)
            await self.say(1, "c")
            await self.wait_for(lambda: calls == ["a", "c"])

    async def test_after_an_error_the_person_can_ask_again(self):
        with patch.object(main, "responder_mensagem", Mock(side_effect=[RuntimeError("x"), "voltei"])):
            await self.say(1, "a")
            await self.wait_for(lambda: self.telegram.deleted == 1)
            self.assertTrue(any("Deu ruim" in t for t in self.telegram.texts(1)))
            await self.say(1, "b")
            await self.wait_for(lambda: "voltei" in self.telegram.texts(1))


class AnswerTest(unittest.TestCase):
    def tavily(self, **data):
        return patch.object(search_web.requests, "post", return_value=Mock(json=lambda: data))

    def test_a_failed_search_never_reaches_the_model_as_a_fact(self):
        with patch.object(search_web.requests, "post", side_effect=ConnectionError), \
                patch.object(agent, "classificar_pergunta", return_value={"tipo": "factual"}), \
                patch.object(agent, "chamar_openrouter") as llm:
            self.assertIn("bugou", agent.responder_mensagem("quem é o técnico?"))
            llm.assert_not_called()

    def test_nothing_found_never_reaches_the_model(self):
        with self.tavily(answer=None, results=[]), \
                patch.object(agent, "classificar_pergunta", return_value={"tipo": "factual"}), \
                patch.object(agent, "chamar_openrouter") as llm:
            self.assertEqual(agent.responder_mensagem("quem é o técnico?"), agent.NADA_ENCONTRADO)
            llm.assert_not_called()

    def test_null_answer_falls_back_to_the_snippet(self):
        with self.tavily(answer=None, results=[{"content": None}, {"content": "A FURIA joga amanhã"}]):
            self.assertEqual(search_web.buscar_conteudo_web("x"), "A FURIA joga amanhã")

    def test_useless_content_is_not_turned_into_an_answer(self):
        with patch.object(agent, "buscar_conteudo_web", return_value="algo"), \
                patch.object(agent, "classificar_pergunta", return_value={"tipo": "factual"}), \
                patch.object(agent, "chamar_openrouter", return_value="Não há informação relevante sobre isso.") as llm:
            self.assertEqual(agent.responder_mensagem("x"), agent.NADA_ENCONTRADO)
            llm.assert_called_once()

    def test_a_failed_model_call_stops_the_answer(self):
        with patch.object(agent, "buscar_conteudo_web", return_value="conteúdo"), \
                patch.object(agent.requests, "post", side_effect=ConnectionError):
            self.assertIn("bugou", agent.responder_mensagem("x"))


if __name__ == "__main__":
    unittest.main()
