import unittest

from handoff import render


class HandoffTest(unittest.TestCase):
    def setUp(self):
        self.head = "b" * 40
        self.event = {"head": self.head, "handoff_id": "release", "label": "Источник",
                      "url": "https://example.org/assignment"}
        self.record = {
            "title": "Проверка", "branch": "test", "head": self.head, "handoff_id": "release",
            "executor": "Автор", "observed_at": "2026-12-11T00:00:00+03:00",
            "assignment": self.event, "ack": None, "result": None, "prior_acceptance": None,
            "next_action": "Подготовить карточку", "owner_decision": "После проверки"
        }

    def test_registration_is_not_ack(self):
        self.assertIn("Ожидаем подтверждение", render(self.record))
        self.record["ack"] = {**self.event, "label": "Квитанция получения"}
        self.assertIn('<p class="phase">В работе</p>', render(self.record))

    def test_result_without_separate_ack(self):
        self.record["result"] = {**self.event, "label": "Карточка готова"}
        html = render(self.record)
        self.assertIn('<p class="phase">Результат передан</p>', html)
        self.assertIn("Подтверждение ожидается", html)

    def test_different_handoff_or_head(self):
        for change in ({"head": "a" * 40}, {"handoff_id": "old-review"}):
            with self.subTest(change=change):
                self.record["ack"] = {**self.event, **change}
                with self.assertRaises(ValueError):
                    render(self.record)

    def test_previous_acceptance_is_scoped_to_commit(self):
        self.record["prior_acceptance"] = {**self.event, "head": "a" * 40, "label": "Старая приёмка"}
        self.assertNotIn("Старая приёмка", render(self.record))
