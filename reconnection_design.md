# Disconnect Handling & Reconnection (Sprint 5 Addition)

This document describes the change that lets a match survive a dropped client.
It is an addition to the earlier design docs (`sow.md`, `protocol_blueprint.md`,
`fsm_specification.md`, `concurrency_design.md`), which are left unchanged.
Where this document disagrees with them, this document describes the current code.

## 1. Requirements

| Requirement | How it is met |
|---|---|
| **State preservation.** A dropped socket (`ConnectionResetError`, `BrokenPipeError`, or a plain close) must not crash the server or delete the room. The player is marked `TEMPORARILY_DISCONNECTED` and the game state is held for a grace period. | The server catches socket errors in each client thread. The player's **seat** (`PlayerSession`) is kept, marked `TEMPORARILY_DISCONNECTED`, and a 60 s timer is started (configurable with `--grace`). The `ZombieHouseGame` object (board, windows, zombies, cash, scores/stats, round, active turn, moves left) is not touched. |
| **Re-connection handshake.** Re-running `client.py` with the player's alias/ID reattaches the new socket to the active session and sends `STATE_RESUME`. | The client re-sends `CONNECT` with a `resume_token`. The server finds the matching session, attaches the new socket, cancels the timer, and sends `STATE_RESUME`. |
| **Resumption.** Both clients receive the current board, scores, and active turn, and play continues with no state lost. | `STATE_RESUME` is sent to **both** players and carries the full `to_state()` snapshot plus identity and opponent info. |

## 2. The "we have no player ID" problem

The server did assign `Player_1` / `Player_2`, but those IDs cannot identify a returning player:

* They are **reused every match**, so `Player_1` means a different person in each match.
* They are **public**: both clients see them, and anyone could claim to be `Player_1`.
* The user never chose or saw them, so they couldn't type them in when re-running the client.

**Solution: a server-issued session token, saved automatically under the player's name (alias).**

1. When a player joins, the server creates a `PlayerSession` with a random, unguessable
   `session_token` (`secrets.token_hex(8)`, 16 hex characters). The token is sent only to that
   player, inside `LOBBY_WAIT` / `GAME_START`.
2. The client saves the token to `~/.zombie_house_sessions/<key>.json`. The key is
   `server-host:port:player-name`, hex-encoded to make a safe filename. Each session has its own
   file, so two clients on the same machine can't overwrite each other's token.
3. When the user re-runs `client.py` and types the **same name**, the client finds the saved token,
   skips the role question, and sends `CONNECT {..., "resume_token": "<token>"}`. To the user,
   the name works as their reconnect ID.
4. If the token file isn't available (for example, rejoining from a different machine), the token
   can be passed by hand: `python3 client.py -i server.scott.edu -p 8080 --resume <token>`.
5. The client deletes the saved token when the match ends (`GAME_OVER`), when the player types
   `quit`, or when the server reports the token has expired.

The server still reports `player_id` (`Player_1` / `Player_2`) and still checks that every `ACT`'s
`player_id` / `player_role` match the connection, as before. The token is only used for reconnecting.

**Why not match on the name alone?** Anyone who typed the other player's name could then take over
their seat. The token means only the original client, or someone that player gave the token to, can resume.

## 3. Protocol changes (`protocol.py`)

Two new server → client message types and two status constants were added. Existing messages
keep their old fields; new fields were only added.

| Message | Direction | Change |
|---|---|---|
| `CONNECT` | C → S | New optional `payload.resume_token`. |
| `LOBBY_WAIT` | S → C | Adds `session_token`, `reconnect_grace_seconds`. |
| `GAME_START` | S → C | Adds `session_token`, `reconnect_grace_seconds`, `opponent_status`. |
| `ERROR` | S → C | May include `session_expired: true` (the token was unknown; the client deletes it). |
| **`STATE_RESUME`** (new) | S → both C | Sent when a dropped player reattaches. |
| **`PLAYER_STATUS`** (new) | S → C | Sent to the remaining player when the opponent drops. |

Constants: `CONNECTED = "CONNECTED"`, `TEMPORARILY_DISCONNECTED = "TEMPORARILY_DISCONNECTED"`.

### Examples

Reconnect request:
```json
{"msg_type":"CONNECT","payload":{"player_name":"alice","preferred_role":"zombie",
 "resume_token":"065895cc138d78db"},"timestamp":1796500000}
```

Opponent dropped (sent to the player still connected):
```json
{"msg_type":"PLAYER_STATUS","payload":{"player_id":"Player_1","name":"alice","role":"zombie",
 "status":"TEMPORARILY_DISCONNECTED","grace_seconds_left":60},"timestamp":1796500000}
```

