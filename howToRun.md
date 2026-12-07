# How to Run Zombie House

## Requirements
- Python 3 (no extra packages needed — standard library only)

## Libraries Used
Every module below is either part of Python's standard library (installed with Python 3) or a file in this repo. There is nothing to `pip install`.

### Python standard library
| Library | Used in | Purpose |
|---|---|---|
| `socket` | `server.py`, `client.py` | TCP connections: bind/listen/accept on the server, connect on the client, send/receive bytes, and DNS lookup (`gethostbyname`). |
| `threading` | `server.py`, `client.py` | Runs one thread per client on the server and a background reader thread on the client. `Lock` protects shared game state and socket writes. |
| `queue` | `client.py` | Thread-safe queue that passes messages from the client's reader thread to the main (display/input) thread. |
| `json` | `protocol.py` | Encodes and decodes every protocol message (one JSON object per line). |
| `argparse` | `server.py`, `client.py` | Parses command-line options (`-p` port, `-i` server host) and validates the port number. |
| `sys` | `server.py`, `client.py` | Exits with a status code (`sys.exit`) and prints errors to `stderr`. |
| `time` | `server.py`, `protocol.py` | Timestamps each protocol message and each server log line. |
| `os` | `client.py` | Clears the terminal (`cls` / `clear`) and exits the process immediately from the reader thread (`os._exit`). |

### Project modules (local files)
| Module | Imported by | Purpose |
|---|---|---|
| `protocol.py` | `server.py`, `client.py` | Message types, JSON encoding/decoding, and `LineReader`, which rebuilds newline-delimited messages from the TCP stream. |
| `game.py` | `server.py` | Game rules and turn state machine (`ZombieHouseGame`). Contains no networking code. |

See `architecture_and_libraries.md` for why each library was chosen.

## 1. Start the server
On the server machine, pick a port and run:

```
python3 server.py -p 8080
```

The server listens on all interfaces (`0.0.0.0`) and hosts one 2-player match at a time.

## 2. Start two clients
Each player runs the client in their own terminal, pointing at the server's hostname (or IP) and port:

```
python3 client.py -i server.scott.edu -p 8080
```

To test on one computer, use `localhost`:

```
python3 client.py -i localhost -p 8080
```

The game starts once two players are connected — one plays the **zombies**, the other the **survivors**.

> On Windows, use `python` or `py` instead of `python3` if needed.

## 3. Play
Type `help` in-game at any time to see your commands.

**Zombies** (each costs 1 move)
- `spawn <lane>` — spawn a regular zombie in lane 1–3
- `special <lane>` — spend 4 cash to spawn a special zombie (5 HP)
- `cash` — bank this move toward a special zombie
- `end` — end your turn early

**Survivors** (each costs 1 move)
- `move <survivor> <lane>` — move survivor 1 or 2 to lane 1–3
- `shoot <survivor>` — shoot the nearest zombie in that survivor's lane
- `repair <survivor>` — repair the window in that survivor's lane by +1
- `end` — end your turn early

**Other:** `help`, `board`, `quit`

## Troubleshooting
- **"Unable to resolve DNS hostname"** — check the hostname spelling or your DNS setup, or use the server's IP address / `localhost` instead.
- **"Could not connect" / timed out** — make sure the server is running, the port matches, and no firewall is blocking it.
