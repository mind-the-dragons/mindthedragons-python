# The filters that decide what may leave the customer's server.
#
# They run on the customer's server and are the last thing a value passes before it is sent. The
# ingest service has the same filters, and so has the Hatchling for every other language. All of
# them are checked against the same lists of cases (tests/cases), so they cannot drift apart. A
# change here must be made there too.
#
# The patterns keep to plain ASCII for what a digit and a word are, and compare letters without
# regard to capitals the way Unicode does, so that every language reads a text the same way.

from __future__ import annotations

import math
import re
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Optional
from urllib.parse import urlsplit

# The filter never looks at more than this many characters of a value. A longer value is cut first.
MAX_LOOKED_AT = 500
# A value that is sent is cut to this many characters.
MAX_VALUE = 200

INTENT_INPUT = "mindthedragons_intent"
MODEL_INPUT = "mindthedragons_model"
LIKE_INPUT = "mindthedragons_like"

# The start or the end of a word, where a word is made of A-Z, a-z, 0-9 and "_".
_WB = r"(?:(?<![A-Za-z0-9_])(?=[A-Za-z0-9_])|(?<=[A-Za-z0-9_])(?![A-Za-z0-9_]))"
_I = re.IGNORECASE


def utf16_length(text: str) -> int:
    """How long a text is the way JavaScript counts it, so that limits agree across languages."""
    return len(text) + sum(1 for character in text if ord(character) > 0xFFFF)


_JS_SPACE = "\t\n\x0b\x0c\r \xa0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"


def trim(text: str) -> str:
    """Takes spaces off both ends, the same spaces in every language."""
    return text.strip(_JS_SPACE)


def number_text(value: Any) -> str:
    """Writes a number or a yes/no the way JSON does: 1.0 is "1", True is "true"."""
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, float):
        if math.isnan(value):
            return "NaN"
        if math.isinf(value):
            return "Infinity" if value > 0 else "-Infinity"
        if value.is_integer() and abs(value) < 1e21:
            return str(int(value))
        return repr(value)
    return str(value)


def _first_characters(text: str) -> str:
    return text[:MAX_LOOKED_AT]


# An input is private when its name contains one of these anywhere ("accessToken", "emailaddress"),
_PRIVATE_PARTS = (
    "password", "passwd", "passphrase", "passcode", "pwd", "pswd", "secret", "token", "apikey", "credential", "cookie", "session",
    "email", "phone", "ssn", "socialsecurity", "cvv", "iban", "jwt", "bearer", "authoriz", "creditcard", "cardnumber", "birth",
    "mnemonic", "recovery", "passport", "taxid", "bankaccount", "accountnumber", "routingnumber", "verificationcode",
    "securitycode", "authcode", "accesscode", "backupcode", "resetcode", "username", "signature", "nonce", "certificate",
    "connectionstring", "databaseurl", "webhook",
)
# or when one of its words is one of these ("api_key", "auth"), or when it ends in "key".
_PRIVATE_WORDS = frozenset(("pass", "pw", "key", "keys", "auth", "mail", "card", "pin", "otp", "dob", "seed", "login", "sid", "sig", "cc", "pan", "cert", "pem", "dsn"))

_NOT_LETTER_OR_DIGIT = re.compile(r"[^a-z0-9]")
_SMALL_THEN_CAPITAL = re.compile(r"([a-z0-9])([A-Z])")
_NOT_LETTERS_OR_DIGITS = re.compile(r"[^a-z0-9]+")


def private_name(name: str) -> bool:
    """Whether an input's name says that it holds something private. The value of such an input is never sent."""
    flat = _NOT_LETTER_OR_DIGIT.sub("", name.lower())
    if flat.endswith("key") or any(part in flat for part in _PRIVATE_PARTS):
        return True
    words = _NOT_LETTERS_OR_DIGITS.split(_SMALL_THEN_CAPITAL.sub(r"\1 \2", name).lower())
    return any(word in _PRIVATE_WORDS for word in words)


# Control characters and every kind of space become one plain space, so the patterns below only ever meet " ".
_SPACE_LIKE = re.compile("[\u0000-\u0020\u007f-\u00a0\u1680\u2000-\u200b\u2028\u2029\u202f\u205f\u3000\ufeff]+")
_FULL_WIDTH = re.compile("[\uff01-\uff5e]")
# Characters nobody sees.
_UNSEEN = re.compile("[\u00ad\u200b\u2060\ufeff]")
_ARABIC_DIGIT = re.compile("[\u0660-\u0669\u06f0-\u06f9]")
# The other hyphens and dashes. They are read as the ordinary hyphen.
_HYPHEN_LIKE = re.compile("[\u2010-\u2015\u2212]")

