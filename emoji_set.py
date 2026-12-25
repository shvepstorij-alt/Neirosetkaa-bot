# -*- coding: utf-8 -*-
"""Свой набор значков бота (23.12.2026): пиксельные значки + официальные логотипы.

Наборы в Telegram: neiro_logo_by_neirosetkaa_bot (одноцветные, берут цвет текста темы)
и neiro_color_by_neirosetkaa_bot (цветные и анимированные). Исходники картинок лежат
вне репозитория: research/premium_emoji/набор_v1.

Откат на прежние значки без правки кода: переменная окружения EMOJI_SET=old.
GTA 6 и TEORA намеренно не тронуты (решение владельца).
"""
import os

ENABLED = os.getenv("EMOJI_SET", "new").strip().lower() != "old"

IDS = {
    "c_Canva": "5287303405088324100",
    "c_Claude": "5285118263167072732",
    "c_Freepik": "5284993700525550797",
    "c_Gamma": "5287439353688144339",
    "c_Gemini": "5287250761674174230",
    "c_Google": "5287495699364107424",
    "c_HeyGen": "5287764675985976779",
    "c_Higgsfield": "5287264685958148984",
    "c_Kling_AI": "5287490193216025211",
    "c_Lovable": "5287473528742915790",
    "c_Make": "5287649403358724071",
    "c_MiniMax": "5287467859386086773",
    "c_NanoBanana": "5287785162979980607",
    "c_Openrouter": "5287525991768435542",
    "c_Perplexity": "5287367756583318588",
    "c_Seedance": "5287569946463745996",
    "c_Spotify": "5287321139008290333",
    "c_Telegram": "5287325313716498549",
    "c_Wan": "5287478721358379489",
    "c_YouTube": "5287739271254421440",
    "c_Zoom": "5287453050338852087",
    "h_laugh": "5287447698809599371",
    "h_think": "5287738334951551313",
    "h_thumb": "5287448605047698724",
    "h_wave": "5287400978155350880",
    "m_Apple": "5287474950377091638",
    "m_CapCut": "5285523729554648750",
    "m_ChatGPT": "5287427383614286747",
    "m_Cursor": "5287347969668985969",
    "m_ElevenLabs": "5287587925196846642",
    "m_Flux": "5287617465981908397",
    "m_Genspark": "5285346252916043303",
    "m_GitHub": "5287438773867558302",
    "m_Ideogram": "5287347973963954764",
    "m_Kimi": "5287428251197682925",
    "m_Krea": "5287295279010197334",
    "m_Manus": "5285307104289140083",
    "m_Midjourney": "5285282524191305111",
    "m_Runway": "5287515653782156378",
    "m_Steam": "5287227890973325491",
    "m_Suno": "5287396318115836888",
    "m_SuperGrok": "5287696471905317917",
    "m_Zai": "5287538975454571507",
    "p_back": "5287778973932106584",
    "p_bag": "5287714128515873287",
    "p_ban": "5287450005207036172",
    "p_bank": "5287431803135636323",
    "p_bolt": "5287614584058852328",
    "p_box": "5287757623649678052",
    "p_brush": "5287668211020509868",
    "p_bulb": "5287711650319742189",
    "p_cal": "5287780228062556134",
    "p_camera": "5287447350917249491",
    "p_card": "5287443631475569842",
    "p_cart": "5287675293421583273",
    "p_cat": "5287407321822048124",
    "p_champ": "5285512884762224598",
    "p_chart": "5287342167168169559",
    "p_chat": "5287301910439704522",
    "p_check": "5287296962637376729",
    "p_clock": "5287629345861448326",
    "p_coffee": "5287622078776783719",
    "p_coin": "5287226559533463680",
    "p_compass": "5287744618488705444",
    "p_croiss": "5285171907308599180",
    "p_cross": "5287508592855924320",
    "p_disk": "5287423406474573105",
    "p_down": "5287670225360173199",
    "p_excl": "5285033424678070638",
    "p_film": "5287761136932926664",
    "p_fire": "5287469001847387204",
    "p_fish": "5287518153453123734",
    "p_flagfr": "5287682680765329351",
    "p_game": "5287786133642596769",
    "p_gear": "5287601729221736987",
    "p_gem": "5287226039842422927",
    "p_gen": "5287501020828579084",
    "p_gift": "5285286608705201569",
    "p_globe": "5285404806205188494",
    "p_hand": "5287539662649342678",
    "p_heart": "5287316427429162233",
    "p_home": "5285495979770950793",
    "p_id": "5287442639338125283",
    "p_image": "5287269500616486874",
    "p_key": "5285160113328401210",
    "p_keyb": "5287776628879963738",
    "p_link": "5287415452195140925",
    "p_lock": "5287758401038756633",
    "p_mail": "5287511753951850915",
    "p_mega": "5285013092302892634",
    "p_mic": "5287676886854446515",
    "p_money": "5287549042857914906",
    "p_n1": "5285143659308695083",
    "p_n2": "5287273890073064436",
    "p_n3": "5287251852595867521",
    "p_n4": "5287234556762567077",
    "p_note": "5287706775531863670",
    "p_orange": "5287546208179500614",
    "p_palette": "5287286783564888386",
    "p_paper": "5287642862123529948",
    "p_party": "5287248227643475786",
    "p_pencil": "5287417758592578710",
    "p_people": "5287418488737016386",
    "p_phone": "5287535440696488862",
    "p_phones": "5287606745743535280",
    "p_pin": "5294005044423732380",
    "p_plane": "5287461236546518091",
    "p_play": "5287454587937141495",
    "p_plus": "5287633752497896967",
    "p_puzzle": "5287475358398985313",
    "p_quest": "5287540710621360445",
    "p_refresh": "5287720897384331363",
    "p_right": "5287230562442980429",
    "p_robot": "5287518905072398285",
    "p_rocket": "5287629753883340677",
    "p_search": "5287715189372795051",
    "p_server": "5287425498123643752",
    "p_shield": "5287352015528178006",
    "p_shop": "5287560085218830821",
    "p_signal": "5287322238519917237",
    "p_siren": "5287528371180319767",
    "p_snow": "5287719742038127317",
    "p_star": "5287706625208004110",
    "p_study": "5287335694652452639",
    "p_ticket": "5287621773834107327",
    "p_trash": "5287320941439792384",
    "p_tree": "5287262207762018408",
    "p_tulip": "5287497142473107576",
    "p_tv": "5287403928797884485",
    "p_up": "5287376810374377871",
    "p_user": "5287785326188739951",
    "p_wait": "5287517496323126860",
    "p_warn": "5287702175621884518",
}


