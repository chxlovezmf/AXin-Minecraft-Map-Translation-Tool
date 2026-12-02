"""Small presets; legacy batch flags remain supported by translator."""

MODES = {"economy": "经济模式", "standard": "标准模式", "fine": "精细模式"}


def mode_from_settings(settings):
    if settings.get("translation_mode") in MODES:
        return settings["translation_mode"]
    if "review" not in settings:
        return "standard"
    if not settings["review"]:
        return "economy"
    return "standard" if settings.get("review_only_issues") else "fine"


def mode_options(mode):
    if mode not in MODES:
        raise ValueError("未知翻译模式")
    return dict(review=mode != "economy", review_only_issues=mode == "standard",
                thinking="enabled" if mode == "fine" else "disabled")
