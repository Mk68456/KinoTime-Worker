"""Telegram episode menu regressions. All messages and callbacks are local fakes."""
import asyncio
import unittest
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from tools.provider_guard import Guard, current
from tools.yougen_bridge import BridgeError
from tools.yougen_discovery import EPISODE, pages


class DiscoveryPageTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.guard = Mock(spec=Guard)
        self.addCleanup(current.reset, current.set(self.guard))
        self.clicks = []
        self.notice = None
        self.timeout = False

    async def click(self, label):
        self.clicks.append(label)
        if self.timeout:
            raise asyncio.TimeoutError
        return SimpleNamespace(message=self.notice)

    def card(self, *labels):
        buttons = [SimpleNamespace(text=s, data=s.encode(), click=partial(self.click, s)) for s in labels]
        return SimpleNamespace(id=42, sender_id=7, out=False, raw_text='', buttons=[buttons])

    async def walk(self, *cards, select=None, pattern=EPISODE):
        client = SimpleNamespace(get_messages=AsyncMock(side_effect=cards))
        with patch('tools.yougen_discovery.asyncio.sleep', AsyncMock()):
            return await pages(client, SimpleNamespace(id=7), 42, pattern, select=select)

    async def test_marked_episode_and_live_arrows_on_last_page(self):
        first = self.card('›1‹', '2', '<<', '<', '1/2', '>', '>>')
        last = self.card('10', '3', '—', '<<', '<', '2/2', '>', '>>')
        self.assertEqual(await self.walk(first, last), ['1', '2', '3', '10'])
        self.assertEqual(self.clicks, ['>'])
        self.guard.restrict.assert_not_called()

    async def test_voice_list_excludes_pagination_controls(self):
        card = self.card('✔ Любительский', '<<', '<', '1 / 1', '>', '>>')
        self.assertEqual(await self.walk(card, pattern=r'.+'), ['Любительский'])
        self.assertEqual(self.clicks, [])

    async def test_missing_episode_does_not_click_past_last_page(self):
        with self.assertRaises(BridgeError):
            await self.walk(self.card('1', '1/2', '>'), self.card('2', '2/2', '>', '>>'), select='3')
        self.assertEqual(self.clicks, ['>'])

    async def test_reopened_last_page_resets_and_is_revisited(self):
        last = self.card('›3‹', '4', '<<', '<', '2/2', '>', '>>')
        first = self.card('1', '2', '<<', '<', '1/2', '>', '>>')
        self.assertEqual(await self.walk(last, first, last), ['1', '2', '3', '4'])
        self.assertEqual(self.clicks, ['<<', '>'])

    async def test_no_reset_button_cannot_return_partial_list(self):
        with self.assertRaises(BridgeError):
            await self.walk(self.card('3', '4', '<', '2/2', '>', '>>'))
        self.assertEqual(self.clicks, [])

    async def test_missing_or_changed_intermediate_page_rejects_plan(self):
        for labels in [('3/3',), ('2/4',), (), ('2/3', '2/3')]:
            with self.subTest(labels=labels):
                self.clicks.clear()
                with self.assertRaises(BridgeError):
                    await self.walk(self.card('1', '1/3', '>'), self.card('3', *labels, '>'))
                self.assertEqual(self.clicks, ['>'])

    async def test_missing_next_button_before_final_page_rejects_plan(self):
        with self.assertRaises(BridgeError):
            await self.walk(self.card('1', '1/2', '>>'))
        self.assertEqual(self.clicks, [])

    async def test_stale_next_notice_aborts_discovery_without_global_pause(self):
        self.notice = 'Нет следующей страницы'
        for labels in [('1/2',), ()]:
            with self.subTest(labels=labels):
                self.clicks.clear()
                with self.assertRaises(BridgeError):
                    await self.walk(self.card('1', *labels, '>'))
                self.assertEqual(self.clicks, ['>'])
                self.guard.restrict.assert_not_called()

    async def test_other_callbacks_still_pause_queue(self):
        for label, notice in [('>', 'Неизвестный ответ'), ('>', 'Нет следующей страницы. Нужна проверка'),
                              ('1', 'Нет следующей страницы')]:
            with self.subTest(label=label, notice=notice):
                self.clicks.clear()
                self.guard.reset_mock()
                self.notice = notice
                with self.assertRaises(BridgeError):
                    await self.walk(self.card('1', '1/2', '>'), select='1' if label == '1' else None)
                self.assertEqual(self.clicks, [label])
                self.guard.restrict.assert_called_once_with()

    async def test_timeout_without_menu_change_stops_without_retry(self):
        self.timeout = True
        first = self.card('1', '1/2', '>')
        with self.assertRaises(BridgeError):
            await self.walk(*([first] * 6))
        self.assertEqual(self.clicks, ['>'])

    async def test_timeout_waits_for_a_late_edit_without_clicking_again(self):
        self.timeout = True
        first = self.card('1', '1/2', '>')
        last = self.card('2', '2/2', '>')
        self.assertEqual(await self.walk(first, first, first, last, last), ['1', '2'])
        self.assertEqual(self.clicks, ['>'])

    async def test_late_access_notice_stops_immediately(self):
        self.timeout = True
        first = self.card('1', '1/2', '>')
        blocked = self.card('2', '2/2', '>')
        blocked.raw_text = 'Открыть видео'
        with self.assertRaisesRegex(BridgeError, 'требует доступ'):
            await self.walk(first, first, blocked)
        self.assertEqual(self.clicks, ['>'])

    async def test_timeout_with_confirmed_change_continues_without_retry(self):
        self.timeout = True
        first = self.card('1', '1/2', '>')
        last = self.card('2', '2/2', '>')
        self.assertEqual(await self.walk(first, last, last), ['1', '2'])
        self.assertEqual(self.clicks, ['>'])
