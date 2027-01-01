"""The built-in Google Workspace connector: an MCP server over stdio for the user's own Gmail, Calendar and Drive.

Local Cortex starts it (core/mcp_client.py). scripts/setup_google_mcp.py signs in, once. The sign-in is in the macOS Keychain, and this program keeps
what it gets for it only in memory. The tools that write are marked as such, and Cortex does them only after a click on a card.
"""
from __future__ import annotations

import base64
import functools
import io
import re
import sys
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage
from html import unescape
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cortex_engine.core import google_account  # noqa: E402

MAX_ITEMS, MAX_TEXT, MAX_FILE_BYTES, MAX_PAGES = 25, 20_000, 15_000_000, 200
SECONDS = 40
_ID = re.compile(r"[A-Za-z0-9_-]{1,200}")
_ADDRESS = re.compile(r"[^\s@<>,;:\"()\[\]\\]+@[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?")
_NOTES = {"application/vnd.google-apps.document": "text/plain", "application/vnd.google-apps.presentation": "text/plain", "application/vnd.google-apps.spreadsheet": "text/csv"}
_WORD = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


class GoogleError(Exception):
    """The message is for the user."""


def only_once():
    """A connection that never sends a request that writes a second time. httplib2 does that by itself if the server hangs up without an answer, and a mail would be sent twice."""
    import http.client

    import httplib2

    class Once(httplib2.Http):
        def _conn_request(self, conn, request_uri, method, body, headers):
            if method in ("GET", "HEAD"):
                return super()._conn_request(conn, request_uri, method, body, headers)
            wait = conn.getresponse

            def answer():
                try:
                    return wait()
                except http.client.HTTPException as exc:
                    raise ConnectionAbortedError("no answer") from exc  # which is not tried again

            conn.getresponse = answer
            try:
                return super()._conn_request(conn, request_uri, method, body, headers)
            finally:
                del conn.getresponse

    return Once(timeout=SECONDS)


def service(name: str, version: str):
    """A client for one of Google's services. A stand-in in the tests."""
    found = google_account.load()
    if not found:
        raise GoogleError(google_account.NOT_CONNECTED.format(python=sys.executable))
    import google_auth_httplib2
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build as build_service

    credentials = Credentials(None, refresh_token=found["refresh_token"], token_uri="https://oauth2.googleapis.com/token", client_id=found["client_id"], client_secret=found["client_secret"], scopes=google_account.SCOPES)
    return build_service(name, version, http=google_auth_httplib2.AuthorizedHttp(credentials, http=only_once()), cache_discovery=False)


def ask(request):
    """Run one request. Google's own errors can hold addresses with ids, so only their kind is passed on."""
    try:
        return request.execute()
    except GoogleError:
        raise
    except Exception as exc:
        if type(exc).__name__ == "RefreshError":
            raise GoogleError(f"Google does not accept the saved sign-in any more. In Terminal, in the Cortex Engine folder, run again: {sys.executable} scripts/setup_google_mcp.py") from None
        if type(exc).__name__ in ("ServerNotFoundError", "TransportError", "ConnectionRefusedError"):  # not even the sign-in was possible
            raise GoogleError("Google could not be reached, so nothing was done. Check the internet connection.") from None
        status = getattr(getattr(exc, "resp", None), "status", None)
        if getattr(request, "method", "GET") not in ("GET", "HEAD") and (status is None or str(status).startswith("5")):
            raise GoogleError("Google did not answer, so nobody can tell whether this was done. Look there before it is tried again.") from None
        reasons = {"400": "it did not understand the request", "401": "the sign-in is not valid any more", "403": "this is not allowed, or its API is not switched on in the Google Cloud project", "404": "there is no such item", "429": "too many requests, try again later"}
        raise GoogleError(f"Google did not do this: {reasons.get(str(status), f'{type(exc).__name__} {status or str()}'.strip())}.") from None


def _id(value: str, what: str) -> str:
    if not _ID.fullmatch(value):
        raise GoogleError(f"This is not the id of {what}. Look it up first.")
    return value


def _limit(number: int) -> int:
    return max(1, min(number, MAX_ITEMS))


def _short(text: str) -> str:
    return text if len(text) <= MAX_TEXT else text[:MAX_TEXT] + "\n[The rest was left out because it is too long.]"


# -- Gmail -------------------------------------------------------------------------------------------------------
def _headers(message: dict) -> dict[str, str]:
    return {h["name"].lower(): h["value"] for h in (message.get("payload") or {}).get("headers") or []}


