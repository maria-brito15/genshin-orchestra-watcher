"""Text rules: is this about Genshin, is it a concert, is it official-looking?

These rules only decide what a text is *about*. Whether an event is official
is decided in verification.py from where the text was published.
"""

from __future__ import annotations

import re
import unicodedata

GENSHIN = re.compile(r"genshin|原神|원신", re.I)

# Words for a concert. "Symphony" and "orchestra" alone are not enough: the
# game uses them for events ("Hypostatic Symphony") and music videos.
CONCERT = re.compile(
    r"\bconcerts?\b|\bkonzert\w*|\bconciertos?\b|\bconcertos?\b(?!\s+(?:in|no\.?|for)\b)"
    r"|コンサート|音楽会|演奏会|音樂會|音乐会|콘서트|음악회|연주회"
    r"|\b(?:orchestra\w*|symphon\w*)\s+tour\b|\bgenshin(?:\s+impact)?\s*:?\s*(?:live\s+)?symphony\b"
    r"|原神\s*(?:symphony|シンフォニー)|交响(?:音乐|乐)?巡演|交響(?:音樂|樂)?巡演",
    re.I,
)

# Official posts that mention music or a concert but do not announce one.
NOISE = re.compile(
    r"primogem|原石|원석|protogem|raffle|giveaway|lucky draw|抽選|抽奖|抽獎|추첨|sorteio|sorteo|verlosung"
    r"|tirage au sort|trailer|\bPV\b|\bMV\b|\bOST\b|hypostatic|live symphony performance"
    r"|symphony of a bygone kingdom|#?impact4music.*(?:recap|highlights)|wish(?:es)? sharing"
    r"|獲得者|コンテスト|loterie|获奖|得獎|winners?\b|fan ?art|collected miscellany"
    r"|web event|網頁活動|网页活动|웹 ?이벤트|ウェブイベント|evento web|web-event|événement web",
    re.I,
)

# Later posts about a concert that has normally been announced already.
FOLLOW_UP = re.compile(
    r"setlist|set list|program(?:me)?\b|teaser|merch|goods|グッズ|周边|周邊|굿즈|recap|highlights|recording"
    r"|録画|录像|錄影|full (?:video|program)|out now|about to begin|learn more|reminder|behind the scenes"
    r"|now available|preview|曲目|节目单|節目單|セットリスト|物販|预告|預告|予告|예고|티저|プログラム|프로그램"
    r"|pré-?visualiza|vorschau|aperçu|programa\b|avance\b|即将开始|即將開始|まもなく|녹화|promotional video"
    r"|presentation video|プロモーション|トレーラー|番組情報|公式映像|CM\b|短片|宣传片|宣傳片|宣传H5|回顾|回顧|录播|錄播"
    r"|礼包|禮包|礼盒|禮盒|节目信息|節目資訊|방송 정보|grabación|gravação|enregistrement|aufzeichnung|produits dérivés"
    r"|fan-artikel|produtos|bande-annonce|tráiler|promocional|publicitario|promotionnelle|werbevideo|prévia"
    r"|saiba mais|conocer más|en savoir plus|weitere infos|informações do|informations du|neue informationen",
    re.I,
)

ONLINE = re.compile(
    r"broadcast|livestream|live stream|premiere|online concert|youtube|twitch|bilibili|配信|直播|線上|线上"
    r"|온라인|방송|on-?line",
    re.I,
)
IN_PERSON = re.compile(r"ticket|venue|in-person|tour\b|チケット|会場|公演|门票|門票|售票|巡演|场馆|티켓|예매|공연장", re.I)

# Explicit statements that an event is not official.
UNOFFICIAL = re.compile(
    r"\bunofficial\b|\bfan[- ]?(?:made|organi[sz]ed|run|led|concert|project|orchestra)\b|\btribute\b"
    r"|\bnot (?:affiliated|associated|endorsed)|\bno affiliation\b|\binspired by\b|\bindependent (?:production|concert)"
    r"|非公式|非官方|同人|粉丝自发|粉絲自發|비공식|팬메이드|\binoffiziell|\bnon officiel|\bno oficial\b"
    r"|\bnão oficial\b|\bcandlelight\b",
    re.I,
)


# Claims anyone can copy: worth a closer look, never proof.
LICENSED = re.compile(r"(?:licensed|authori[sz]ed) by (?:mihoyo|hoyoverse|cognosphere)", re.I)
# Disclaimers in the body of a page. Ticket resellers use them too, so they
# are shown to the reader and do not reject the page.
DISCLAIMER = re.compile(
    r"\bunofficial\b|\bfan[- ]made\b|\bnot (?:\w+ ){0,2}(?:affiliated|associated|endorsed)\b|非公式|非官方|비공식", re.I
)


def normalize(text: str) -> str:
    """Fold case, accents and punctuation; keep letters of every script."""
    decomposed = unicodedata.normalize("NFKD", text).casefold()
    # Only strip accents from Latin text: in kana and Hangul they are letters.
    kept = "".join(c for c in decomposed if not ("̀" <= c <= "ͯ"))
    kept = unicodedata.normalize("NFC", kept)
    return " ".join("".join(c if c.isalnum() else " " for c in kept).split())


def is_genshin_concert(text: str) -> bool:
    return bool(GENSHIN.search(text) and CONCERT.search(text))


def excluded_production(text: str, excluded: tuple[str, ...]) -> str | None:
    folded = normalize(text).replace(" ", "")
    for name in excluded:
        if normalize(name).replace(" ", "") in folded:
            return name
    return None


def classify_official_post(title: str, intro: str, excluded: tuple[str, ...] = ()) -> str:
    """Return "announcement", "followup", "noise" or "unrelated".

    The feed itself is official and about Genshin, so only the subject counts.
    """
    # The intro is used only for clear phrases, because ordinary posts
    # sometimes mention music in passing.
    if not CONCERT.search(title) and not (is_genshin_concert(intro) and IN_PERSON.search(intro)):
        return "unrelated"
    if excluded_production(title, excluded) or NOISE.search(title):
        return "noise"
    return "followup" if FOLLOW_UP.search(title) else "announcement"


def concert_mode(text: str) -> str | None:
    """'online' only when the text talks of a broadcast and of no venue or tickets."""
    if IN_PERSON.search(text):
        return "in_person"
    return "online" if ONLINE.search(text) else None