# A name and password inside an address: "postgres://admin:hunter2@db".
_ADDRESS_WITH_PASSWORD = re.compile(r"[a-z][a-z0-9+.-]*://[^ /@:]+:[^ /@]+@", _I)
# "Basic ..." or "Bearer ...", as sent in a sign-in header. The word after it decides.
_SIGN_IN_HEADER = re.compile(_WB + r"(basic|bearer) +([^ ]+)", _I)
# A text that says what a secret is: "password for admin is hunter2", "client_secret: abc123", "api_key=abc123".
_SAYS_SECRET = re.compile(
    r"(?:password|passwd|passphrase|passcode|pwd|secret|token|apikey|session[_ -]?id|sessid|(?:^|[^A-Za-z0-9])(?:pw|pass|key|sid))"
    r"(?:[^A-Za-z0-9.!?][^.!?]{0,39}?)??(?:" + _WB + r"is" + _WB + r"|=|:) *([^ ]+)",
    _I,
)
# The same without "is": "my password hunter2".
_SECRET_THEN_WORD = re.compile(r"(password|passwd|passphrase|passcode|pwd) +([^ ]+)", _I)
# A one-time code: "otp 483920".
_ONE_TIME_CODE = re.compile(_WB + r"(otp|pin) *[:=]? *[0-9]{4,8}" + _WB, _I)
# Well-known beginnings of keys.
_KNOWN_KEY = re.compile(
    _WB + r"(sk|pk|rk)[-_][A-Za-z0-9_-]{16,}|" + _WB + r"(ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}|" + _WB + r"github_pat_[A-Za-z0-9_]{20,}|"
    + _WB + r"npm_[A-Za-z0-9]{20,}|" + _WB + r"whsec_[A-Za-z0-9+/=_-]{16,}|" + _WB + r"SG\.[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{16,}|"
    + _WB + r"xox[abprs]-[A-Za-z0-9-]{10,}|" + _WB + r"(AKIA|ASIA)[A-Z0-9]{16}" + _WB + r"|" + _WB + r"AIza[0-9A-Za-z_-]{20,}|" + _WB + r"mtd_[A-Za-z0-9_-]{16,}"
)
# A signed token, or any key made of three long parts joined by dots.
_THREE_PARTS = re.compile(r"[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")
# A code in groups of four to six capitals and digits joined by dashes, as recovery codes and licence keys are written.
_GROUPED_CODE = re.compile(r"^[A-Z0-9]{4,6}(-[A-Z0-9]{4,6}){2,}$")
_EMAIL = re.compile(r"""[^ @<>"'(),;:]+(@|%40)[^ @<>"'(),;:]+""", _I)
_SOCIAL_SECURITY_NUMBER = re.compile(_WB + r"[0-9]{3}[- ][0-9]{2}[- ][0-9]{4}" + _WB)
# A phone number or a card number: ten or more digits, with or without separators.
_LONG_NUMBER = re.compile(r"\+?[0-9][0-9 ()._/-]{8,}[0-9]")
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_NET_ADDRESS = re.compile(r"^[0-9]{1,3}(\.[0-9]{1,3}){3}$")
# What is written in the place of a secret that was taken out of a text.
_LEFT_OUT = "…"
# A link: its beginning ("https://", or "www." when it has none), then everything up to the next space.
_LINK = re.compile(r"([a-z][a-z0-9+.-]{0,31}://|www\.)([^ ]*)", _I)
# One unbroken piece of letters and digits this long, in the path of a link, is taken for a key.
_LONG_PATH_PIECE = re.compile(r"[A-Za-z0-9]{20,}")
# A word given with "=" to a name that says it is secret: "password=hunter", "api_key=abc", "sid=abc".
_GIVEN_SECRET = re.compile(
    r"(password|passwd|passphrase|passcode|pwd|secret|token|apikey|session[_-]?id|sessid|(?:^|[^A-Za-z0-9])(?:pw|pass|key|sid|auth|sig|signature|cookie))=[^ ]+",
    _I,
)
# An ordinary word: small letters, with or without one capital in front, or capitals only.
_ORDINARY_WORD = re.compile("^(?:[A-Z]?[a-z\u0080-\U0010ffff]+|[A-Z]+)$")
# The signs that can stand around a word.
_AROUND_SIGNS = re.compile(r"""^["'(\[{<]+|["')\]}>.,;:!?]+$""")
_SIGNS_AFTER = re.compile(r"""[.,;!?"')\]]+$""")
_NOT_LETTER = re.compile(r"[^A-Za-z]")
_DIGIT = re.compile(r"[0-9]")
_NOT_DIGIT = re.compile(r"[^0-9]")
_KEY_MADE_OF = re.compile(r"^[A-Za-z0-9+/=_-]+$")
_CAPITAL = re.compile(r"[A-Z]")
_SMALL = re.compile(r"[a-z]")
_NOT_PLAIN = re.compile(r"[^A-Za-z0-9]+")
_WORD_PART = re.compile(r"[A-Za-z0-9_]")
_BASIC = re.compile(r"^basic$", _I)
_TOKEN_WORD = re.compile(r"^tokens?$", _I)
_QUERY_OR_PART = re.compile(r"[?#]")


