"""One local checkpoint for [best] discovery. Never stores media, captions or session data."""
import json
import re
import time
from pathlib import Path


class SeriesProgress:
    def __init__(self, path, batch_id):
        self.path = Path(path)
        self.batch_id = batch_id
        self.rows = {}
        self.created = time.time()
        try:
            data = json.loads(self.path.read_text(encoding='utf-8'))
            if (isinstance(data, dict) and data.get('batch') == batch_id
                    and 0 <= self.created - float(data['created']) < 86400
                    and isinstance(data.get('episodes'), dict)):
                self.rows = data['episodes']
                self.created = float(data['created'])
        except (OSError, ValueError, TypeError, KeyError):
            pass

    def get(self, season, episode):
        row = self.rows.get(f'S{season}E{episode}')
        if (isinstance(row, dict) and type(row.get('message')) is int and row['message'] > 0
                and type(row.get('document')) is int and row['document'] != 0
                and isinstance(row.get('quality'), str) and re.fullmatch(r'\d{3,4}p', row['quality'])):
            return row
        return None

    def save(self, season, episode, card, quality, dimensions):
        key = f'S{season}E{episode}'
        if quality:
            self.rows[key] = dict(message=card.id, document=card.document.id, quality=quality,
                                  width=dimensions[0], height=dimensions[1])
        else:
            self.rows[key] = dict(unavailable=True)
        temp = self.path.with_suffix('.tmp')
        try:
            temp.write_text(json.dumps(dict(batch=self.batch_id, created=self.created, episodes=self.rows)),
                            encoding='utf-8')
            temp.replace(self.path)
        except OSError:
            # Losing a checkpoint must not interrupt a read-only discovery.
            print('Не удалось записать промежуточный результат поиска.', flush=True)
