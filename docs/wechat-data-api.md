# WeChat Local Data API v1 Draft

This document describes a proposed local, read-only API for accessing the user's
own WeChat contacts, sessions, group metadata, and chat history through
`wechat-cli`.

The API is intended for another local project to consume WeChat data without
directly reading WeChat's encrypted SQLite databases.

## Goals

- Provide a stable local data interface over WeChat's internal database layout.
- Keep decryption, key management, message table discovery, and contact parsing inside `wechat-cli`.
- Support filtering by contact, session type, group size, message type, and time range.
- Support both interactive queries and large batch exports.
- Avoid exposing arbitrary SQL or raw database paths.

## Non-Goals

- This API does not send data to a remote server.
- This API does not modify WeChat data.
- This API does not provide arbitrary SQL access.
- This API does not guarantee compatibility with undocumented WeChat internals outside the `wechat-cli` adapter layer.

## Security Model

The server should run locally only:

```text
Host: 127.0.0.1
Default port: 8765
Transport: HTTP
Auth: Bearer token
```

Every request, except `/api/health`, should require:

```http
Authorization: Bearer <local_token>
```

Recommended defaults:

- Bind only to `127.0.0.1`.
- Generate a random token at server startup if none is configured.
- Print the generated token to the terminal.
- Also set the same token as a same-origin browser cookie so the bundled Web UI can call local APIs without custom JavaScript configuration.
- Never expose an endpoint for arbitrary SQL.
- Require `limit` or time filtering for message-heavy endpoints.
- Log query metadata, not message content.

Token configuration:

```bash
wechat-cli web --port 8765
WECHAT_CLI_API_TOKEN=dev-token wechat-cli web --port 8765
wechat-cli web --api-token dev-token --port 8765
```

External clients should pass:

```http
Authorization: Bearer <local_token>
```

`GET /api/health` is the only endpoint that does not require a token.

## Data Types

### Session Kind

Known session kinds:

```text
contact             Normal contact
group               Group chat
service-account     WeChat service account
official-account    Official account
verified            Verified account
officials           Official accounts entry
service-notice      Service notification
folded              Folded session entry
tool                Built-in tool account
system              System account
```

### Message Type

Initial message type filters:

```text
text
image
voice
video
sticker
location
link
file
call
system
```

## Common Query Parameters

Pagination:

```text
limit          Integer. Default endpoint-specific. Maximum endpoint-specific.
cursor         Opaque cursor returned by previous response.
after_cursor   Optional cursor for incremental reads after a previously seen item.
since          Optional timestamp lower bound for incremental reads.
```

Cursor requirements:

- Clients must treat cursors as opaque strings.
- Servers must generate cursors from stable sort keys, not from page offsets.
- Cursors must remain valid across process restarts and across days as long as the underlying local data still exists.
- Message cursors must be based on the stable order `(timestamp, message_id)`.
- Chat/session cursors must be based on the stable order `(updated_at, conversation_id)`.
- `cursor` means "continue this paginated listing from the previous response".
- `after_cursor` means "return items strictly after this already processed item".
- `since` is a coarser timestamp-based incremental filter and may return already seen items when multiple records share the same timestamp.
- For reliable incremental sync, clients should prefer `after_cursor` over `since`.

Time range:

```text
start_time  "YYYY-MM-DD" or "YYYY-MM-DD HH:MM[:SS]"
end_time    "YYYY-MM-DD" or "YYYY-MM-DD HH:MM[:SS]"
```

Format:

```text
format      json | jsonl
```

## Common Response Envelope

List endpoints should return:

```json
{
  "items": [],
  "next_cursor": null,
  "count": 0,
  "order": "timestamp,message_id"
}
```

Errors should return:

```json
{
  "error": {
    "code": "not_found",
    "message": "Chat not found"
  }
}
```

## Endpoints

### Health

```http
GET /api/health
```

Response:

```json
{
  "ok": true,
  "service": "wechat-cli-data-api",
  "version": "1.0-draft"
}
```

### Local Account Summary

```http
GET /api/me
```

Returns high-level local database status.

Response:

```json
{
  "self_username": "wxid_self",
  "self_display_name": "Me",
  "db_dir": "/Users/example/.../db_storage",
  "message_db_count": 13,
  "session_count": 9999,
  "contact_count": 6000,
  "group_count": 4584,
  "message_count": 3403748,
  "message_time_range": {
    "start_time": "2014-12-05",
    "end_time": "2026-05-02"
  }
}
```

