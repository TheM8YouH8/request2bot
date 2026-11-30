FEED_CATEGORY = "Лента (новости, онгоини, офферы etc)"
ASSISTANT_CATEGORY = "ИИ-ассистент (кнопка, услуги, каталог жизненных ситуаций)"

CATEGORY_ROUTING = {
    FEED_CATEGORY: ("#лента", "@annrogozhina"),
    ASSISTANT_CATEGORY: ("#ии_ассистент", "@serjhzz"),
    "Центр уведомлений": ("#уведомления_и_онгоины", "@serjhzz"),
    "Сплеш скрин и фотогалерея": ("#сплеш_и_фотогалерея", "@annrogozhina"),
    "Платежи": ("#платежи", "@ya_rouse_love"),
    "Профиль и настройки": ("#профиль_и_настройки", "@yonjioo"),
    "Ачивки": ("#ачивки", "@oks_asachenko"),
    "Авторизация (биометрия и аватары)": ("#авторизация", "@oks_asachenko"),
    "Госдоки и госкан": ("#госдоки_и_госкан", "@oks_asachenko"),
    "Семейный доступ": ("#семейный_доступ", "@dim345"),
    "Другое": ("#другое", "@ya_rouse_love"),
}
CATEGORIES = tuple(CATEGORY_ROUTING)

CATEGORY_ALIASES = {
    "Лента (новости, офферы etc)": FEED_CATEGORY,
    "ИИ-ассистент (кнопка, услуги)": ASSISTANT_CATEGORY,
    "Уведомления и онгоинги": "Центр уведомлений",
    "Авторизация": "Авторизация (биометрия и аватары)",
    "Лента": FEED_CATEGORY,
    "Цифровой ассистент": ASSISTANT_CATEGORY,
    "Профиль": "Профиль и настройки",
}


def routing_for_category(category):
    return CATEGORY_ROUTING.get(CATEGORY_ALIASES.get(category, category), (None, None))
