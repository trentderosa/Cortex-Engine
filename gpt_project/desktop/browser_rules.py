"""What the agent may do in the desktop's Chromium. Used by the app (core/local_browser.py) and, inside the VM, by cortex-driver.

By itself it only reads (check_click). What changes something waits for the user's click on a card (needs_card), and some things it never does.

Pages are not trusted: nothing here believes what a page says about itself if that would allow more.
"""
import ipaddress
import re
import socket
from urllib.parse import unquote, urlsplit

LOCAL = "This address belongs to this computer or a home network. The browser tools only open public websites."
# Names that never belong to a public website.
_LOCAL_NAMES = ("localhost", "local", "localdomain", "internal", "intranet", "lan", "home", "corp", "private", "arpa", "test", "invalid", "onion")

_ACTIONS = (
    r"submit|send|post|repost|publish|delete|remove|erase|discard|drop|withdraw|unenroll|enroll|register|save|apply|pay|purchase|buy|order|check ?out|donate|confirm|agree|accept"
    r"|approve|decline|reject|authorize|allow|join|leave|reply|comment|message|email|upload|attach|download|install|sign ?(?:out|off|up)|log ?(?:out|off)|logoff|unsubscribe|subscribe|follow"
    r"|unfollow|like|share|vote|cancel|reset|clear|archive|mark|mute|block|report|create|add|new|edit|rename|move|swap|turn ?in|hand ?in|start|begin|retake|resume|finish|book|reserve|print"
)
_FORMS = r"delet(?:es?|ed|ing)|submit(?:s|ting)?|remov(?:es?|ing)|drop(?:s|ping)?|send(?:s|ing)?|pay(?:s|ing)?|withdraw(?:s|ing)?|sav(?:es?|ing)|enroll(?:s|ing)?|unenroll(?:s|ing)?|confirm(?:s|ing)?"
_ANY_ACTION = re.compile(rf"\b(?:{_ACTIONS}|{_FORMS})\b", re.IGNORECASE)
# A link is only opened, so short names that begin with one of these are enough: "Post a reply", but not "Discussion: your first post".
_LINK_ACTION = re.compile(
    r"^\W*(?:submit|send|post|publish|delete|remove|drop|withdraw|unenroll|enroll|register|save|pay|purchase|buy|check ?out|donate|confirm|accept|decline|approve|reject|upload|download|vote|cancel"
    r"|turn ?in|retake|unfollow|mark (?:as|all))\b"
    rf"|^\W*(?:yes|ok|okay|sure|i|please|really)\b.*\b(?:{_ACTIONS}|{_FORMS})\b"
    r"|\b(?:start|begin|resume|take|launch)\b.*\b(?:quiz|exam|test|attempt|assessment)\b|\b(?:quiz|exam|test|attempt|assessment)\b\W+(?:start|begin|resume|submit)\b", re.IGNORECASE)  # fmt: skip
_NEVER = re.compile(r"\b(?:sign|log)[ -]?(?:out|off)\b|\bunsubscribe\b|\bdeactivate\b|\bdelete (?:my|your|this|the)\b", re.IGNORECASE)
_READS = re.compile(r"^\W*(?:post office|post-|report cards?|new(?:s|est| (?:announcements?|messages?|grades?))|start (?:page|here)|order of|clear skies|move-in|message boards?|like )", re.IGNORECASE)
# Parts of an address that do something when it is only opened.
_ACTING_PARTS = {
    "logout", "logoff", "signout", "signoff", "delete", "destroy", "remove", "unsubscribe", "deactivate", "enroll", "unenroll", "drop", "submit", "formresponse", "confirm", "accept", "decline",
    "pay", "checkout", "purchase", "download", "downloads", "export", "markasread", "markread", "markallread", "vote", "cancel",
}  # fmt: skip
_FILES = re.compile(r"\.(?:zip|exe|dmg|pkg|msi|deb|rpm|apk|iso|tar|gz|tgz|7z|rar|docx?|xlsx?|pptx?|csv|ics|jar|sh|bat|mp3|mp4|mov)$", re.IGNORECASE)

_SIGN_IN_HOST = re.compile(r"(?:^|\.)(?:okta(?:preview|-emea)?\.com|duosecurity\.com|duo\.com|onelogin\.com|auth0\.com|login\.live\.com|accounts\.google\.com|appleid\.apple\.com)$|^(?:my)?(?:login|signin|logon|sso|idp|adfs|cas|shibboleth)(?:\d[\w-]*|-[\w-]+)?\.")
_SIGN_IN_PATH = re.compile(r"/(?:login|log-in|signin|sign-in|signon|logon|sso|saml2?|oauth2?|authorize|adfs|cas|idp|mfa|2fa|two-factor|otp)(?:[/.;?]|$)", re.IGNORECASE)
_SIGN_IN_TITLE = re.compile(r"\b(?:sign|log)[ -]?(?:in|on)\b|\blogin\b|\btwo-(?:factor|step)\b|\b2fa\b|\bmulti-?factor\b|\bverify (?:your identity|it'?s you)\b|\bduo\b|\bsingle sign-on\b", re.IGNORECASE)