`self_username` should be used by clients to normalize messages where
`is_from_me` is true. If WeChat does not expose the local account identity
reliably, the field may be `null`, but the server should still provide
`is_from_me` on message items when it can infer direction from the message row.

### Contacts

```http
GET /api/contacts?query=&kind=&limit=100&cursor=
```

Returns contacts and account-like contacts.

Parameters:

```text
query   Optional search string matched against display name, remark, alias, username.
kind    Optional session kind filter. Example: contact, official-account.
```

Response:

```json
{
  "items": [
    {
      "username": "wxid_xxx",
      "display_name": "Alice",
      "nick_name": "Alice",
      "remark": "Alice Chen",
      "alias": "alicechen",
      "kind": "contact",
      "is_group": false
    }
  ],
  "next_cursor": "eyJ2IjoxLCJkaXNwbGF5X25hbWUiOiJBbGljZSIsInVzZXJuYW1lIjoid3hpZF94eHgifQ",
  "count": 1,
  "order": "display_name,username"
}
```

### Sessions

```http
GET /api/sessions?kind=&limit=100&cursor=
```

Returns recent session index entries.

Parameters:

```text
kind    Optional session kind filter.
```

Response:

```json
{
  "items": [
    {
      "username": "123456@chatroom",
      "display_name": "Project Group",
      "kind": "group",
      "kind_label": "群聊",
      "member_count": 8,
      "unread": 0,
      "last_timestamp": 1777697453,
      "last_time": "2026-05-02 13:01:08",
      "last_message_preview": "See you tomorrow",
      "last_message_type": "文本"
    }
  ],
  "next_cursor": "eyJ2IjoxLCJsYXN0X3RpbWVzdGFtcCI6MTc3NzY5NzQ1MywiY2hhdCI6IjEyMzQ1NkBjaGF0cm9vbSJ9",
  "count": 1,
  "order": "last_timestamp,username"
}
```

### Chats

```http
GET /api/chats?kind=&max_members=&updated_after=&limit=100&cursor=
```

Returns normalized conversations across contacts, groups, and account-like chats.
This is the preferred endpoint for synchronization because it is not limited to
the recent session window.

Parameters:

```text
kind             Optional session kind filter. Example: contact, group.
max_members      Optional upper bound for group member count.
updated_after    Optional timestamp lower bound for conversations updated after this time.
limit            Default 100.
cursor           Opaque pagination cursor.
```

Stable order:

```text
updated_at ASC, conversation_id ASC
```

Response:

```json
{
  "items": [
    {
      "conversation_id": "wxid_xxx",
      "chat_username": "wxid_xxx",
      "display_name": "Alice",
      "kind": "contact",
      "member_count": null,
      "updated_at": 1777697453,
      "updated_time": "2026-05-02 13:01:08",
      "last_message_id": "message/message_0.db:Msg_abcd:12345"
    }
  ],
  "next_cursor": "eyJ2IjoxLCJ1cGRhdGVkX2F0IjoxNzc3Njk3NDUzLCJjaGF0Ijoid3hpZF94eHgifQ",
  "count": 1,
  "order": "updated_at,conversation_id"
}
```

Notes:

- `conversation_id` should be stable and should normally equal `chat_username`.
- For group chats, `conversation_id` should be the `@chatroom` username.
- `updated_after` is timestamp-based and may return duplicates around the boundary; clients should de-duplicate by `conversation_id`.
- `last_message_id` is nullable when the server cannot determine a stable latest message id.

### Groups

```http
GET /api/groups?min_members=1&max_members=10&limit=100&cursor=
```

Returns group chats with member counts.

Parameters:

```text
min_members    Optional inclusive lower bound.
max_members    Optional inclusive upper bound.
query          Optional group name search.
```

Response:

```json
{
  "items": [
    {
      "username": "123456@chatroom",
      "display_name": "Small Group",
      "member_count": 8,
      "owner": "wxid_owner",
      "last_timestamp": 1777697453
    }
  ],
  "next_cursor": "eyJ2IjoxLCJtZW1iZXJzIjo4LCJjaGF0IjoiMTIzNDU2QGNoYXRyb29tIn0",
  "count": 1,
  "order": "member_count,username"
}
```

### Group Members

```http
GET /api/groups/{username}/members
```

Response:

