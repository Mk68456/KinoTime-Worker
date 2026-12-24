"""Exercise full-series discovery against an in-memory Telegram conversation."""
import tempfile
import unittest
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from tools.yougen_discovery import checked_progress, discover
from tools.yougen_worker import (exact_video, observed_video, original_setting, remember_video,
                                 video_dimensions, video_quality, wait_card)
from tools.yougen_bridge import BridgeError, video_record
from tools.series_progress import SeriesProgress


class SeriesClient:
    """The provider edits one video card in place, keeping the last page arrows."""

    title = 'Доктор Кто (Doctor Who)'

    def __init__(self):
        self.screen = None
        self.playing = (1, 1)
        self.season = 1
        self.page = 1
        self.quality_checks = []
        self.page_turns = []

    async def inline_query(self, source, query):
        async def open_card(entity):
            self.screen = 'main'

        return [SimpleNamespace(title=self.title, description='Сериал | 1963\nВеликобритания | Фантастика',
                                click=open_card)]

    def rows(self):
        if self.screen == 'main':
            return [['Серии', 'Озвучка', 'Качество']]
        if self.screen == 'seasons':
            return [['Сезон 1', 'Сезон 2'], ['Назад']]
        if self.screen == 'episodes':
            numbers = ['1', '2'] if self.page == 1 else ['3', '—']
            active = str(self.playing[1]) if self.season == self.playing[0] else None
            episodes = [f'›{label}‹' if label == active else label for label in numbers]
            return [[f'Сезон {self.season}'], episodes, ['<<', '<', f'{self.page}/2', '>', '>>'], ['Назад']]
        if self.screen == 'voices':
            return [['✅ Озвучки серии', 'Все озвучки'], ['✔ Любительский'], ['Назад']]
        if self.screen == 'quality':
            return [['✔ 1080p'], ['Назад']]
        raise AssertionError(self.screen)

    def button(self, label):
        async def click():
            if label == 'Назад':
                self.screen = 'main'
            elif self.screen == 'main':
                self.screen = {'Серии': 'seasons', 'Озвучка': 'voices', 'Качество': 'quality'}[label]
                if self.screen == 'quality':
                    self.quality_checks.append(self.playing)
            elif self.screen == 'seasons':
                self.season = int(label.split()[-1])
                self.page = 1
                self.screen = 'episodes'
            elif self.screen == 'episodes' and label == '>' and self.page == 1:
                self.page_turns.append(self.season)
                self.page = 2
            elif self.screen == 'episodes' and label.isdigit():
                self.playing = self.season, int(label)
                self.screen = 'main'
            else:
                # This includes the active episode/voice, fillers and the last page's '>'.
                raise AssertionError(f'Unexpected click on {self.screen} page {self.page}: {label}')

        return SimpleNamespace(text=label, data=label.encode(), click=click)

    async def get_messages(self, source, *, ids=None, limit=None, min_id=0):
        if self.screen is None:
            return []
        season, episode = self.playing
        card = SimpleNamespace(
            id=42, sender_id=source.id, out=False, video=True, document=SimpleNamespace(size=500_000_000),
            raw_text=f'Доктор Кто (Любительский [1080p])\n{season} сезон {episode} серия',
            buttons=[[self.button(label) for label in row] for row in self.rows()],
        )
        if ids is not None:
            return card if ids == card.id else None
        return [card] if min_id < card.id else []


class SeriesDiscoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_checkpoint_requires_same_batch_and_fresh_matching_telegram_file(self):
        source = SimpleNamespace(id=7)
        client = SeriesClient()
        client.screen = 'main'
        card = await client.get_messages(source, ids=42)
        card.document.attributes = [SimpleNamespace(w=640, h=468)]
        card.document.id = 99
        client.get_messages = AsyncMock(return_value=card)
        target = dict(title='Доктор Кто', year='1963', content_type='series', season=1, episode=1,
                      voice='Любительский')
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'progress.json'
            progress = SeriesProgress(path, 'one')
            progress.save(1, 1, card, '480p', (640, 468))
            progress.save(1, 2, None, None, None)
            self.assertIsNone(SeriesProgress(path, 'two').get(1, 1))
            self.assertIsNone(SeriesProgress(path, 'one').get(1, 2))
            row = SeriesProgress(path, 'one').get(1, 1)
            self.assertIs(await checked_progress(client, source, row, target), card)
            self.assertIsNone(await checked_progress(client, source, row, {**target, 'episode': 2}))
            card.document.id += 1
            self.assertIsNone(await checked_progress(client, source, row, target))
            card.noforwards = True
            with self.assertRaises(BridgeError):
                await checked_progress(client, source, row, target)
            card.raw_text = ''
            self.assertIsNone(video_record(card))

    def test_cropped_frame_keeps_true_dimensions_in_its_catalogue_tier(self):
        for height, quality in [(468, '480p'), (480, '480p'), (456, '480p'), (432, '360p'),
                                (360, '360p'), (720, '720p'), (1080, '1080p'), (160, None)]:
            with self.subTest(height=height):
                video = SimpleNamespace(w=640, h=height)
                card = SimpleNamespace(document=SimpleNamespace(attributes=[video]))
                self.assertEqual(video_dimensions(card), (640, height))
                self.assertEqual(video_quality(card), quality)

    async def test_reuse_checks_live_source_document_caption_and_permissions(self):
        client = SeriesClient()
        client.screen = 'main'
        source = SimpleNamespace(id=7)
        payload = dict(title='Доктор Кто', year='1963', content_type='series', result_title=client.title,
                       season=1, episode=1, voice='Любительский', quality='480p')
        card = await client.get_messages(source, ids=42)
        card.document.attributes = [SimpleNamespace(w=640, h=480)]
        card.document.id = 99
        client.get_messages = AsyncMock(return_value=card)
        remember_video(source, payload, client.title, card)
        self.assertEqual(original_setting(source, payload), '1080p')
        self.assertEqual(original_setting(source, {**payload, 'year': '2005'}), '480p')
        self.assertIsNone(await observed_video(client, source, {**payload, 'year': '2005'}))
        client.get_messages.assert_not_awaited()
        self.assertIs(await observed_video(client, source, payload), card)
        self.assertIsNone(await observed_video(client, source, payload))
        remember_video(source, payload, client.title, card)
        card.document.id = 100
        self.assertIsNone(await observed_video(client, source, payload))
        remember_video(source, payload, client.title, card)
        card.noforwards = True
        with self.assertRaises(BridgeError):
            await observed_video(client, source, payload)

    async def test_best_uses_actual_height_and_only_the_selected_voice(self):
        class BestClient(SeriesClient):
            def rows(self):
                if self.screen == 'main':
                    return super().rows() + [['Вперед ➡️']]
                if self.screen == 'quality':
                    return [['240p'], ['480p'], ['720p'], ['1080p'], ['Назад']]
                return super().rows()

            def button(self, label):
                if label != 'Вперед ➡️':
                    return super().button(label)

                async def advance():
                    self.playing = (self.playing[0], self.playing[1] + 1)

                return SimpleNamespace(text=label, data=b'next', click=advance)

            async def get_messages(self, *args, **kwargs):
                messages = await super().get_messages(*args, **kwargs)
                for message in messages if isinstance(messages, list) else [messages]:
                    if self.playing != (2, 2):
                        message.raw_text = message.raw_text.replace('Любительский', 'Перевод')
                    message.document.attributes = [SimpleNamespace(w=640, h=468 if self.playing[0] == 1 else 720)]
                return messages

        payload = dict(query='Доктор Кто', title='Доктор Кто', year='1963', content_type='series',
                       voice='Перевод [best]')
        client = BestClient()
        with patch('tools.yougen_discovery.asyncio.sleep', AsyncMock()), \
                patch('tools.yougen_discovery.wait_card', partial(wait_card, timeout=0)):
            plan = await discover(client, SimpleNamespace(id=7), payload, client.title)
        self.assertEqual([(i['season'], i['episode'], i['voice'], i['quality']) for i in plan], [
            (1, 1, 'Перевод', '480p'), (1, 2, 'Перевод', '480p'), (1, 3, 'Перевод', '480p'),
            (2, 1, 'Перевод', '720p'), (2, 3, 'Перевод', '720p')])
        card = await client.get_messages(SimpleNamespace(id=7), ids=42)
        self.assertIsNone(exact_video(card, {**plan[-1], 'quality': '1080p'}))
        self.assertEqual(exact_video(card, plan[-1])['quality'], '720p')
        card.noforwards = True
        self.assertIsNone(exact_video(card, plan[-1]))

    async def test_best_rejects_missing_dimensions(self):
        client = SeriesClient()
        payload = dict(query='Доктор Кто', title='Доктор Кто', year='1963', content_type='series',
                       voice='Любительский [best]')
        with patch('tools.yougen_discovery.asyncio.sleep', AsyncMock()), self.assertRaises(BridgeError):
            await discover(client, SimpleNamespace(id=7), payload, client.title)

    async def test_complete_plan_includes_active_episode_and_stops_at_last_page(self):
        client = SeriesClient()
        payload = dict(query='Доктор Кто', title='Доктор Кто', year='1963', content_type='series')
        # The fake edits the card synchronously. A mismatched card must fail immediately.
        with patch('tools.yougen_discovery.asyncio.sleep', AsyncMock()), \
                patch('tools.yougen_discovery.wait_card', partial(wait_card, timeout=0)):
            plan = await discover(client, SimpleNamespace(id=7), payload, client.title)

        positions = [(season, episode) for season in (1, 2) for episode in (1, 2, 3)]
        self.assertEqual(set(client.page_turns), {1, 2})
        self.assertCountEqual(client.quality_checks, positions)
        self.assertCountEqual(plan, [
            dict(payload, season=season, episode=episode, voice='Любительский', quality='1080p')
            for season, episode in positions
        ])
