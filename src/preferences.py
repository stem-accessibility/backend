"""Student settings: what is allowed, the defaults, and cleaning what arrives.

One shape for everything, so the page, the figure screens and the downloads all read the same thing.
Unknown keys are dropped, wrong types and values are refused with a message a person can read."""

VIEWS = ("", "visual", "navigable", "table", "tactile", "braille", "sound")
BUNDLE_FORMATS = ("md", "doc", "tex")
FIGURE_FORMATS = ("html", "md", "txt", "brf")
LONG_DESCRIPTION = ("expanded", "collapsed")

DEFAULTS = {
    "layout": {
        "original_first": False,      # the figure as it was drawn, above everything else
        "show_alt_text": True,        # the alt text as visible text (it stays the image's alt either way)
        "long_description": "expanded",
    },
    "audio": {
        "prominent_button": False,    # a large "Read aloud" button at the top
        "rate": 1.0,                  # 0.5 to 2
    },
    "default_view": "",               # which accessible version opens first ("" = the usual order)
    "downloads": {
        "bundle_format": "md",        # lecture study bundle
        "figure_format": "txt",             # a single figure's long description
        "include_sources": True,      # source files (Mermaid, CircuiTikZ, data tables...) in the bundle
        "include_notes": True,        # the student's own notes in Word, LaTeX and Markdown downloads
    },
}


class PreferenceError(ValueError):
    pass


def _choice(value, allowed, name):
    if value not in allowed:
        raise PreferenceError(f"{name} must be one of: " + ", ".join(repr(a) for a in allowed if a != "") + ("," if "" in allowed else "") + (" or empty." if "" in allowed else "."))
    return value


def _flag(value, name):
    if not isinstance(value, bool):
        raise PreferenceError(f"{name} must be true or false.")
    return value


def merged(raw) -> dict:
    """The defaults, with whatever valid settings `raw` holds on top. Never raises: bad stored data falls back."""
    out = {k: (dict(v) if isinstance(v, dict) else v) for k, v in DEFAULTS.items()}
    try:
        clean = clean_preferences(raw if isinstance(raw, dict) else {}, strict=False)
    except PreferenceError:
        return out
    for k, v in clean.items():
        if isinstance(v, dict):
            out[k].update(v)
        else:
            out[k] = v
    return out


def clean_preferences(raw: dict, strict: bool = True) -> dict:
    """The settings in `raw` that are known and valid. With strict, a bad value raises; without, it is skipped."""
    if not isinstance(raw, dict):
        raise PreferenceError("Settings must be an object.")
    out: dict = {}

    def take(group, key, check):
        src = raw.get(group)
        if not isinstance(src, dict) or key not in src:
            return
        try:
            val = check(src[key])
        except PreferenceError:
            if strict:
                raise
            return
        out.setdefault(group, {})[key] = val

    take("layout", "original_first", lambda v: _flag(v, "original_first"))
    take("layout", "show_alt_text", lambda v: _flag(v, "show_alt_text"))
    take("layout", "long_description", lambda v: _choice(v, LONG_DESCRIPTION, "long_description"))
    take("audio", "prominent_button", lambda v: _flag(v, "prominent_button"))

    def rate(v):
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0.5 <= v <= 2:
            raise PreferenceError("rate must be a number from 0.5 to 2.")
        return float(v)

    take("audio", "rate", rate)
    take("downloads", "bundle_format", lambda v: _choice(v, BUNDLE_FORMATS, "bundle_format"))
    take("downloads", "figure_format", lambda v: _choice(v, FIGURE_FORMATS, "figure_format"))
    take("downloads", "include_sources", lambda v: _flag(v, "include_sources"))
    take("downloads", "include_notes", lambda v: _flag(v, "include_notes"))

    if "default_view" in raw:
        try:
            out["default_view"] = _choice(raw["default_view"], VIEWS, "default_view")
        except PreferenceError:
            if strict:
                raise
    return out
