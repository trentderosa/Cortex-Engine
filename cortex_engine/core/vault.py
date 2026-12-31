"""Saved logins of Local Cortex. The passwords are in the macOS Keychain and nowhere else: not in the database, a log, a chat or a prompt.

The database only knows which logins there are. Secrets leave this module in one way, Vault.secret(), which only the code behind an approved card calls
(local_browser.fill_login).
"""
from __future__ import annotations

import ctypes
import sys
from ctypes import c_char_p, c_int32, c_long, c_uint32, c_void_p
from ctypes.util import find_library
from functools import lru_cache

from ..desktop import browser_rules as rules

SERVICE = "Cortex Engine Vault"
MAX_LOGINS = 200


class VaultError(Exception):
    """The message is for the user, and never holds a secret."""


def clean_domain(text: str) -> str:
    """The host of a sign-in page, from an address or a name. Compared as a whole later, so 'jmu.edu' is not 'mylogin.jmu.edu'."""
    text = text.strip()
    try:
        url = rules.check_url(text if "://" in text else f"https://{text}")
        host = rules.login_host(url)
        return host if host.isascii() else host.encode("idna").decode("ascii")
    except (rules.Refused, UnicodeError) as exc:
        raise VaultError(f"This is not the address of a sign-in page: {exc}") from exc


class Keychain:
    """Generic passwords in the login keychain, through Apple's own interface: a command would show the password in the list of processes, and an entry
    that a command made can be read by every program that runs the same command."""

    MISSING = -25300

    def __init__(self, service: str = SERVICE):
        """service: under which name its entries are, for example those of the Vault."""
        if sys.platform != "darwin":
            raise VaultError("This needs the macOS Keychain.")
        self.service = service
        self.api = _frameworks()

    def _dictionary(self, account: str, **more) -> c_void_p:
        cf, sec, made = *self.api, []

        def text(value: str) -> c_void_p:
            made.append(c_void_p(cf.CFStringCreateWithCString(None, value.encode(), 0x08000100)))
            return made[-1]

        def constant(name: str) -> c_void_p:
            return c_void_p.in_dll(cf if name.startswith("kCF") else sec, name)

        rows = [("kSecClass", constant("kSecClassGenericPassword")), ("kSecAttrService", text(self.service)), ("kSecAttrAccount", text(account))]
        for name, value in more.items():
            if isinstance(value, bytes):
                made.append(c_void_p(cf.CFDataCreate(None, value, len(value))))
                value = made[-1]
            else:
                value = constant(value)
            rows.append((name, value))
        keys, values = ((c_void_p * len(rows))(*column) for column in ([constant(name) for name, _ in rows], [value for _, value in rows]))
        kinds = [ctypes.byref(c_void_p.in_dll(cf, name)) for name in ("kCFTypeDictionaryKeyCallBacks", "kCFTypeDictionaryValueCallBacks")]
        found = c_void_p(cf.CFDictionaryCreate(None, keys, values, len(rows), *kinds))
        for part in made:
            cf.CFRelease(part)  # the dictionary keeps them
        return found

    def _run(self, name: str, *queries: c_void_p, out=()) -> int:
        try:
            return getattr(self.api[1], name)(*queries, *out)
        finally:
            for query in queries:
                self.api[0].CFRelease(query)

    @staticmethod
    def _check(status: int) -> None:
        if status in (-128, -25293, -25308):
            raise VaultError("macOS did not allow access to the Keychain. Unlock it, or allow Cortex's Python when macOS asks.")
        if status:
            raise VaultError(f"The macOS Keychain did not work (error {status}).")

    def set(self, account: str, secret: bytes) -> None:
        status = self._run("SecItemUpdate", self._dictionary(account), self._changes(secret))
        if status == self.MISSING:
            status = self._run("SecItemAdd", self._dictionary(account, kSecValueData=secret), out=(None,))
        self._check(status)

    def _changes(self, secret: bytes) -> c_void_p:
        cf, sec = self.api
        data = c_void_p(cf.CFDataCreate(None, secret, len(secret)))
        kinds = [ctypes.byref(c_void_p.in_dll(cf, name)) for name in ("kCFTypeDictionaryKeyCallBacks", "kCFTypeDictionaryValueCallBacks")]
        found = c_void_p(cf.CFDictionaryCreate(None, (c_void_p * 1)(c_void_p.in_dll(sec, "kSecValueData")), (c_void_p * 1)(data), 1, *kinds))
        cf.CFRelease(data)
        return found

    def get(self, account: str) -> bytes | None:
        cf, found = self.api[0], c_void_p()
        status = self._run("SecItemCopyMatching", self._dictionary(account, kSecReturnData="kCFBooleanTrue", kSecMatchLimit="kSecMatchLimitOne"), out=(ctypes.byref(found),))
        if status == self.MISSING:
            return None
        self._check(status)
        try:
            return ctypes.string_at(cf.CFDataGetBytePtr(found), cf.CFDataGetLength(found))
        finally:
            cf.CFRelease(found)

    def delete(self, account: str) -> None:
        status = self._run("SecItemDelete", self._dictionary(account))
        if status != self.MISSING:
            self._check(status)