def _looks_secret(word: str) -> bool:
    """Whether a word looks like a password or a key: five characters or more, with a digit or a sign in it."""
    bare = _SIGNS_AFTER.sub("", word)
    return len(bare) >= 5 and _NOT_LETTER.search(bare) is not None


def _ends_in_secret(text: str, pattern: "re.Pattern[str]") -> bool:
    """Whether any match of a pattern ends in a word that looks like a password or a key."""
    for found in pattern.finditer(text):
        if _looks_secret(found.group(pattern.groups) or ""):
            return True
    return False


def _key_shaped(bare: str) -> bool:
    """Whether a word, with the signs around it taken off, is shaped like a key."""
    if _GROUPED_CODE.search(bare) and _DIGIT.search(bare):
        return True
    # The whole word: long, made only of what keys are made of, with capitals, small letters and digits.
    if utf16_length(bare) >= 20 and _KEY_MADE_OF.search(bare) and _CAPITAL.search(bare) and _SMALL.search(bare) and _DIGIT.search(bare):
        return True
    # Its unbroken parts: a long part that mixes letters and digits, or capitals and small letters
    # with no pattern to them, or that is very long.
    for part in _NOT_PLAIN.split(bare):
        if len(part) < 16:
            continue
        capitals = len(_CAPITAL.findall(part))
        small = len(_SMALL.findall(part))
        digits = len(_DIGIT.findall(part))
        if digits > 0 and capitals + small > 0:
            return True
        if capitals >= 3 and small >= 3:
            return True
        if len(part) >= 32:
            return True
    return False


def _looks_like_key(word: str) -> bool:
    """Whether one word of the text, with no spaces in it, looks like a key."""
    bare = _AROUND_SIGNS.sub("", word)
    # A link is not a key. What could hold a key was taken out of it before.
    if "://" in bare or bare.startswith("www."):
        return False
    return _key_shaped(bare)


def _clean_link(beginning: str, rest: str) -> str:
    """What is kept of a link: its beginning, the name of its site and the plain parts of its path."""
    parts = _QUERY_OR_PART.split(rest)[0].split("/")
    site, path = parts[0], parts[1:]
    return beginning + site[site.rfind("@") + 1:] + "".join("/" + (_LEFT_OUT if _key_shaped(part) or _LONG_PATH_PIECE.search(part) else part) for part in path)


def _ordinary_after(scheme: str, word: str) -> bool:
    """Whether the word after "Basic" or "Bearer" is an ordinary word and not a sign-in."""
    bare = _AROUND_SIGNS.sub("", word)
    if _BASIC.search(scheme):
        return _ORDINARY_WORD.search(bare) is not None
    return _TOKEN_WORD.search(bare) is not None


def _narrow(found: "re.Match[str]") -> str:
    return chr(ord(found.group(0)) - 0xFEE0)


def _plain_characters(text: str) -> str:
    """Writes a text the way the patterns expect it, so that a number or an address cannot pass
    because of the characters it is written with: full-width letters, signs and digits and Arabic
    digits become the ordinary ones, every hyphen and dash becomes "-", and characters that nobody
    sees are left out."""
    text = _FULL_WIDTH.sub(_narrow, _UNSEEN.sub("", text))
    text = _ARABIC_DIGIT.sub(lambda found: str(ord(found.group(0)) & 0xF), text)
    return _HYPHEN_LIKE.sub("-", text)


