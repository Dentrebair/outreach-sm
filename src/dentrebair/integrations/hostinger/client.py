"""Hostinger Mail API client.

Built from the official OpenAPI spec (https://api.mail.hostinger.com/openapi/openapi.json,
v1.4.0, read 2026-11-30). Relevant facts:
  * Base URL https://api.mail.hostinger.com, `Authorization: Bearer <Mail API token>`.
    Hostinger hosting-API tokens do not work here.
  * GET  /api/v1/me -> {"data": {"orderResourceId", "mailboxes": [{"resourceId", "address"}]}}
  * POST /api/v1/mailboxes/{id}/send  body V1.Send.Request (to, cc, bcc, displayName, subject,
    text, html, attachments, inReplyTo{uid, folder} | forwardOf{uid, folder}).
    204 = "accepted for delivery ... dispatched within a few seconds and then saved to the sent
    folder; a delivery failure is not reported on this call". No message id is returned, no
    idempotency key exists, and custom headers cannot be set.
  * GET  /api/v1/mailboxes/{id}/folders/{folder}/messages?page&perPage(<=100)&sort(-uid default)
  * POST /api/v1/mailboxes/{id}/folders/{folder}/messages/search  body: since, before (YYYY-MM-DD),
    flags, uid, subject/from/to/cc/body (OR-combined substrings), header, larger, smaller, text.
  * GET  .../messages/{uid}/text -> {"data": {"text", "html"}};  GET .../messages/{uid}/source (rfc822)
  * GET  /api/v1/mailboxes/{id}/quota
  * Errors: {"error", "code", "params"}; send may return 401, 403, 422, 500, 502, 504; 429 on rate limit.
"""
from __future__ import annotations

from typing import Any
from urllib.parse import quote

import httpx
from pydantic import BaseModel, Field

BASE_URL = "https://api.mail.hostinger.com"
SENT_FOLDER = "INBOX.Sent"


class Address(BaseModel):
    name: str = ""
    address: str


class MessageRef(BaseModel):
    uid: int
    folder: str


class Attachment(BaseModel):
    filename: str
    content: str                 # base64 by default (spec: "Base64-encoded by default")
    contentType: str
    cid: str | None = None       # inline image, referenced from HTML as <img src="cid:...">
    encoding: str = "base64"


class SendRequest(BaseModel):
    to: list[str]
    subject: str
    text: str
    html: str | None = None
    displayName: str | None = None
    attachments: list[Attachment] | None = None
    inReplyTo: MessageRef | None = None


class FolderMessage(BaseModel):
    uid: int
    path: str
    date: str
    flags: list[str] = Field(default_factory=list)
    unseen: bool = False
    size: int = 0
    subject: str | None = None
    from_: Address | None = Field(default=None, alias="from")
    to: list[Address] = Field(default_factory=list)
    cc: list[Address] = Field(default_factory=list)
    messageId: str | None = None
    inReplyTo: str | None = None

    model_config = {"populate_by_name": True, "extra": "ignore"}


class HostingerError(Exception):
    """`ambiguous` means the message may have been accepted despite the error."""

    def __init__(self, status: int | None, code: str | None, message: str, *, ambiguous: bool, retryable: bool):
        self.status, self.code, self.ambiguous, self.retryable = status, code, ambiguous, retryable
        super().__init__(f"Hostinger Mail API {status} {code}: {message}")


DEFINITE_FAILURES = {400, 401, 403, 404, 422}
AMBIGUOUS_STATUSES = {500, 502, 504}


class HostingerMailClient:
    def __init__(self, token: str, timeout_s: float = 30.0, transport: httpx.BaseTransport | None = None):
        self._http = httpx.Client(base_url=BASE_URL, timeout=timeout_s, transport=transport,
                                  headers={"Authorization": f"Bearer {token}", "Accept": "application/json"})

    @staticmethod
    def _folder(folder: str) -> str:
        return quote(folder, safe="")

    def _error(self, resp: httpx.Response) -> HostingerError:
        code, msg = None, resp.text[:300]
        try:
            body = resp.json()
            code, msg = body.get("code"), body.get("error", msg)
        except ValueError:
            pass
        status = resp.status_code
        return HostingerError(status, code, msg, ambiguous=status in AMBIGUOUS_STATUSES,
                              retryable=status == 429 or status in AMBIGUOUS_STATUSES)

    def me(self) -> dict[str, Any]:
        resp = self._http.get("/api/v1/me")
        if resp.status_code != 200:
            raise self._error(resp)
        return resp.json()["data"]

    def send(self, mailbox_id: str, req: SendRequest) -> None:
        try:
            resp = self._http.post(f"/api/v1/mailboxes/{mailbox_id}/send", json=req.model_dump(exclude_none=True))
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            # Connection never established: the request was not received.
            raise HostingerError(None, "CONNECT_ERROR", str(exc), ambiguous=False, retryable=True)
        except httpx.HTTPError as exc:
            # Timeouts / resets after the request may have been sent: outcome unknown.
            raise HostingerError(None, "TRANSPORT_ERROR", str(exc), ambiguous=True, retryable=False)
        if resp.status_code == 204:
            return None
        raise self._error(resp)

    def list_messages(self, mailbox_id: str, folder: str, page: int = 1, per_page: int = 50, sort: str = "-uid") -> dict:
        resp = self._http.get(f"/api/v1/mailboxes/{mailbox_id}/folders/{self._folder(folder)}/messages",
                              params={"page": page, "perPage": min(per_page, 100), "sort": sort})
        if resp.status_code != 200:
            raise self._error(resp)
        return resp.json()

    def search_messages(self, mailbox_id: str, folder: str, criteria: dict[str, Any], page: int = 1,
                        per_page: int = 50, sort: str = "-uid") -> dict:
        resp = self._http.post(f"/api/v1/mailboxes/{mailbox_id}/folders/{self._folder(folder)}/messages/search",
                               params={"page": page, "perPage": min(per_page, 100), "sort": sort}, json=criteria)
        if resp.status_code != 200:
            raise self._error(resp)
        return resp.json()

    def get_text(self, mailbox_id: str, folder: str, uid: int) -> dict:
        resp = self._http.get(f"/api/v1/mailboxes/{mailbox_id}/folders/{self._folder(folder)}/messages/{uid}/text")
        if resp.status_code != 200:
            raise self._error(resp)
        return resp.json()["data"]

    def get_source(self, mailbox_id: str, folder: str, uid: int) -> str:
        resp = self._http.get(f"/api/v1/mailboxes/{mailbox_id}/folders/{self._folder(folder)}/messages/{uid}/source")
        if resp.status_code != 200:
            raise self._error(resp)
        return resp.text

    def quota(self, mailbox_id: str) -> dict:
        resp = self._http.get(f"/api/v1/mailboxes/{mailbox_id}/quota")
        if resp.status_code != 200:
            raise self._error(resp)
        return resp.json()["data"]