def eid(name: str, old: str = "") -> str:
    """id значка из своего набора; при откате (EMOJI_SET=old) — прежний id."""
    return IDS.get(name, old) if ENABLED else old


# Ключ UI_EMOJI_IDS -> значок
UI = {
    "menu_image": "p_image", "menu_video": "p_film", "menu_edit": "p_brush", "menu_anim": "p_play",
    "menu_chat": "p_chat", "menu_favorites": "p_heart", "menu_buy": "p_card", "menu_shop": "p_shop",
    "menu_profile": "p_user", "menu_gen": "p_gen", "menu_vpn": "p_shield", "back_main": "p_home",
    "menu_catalog": "p_bag", "menu_vps": "p_server",
    "chat_prompt_img": "p_image", "chat_prompt_vid": "p_film", "chat_vpn": "p_shield",
    "chat_register": "p_pencil", "chat_compare": "p_chart", "chat_other": "p_chat",
    "pack_p15": "p_gift", "pack_p25": "p_star", "pack_p50": "p_rocket", "pack_p150": "p_bolt",
    "pack_p500": "p_fire", "pack_p1200": "p_gem", "payment_issue": "p_warn",
    "menu_ref": "p_people", "profile_history": "p_paper", "menu_upscale": "p_search",
    "iband_gptimg": "m_ChatGPT", "iband_imagen": "c_Google", "iband_nano": "c_NanoBanana",
    "iband_flux": "m_Flux", "iband_ideogram": "m_Ideogram", "iband_grok": "m_SuperGrok",
    "vband_veo": "c_Gemini", "vband_kling": "c_Kling_AI", "vband_seedance": "c_Seedance",
    "vband_wan": "c_Wan", "vband_grok": "m_SuperGrok", "vband_minimax": "c_MiniMax", "vband_flux": "m_Flux",
    "gift_stars": "p_star", "gift_premium": "c_Telegram", "gift_steam": "m_Steam", "gift_esim": "p_plane",
}

# Ключ сервиса магазина (код и БД, регистр важен) -> логотип
SERVICES = {
    "chatgpt": "m_ChatGPT", "chatgpt_12a32": "m_ChatGPT", "claude": "c_Claude", "grok": "m_SuperGrok",
    "perplexity": "c_Perplexity", "Perplexity": "c_Perplexity", "cursor": "m_Cursor", "cursor_9abda": "m_Cursor",
    "midjourney": "m_Midjourney", "canva": "c_Canva", "suno": "m_Suno", "krea": "m_Krea", "Krea": "m_Krea",
    "runway": "m_Runway", "gamma": "c_Gamma", "heygen": "c_HeyGen", "elevenlabs": "m_ElevenLabs",
    "kimi": "m_Kimi", "Kimi": "m_Kimi", "make": "c_Make", "Make": "c_Make", "manus": "m_Manus", "Manus": "m_Manus",
    "lovable": "c_Lovable", "kling": "c_Kling_AI", "Kling AI": "c_Kling_AI", "gemini_766cc": "c_Gemini",
    "CapCut": "m_CapCut", "Spotify": "c_Spotify", "YouTube": "c_YouTube", "Zoom": "c_Zoom", "GitHub": "m_GitHub",
    "Higgsfield AI": "c_Higgsfield", "higgsfield": "c_Higgsfield", "Freepik": "c_Freepik",
    "Genspark": "m_Genspark", "Router": "c_Openrouter", "Z.ai": "m_Zai", "Disk": "c_Google",
    "appstore": "m_Apple", "Icloud": "m_Apple", "svc_517c3": "p_phone",
    "Telegram premium": "c_Telegram", "Telegram Premium": "c_Telegram", "telegram": "c_Telegram",
    "tgstars": "p_star", "steam": "m_Steam", "esim": "p_plane",
}

