"""Enumerate observed menus only. No guessed callback data and no automatic transfers."""
import asyncio
import re

from tools.yougen_bridge import (BridgeError, VOICES, plain_label, message_by_id,
                                 snapshot, open_result, video_record)
from tools.yougen_worker import exact_video, remember_video, video_dimensions, video_quality, wait_card
from tools.provider_identity import full_video_title_matches, video_label
from tools.yougen_series import navigation_record, voice_menu


def next_page(label):
    return label.strip().casefold() in {'➡️', '➡', '▶️', '▶', '>', '›', '»', 'следующая',
                                            'следующая страница', 'следующая страница ➡️', 'вперёд', 'вперед'}


def menu_state(message):
    return tuple((b.text, getattr(b, 'data', None)) for row in message.buttons or [] for b in row)


async def click(client, source, message, label):
    matches = [b for row in message.buttons or [] for b in row if b.text == label and getattr(b, 'data', None)]
    if len(matches) != 1:
        raise BridgeError('Меню изменилось или вариант неоднозначен.')
    before = menu_state(message)
    try:
        result = await asyncio.wait_for(matches[0].click(), timeout=8)
    except asyncio.TimeoutError:
        # Some provider buttons edit the menu but never answer the callback.
        # Observe the result; never repeat a click whose outcome is uncertain.
        for delay in (0, 2, 4, 6, 8):
            if delay:
                await asyncio.sleep(delay)
            updated = await message_by_id(client, source, message.id)
            if snapshot(updated)['access_required']:
                raise BridgeError('Источник требует доступ. Проверьте Telegram.') from None
            if menu_state(updated) != before:
                break
        else:
            raise BridgeError('Нет подтверждения перехода меню; повтор не выполнен.') from None
        result = None
    if result and getattr(result, 'message', None):
        if next_page(label) and result.message.strip() == 'Нет следующей страницы':
            # A stale/missing page counter is not evidence that the full list was seen.
            raise BridgeError('Источник не подтвердил следующую страницу. Проверьте список серий.')
        from tools.provider_guard import current
        guard = current.get()
        if guard:
            guard.restrict()
        raise BridgeError('Источник показал уведомление. Проверьте доступ в Telegram.')
    await asyncio.sleep(1)


async def menu(client, source, card_id, label):
    for _ in range(4):
        card = await message_by_id(client, source, card_id)
        labels = [b.text for row in card.buttons or [] for b in row]
        wanted = [s for s in labels if plain_label(s) == label]
        if len(wanted) == 1:
            await click(client, source, card, wanted[0])
            return
        back = [s for s in labels if plain_label(s) == 'Назад']
        if len(back) != 1:
            break
        await click(client, source, card, back[0])
    raise BridgeError('Не удалось открыть меню: ' + label)


EPISODE = r'[1-9][0-9]{0,2}'


def option_label(text):
    # Telegram marks the currently playing episode as ›1‹, not a bare integer.
    active = re.fullmatch(r'›\s*(' + EPISODE + r')\s*‹', text.strip())
    return active[1] if active else plain_label(text)


async def episode_grid(client, source, card_id):
    card = await message_by_id(client, source, card_id)
    buttons = [b for row in card.buttons or [] for b in row if getattr(b, 'data', None)]
    if not any(re.fullmatch(EPISODE, option_label(b.text)) for b in buttons):
        all_episodes = [b for b in buttons if plain_label(b.text) == 'Все серии']
        if len(all_episodes) == 1:
            await click(client, source, card, all_episodes[0].text)


async def select_episode(client, source, card_id, episode):
    await episode_grid(client, source, card_id)
    await pages(client, source, card_id, EPISODE, select=str(episode))


def page_counter(card):
    counters = [match for row in card.buttons or [] for button in row
                if (match := re.fullmatch(r'([0-9]{1,4})\s*/\s*([0-9]{1,4})', button.text.strip()))]
    if not counters:
        return None
    page, total = map(int, counters[0].groups())
    if len(counters) != 1 or not 1 <= page <= total:
        raise BridgeError('Неоднозначная нумерация страниц меню.')
    return page, total