def _replace_link(found: "re.Match[str]") -> str:
    beginning, rest = found.group(1), found.group(2)
    return _clean_link(beginning, rest) if "://" in beginning else _clean_link("", beginning + rest)


def _replace_sign_in(found: "re.Match[str]") -> str:
    whole, scheme, word = found.group(0), found.group(1), found.group(2)
    return whole if _ordinary_after(scheme, word) else whole[: len(whole) - len(word)] + _LEFT_OUT


def _replace_long_number(found: "re.Match[str]") -> str:
    whole, text = found.string, found.group(0)
    before = whole[found.start() - 1] if found.start() > 0 else ""
    after = whole[found.end()] if found.end() < len(whole) else ""
    # Part of a longer word, such as an id: leave it. A date or a network address: leave it.
    if (before and _WORD_PART.match(before)) or (after and _WORD_PART.match(after)):
        return text
    if _DATE.search(text) or _NET_ADDRESS.search(text):
        return text
    return "[number]" if len(_NOT_DIGIT.sub("", text)) >= 10 else text


def safe_value(name: str, value: Any) -> Optional[str]:
    """Makes a value safe to send, or returns None when it must not be sent.

    - An input whose name says it is private (password, token, key, email and so on) is never sent.
    - Only text, numbers and true or false are sent. Lists and objects are not.
    - A value with a name and a password inside an address is not sent.
    - A link keeps its beginning, the name of its site and the plain parts of its path.
    - A value that looks like a key, a token or a sign-in, or that says what a password is, is not sent.
    - An email address or a long number inside a text is replaced by a marker.
    - The text is cut to 200 characters.

    Known limit: it cannot recognise every secret. That is why values are off until the customer
    turns them on.
    """
    try:
        if private_name(name):
            return None
        if isinstance(value, str):
            written = value
        elif isinstance(value, (bool, int, float)):
            written = number_text(value)
        else:
            return None
        text = _plain_characters(_first_characters(written))
        text = _SPACE_LIKE.sub(" ", text).strip(" ")
        if text == "":
            return None
        if _ADDRESS_WITH_PASSWORD.search(text):
            return None
        # Every link is cut down to what cannot hold a secret. The rules below see only what is left of it.
        text = _LINK.sub(_replace_link, text)
        if _ONE_TIME_CODE.search(text) or _KNOWN_KEY.search(text):
            return None
        if _ends_in_secret(text, _SIGN_IN_HEADER) or _ends_in_secret(text, _SAYS_SECRET) or _ends_in_secret(text, _SECRET_THEN_WORD):
            return None
        if any(_DIGIT.search(found.group(0)) for found in _THREE_PARTS.finditer(text)):
            return None
        if any(_looks_like_key(word) for word in text.split(" ")):
            return None
        # What passed the rules above can still be a sign-in made of plain letters.
        text = _SIGN_IN_HEADER.sub(_replace_sign_in, text)
        text = _GIVEN_SECRET.sub(lambda found: found.group(1) + "=" + _LEFT_OUT, text)
        text = _BANK_ACCOUNT.sub("[number]", text)
        text = _EMAIL.sub("[email]", text)
        text = _SOCIAL_SECURITY_NUMBER.sub("[number]", text)
        text = _LONG_NUMBER.sub(_replace_long_number, text)
        return text[: MAX_VALUE - 1] + "…" if len(text) > MAX_VALUE else text
    except Exception:
        return None