def _text(part: dict, kind: str) -> str:
    if part.get("mimeType") == kind and not part.get("filename") and (data := (part.get("body") or {}).get("data")):
        return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8", "replace")
    return "\n".join(filter(None, (_text(inner, kind) for inner in part.get("parts") or [])))


def _body(message: dict) -> str:
    payload = message.get("payload") or {}
    if plain := _text(payload, "text/plain").strip():
        return plain
    html = re.sub(r"(?is)<(script|style|head)\b.*?</\1>|<!--.*?-->", " ", _text(payload, "text/html"))
    return re.sub(r"\n\s*\n+", "\n\n", re.sub(r"[ \t\r]+", " ", unescape(re.sub(r"(?s)<[^>]*>", " ", re.sub(r"(?i)<(?:br|/p|/div|/tr|/li)\b[^>]*>", "\n", html))))).strip()


def gmail_search(query: str, limit: int = 10) -> str:
    """Search the user's Gmail. query: like in Gmail's search box, for example 'from:anna newer_than:7d' or 'is:unread in:inbox'. Gives the newest conversations with their ids."""
    messages = service("gmail", "v1").users().messages()
    found = ask(messages.list(userId="me", q=query, maxResults=_limit(limit))).get("messages") or []
    rows, seen = [], set()
    for one in found:
        if one["threadId"] in seen:
            continue
        seen.add(one["threadId"])
        message = ask(messages.get(userId="me", id=one["id"], format="metadata", metadataHeaders=["From", "To", "Subject", "Date"]))
        head = _headers(message)
        unread = ", unread" if "UNREAD" in (message.get("labelIds") or []) else ""
        rows.append(f"[thread {one['threadId']}{unread}] {head.get('date', '')}\nFrom: {head.get('from', '')}\nSubject: {head.get('subject', '(none)')}\n{unescape(message.get('snippet') or '')}")
    return "\n\n".join(rows) or "No mails were found."


def gmail_read_thread(thread_id: str) -> str:
    """Read all mails of one conversation. thread_id: from gmail_search."""
    thread = ask(service("gmail", "v1").users().threads().get(userId="me", id=_id(thread_id, "a conversation"), format="full"))
    rows = []
    for message in thread.get("messages") or []:
        head = _headers(message)
        rows.append(f"From: {head.get('from', '')}\nTo: {head.get('to', '')}\nDate: {head.get('date', '')}\nSubject: {head.get('subject', '(none)')}\n\n{_body(message)[:8000] or '(no text)'}")
    return _short("\n\n-----\n\n".join(rows)) or "This conversation is empty."


def _addresses(given: list[str], what: str) -> list[str]:
    for address in given:
        if not _ADDRESS.fullmatch(address) or "=?" in address:  # only the address itself, so that a name can't hide another one
            raise GoogleError(f"{what}: give plain addresses such as anna@example.com, one for each person.")
    return given


def _mail(to: list[str], subject: str, body: str, cc: list[str] | None, bcc: list[str] | None, thread_id: str, gmail) -> dict:
    if not to:
        raise GoogleError("to: at least one address is needed.")
    if not subject.isprintable() or len(subject) > 500 or "=?" in subject:  # that is how mail encodes text, so the card would show something else
        raise GoogleError("The subject must be one line of plain text with at most 500 characters.")
    mail = EmailMessage()
    for name, addresses in (("To", to), ("Cc", cc or []), ("Bcc", bcc or [])):
        if addresses:
            mail[name] = ", ".join(_addresses(addresses, name))
    mail["Subject"] = subject
    mail.set_content(body)
    more = {}
    if thread_id:
        thread = ask(gmail.users().threads().get(userId="me", id=_id(thread_id, "a conversation"), format="metadata", metadataHeaders=["Message-ID", "References"]))
        last = _headers((thread.get("messages") or [{}])[-1])
        if (number := " ".join(last.get("message-id", "").split())):
            mail["In-Reply-To"] = number
            mail["References"] = " ".join(f"{last.get('references', '')} {number}".split())[:2000]
        more["threadId"] = thread_id
    return {"raw": base64.urlsafe_b64encode(mail.as_bytes()).decode(), **more}