async def pages(client, source, card_id, pattern, *, select=None, max_pages=200):
    """Walk a finite observed next-page chain; repeated pages are an error, not success."""
    values, seen = {}, set()
    expected = None
    for _ in range(max_pages):
        card = await message_by_id(client, source, card_id)
        if snapshot(card)['access_required']:
            raise BridgeError('Источник требует доступ.')
        fingerprint = menu_state(card)
        if fingerprint in seen:
            raise BridgeError('Повтор страницы: обход остановлен без неполного плана.')
        seen.add(fingerprint)
        counter = page_counter(card)
        if (expected is not None or len(seen) > 1) and expected != counter:
            raise BridgeError('Нумерация страниц изменилась. Неполный план не отправлен.')
        if counter and counter[0] != 1 and not expected:
            # Some menus reopen on the active episode's page.
            first = [b for row in card.buttons for b in row if b.text.strip() == '<<' and getattr(b, 'data', None)]
            if len(first) != 1:
                raise BridgeError('Не удалось подтвердить начало списка.')
            await click(client, source, card, first[0].text)
            expected = (1, counter[1])
            seen.clear()
            continue
        for row in card.buttons or []:
            for b in row:
                label = option_label(b.text)
                if not label or next_page(b.text) or re.fullmatch(r'[0-9]+\s*/\s*[0-9]+', label):
                    continue
                match = re.fullmatch(pattern, label)
                if match and getattr(b, 'data', None):
                    values[label] = b.text
                    if select == label:
                        await click(client, source, card, b.text)
                        return label
        arrows = [b for row in card.buttons or [] for b in row if next_page(b.text) and getattr(b, 'data', None)]
        # Both > and >> remain clickable at 2/2. Clicking > there shows a modal.
        if (counter and counter[0] == counter[1]) or (not counter and not arrows):
            if select is not None:
                raise BridgeError('Вариант не найден на страницах меню: ' + select)
            return sorted(values, key=lambda label: (0, int(re.search(r'[0-9]+', label)[0]), label)
                          if re.search(r'[0-9]+', label) else (1, 0, label))
        if len(arrows) != 1:
            raise BridgeError('Неоднозначное перелистывание меню.')
        if counter:
            expected = (counter[0] + 1, counter[1])
        await click(client, source, card, arrows[0].text)
    raise BridgeError('Превышен предел страниц. План не отправлен.')


def choose_index(results, payload, result_title):
    """Exact title first; identical titles repeat the resolving step's identity rules."""
    from tools.provider_matching import identity_score, source_kind_year
    indices = [i for i, item in enumerate(results) if item.title == result_title]
    if len(indices) == 1:
        return indices[0]
    ranked = []
    for i, row in enumerate(results):
        kind, years = source_kind_year(row)
        score = identity_score(row, payload)
        if (row.title == result_title and score is not None
                and kind == payload.get('content_type')
                and (not payload.get('year') or str(payload['year']) in years)):
            ranked.append((score, i))
    best = max((score for score, _ in ranked), default=None)
    final = [i for score, i in ranked if score == best]
    if len(final) != 1:
        raise BridgeError('Результат поиска изменился.')
    return final[0]


def voice_label(value):
    """True unless the button is navigation or a purchase promo, not a voice."""
    from tools.provider_identity import valid_voice_name
    text = value.strip()
    if text in VOICES:
        return True
    lowered = text.casefold().replace('ё', 'е')
    return (valid_voice_name(text) and not text.isdigit()
            and not any(word in lowered for word in ('назад', 'купить', 'vip', 'продлить', 'подписка', 'меню')))


QUALITIES = {'240p', '360p', '480p', '720p', '1080p', '1440p', '2160p'}


async def episode_card(client, source, card, before, target):
    season, episode = target['season'], target['episode']
    record = navigation_record(card, target)
    if record and (record['season'], record['episode']) == (season, episode):
        return card
    current = await message_by_id(client, source, card.id)
    buttons = [b for row in current.buttons or [] for b in row if getattr(b, 'data', None)]
    forward = [b for b in buttons if b.text.strip() in ('Вперед ➡️', 'Вперёд ➡️', 'Вперед ➡', 'Вперёд ➡')]
    # Only use next episode within the same already enumerated season.
    if (record and record['season'] == season and record['episode'] + 1 == episode
            and len(forward) == 1 and any(plain_label(b.text) == 'Серии' for b in buttons)):
        await click(client, source, current, forward[0].text)
    else:
        await menu(client, source, card.id, 'Серии')
        await pages(client, source, card.id, r'Сезон [1-9][0-9]{0,2}', select=f'Сезон {season}')
        current = await message_by_id(client, source, card.id)
        if f'Сезон {season}' not in [plain_label(b.text) for row in current.buttons or [] for b in row]:
            raise BridgeError('Сезон не подтверждён заголовком меню.')
        await select_episode(client, source, card.id, episode)
    return await wait_card(client, source, max(before, card.id - 1), target, target_episode=True, allow_navigation=True)