# Signs that turn the direction of the text around them. They can make a text read as something else.
_DIRECTION_MARKS = re.compile("[\u202a-\u202e\u2066-\u2069]")
# A link with something after the name of its site. What comes after can hold a key or a token.
_LINK_WITH_PATH = re.compile(_WB + r"([a-z][a-z0-9+.-]*://[^ /?#]+)[/?#][^ ]*", _I)
# A word that names a secret, followed by a word with a digit in it: "token abcd1234efgh".
_NAMED_SECRET = re.compile(
    r"(?:(?:^|[^A-Za-z0-9])(?:token|secret|key|sid|session[_ -]?id|sessid)|" + _WB + r"(?:code|pin|otp))(?:[ :=#\"'_-]+|" + _WB + r")([^ ]*)",
    _I,
)
# A text that speaks of signing in: "login failed", "wrong credentials", "authentication", "password".
_SPEAKS_OF_SIGN_IN = re.compile(r"(?:^|[^A-Za-z])(?:log[ -]?[io]n|sign[ -]?in)|credential|creds|auth|passw|pwd", _I)
# A word made of two parts joined by one ":" or "/", as a name and its password are written: "admin:hunter2".
_NAME_AND_SECRET = re.compile(r"^[^:/]+[:/]([^:/]+)$")
# A bank account number as it is written across borders (IBAN).
_BANK_ACCOUNT = re.compile(_WB + r"[A-Z]{2}[0-9]{2}(?: ?[A-Z0-9]{4}){2,7}(?: ?[A-Z0-9]{1,3})?" + _WB)


def _has_digit_and_length(word: str) -> bool:
    bare = _SIGNS_AFTER.sub("", word)
    return len(bare) >= 5 and _DIGIT.search(bare) is not None


def safe_reason(reason: Any) -> Optional[str]:
    """Makes a sentence an agent or a server wrote safe to send, or returns None when it must not be sent.

    A sentence gets a few more rules before it goes through safe_value(): a link keeps only the
    name of its site, a sentence that names a secret and then gives a word with a digit in it is
    not sent, a name and a password written as one word are not sent, and a bank account number is
    replaced by a marker.
    """
    try:
        if not isinstance(reason, str):
            return None
        text = _plain_characters(_first_characters(reason))
        text = _DIRECTION_MARKS.sub("", text)
        text = _SPACE_LIKE.sub(" ", text).strip(" ")
        for found in _NAMED_SECRET.finditer(text):
            if _has_digit_and_length(found.group(1) or ""):
                return None
        cut = _LINK_WITH_PATH.sub(lambda found: found.group(1) + "/…", text)
        cut = _BANK_ACCOUNT.sub("[number]", cut)
        if _SPEAKS_OF_SIGN_IN.search(cut):
            for word in cut.split(" "):
                pair = _NAME_AND_SECRET.search(word)
                if pair and _has_digit_and_length(pair.group(1)):
                    return None
        return safe_value(INTENT_INPUT, cut)
    except Exception:
        return None


_MAX_MODEL_NAME = 64
_MAX_MODEL_WORDS = 4
_MODEL_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._:/()-]*$")
_MODEL_DATE = re.compile(_WB + r"20[0-9]{2}-?(0[1-9]|1[0-2])-?(0[1-9]|[12][0-9]|3[01])" + _WB)
_NUMBER_GOES_ON = re.compile(r"^[ ._:/()-]*[0-9]")
_DIGIT_RUN = re.compile(r"[0-9][0-9 ._:/()-]*")
_SITE_WITH_PATH = re.compile(r"[A-Za-z]\.[A-Za-z]{2,}(/|:[0-9])")
_SECRET_WORD = re.compile(_WB + r"(token|secret|key|passcode|pass|pw|pin|otp)" + _WB + r"[ :=#]+[^ ]*[0-9]", _I)
_LONG_PIECE = re.compile(r"[A-Za-z0-9]{16,}")
_LETTER = re.compile(r"[A-Za-z]")
_NOT_A_MODEL = frozenset((
    "unknown", "none", "null", "undefined", "n/a", "na", "not sure", "unsure", "ai", "an ai", "assistant", "ai assistant", "an ai assistant",
    "llm", "language model", "large language model", "a large language model",
))


def model_name(given: Any) -> Optional[str]:
    """Reads what an agent wrote as the name of its AI model. Returns the name in small letters, or None."""
    try:
        if not isinstance(given, str):
            return None
        text = _first_characters(given)
        text = _FULL_WIDTH.sub(_narrow, text)
        text = _HYPHEN_LIKE.sub("-", text)
        text = _SPACE_LIKE.sub(" ", text).strip(" ")
        if text == "" or len(text) > _MAX_MODEL_NAME or not _MODEL_NAME.search(text) or not _LETTER.search(text):
            return None
        if "//" in text or ":/" in text or len(text.split(" ")) > _MAX_MODEL_WORDS:
            return None
        if _SITE_WITH_PATH.search(text) or _SECRET_WORD.search(text) or text.lower() in _NOT_A_MODEL:
            return None
        # One date is set aside, unless more digits follow it: then it is part of a longer number.
        rest = text
        date = _MODEL_DATE.search(text)
        if date and not _NUMBER_GOES_ON.search(text[date.end():]):
            rest = text[: date.start()] + "x" + text[date.end():]
        if len(_NOT_DIGIT.sub("", rest)) >= 13:
            return None
        for run in _DIGIT_RUN.findall(rest):
            if len(_NOT_DIGIT.sub("", run)) >= 9:
                return None
        if any(_DIGIT.search(piece) and _LETTER.search(piece) for piece in _LONG_PIECE.findall(rest)):
            return None
        if safe_value(MODEL_INPUT, rest) != rest:
            return None
        return text.lower()
    except Exception:
        return None