@lru_cache(maxsize=1)
def _frameworks() -> tuple[ctypes.CDLL, ctypes.CDLL]:
    cf, sec = ctypes.CDLL(find_library("CoreFoundation")), ctypes.CDLL(find_library("Security"))
    for library, name, result, arguments in (
        (cf, "CFStringCreateWithCString", c_void_p, [c_void_p, c_char_p, c_uint32]),
        (cf, "CFDataCreate", c_void_p, [c_void_p, c_char_p, c_long]),
        (cf, "CFDataGetBytePtr", c_void_p, [c_void_p]),
        (cf, "CFDataGetLength", c_long, [c_void_p]),
        (cf, "CFDictionaryCreate", c_void_p, [c_void_p, c_void_p, c_void_p, c_long, c_void_p, c_void_p]),
        (cf, "CFRelease", None, [c_void_p]),
        (sec, "SecItemAdd", c_int32, [c_void_p, c_void_p]),
        (sec, "SecItemUpdate", c_int32, [c_void_p, c_void_p]),
        (sec, "SecItemCopyMatching", c_int32, [c_void_p, c_void_p]),
        (sec, "SecItemDelete", c_int32, [c_void_p]),
    ):
        function = getattr(library, name)
        function.restype, function.argtypes = result, arguments
    return cf, sec


class Vault:
    """The logins of one user. keychain: something with set, get and delete, which is a stand-in in the tests."""

    def __init__(self, store, user_id: int, keychain):
        self.store, self.user_id, self.keychain = store, user_id, keychain
        self.owner = store.owner()[0]  # so that two databases on one Mac don't share entries

    def _account(self, login_id: int) -> str:
        return f"{self.owner}:{self.user_id}:{login_id}"

    def list(self, domain: str | None = None) -> list[dict]:
        """Without passwords."""
        return [login for login in self.store.list_logins(self.user_id) if domain is None or login["domain"] == domain]

    def names(self) -> list[dict]:
        """What the model may know: websites and labels."""
        return [{"domain": login["domain"], "label": login["label"]} for login in self.list()]

    def save(self, domain: str, label: str, username: str, password: str | None, login_id: int | None = None, auto_sign_in: bool | None = None) -> dict:
        """A new login, or a changed one. password None: it stays as it is. auto_sign_in None: that too, but it is off for a new login and for another website."""
        domain, label, username = clean_domain(domain), " ".join(label.split())[:80], username.strip()
        old = self._own(login_id) if login_id else None
        if not username or (not old and not password):
            raise VaultError("A login needs a user name and a password.")
        if old and old["domain"] != domain and not password:
            raise VaultError("Enter the password again to use this login for another website.")
        if any(login["username"] == username and login["id"] != login_id for login in self.list(domain)):
            raise VaultError("There is a login for this website with this user name already. Edit that one.")
        if not old and len(self.list()) >= MAX_LOGINS:
            raise VaultError(f"The Vault holds at most {MAX_LOGINS} logins.")
        if old:
            if password:
                self.keychain.set(self._account(login_id), password.encode())
            if old["domain"] != domain:
                self.store.set_auto_sign_in(login_id, False)
            self.store.change_login(login_id, domain, label, username)
            if auto_sign_in is not None:
                self.store.set_auto_sign_in(login_id, auto_sign_in)
            return self._own(login_id)
        made = self.store.add_login(self.user_id, domain, label, username)
        try:
            self.keychain.set(self._account(made), password.encode())
        except BaseException:
            self.store.delete_login(made)
            raise
        if auto_sign_in:
            self.store.set_auto_sign_in(made, True)
        return self._own(made)

    def auto(self, host: str) -> dict | None:
        """The login that the user lets the app use on exactly this host without a click. None also if there are two: then the user has to choose."""
        found = [login for login in self.list(host) if login["auto_sign_in"]]
        return found[0] if len(found) == 1 else None

    def stop_auto(self, login_id: int) -> None:
        self.store.set_auto_sign_in(self._own(login_id)["id"], False)

    def delete(self, login_id: int) -> None:
        self._own(login_id)
        self.keychain.delete(self._account(login_id))  # first, so that no password is left without its login
        self.store.delete_login(login_id)

    def secret(self, login_id: int) -> tuple[dict, str]:
        """(the login, its password). Only for filling it in, after the user approved that or switched Auto sign-in on for it."""
        login = self._own(login_id)
        found = self.keychain.get(self._account(login_id))
        if found is None:
            raise VaultError("The password of this login is not in the Keychain any more. Edit the login in the Vault and enter it again.")
        return login, found.decode()

    def _own(self, login_id: int) -> dict:
        for login in self.list():
            if login["id"] == login_id:
                return login
        raise VaultError("This login is not in the Vault any more.")