class Refused(Exception):
    """The message is written for the model and the user."""


def check_url(url: str) -> str:
    """The address, if it can be a public website's. Everything a browser would read differently than this function is refused."""
    if not isinstance(url, str) or not url.strip():
        raise Refused("The address is empty.")
    url = url.strip()
    if len(url) > 2000 or re.search(r"[\s\\\x00-\x20\x7f-\x9f]", url):
        raise Refused("This is not a valid web address.")
    if not re.match(r"[a-z][a-z0-9+.-]*:", url, re.IGNORECASE) or re.match(r"[\w-]+(?:\.[\w-]+)+(?::\d+)?(?:[/?#]|$)", url):
        url = "https://" + url  # "canvas.jmu.edu"
    if not re.match(r"https?://[^/]", url, re.IGNORECASE):
        raise Refused("Only addresses that begin with http:// or https:// can be opened.")
    try:
        parts = urlsplit(url)
        host, _ = (parts.hostname or "").rstrip("."), parts.port
    except ValueError as exc:
        raise Refused("This is not a valid web address.") from exc
    if "@" in parts.netloc:
        raise Refused("Addresses with a user name in them can't be opened.")
    if parts.netloc.startswith("["):
        if not is_public(host):
            raise Refused(LOCAL)
        return url
    if not host.isascii():
        try:
            host = host.encode("idna").decode("ascii")
        except UnicodeError as exc:
            raise Refused("This is not a valid web address.") from exc
    if not re.fullmatch(r"[a-z0-9_-]+(?:\.[a-z0-9_-]+)*", host):
        raise Refused("This is not a valid web address.")
    last = host.rsplit(".", 1)[-1]
    if re.fullmatch(r"\d+|0x[0-9a-f]*", last):  # a browser takes this for an IPv4 address, also in odd forms such as 0x7f.1
        if not is_public(host):
            raise Refused(LOCAL)
    elif "." not in host or last in _LOCAL_NAMES:
        raise Refused(LOCAL)
    return url


def is_public(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address.partition("%")[0])
    except ValueError:
        return False
    if ip.version == 6 and (ip.ipv4_mapped or ip.sixtofour or ip.teredo or ip in ipaddress.ip_network("64:ff9b::/96") or ip in ipaddress.ip_network("::/96")):
        return False  # another address is inside
    return ip.is_global and not (ip.is_multicast or ip.is_reserved or ip.is_unspecified)


def check_name(url: str, look_up=socket.getaddrinfo) -> None:
    """Refuses a public name that leads to a home network. Chromium itself checks this again for everything it loads (policies.json)."""
    host = (urlsplit(url).hostname or "").rstrip(".")
    try:
        found = {entry[4][0] for entry in look_up(host, None)}
    except (OSError, UnicodeError) as exc:
        raise Refused(f"There is no website at {host[:100]}, or this computer is offline.") from exc
    if not found or not all(is_public(address) for address in found):
        raise Refused(LOCAL)


def check_link(url: str) -> str:
    """check_url, and without what acts when it is only opened, such as /logout or a download."""
    url = check_url(url)
    parts = urlsplit(url)
    path = unquote(parts.path)
    for part in re.split(r"[/?&=;#]+", f"{path}?{unquote(parts.query)}#{unquote(parts.fragment)}"):
        if re.sub(r"[\W_]", "", re.sub(r"\.\w{2,5}$", "", part)).lower() in _ACTING_PARTS:
            raise Refused("This address does something, for example sign out, change or download something. The browser tools can only read.")
    if _FILES.search(path):
        raise Refused("This address is a file to download. The browser tools can only read pages.")
    return url