```json
{
  "group": {
    "conversation_id": "123456@chatroom",
    "chat_username": "123456@chatroom",
    "username": "123456@chatroom",
    "display_name": "Small Group",
    "member_count": 8,
    "owner": "wxid_owner",
    "owner_display_name": "Owner Name"
  },
  "members": [
    {
      "username": "wxid_xxx",
      "display_name": "Alice",
      "nick_name": "Alice",
      "remark": ""
    }
  ]
}
```

### Chat Detail

```http
GET /api/chats/{username}
```

Returns normalized metadata for one contact, group, or account.

Response:

```json
{
  "username": "wxid_xxx",
  "conversation_id": "wxid_xxx",
  "chat_username": "wxid_xxx",
  "display_name": "Alice",
  "kind": "contact",
  "is_group": false,
  "member_count": null,
  "message_count": 12345,
  "last_message_id": "message/message_0.db:Msg_abcd:12345",
  "message_time_range": {
    "start_time": "2017-01-02 10:00:00",
    "end_time": "2026-05-02 12:00:00"
  }
}
```

### Chat Messages

```http
GET /api/chats/{username}/messages?start_time=&end_time=&type=&limit=100&cursor=&after_cursor=&since=
```

Returns messages for one chat.

Parameters:

```text
start_time    Optional lower bound.
end_time      Optional upper bound.
type          Optional message type filter.
limit         Default 100. Recommended maximum 1000 for JSON.
cursor        Opaque pagination cursor.
after_cursor  Optional incremental cursor. Returns messages strictly after this cursor.
since         Optional timestamp lower bound. Less precise than after_cursor.
```

Stable order:

```text
timestamp ASC, message_id ASC
```

Incremental form:

```http
GET /api/chats/{username}/messages?after_cursor=&limit=1000
```

The `next_cursor` returned by this endpoint should be persisted by clients and
later passed as `after_cursor` to resume from the last processed message. This
allows clients to sync new messages without re-reading the whole chat.

Response item:

```json
{
  "conversation_id": "wxid_xxx",
  "message_id": "message/message_3.db:Msg_abcd:12345",
  "sort_key": {
    "timestamp": 1714540800,
    "message_id": "message/message_3.db:Msg_abcd:12345"
  },
  "content_hash": "sha256:9f86d081884c7d659a2feaa0c55ad015...",
  "chat_username": "wxid_xxx",
  "chat_name": "Alice",
  "sender_username": "wxid_xxx",
  "sender_name": "Alice",
  "is_from_me": false,
  "timestamp": 1714540800,
  "time": "2024-05-01 12:00:00",
  "type": "text",
  "type_label": "文本",
  "text": "Hello",
  "raw_type": 1
}
```

Notes:

- For group chats, `sender_username` and `sender_name` identify the actual sender.
- For non-text messages, `text` should contain a human-readable description such as `[图片]`, `[文件] report.pdf`, or `[链接] Title`.
- Media file paths should be omitted by default unless explicitly requested by a future option.
- `message_id` must be stable across server restarts. A recommended format is `db_rel_path:table_name:local_id`.
- `sort_key` must match the endpoint ordering and is provided so clients can inspect or debug cursor behavior.
- `content_hash` should hash normalized content and key metadata, for example `sha256(chat_username, sender_username, timestamp, type, text)`. It is for de-duplication and change detection, not for security.

### Search

```http
GET /api/search?q=&chat=&kind=&start_time=&end_time=&type=&limit=100&cursor=
```

Searches messages.

Parameters:

```text
q             Required search keyword.
keyword       Alias for q, kept for compatibility with the existing Web UI.
chat          Optional username or display name scope.
kind          Optional session kind scope. Example: contact, group.
start_time    Optional lower bound.
end_time      Optional upper bound.
type          Optional message type filter.
```

Response item:

```json
{
  "message_id": "message/message_3.db:Msg_abcd:12345",
  "chat_username": "wxid_xxx",
  "chat_name": "Alice",
  "sender_name": "Alice",
  "time": "2024-05-01 12:00:00",
  "type": "text",
  "snippet": "Hello keyword world"
}
```

### Stats (Optional)

This endpoint is useful for analysis, but it is not a v1 import blocker.

```http
GET /api/chats/{username}/stats?start_time=&end_time=
```

Response:

```json
{
  "username": "wxid_xxx",
  "display_name": "Alice",
  "total": 12345,
  "type_breakdown": {
    "文本": 10000,
    "图片": 1200
  },
  "top_senders": [],
  "hourly": {
    "0": 10,
    "1": 5
  }
}
```

