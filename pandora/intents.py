"""Small, explicit conversational vocabulary; publication still requires buttons."""
import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Intent:
    action: str
    query: str = ''


def parse_intent(text):
    text = re.sub(r'\s+', ' ', text.casefold().replace('’', "'").replace('ё','е')).strip(' .!?,;:')
    text=re.sub(r'[, ]+(?:будь ласка|пліз|плиз|пожалуйста)$','',text)
    if not text or text.startswith('/'):
        return None
    exact = {
        'черга':'queue','покажи чергу':'queue','моя черга':'queue',
        'улюблені':'favorites','мої улюблені':'favorites','покажи улюблені':'favorites',
        'змішай мої пісні':'mix','мікс із каналу':'mix','увімкни мікс':'mix',
        'скасуй':'cancel','відміна':'cancel','скасувати пошук':'cancel','стоп пошук':'cancel',
        'мої основи':'seeds','покажи основи':'seeds',
        'додай до основи':'seed_add','додай цю до основи':'seed_add',
        'змішай основи':'blend','змішай вайб':'blend',
        'влучив':'feedback_yes','це мій вайб':'feedback_yes','те що треба':'feedback_yes',
        'не мій вайб':'feedback_no','не те по вайбу':'feedback_no',
        'давно не діставав':'forgotten','забуті пісні':'forgotten','щось зі старого':'forgotten',
    }
    if text in exact:
        return Intent(exact[text])
    more = r"(?:ще|іще|давай ще|дай ще|скинь ще|покажи ще|знайди ще|еще|давай еще)"
    if re.fullmatch(more+r"\s*(?:5|п['’]?ять|пять|таких|такого|подібного|схожого|подібних|схожих|нових|пісень|треків|песен|похожих)(?:\s+(?:таких|нових|схожих|пісень|треків|пісеньок|похожих|песен))*(?:\s+як\s+(?:ці|ці пісні|ці треки))?",text):
        return Intent('more')
    prefix = r'(?:(?:знайди|найди|підбери|порадь|покажи|дай|скинь|хочу|давай)\s+)?'
    similar = r'(?:щось\s+схоже|шось\s+схоже|щось\s+подібне|шось\s+подібне|щось\s+у\s+такому\s+вайбі|схожу\s+музику|схожі(?:\s+пісні|\s+треки)?|подібні(?:\s+пісні|\s+треки)?|аналоги|похожее|похожие(?:\s+песни)?)'
    match = re.fullmatch(prefix+similar+r'(?:\s+(?:на|до|для)\s+(.+))?',text)
    if match:
        query=(match.group(1) or '').strip(' «»"')
        if query in {'цю','це','цієї','цієї пісні','цього треку','цю пісню','цей трек','той трек','ту пісню','эту','эту песню'}:
            query=''
        return Intent('discover',query)
    match=re.fullmatch(r'(?:знайди|пошукай|найди)\s+(?:пісню|трек|песню)\s+(.+)',text)
    return Intent('search',match.group(1)) if match else None