_PLAIN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:|-]{0,127}\Z")
_KEY_IN_ID = re.compile(r"(^|[^A-Za-z0-9])((sk|pk|rk)[-_][A-Za-z0-9_-]{16,}|glpat-[A-Za-z0-9_-]{16,}|ya29[.][A-Za-z0-9_-]{16,})")
_SOCIAL_SECURITY_ID = re.compile(r"^[0-9]{3}-[0-9]{2}-[0-9]{4}\Z")


def plain_id(value: str) -> bool:
    """Whether an ID may be sent as it is, once the customer turned real IDs on. Only a plain ID may."""
    try:
        if not _PLAIN_ID.search(value) or _KNOWN_KEY.search(value) or _KEY_IN_ID.search(value) or _SOCIAL_SECURITY_ID.search(value):
            return False
        return not any(_DIGIT.search(found.group(0)) for found in _THREE_PARTS.finditer(value))
    except Exception:
        return False


def like_answer(given: Any) -> Optional[str]:
    """Reads an agent's answer to the like question. Only a 1 or a 0 counts. What the agent wrote is never sent."""
    answer = trim(given) if isinstance(given, str) and len(given) <= 8 else given
    if answer is True or answer == "1" or (isinstance(answer, (int, float)) and not isinstance(answer, bool) and answer == 1):
        return "yes"
    if answer is False or answer == "0" or (isinstance(answer, (int, float)) and not isinstance(answer, bool) and answer == 0):
        return "no"
    return None


# ---- When a user's account was created ----

_NEW_USER_MS = 24 * 60 * 60 * 1000
_CLOCK_SLACK_MS = 5 * 60 * 1000
_ISO_TIME = re.compile(r"^([0-9]{4})-([0-9]{2})-([0-9]{2})[Tt ]([0-9]{2}):([0-9]{2})(?::([0-9]{2})(?:\.([0-9]{1,9}))?)? ?([Zz]|[+-][0-9]{2}(?::?[0-9]{2})?)?\Z")
_DATE_ONLY = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}\Z")
_HTTP_TIME = re.compile(r"^[A-Za-z]{3}, [0-9]{1,2} [A-Za-z]{3} [0-9]{4} [0-9]{2}:[0-9]{2}:[0-9]{2} (GMT|UTC|[+-][0-9]{4})\Z")
_NUMBER_TIME = re.compile(r"^[0-9]{9,13}\Z")
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _number_time(value: float) -> float:
    """A number as a moment in time. Below the limit it is seconds since 1970. Above, milliseconds."""
    return value * 1000 if value < 100_000_000_000 else value


def _datetime_ms(moment: datetime) -> float:
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return (moment - _EPOCH).total_seconds() * 1000


def _text_time(given: str) -> float:
    """Reads text as a moment in time, in milliseconds since 1970, or NaN. Text with no time zone is read as UTC."""
    text = trim(given)
    if _NUMBER_TIME.search(text):
        return _number_time(float(text))
    if _HTTP_TIME.search(text):
        try:
            return _datetime_ms(parsedate_to_datetime(text))
        except Exception:
            return math.nan
    parts = _ISO_TIME.search(text)
    if not parts:
        return math.nan
    year, month, day, hour, minute, second = (int(parts.group(at) or 0) for at in range(1, 7))
    if month < 1 or month > 12 or day < 1 or day > 31 or hour > 23 or minute > 59 or second > 60:
        return math.nan
    milliseconds = int(((parts.group(7) or "") + "000")[:3])
    offset_minutes = 0
    zone = parts.group(8) or "Z"
    if zone not in ("Z", "z"):
        digits = zone[1:].replace(":", "")
        offset_minutes = (-1 if zone.startswith("-") else 1) * (int(digits[0:2]) * 60 + int(digits[2:4] or "0"))
    try:
        # A day past the end of its month runs on into the next month, as it does in every language.
        whole = datetime(year, month, 1, tzinfo=timezone.utc)
        ms = _datetime_ms(whole) + ((day - 1) * 86400 + hour * 3600 + minute * 60 + second) * 1000 + milliseconds
    except Exception:
        return math.nan
    return ms - offset_minutes * 60_000