Resume (each player gets their own version; `state` is identical for both):
```json
{"msg_type":"STATE_RESUME","payload":{
  "player_id":"Player_1","role":"zombie","session_token":"065895cc138d78db",
  "reconnect_grace_seconds":60,
  "opponent_name":"bob","opponent_role":"survivor",
  "opponent_status":{"player_id":"Player_2","name":"bob","role":"survivor","status":"CONNECTED"},
  "resumed_player_id":"Player_1","resumed_name":"alice",
  "rules":{"lanes":3,"yard_depth":5,"...":"..."},
  "state":{"phase":"ZOMBIE_TURN","round":1,"active_role":"zombie","moves_left":2,
           "zombie_cash":1,"windows":[...],"survivors":[...],"zombies":[...],
           "stats":{...},"log":[...]}
},"timestamp":1796500000}
```

## 4. Server design (`server.py`)

### 4.1 Seat vs. socket

Before this change, one `PlayerConnection` object was both the socket and the player, so losing
the socket meant losing the player. They are now split:

* `PlayerConnection` is one TCP socket. It comes and goes.
* `PlayerSession` is a seat in the match: `player_id`, `role`, `name`, `token`, `status`,
  `conn` (the current socket, or `None`), `grace_timer`, `reconnect_deadline`. It lives until the match ends.

`GameServer.players` now holds sessions. `_broadcast()` sends to every session and skips any
session whose `conn` is `None`, so a broadcast never fails because a player is missing.

### 4.2 Per-player connection states

```mermaid
stateDiagram-v2
    [*] --> CONNECTED: CONNECT (new seat + token)
    CONNECTED --> TEMPORARILY_DISCONNECTED: socket reset / broken pipe / closed<br/>(game in progress)
    CONNECTED --> [*]: DISCONNECT message → opponent wins now
    CONNECTED --> [*]: socket drop while still in lobby → seat freed
    TEMPORARILY_DISCONNECTED --> CONNECTED: CONNECT with matching resume_token<br/>→ STATE_RESUME to both
    TEMPORARILY_DISCONNECTED --> [*]: grace period expires → opponent wins (GAME_OVER)
    CONNECTED --> CONNECTED: CONNECT with token while old socket still open<br/>(takeover: old socket closed)
```

### 4.3 What happens on each event

**Unexpected drop.** In `handle_client`, `read_line()` raises `OSError` (`ConnectionResetError` /
`BrokenPipeError` are subclasses), or returns `None` on a clean close with no `DISCONNECT`. The
`finally` block calls `handle_disconnect(conn, intentional=False)`. Under the lock, this:
1. Detaches the socket from the session (`session.conn = None`).
2. If no game has started yet (lobby), frees the seat. There is no game state to keep.
3. Otherwise sets `status = TEMPORARILY_DISCONNECTED`, records `reconnect_deadline`, starts a
   `threading.Timer(grace, _grace_expired)`, and sends `PLAYER_STATUS` to the opponent.
   **The game object is not changed.**

**Intentional quit.** A `DISCONNECT` message is handled as before: the opponent wins immediately
and resources are released. This matches the original FSM's "DISCONNECT command" branch.

**Reconnect.** In `handle_connect`, a `resume_token` matching a session in the current match calls
`_resume()`, which cancels the timer, attaches the new socket, sets `CONNECTED`, and sends
`STATE_RESUME` to both players.

**Grace expiry.** `_grace_expired()` takes the lock and checks that the session is still in this
match and still disconnected. A late timer firing after a reconnect therefore does nothing. If the
player hasn't returned, the server calls `game.forfeit()`, broadcasts `GAME_OVER`, and runs
`_end_match()`, which cancels all timers and closes all sockets.

**Unknown or expired token.** If the server is idle, the client gets a non-fatal
`ERROR {session_expired: true}` and is joined as a new player. If a match is in progress, it gets a
fatal `ERROR` and the running match is unaffected.

### 4.4 Concurrency and race conditions

All of the above runs while holding `GameServer.lock`, the same single lock from Sprint 2. The timer
thread takes the same lock. Specific races and how they're handled:

| Race | Handling |
|---|---|
| Timer fires just as the player reconnects | Whichever gets the lock second sees the other's result: the timer checks `status != TEMPORARILY_DISCONNECTED`; `_resume` cancels the timer. |
| Client reconnects before the server noticed the old socket died (half-open TCP) | **Takeover:** the new socket replaces the old one, which is closed. The old thread's `handle_disconnect` sees `conn.session is None` / `session.conn is not conn` and does nothing. |
| Send to a dead socket | `PlayerConnection.send` catches `OSError` and returns `False`. Nothing is raised, and the reader thread reports the drop. |
| Both players drop | Each gets its own timer. The first to expire forfeits, and the match is released. If one comes back first, they see the other as disconnected in `STATE_RESUME.opponent_status`. |