def gmail_create_draft(to: list[str], subject: str, body: str, cc: list[str] | None = None, bcc: list[str] | None = None, reply_to_thread: str = "") -> str:
    """Save a draft in the user's Gmail. It is not sent. reply_to_thread: the thread's id from gmail_search if this is an answer; then keep its subject."""
    gmail = service("gmail", "v1")
    ask(gmail.users().drafts().create(userId="me", body={"message": _mail(to, subject, body, cc, bcc, reply_to_thread, gmail)}))
    return "The draft is in Gmail, under Drafts. It was not sent."


def gmail_send_email(to: list[str], subject: str, body: str, cc: list[str] | None = None, bcc: list[str] | None = None, reply_to_thread: str = "") -> str:
    """Send a mail from the user's Gmail address. reply_to_thread: the thread's id from gmail_search if this is an answer; then keep its subject."""
    gmail = service("gmail", "v1")
    ask(gmail.users().messages().send(userId="me", body=_mail(to, subject, body, cc, bcc, reply_to_thread, gmail)))
    return "The mail was sent."


# -- Calendar -----------------------------------------------------------------------------------------------------
def _moment(text: str, end: bool = False) -> str:
    """A date or a time, as Google wants it. Without a time zone it is meant as on this Mac."""
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
            found = datetime.combine(date.fromisoformat(text) + timedelta(days=end), datetime.min.time())
        else:
            found = datetime.fromisoformat(text)
        return (found if found.tzinfo else found.astimezone()).isoformat()
    except (ValueError, OverflowError):
        raise GoogleError("Give dates as 2026-01-31 and times as 2026-01-31T15:00.") from None


def _when(event: dict, side: str = "start") -> str:
    return (event.get(side) or {}).get("dateTime") or (event.get(side) or {}).get("date") or ""


def calendar_list_events(from_date: str = "", to_date: str = "", query: str = "", limit: int = 20) -> str:
    """Events in the user's Google Calendar, with their ids. Dates like 2026-01-31, both included. Without dates: the next 7 days. query: words to search for."""
    start = _moment(from_date) if from_date else datetime.now(timezone.utc).isoformat()
    end = _moment(to_date, end=True) if to_date else (datetime.fromisoformat(start) + timedelta(days=7)).isoformat()
    found = ask(service("calendar", "v3").events().list(calendarId="primary", timeMin=start, timeMax=end, singleEvents=True, orderBy="startTime", maxResults=_limit(limit), **({"q": query} if query else {})))
    rows = []
    for event in found.get("items") or []:
        people = [p.get("email", "") for p in event.get("attendees") or []][:15]
        rows.append("\n".join(filter(None, [
            f"[event {event['id']}] {_when(event)} to {_when(event, 'end')}: {event.get('summary', '(no title)')}", f"Where: {event['location']}" if event.get("location") else "", f"With: {', '.join(people)}" if people else "",
            f"Notes: {' '.join(event['description'].split())[:500]}" if event.get("description") else "",
        ])))  # fmt: skip
    return "\n\n".join(rows) or "No events were found."


def calendar_create_event(title: str, start: str, end: str, location: str = "", description: str = "", attendees: list[str] | None = None) -> str:
    """Create an event in the user's Google Calendar. start and end: 2026-01-31T15:00 in the user's own time, or only dates for whole days (end is the last day). Google sends an invitation to every address in attendees."""
    days = [bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}", moment)) for moment in (start, end)]
    if days[0] != days[1]:
        raise GoogleError("start and end must both be dates, or both have a time.")
    first, last = _moment(start), _moment(end, end=days[1])
    if datetime.fromisoformat(first) >= datetime.fromisoformat(last):
        raise GoogleError("The event must end after it starts.")
    body = {"summary": title, "start": {"date": first[:10]} if days[0] else {"dateTime": first}, "end": {"date": last[:10]} if days[0] else {"dateTime": last}}
    body.update({key: value for key, value in (("location", location), ("description", description)) if value})
    if attendees:
        body["attendees"] = [{"email": address} for address in _addresses(attendees, "attendees")]
    made = ask(service("calendar", "v3").events().insert(calendarId="primary", body=body, sendUpdates="all" if attendees else "none"))
    return f"The event was created: [event {made.get('id', '')}] {_when(made)}: {made.get('summary', '')}"


def _letters(text: str) -> str:
    """Without spaces and invisible characters, which do not all survive on the way through the chat."""
    return "".join(char for char in text if char.isprintable() and not char.isspace())