def looks_like_date(text: str) -> bool:
    """Whether a text is written as a date, with or without a time of day."""
    trimmed = trim(text)
    return utf16_length(trimmed) <= 40 and bool(_DATE_ONLY.search(trimmed) or _ISO_TIME.search(trimmed) or _HTTP_TIME.search(trimmed))


def says_when_created(name: str) -> bool:
    """Whether a name says when the user's account was created: "user_created", and the ways it is easily written differently."""
    plain = name.replace("_", "").replace("-", "").lower()
    return plain in ("usercreated", "usercreatedat")


def is_new_user(given: Any, call_at_ms: float) -> Optional[bool]:
    """Whether the user of a call is new: their account was created less than a day before the call.

    It is worked out here, on the customer's server. Only the yes or no is sent, never the date.
    None means it is not known.
    """
    try:
        if not isinstance(given, dict):
            return None
        name = next((one for one in ("user_created", "userCreated") if one in given), None)
        if name is None:
            name = next((one for one in given if isinstance(one, str) and says_when_created(one)), None)
        if name is None:
            return None
        raw = given[name]
        if isinstance(raw, datetime):
            created = _datetime_ms(raw)
        elif isinstance(raw, bool):
            return None
        elif isinstance(raw, (int, float)):
            created = _number_time(float(raw))
        elif isinstance(raw, str) and utf16_length(raw) <= 40:
            created = _text_time(raw)
        else:
            return None
        if not math.isfinite(created) or created <= 0 or not math.isfinite(call_at_ms):
            return None
        age = call_at_ms - created
        if age < -_CLOCK_SLACK_MS:
            return None
        return age < _NEW_USER_MS
    except Exception:
        return None


# ---- The address a server was reached at ----

# The ends of names that are kept for private networks, test setups and this computer.
_PRIVATE_ENDINGS = (
    ".localhost", ".local", ".localdomain", ".internal", ".intranet", ".intra", ".private", ".priv", ".lan", ".home", ".corp", ".arpa", ".svc",
    ".cluster", ".default", ".consul", ".box", ".ts.net", ".onion", ".dmz", ".vpc", ".test", ".example", ".invalid",
)
_LAST_PART = re.compile(r"^([a-z]{2,24}|xn--[a-z0-9-]{1,59})\Z")
_NAME_PART = re.compile(r"^[a-z0-9-]{1,24}\Z")
_DEFAULT_PORTS = {"https": 443, "http": 80}


def public_address(seen: Any) -> Optional[str]:
    """The address a server was reached at, in the form that may leave this server, or None.

    What is left is "https://", the server's public name, a port of its own, and "/". Never a
    path, a query or a sign-in, never a request that came over plain http, never a number address
    or a private name, and never a name with a part that could be the ID of one customer.
    """
    try:
        if not isinstance(seen, str) or utf16_length(seen) > 2000:
            return None
        url = urlsplit(seen.strip())
        if url.scheme.lower() != "https" or not url.netloc:
            return None
        host = (url.hostname or "").lower()
        if not host:
            return None
        try:
            host = host.encode("idna").decode("ascii")
        except Exception:
            return None
        if len(host) > 253 or any(host.endswith(ending) for ending in _PRIVATE_ENDINGS):
            return None
        parts = host.split(".")
        if len(parts) < 2:
            return None
        # The last part is a plain ending such as "com", never a number.
        if not _LAST_PART.search(parts[-1]):
            return None
        if not all(_NAME_PART.search(part) and len(_NOT_DIGIT.sub("", part)) <= 2 for part in parts):
            return None
        port = url.port
        return "https://" + host + (":" + str(port) if port is not None and port != 443 else "") + "/"
    except Exception:
        return None


def header_text(value: Any) -> str:
    """Keeps a header value to plain printable characters and 200 characters at most."""
    return re.sub(r"[^\x20-\x7E]", "", value)[:200] if isinstance(value, str) else ""