### 4.5 Gameplay while a player is away

The game is **not** paused. Because it's strictly turn-based, the result is the same:

* If it's the **missing** player's turn, nothing can happen until they return. The connected player sees a waiting message.
* If it's the **connected** player's turn, they can finish it. The turn then passes to the missing player and the game waits.

So the absent player never loses a move, and the server didn't need a separate "paused" state.

## 5. Client design (`client.py`)

* **Setup:** asks for the name, then looks up a saved session for `server:port:name`. If one is
  found, it prints `Found a saved session for 'alice' ... Trying to rejoin it...` and sends the token.
* **`STATE_RESUME`:** takes the identity, rules, opponent and full state from the message, redraws
  the board, and prompts if it's this player's turn.
* **`PLAYER_STATUS`:** the board shows
  `!!! bob is DISCONNECTED. They have about 52s to reconnect or they forfeit.`
* **Messages that arrive while the user is typing at the prompt:** the background reader thread
  prints `PLAYER_STATUS` and `STATE_RESUME` notices immediately (as it already did for `GAME_OVER`),
  so they don't wait in the queue.
* **No double prompts:** a `pending_act` flag is set when an `ACT` is sent and cleared by the reply
  (`STATE_UPDATE` / `ERROR`). A `STATE_RESUME` that arrives while an `ACT` is still waiting for its
  reply only redraws the board and doesn't open a second prompt.
* **Ctrl+C vs. `quit` (behaviour change):**
  * `quit` (typed in game) = intentional leave: sends `DISCONNECT`, the opponent wins, and the
    saved token is deleted.
  * **Ctrl+C** (or closing the terminal / killing the process) = a drop: the socket closes **without**
    `DISCONNECT`, so the match is held and the player can rejoin. Previously Ctrl+C forfeited.

## 6. How to demo it

```bash
# Server (Subnet C). --grace is optional; default 60 s.
python3 server.py -p 8080

# Client 1 and Client 2 (Subnets A and B)
python3 client.py -i server.scott.edu -p 8080   # name: alice, role: z
python3 client.py -i server.scott.edu -p 8080   # name: bob
```

1. Play a few moves (e.g. alice: `spawn 2`, `cash`).
2. Kill alice's client (Ctrl+C, close the window, or `kill`). The server logs
   `Player_1 (alice, zombie) lost connection; holding match #1 for 60s`, and bob's screen shows the
   disconnect warning.
3. Within 60 s, re-run `client.py` on alice's node and type `alice`. It rejoins automatically, and both
   screens show the same board, cash, scores, round, and turn (e.g. still 2 moves left).
4. To show the timeout, repeat step 2 and wait past the grace period. Bob gets
   `GAME OVER ... did not reconnect within 60 seconds`.

For Wireshark, the reconnect is a new TCP handshake from a new source port followed by
`CONNECT` (with `resume_token`) → `STATE_RESUME`, and a `STATE_RESUME` to the other client.

## 7. Testing performed

A scratch test harness drove the real server and real `client.py` processes on localhost:

* An abrupt RST drop mid-turn sends `PLAYER_STATUS` to the opponent. The reconnect sends
  `STATE_RESUME` to both, with the state **identical** to before the drop (moves left 2, cash 1, 1 zombie). Play then continues normally.
* The grace period expiring gives the opponent the win with the correct reason, at the expected time.
* An intentional `DISCONNECT` still forfeits immediately.
* An invalid token during a match is rejected, and the match is unaffected.
* An expired token with the server idle joins as a new player.
* Takeover with the old socket still open: the new socket is attached and the old one closed.
* Both players dropping, then one returning, works, followed by the other's grace period expiring.
* A real `client.py` killed and re-run with only the same name resumed automatically. Saved session
  files are removed when the game ends.

## 8. Known limitations

* **Silent network loss** (e.g. a cable pulled with no RST/FIN) is not noticed until TCP gives up,
  which can take a long time. The player can still reconnect at any time (takeover), but the grace
  timer won't start until the drop is detected. Application-level heartbeats would fix this.
* A player who drops while **in the lobby** loses their seat (there's no game state to keep).
  Re-running the client rejoins the lobby as a new player.
* The token is sent in plain text, like the rest of the protocol (no TLS). This is fine for the lab
  but not for production use.
* Only one match runs at a time, as before. While a player is away, their seat is held and new
  clients are still turned away.