async def best_video(client, source, card, target, voice):
    """Use the highest offered setting for this voice, then read the real video dimensions."""
    video = video_record(card)
    parsed = video_label(video['label']) if video else None
    if not parsed or parsed['voice'] != voice:
        await voice_menu(client, source, card.id, series=True)
        voices = await pages(client, source, card.id, r'.+')
        if voice not in voices:
            unavailable = 'выбранная озвучка в этой серии еще не загружена' in (
                getattr(card, 'raw_text', '') or '').casefold().replace('ё', 'е')
            if not unavailable and not any(voice_label(v) for v in voices
                                           if v not in {'Озвучки серии', 'Все озвучки', 'Озвучка'}):
                raise BridgeError('Меню озвучек не распознано. Проверьте источник.')
            return card, None
        await pages(client, source, card.id, r'.+', select=voice)
        card = await wait_card(client, source, card.id - 1, target, voice=voice, target_episode=True)
    await menu(client, source, card.id, 'Качество')
    qualities = await pages(client, source, card.id, r'[0-9]{3,4}p')
    if not qualities or not set(qualities) <= QUALITIES:
        raise BridgeError('Не удалось определить лучшее качество.')
    highest = max(qualities, key=lambda q: int(q[:-1]))
    if video_record(card)['quality'] != highest:
        await pages(client, source, card.id, r'[0-9]{3,4}p', select=highest)
        # A previous message can have the same voice, so require the newly selected setting.
        card = await wait_card(client, source, card.id - 1, target, voice=voice, target_episode=True,
                               source_quality=highest)
    else:
        await menu(client, source, card.id, 'Назад')
        card = await message_by_id(client, source, card.id)
    actual = video_quality(card)
    if actual not in QUALITIES or not exact_video(card, {**target, 'voice': voice, 'quality': actual}):
        raise BridgeError(f"Не подтверждены параметры видео S{target['season']}E{target['episode']}.")
    return card, actual


async def checked_progress(client, source, row, target):
    if not row:
        return None
    card = await client.get_messages(source, ids=row['message'])
    if not card or card.out or card.sender_id != source.id or card.id != row['message']:
        return None
    from tools.provider_guard import observe
    observe(card)
    if getattr(card, 'noforwards', False) or snapshot(card)['access_required']:
        raise BridgeError('Источник ограничил передачу. Проверьте доступ в Telegram.')
    if (getattr(getattr(card, 'document', None), 'id', None) == row['document']
            and video_dimensions(card) == (row.get('width'), row.get('height'))
            and video_quality(card) == row['quality']
            and exact_video(card, {**target, 'quality': row['quality']})):
        return card
    return None