def check_click(item: dict) -> None:
    """item: what cortex-driver found out about an element. Only links to other pages, tabs, and what opens a menu or a section pass."""
    label = " ".join(str(item.get("label") or "").split())
    kind, href = item.get("kind"), str(item.get("href") or "")
    if item.get("submits") or item.get("tag") in ("input", "select", "textarea", "option", "label"):
        raise Refused("This is part of a form. The browser tools can only read, so the user has to do this.")
    if kind != "link" and item.get("inside"):  # the click would reach that one too
        raise Refused("This is part of a button, a link or a form field. The browser tools can only read, so the user has to do this.")
    if _NEVER.search(label):
        raise Refused(f"'{label[:60]}' changes something. The browser tools can only read, so the user has to do this.")
    if kind == "link":
        if item.get("download"):
            raise Refused("This link downloads a file. The browser tools can only read pages.")
        if not re.match(r"https?://", href, re.IGNORECASE):
            raise Refused(f"This link does not lead to a web page ({href.partition(':')[0][:20] or 'no address'}).")
        if len(label.split()) <= 5 and _LINK_ACTION.search(label) and not _READS.search(label):
            raise Refused(f"'{label[:60]}' may change something. The browser tools can only read, so the user has to do this.")
        check_link(href)
    elif kind in ("tab", "opens"):
        if not label:
            raise Refused("This has no name, so nobody knows what it does.")
        if _ANY_ACTION.search(label) and not _READS.search(label):
            raise Refused(f"'{label[:60]}' may change something. The browser tools can only read, so the user has to do this.")
    else:
        raise Refused("This is a button, not a link, a tab or a menu. The browser tools can only read, so the user has to do this.")


def needs_card(item: dict) -> None:
    """Passes what the agent may click after the user approved exactly that, such as Send. Raises Refused for what it never clicks."""
    label = " ".join(str(item.get("label") or "").split())
    kind, href, tag = item.get("kind"), str(item.get("href") or ""), item.get("tag")
    if not label:
        raise Refused("This has no name, so nobody knows what it does.")
    if kind not in ("link", "tab", "opens", "button") or tag in ("select", "textarea", "option", "label") or (tag == "input" and not item.get("presses")):
        raise Refused("This is a form field. Only the user can change it, or browser_type if it takes text.")
    if item.get("inside"):
        raise Refused("This is part of another button, link or form field, so it is not clear what a click would do. The user has to do this.")
    if kind == "link":
        if item.get("download"):
            raise Refused("This link downloads a file. The browser tools can't download.")
        if re.match(r"javascript:", href, re.IGNORECASE):
            return
        if not re.match(r"https?://", href, re.IGNORECASE):
            raise Refused(f"This link does not lead to a web page ({href.partition(':')[0][:20] or 'no address'}).")
        check_url(href)
        if _FILES.search(unquote(urlsplit(href).path)):
            raise Refused("This is a file to download. The browser tools can't download.")


def sign_in_need(url: str, title: str, facts: dict) -> str:
    """What a sign-in page waits for: 'login' for a user name or password, 'captcha', or 'code' for everything after that, such as Duo or a passkey."""
    host = (urlsplit(url).hostname or "").lower()
    if re.search(r"(?:^|\.)duo(?:security)?\.com$", host) or any(re.search(r"(?:^|\.)duo(?:security)?\.com$", frame) for frame in facts.get("frames") or []):
        return "code"
    login = facts.get("login") or {}
    if not login.get("user") and not login.get("pass"):
        return "captcha" if facts.get("captcha") else "code"
    if not login.get("pass") and re.search(r"\btwo-(?:factor|step)\b|\b2fa\b|\bmulti-?factor\b|\bverif(?:y|ication)\b|\bpasscode\b", title or "", re.IGNORECASE):
        return "code"
    return "login"


def called_sign_in(url: str, title: str) -> bool:
    """Whether the page's address or title says that it is for signing in. A page with a password field alone can also be for deleting an account."""
    parts = urlsplit(url)
    return any(pattern.search(text) for pattern, text in ((_SIGN_IN_HOST, (parts.hostname or "").lower()), (_SIGN_IN_TITLE, title or ""), (_SIGN_IN_PATH, parts.path)))


def login_host(url: str) -> str:
    """The host of a page where a saved login may be used. Only https on its usual port, and never a part of a name: the caller compares it as a whole."""
    parts = urlsplit(url)
    if parts.scheme.lower() != "https":
        raise Refused("This page is not protected with https, so no login is filled in there.")
    check_url(url)
    if parts.port not in (None, 443):
        raise Refused("This page uses an unusual port, so no login is filled in there.")
    return (parts.hostname or "").rstrip(".").lower()


def is_sign_in(url: str, title: str, facts: dict) -> bool:
    """facts: passwords and fields (how many are visible), length (of the text), frames (the hosts of embedded pages)."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if _SIGN_IN_HOST.search(host) or any(_SIGN_IN_HOST.search(frame) and "duo" in frame for frame in facts.get("frames") or []):
        return True
    named = bool(_SIGN_IN_TITLE.search(title or ""))
    if facts.get("passwords"):
        return named or bool(_SIGN_IN_PATH.search(parts.path)) or facts.get("length", 0) < 4000
    return bool(facts.get("fields")) and facts.get("length", 0) < 3000 and (named or bool(_SIGN_IN_PATH.search(parts.path)))