def calendar_delete_event(event_id: str, title: str, start: str) -> str:
    """Delete an event from the user's Google Calendar. All three exactly as calendar_list_events shows them, so that the user sees which event it is. Its guests are told by Google."""
    events = service("calendar", "v3").events()
    event = ask(events.get(calendarId="primary", eventId=_id(event_id, "an event")))
    if _letters(event.get("summary", "(no title)")) != _letters(title) or _when(event) != start:
        raise GoogleError("The event with this id has another title or start than was given, so nothing was deleted. List the events again.")
    ask(events.delete(calendarId="primary", eventId=event_id, sendUpdates="all"))
    return "The event was deleted."


# -- Drive ----------------------------------------------------------------------------------------------------------
def drive_search(query: str, limit: int = 10) -> str:
    """Search the user's Google Drive for words in names and contents. Gives the last changed files with their ids."""
    words = query.replace("\\", "\\\\").replace("'", "\\'")
    found = ask(service("drive", "v3").files().list(q=f"(name contains '{words}' or fullText contains '{words}') and trashed = false", pageSize=_limit(limit), fields="files(id,name,mimeType,modifiedTime,size)"))
    files = sorted(found.get("files") or [], key=lambda file: file.get("modifiedTime", ""), reverse=True)
    return "\n".join(f"[file {f['id']}] {f['name']} ({f['mimeType'].rsplit('.', 1)[-1]}, changed {f.get('modifiedTime', '')[:10]})" for f in files) or "No files were found."


def drive_read_file(file_id: str) -> str:
    """Read the text of a file in the user's Google Drive: Google Docs, Sheets and Slides, PDF, Word and text files. file_id: from drive_search."""
    files = service("drive", "v3").files()
    about = ask(files.get(fileId=_id(file_id, "a file"), fields="name,mimeType,size"))
    kind = about["mimeType"]
    if kind in _NOTES:
        raw = ask(files.export(fileId=file_id, mimeType=_NOTES[kind]))
    elif not (kind.startswith("text/") or kind in ("application/json", "application/xml", "application/pdf", _WORD)):
        raise GoogleError(f"{about['name']} is of the type {kind}, which can't be read as text.")
    elif int(about.get("size") or 0) > MAX_FILE_BYTES:
        raise GoogleError(f"{about['name']} is too large to be read. At most {MAX_FILE_BYTES // 1_000_000} MB.")
    else:
        raw = ask(files.get_media(fileId=file_id))
    raw = raw.encode() if isinstance(raw, str) else raw
    try:
        text = _pdf(raw) if kind == "application/pdf" else _word(raw) if kind == _WORD else raw.decode("utf-8", "replace")
    except GoogleError:
        raise
    except Exception:
        raise GoogleError(f"{about['name']} can't be read. It may be damaged or have a password.") from None
    return _short(f"{about['name']}\n\n{text.strip() or '(no text in it)'}")


def _pdf(raw: bytes) -> str:
    from pypdf import PdfReader

    parts, length = [], 0
    for page in PdfReader(io.BytesIO(raw)).pages[:MAX_PAGES]:
        parts.append(page.extract_text() or "")
        length += len(parts[-1])
        if length > MAX_TEXT:
            break
    return "\n".join(parts)


def _word(raw: bytes) -> str:
    import zipfile

    from docx import Document

    with zipfile.ZipFile(io.BytesIO(raw)) as packed:
        if sum(part.file_size for part in packed.infolist()) > 10 * MAX_FILE_BYTES:
            raise GoogleError("This Word file is too large to be read.")
    return "\n".join(paragraph.text for paragraph in Document(io.BytesIO(raw)).paragraphs)


READS = (gmail_search, gmail_read_thread, calendar_list_events, drive_search, drive_read_file)
WRITES = (gmail_create_draft, gmail_send_email, calendar_create_event)
DELETES = (calendar_delete_event,)


def told(tool):
    """The SDK passes on only its own kind of error with its message."""
    from mcp.server.mcpserver.exceptions import ToolError

    @functools.wraps(tool)
    def run(*arguments, **named):
        try:
            return tool(*arguments, **named)
        except GoogleError as exc:
            raise ToolError(str(exc)) from None

    return run


def build():
    from mcp.server import MCPServer
    from mcp.types import ToolAnnotations

    server = MCPServer("Google Workspace")
    for tools, notes in ((READS, {"read_only_hint": True}), (WRITES, {"read_only_hint": False, "destructive_hint": False}), (DELETES, {"read_only_hint": False, "destructive_hint": True})):
        for tool in tools:
            server.tool(annotations=ToolAnnotations(**notes), structured_output=False)(told(tool))
    return server


if __name__ == "__main__":
    build().run()