# Обычный эмодзи в текстах и на кнопках -> значок
CHARS = {
    "p_check": "✅☑✔", "p_cross": "❌✖", "p_warn": "⚠", "p_card": "💳", "p_key": "🔑🗝", "p_gift": "🎁",
    "p_wait": "⏳⌛", "p_home": "🏠🏡", "p_back": "⬅◀↩🔙", "p_box": "📦", "p_money": "💵💰💸", "p_coin": "🪙",
    "p_down": "👇⬇", "p_right": "➡👉", "p_up": "⬆👆", "p_bolt": "⚡", "p_party": "🎉🎊", "p_quest": "❓❔",
    "p_excl": "❗‼", "p_bulb": "💡", "p_ban": "🚫⛔", "p_clock": "⏱⏰🕐🕒", "p_paper": "🧾📋📄📃📜",
    "p_pencil": "✏📝✍", "p_pin": "📍", "p_ticket": "🎟🎫", "p_refresh": "🔄🔁♻🔀", "p_mail": "📧✉📨📩", "p_search": "🔍🔎",
    "p_film": "🎬🎥🎞", "p_chart": "📊📈📉", "p_camera": "📷📸", "p_cal": "📅📆🗓", "p_gem": "💎", "p_plus": "➕",
    "p_globe": "🌐🌍🌎🌏", "p_rocket": "🚀", "p_robot": "🤖", "p_trash": "🗑", "p_gear": "⚙🔧🛠", "p_palette": "🎨",
    "p_link": "🔗", "p_lock": "🔐🔒", "p_phone": "📱📞☎", "p_signal": "📶", "p_image": "🖼", "p_brush": "🖌",
    "p_heart": "❤", "p_fire": "🔥", "p_people": "👥🤝", "p_note": "🎵🎶", "p_mic": "🎙🎤", "p_siren": "🚨",
    "p_play": "▶", "p_game": "🎮", "p_id": "🆔", "p_bank": "🏦🏢", "p_cart": "🛒", "p_tree": "🎄",
    "p_mega": "📣📢", "p_keyb": "⌨", "p_star": "⭐🌟", "p_gen": "✨", "p_plane": "✈", "p_server": "🖥",
    "p_shop": "🏪", "p_study": "🎓", "p_shield": "🛡", "p_chat": "💬", "p_user": "👤", "p_bag": "🛍",
    "m_Apple": "🍎", "c_NanoBanana": "🍌", "p_champ": "🥂🍾", "p_coffee": "☕", "p_croiss": "🥐", "p_fish": "🐟", "p_tulip": "🌷",
    "p_disk": "💾💿", "p_puzzle": "🧩", "p_tv": "📺", "p_phones": "🎧", "p_snow": "❄",
    "p_orange": "🍊", "p_cat": "🐱", "p_compass": "🧭", "h_wave": "👋", "h_thumb": "👍", "h_think": "🤔",
}
DIGITS = {"1": "p_n1", "2": "p_n2", "3": "p_n3", "4": "p_n4"}


def char_map() -> dict:
    """Эмодзи без variation selector -> id. Пусто при откате."""
    if not ENABLED:
        return {}
    out = {ch: IDS[name] for name, chars in CHARS.items() if name in IDS for ch in chars}
    if "p_flagfr" in IDS:
        out["🇫🇷"] = IDS["p_flagfr"]
    for d, name in DIGITS.items():
        if name in IDS:
            out[d + "\ufe0f\u20e3"] = out[d + "\u20e3"] = IDS[name]
    return out


def apply(ui: dict, services: dict, catalog: dict) -> None:
    """Подменить значки в словарях config.py на свой набор."""
    if not ENABLED:
        return
    ui.update({k: IDS[n] for k, n in UI.items() if n in IDS})
    services.update({k: IDS[n] for k, n in SERVICES.items() if n in IDS})
    for key, svc in catalog.items():
        if SERVICES.get(key) in IDS:
            svc["emoji_id"] = IDS[SERVICES[key]]