## Export Jobs

Large exports should be asynchronous.

### Create Export Job

```http
POST /api/exports
Content-Type: application/json
```

Request:

```json
{
  "scope": {
    "contacts": true,
    "groups": {
      "max_members": 10
    },
    "include_usernames": [],
    "exclude_usernames": []
  },
  "time_range": {
    "start_time": "2020-01-01",
    "end_time": "2026-05-02"
  },
  "message_types": ["text", "image", "file", "link"],
  "format": "jsonl",
  "include_empty_chats": false,
  "cursor_mode": "stable"
}
```

Response:

```json
{
  "job_id": "exp_20260502_130000",
  "status": "queued"
}
```

### Export Job Status

```http
GET /api/exports/{job_id}
```

Response:

```json
{
  "job_id": "exp_20260502_130000",
  "status": "running",
  "created_at": "2026-05-02 13:00:00",
  "finished_at": null,
  "cancel_requested_at": null,
  "progress": {
    "chats_total": 5200,
    "chats_done": 120,
    "messages_written": 34000
  },
  "output": null,
  "error": null
}
```

### Cancel Export Job

```http
POST /api/exports/{job_id}/cancel
```

Requests cancellation of a queued or running export job.

Response:

```json
{
  "job_id": "exp_20260502_130000",
  "status": "cancel_requested"
}
```

Cancellation semantics:

- Cancellation is cooperative.
- The server should stop before starting the next chat or next message batch.
- Partial output may remain available if the job has already written data.
- A cancelled job status should eventually become `cancelled`.

### Download Export

```http
GET /api/exports/{job_id}/download
```

For `jsonl`, each line should be one normalized message:

```json
{"conversation_id":"wxid_xxx","message_id":"message/message_3.db:Msg_abcd:12345","sort_key":{"timestamp":1714540800,"message_id":"message/message_3.db:Msg_abcd:12345"},"content_hash":"sha256:9f86d081884c7d659a2feaa0c55ad015...","chat_username":"wxid_xxx","chat_name":"Alice","sender_username":"wxid_xxx","sender_name":"Alice","is_from_me":false,"timestamp":1714540800,"time":"2024-05-01 12:00:00","type":"text","type_label":"文本","text":"Hello","raw_type":1}
```

Exported JSONL message rows should use the same normalized message schema as
`GET /api/chats/{username}/messages`, including `message_id`,
`conversation_id`, `sort_key`, and `content_hash`.

## Recommended v1 Implementation Order

1. `GET /api/health`
2. `GET /api/sessions`
3. `GET /api/contacts`
4. `GET /api/chats`
5. `GET /api/groups`
6. `GET /api/groups/{username}/members`
7. `GET /api/chats/{username}`
8. `GET /api/chats/{username}/messages`
9. `POST /api/exports`
10. `GET /api/exports/{job_id}`
11. `POST /api/exports/{job_id}/cancel`
12. `GET /api/exports/{job_id}/download`

## Example Use Cases

### Fetch all small groups

```http
GET /api/groups?max_members=10&limit=100
```

### Fetch chats changed after a timestamp

```http
GET /api/chats?updated_after=2026-05-01%2000:00:00&limit=100
```

### Fetch messages with a person in a time range

```http
GET /api/chats/wxid_xxx/messages?start_time=2020-01-01&end_time=2021-01-01&limit=1000
```

### Continue message sync after a saved cursor

```http
GET /api/chats/wxid_xxx/messages?after_cursor=eyJ2IjoxLCJ0cyI6MTcxNDU0MDgwMCwiaWQiOiIuLi4ifQ&limit=1000
```

### Export contacts and groups with at most 10 members

```http
POST /api/exports
Content-Type: application/json
```

```json
{
  "scope": {
    "contacts": true,
    "groups": {
      "max_members": 10
    }
  },
  "time_range": {
    "start_time": "2014-12-05",
    "end_time": "2026-05-02"
  },
  "format": "jsonl"
}
```

## Current Local Data Notes

The current local dataset is known to include:

```text
message_0.db through message_12.db
message count: about 3.4 million records
time range: 2014-12-05 to 2026-05-02
effective session count: about 9999
effective group session count: about 4584
small groups with <= 10 members: about 4200
```

These numbers are local observations and should not be hard-coded by API clients.
