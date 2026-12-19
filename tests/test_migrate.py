"""그룹이 슈퍼그룹으로 바뀌어 ID가 달라질 때 (네트워크 없이)."""

import tempfile
import unittest
from pathlib import Path

from sokbo.category import RoomPrefs
from sokbo.delivery import Delivery
from sokbo.env import replace_chat_id
from sokbo.journal import Journal
from sokbo.telegram_bot import Responder, TelegramError, TelegramSender, UpdateListener
from tests.test_telegram import FakeAPI, msg

OLD, NEW = "-5", "-1009"


class MigrateTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.env = self.dir / ".env"
        self.env.write_text(f"TELEGRAM_BOT_TOKEN=t=x\n# 메모\nTELEGRAM_CHAT_ID=111, {OLD}\nLLM_MODEL=m\n")
        self.env.chmod(0o600)
        self.prefs = RoomPrefs(self.dir / "room_prefs.json")
        for key, v in (("", ["경제"]), ("mute:", ["로또"]), ("digest:", [])):
            self.prefs.set(f"{key}tg:{OLD}", v)
        self.prefs.set("tg:-55", ["정치"])  # 번호가 비슷한 다른 채팅
        db = str(self.dir / "t.db")
        self.journal, self.delivery = Journal(db), Delivery(db)
        self.api = FakeAPI()
        self.s = TelegramSender(token="t", chat_id=f"111,{OLD}", api=self.api, prefs=self.prefs,
                                journal=self.journal, delivery=self.delivery)
        self.s.env_path = self.env
        self.listener = UpdateListener(self.api, Responder(prefs=self.prefs, chat_ids=lambda: self.s.chat_ids),
                                       on_migrate=self.s.migrate)

    def check_moved(self):
        self.assertEqual(self.s.chat_ids, ["111", NEW])
        self.assertEqual(self.env.read_text(),
                         f"TELEGRAM_BOT_TOKEN=t=x\n# 메모\nTELEGRAM_CHAT_ID=111,{NEW}\nLLM_MODEL=m\n")
        self.assertEqual(self.env.stat().st_mode & 0o777, 0o600)
        again = RoomPrefs(self.dir / "room_prefs.json")
        self.assertEqual([again.get(k + f"tg:{NEW}") for k in ("", "mute:", "digest:")], [["경제"], ["로또"], []])
        self.assertIsNone(again.get(f"tg:{OLD}"))
        self.assertEqual(again.get("tg:-55"), ["정치"])

    def test_notice_from_either_group(self):
        self.delivery.queue(OLD, "모아 둔 속보")
        self.journal.record(title="a", core="보낸 속보", source="s", link="l", published=msg().published,
                            verdict="sent", reason="sent", chat_id=OLD)
        self.listener.handle({"update_id": 1, "message": {"chat": {"id": -5, "type": "group"},
                                                          "migrate_to_chat_id": -1009}})
        self.listener.handle({"update_id": 2, "message": {"chat": {"id": -1009, "type": "supergroup"},
                                                          "migrate_from_chat_id": -5}})
        self.check_moved()
        self.assertEqual(self.delivery.take(NEW), ["모아 둔 속보"])
        self.assertEqual(len(self.journal.recent_rendered(NEW)), 1)

    def test_error_while_sending(self):
        self.prefs.set(f"tg:{OLD}", ["경제"])
        self.s.prefs.set(f"tg:{OLD}", None)
        self.api.errors[OLD] = TelegramError("sendMessage", 400, "upgraded", {"migrate_to_chat_id": -1009})
        self.s.send(msg())
        self.assertEqual([c for c, _, _ in self.api.sent], ["111", NEW])
        self.assertEqual(len(self.journal.recent_rendered(NEW)), 1)  # 기록도 새 ID로 남는다
        self.assertIn(f"TELEGRAM_CHAT_ID=111,{NEW}\n", self.env.read_text())

    def test_added_notice_in_same_batch_is_not_unregistered(self):
        batch = [{"update_id": 1, "my_chat_member": {"chat": {"id": -1009, "type": "supergroup"},
                                                     "new_chat_member": {"status": "administrator"}}},
                 {"update_id": 2, "message": {"chat": {"id": -5}, "migrate_to_chat_id": -1009}}]
        self.api.get_updates = lambda offset: batch
        self.listener.poll_once()
        self.assertEqual(self.listener.offset, 3)
        self.assertNotIn("받는 목록에 없어요", self.api.sent[0][1])

    def test_unregistered_group_ignored(self):
        self.listener.handle({"update_id": 1, "message": {"chat": {"id": -7}, "migrate_to_chat_id": -1007}})
        self.assertEqual(self.s.chat_ids, ["111", OLD])
        self.assertNotIn("-1007", self.env.read_text())

    def test_env_missing_or_other_id(self):
        self.assertFalse(replace_chat_id(self.dir / "none", OLD, NEW))
        self.assertFalse(replace_chat_id(self.env, "-6", NEW))


if __name__ == "__main__":
    unittest.main()
