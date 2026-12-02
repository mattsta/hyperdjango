# WebSocket Chat

Real-time chat application using the native Zig RFC 6455 WebSocket server with rooms, presence tracking, and channel pub/sub.

## Quick Start

```bash
uv run hyper service run websocket_chat
```

Seeded accounts: `admin` (superuser, `staff` role; password from
`HYPER_ADMIN_PASSWORD`) and `alice` (plain; password from `seed_password`).

## Features

- Native Zig HTTP server with RFC 6455 WebSocket upgrade (SIMD XOR unmasking)
- Room system with create, join, leave, and member listing
- Real-time presence tracking (online members list)
- Typing indicators broadcast to room members
- Message persistence to PostgreSQL
- Message history loaded on room join
- Channel pub/sub via InMemoryChannelLayer
- LiveQuery model-change streaming (`/ws/live`, filterable)
- WebSocket rate limiting (per-second and per-minute limits on the platform rate limiter)
- ConnectionManager for WebSocket lifecycle tracking
- CSRF protection (double-submit cookie pattern)
- htmx for interactive room creation (no page reloads)
- Bidirectional async message loop (concurrent read/write)

## Platform Features Demonstrated

- **Platform identity** — no service user table and no password column. An
  account is a `hyper_users` row; register / login / logout / password are the
  platform's `mount_account_routes` rendering this service's `login.html` and
  `register.html` (lockout counted before any password is checked, the
  configured password policy as the only password rule, `change_password`
  ending the account's other sessions). A room's creator and a message's
  author are foreign keys to `hyper_users`.
- **Pre-upgrade WebSocket auth** — `/ws/chat`, `/ws/live` and `/ws/room/{room}`
  are admitted by `websocket_upgrade_guard(auth, Require.authenticated())`
  before the 101, from the same platform session HTTP requests resolve: an
  anonymous client gets a plain 401. The guard hands the user it admitted to
  the handler as `ws.user`, so the session is resolved once per connection.
- **RBAC + `@guard`** — removing a message is a moderator action:
  `Require.staff()` admits the `staff` role, a plain account gets 403. The
  delete goes through the instance, so `post_delete` fires and LiveQuery
  subscribers hear it.
- **Context processors** — every page is `app.render(..., request=request)`:
  the signed-in user and the CSRF token come from the platform.
- **@app.websocket** / **@app.channel** routes, **InMemoryChannelLayer**,
  **Room** with RoomConfig, **ConnectionManager**, **WebSocketRateLimiter**,
  **LiveQuery**
- **SecurityHeadersMiddleware** and **CSRFMiddleware** (no exemptions)
- **HyperAdmin** with the platform's own user / group / permission screens

## WebSocket Protocol

Connect to `ws://localhost:8000/ws/chat/{id}` with a valid session cookie.

Messages sent to server:

```json
{"type": "message", "content": "Hello!"}
{"type": "typing", "typing": true}
```

Messages received from server:

```json
{"type": "history", "messages": [...]}
{"type": "presence", "members": [{"user_id": "1", "display_name": "alice"}]}
{"type": "message", "user_id": "1", "content": "Hello!", "timestamp": "2026-11-11T19:00:00.123456+00:00"}
{"type": "typing", "user_id": "1", "typing": true}
{"type": "rate_limited", "detail": "Too many messages"}
{"type": "error", "detail": "..."}
```

## Pages and API

```
GET    /                              Room list (signed in)
POST   /rooms/create                  Create room (htmx partial response)
GET    /rooms/{id}                    Chat room page with WebSocket client
GET    /login, /register              Account pages (platform routes, service templates)
POST   /login, /register              Sign in / create an account
GET    /password                      Change own password (platform page)
POST   /logout                        Sign out
GET    /api/rooms/                    Rooms with message counts (JSON)
GET    /api/rooms/{id}/history        Room message history (signed in)
GET    /api/rooms/{id}/search?q=      Search a room's messages (signed in)
DELETE /api/messages/{id}             Remove a message (staff role)
GET    /api/live/status               LiveQuery subscription status
WS     /ws/chat/{id}                  Room chat (signed in, an unknown room refused pre-upgrade)
WS     /ws/live?models=ChatMessage    Model-change stream (signed in)
WS     /ws/room/{room}                Room-per-URL channel broadcast (signed in)
```

## HyperAdmin Panel

Admin panel at `/admin/` with:

- The platform's users, groups and permissions
- ChatRoom (search by name)
- ChatMessage (search by username/content, filter by room)

## Project Structure

```
websocket_chat/
    app.py          Models, WebSocket handlers, room management, admin
    seed.py         Accounts (admin, alice), starter rooms, a welcome message
    templates/      HTML templates (index, room, login, register)
    static/         htmx
```