async def discover(client, source, payload, result_title, *, source_query=None, progress=None):
    requested = payload.get('voice') or ''
    best = re.fullmatch(r'(.+?)\s+\[best\]', requested, re.I)
    if best and (payload['content_type'] != 'series' or not voice_label(best[1])):
        raise BridgeError('Для режима [best] укажите сериал и точное название озвучки.')
    query = source_query or payload['query']
    results = await client.inline_query(source, query)
    index = choose_index(results, payload, result_title)
    last = await client.get_messages(source, limit=1)
    before = last[0].id if last else 0
    await open_result(client, source, query, index, result_title)
    series = payload['content_type'] == 'series'
    card = await wait_card(client, source, before, payload, allow_navigation=series)
    initial = navigation_record(card, payload)
    if not initial or not full_video_title_matches(initial['label'], payload['title']):
        raise BridgeError('Полное название видео не совпадает: обход не запущен.')
    positions = [(0, 0)]
    if series:
        await menu(client, source, card.id, 'Серии')
        seasons = await pages(client, source, card.id, r'Сезон [1-9][0-9]{0,2}')
        if not seasons:
            raise BridgeError('Нет подтверждённого списка сезонов.')
        positions = []
        for season_label in seasons:
            await menu(client, source, card.id, 'Серии')
            await pages(client, source, card.id, r'Сезон [1-9][0-9]{0,2}', select=season_label)
            season = int(season_label.split()[-1])
            current = await message_by_id(client, source, card.id)
            if season_label not in [plain_label(b.text) for row in current.buttons or [] for b in row]:
                raise BridgeError('Сезон не подтверждён заголовком меню.')
            await episode_grid(client, source, card.id)
            episodes = await pages(client, source, card.id, EPISODE)
            if not episodes:
                raise BridgeError('Пустой сезон или неизвестный формат серий.')
            positions.extend((season, int(e)) for e in episodes)
    if len(positions) > 5000:
        raise BridgeError('Более 5000 серий. Нужна загрузка частями.')
    base = {k: v for k, v in payload.items() if k != 'metadata'}
    plan = []
    for number, (season, episode) in enumerate(positions, 1):
        if number == 1 or number % 10 == 0 or number == len(positions):
            print(f'Обход: {number}/{len(positions)}, сезон {season}, серия {episode}', flush=True)
        target = {**payload, 'season': season, 'episode': episode}
        if best and progress:
            row = progress.get(season, episode)
            saved = await checked_progress(client, source, row, {**target, 'voice': best[1]})
            if saved:
                # Keep the new navigation card active. The old one may have no menu.
                plan.append({**base, 'season': season, 'episode': episode, 'voice': best[1], 'quality': row['quality']})
                remember_video(source, plan[-1], result_title, saved)
                print(f"Видео S{season}E{episode} {row['width']}x{row['height']} {row['quality']} (проверено)", flush=True)
                continue
        if series:
            card = await episode_card(client, source, card, before, target)
        if best:
            card, quality = await best_video(client, source, card, target, best[1])
            if progress:
                progress.save(season, episode, card, quality, video_dimensions(card))
            if quality:
                width, height = video_dimensions(card)
                print(f'Видео S{season}E{episode} {width}x{height} {quality}', flush=True)
                plan.append({**base, 'season': season, 'episode': episode, 'voice': best[1], 'quality': quality})
                remember_video(source, plan[-1], result_title, card)
            else:
                print(f'Нет выбранной озвучки: S{season}E{episode}', flush=True)
            continue
        if series:
            await voice_menu(client, source, card.id, series=True)
        else:
            await menu(client, source, card.id, 'Озвучка')
        voices = await pages(client, source, card.id, r'.+')
        voices = [v for v in voices if v not in {'Назад', 'Озвучка', 'Все озвучки', 'Озвучки серии'}
                  and not next_page(v) and v.strip() not in {'⬅️', '⬅', '◀️', '◀', '<', '‹', '«'}]
        # Source adds studios over time; unknown labels are planned like known ones because
        # the worker confirms every voice by the card caption. Only navigation/promo is skipped.
        skipped = [v for v in voices if not voice_label(v)]
        if skipped:
            print({'batch_payload_title': payload.get('title'), 'skipped_voice_buttons': skipped})
        voices = [v for v in voices if voice_label(v)]
        if not voices:
            raise BridgeError('Меню озвучек не распознано: проверьте список источника.')
        if requested:
            from tools.provider_identity import same_voice
            matching = [v for v in voices if same_voice(v, requested)]
            if len(matching) != 1:
                raise BridgeError('Озвучка не найдена у источника или названа неоднозначно. '
                                  'Варианты меню: ' + '; '.join(voices[:12]) + '.')
            voices = matching
        video = video_record(card)
        active = video_label(video['label']) if series and video else None
        if active and active['voice'] in voices:
            voices.sort(key=lambda voice: voice != active['voice'])
        for i, voice in enumerate(voices):
            if not active or active['voice'] != voice:
                if i and series:
                    await voice_menu(client, source, card.id, series=True)
                elif not series:
                    await menu(client, source, card.id, 'Озвучка')
                await pages(client, source, card.id, r'.+', select=voice)
                card = await wait_card(client, source, before, target, voice=voice, target_episode=series)
            if not video_record(card):
                raise BridgeError('Источник не подтвердил выбранную озвучку.')
            await menu(client, source, card.id, 'Качество')
            qualities = await pages(client, source, card.id, r'[0-9]{3,4}p')
            if not qualities or not set(qualities) <= QUALITIES:
                raise BridgeError('Источник предлагает неподдерживаемое качество. Нужна проверка.')
            plan.extend({**base, 'season': season, 'episode': episode, 'voice': voice, 'quality': q} for q in qualities)
            if len(plan) > 5000:
                raise BridgeError('Более 5000 вариантов. Нужна загрузка частями.')
    if not plan:
        raise BridgeError('Нет доступных файлов с выбранной озвучкой и качеством.')
    return plan
