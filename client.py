#!/usr/bin/env python3
"""Zombie House game client.

A background thread reads newline-delimited JSON frames from the server and
queues them; the main thread draws the board and reads commands when it is
this player's turn.

Reconnection (see reconnection_design.md): the server gives each player a
session token. It is saved in ~/.zombie_house_sessions/ under the server
address and player name, so if this client crashes or loses its connection,
re-running it and typing the same name rejoins the match in progress.

Usage:
    python3 client.py -i server.scott.edu -p 8080 [--resume TOKEN]
"""

import argparse
import json
import os
import queue
import socket
import sys
import threading
import time

from protocol import (
    ACT, CONNECT, DISCONNECT, ERROR, GAME_OVER, GAME_START, LOBBY_WAIT,
    PLAYER_STATUS, STATE_RESUME, STATE_UPDATE, TEMPORARILY_DISCONNECTED,
    LineReader, ProtocolError, decode_message, encode_message,
)

ZOMBIE = "zombie"
SURVIVOR = "survivor"
CONNECT_TIMEOUT = 10  # seconds
CELL_WIDTH = 7
SESSION_DIR = os.path.join(os.path.expanduser("~"), ".zombie_house_sessions")

ZOMBIE_HELP = """\
Zombie commands (each costs 1 move):
  spawn <lane>      Spawn a regular zombie at the far end of a lane (1-3)
  special <lane>    Spend 4 cash to spawn a special zombie (5 HP)
  cash              Bank this move toward a special zombie
  end               End your turn early (remaining moves are lost)
Other: help, board, quit (forfeit)"""

SURVIVOR_HELP = """\
Survivor commands (each costs 1 move):
  move <survivor> <lane>   Move survivor 1 or 2 to another window (lane 1-3)
  shoot <survivor>         Shoot the nearest zombie in that survivor's lane
  repair <survivor>        Repair +1 the window in that survivor's lane
  end                      End your turn early (remaining moves are lost)
Other: help, board, quit (forfeit)"""


# ---------------------------------------------------------------------- #
# Command-line arguments and connection setup
# ---------------------------------------------------------------------- #
def port_number(value):
    try:
        port = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"'{value}' is not a number") from None
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError("port must be between 1 and 65535")
    return port


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Zombie House client. Connects to a Zombie House server and plays "
                    "as the zombies or the survivors.",
        epilog="Example: python3 client.py -i server.scott.edu -p 8080",
    )
    parser.add_argument("-i", "--host", dest="hostname", metavar="HOSTNAME", required=True,
                        help="server DNS hostname (e.g. server.scott.edu)")
    parser.add_argument("-p", "--port", type=port_number, required=True,
                        help="server TCP port")
    parser.add_argument("-r", "--resume", metavar="TOKEN",
                        help="session token to rejoin a match (normally not needed: the "
                             "token is saved automatically and reused when you enter the same name)")
    return parser.parse_args(argv)


# ---------------------------------------------------------------------- #
# Saved sessions (for reconnecting after a crash or network drop)
# ---------------------------------------------------------------------- #
def session_key(hostname, port, name):
    return f"{hostname.lower()}:{port}:{name.strip().lower()}"


def session_path(key):
    # One file per session, so two clients on the same machine never overwrite
    # each other's saved token. The key is hex-encoded to make a safe filename.
    return os.path.join(SESSION_DIR, key.encode("utf-8").hex() + ".json")


def load_session(key):
    try:
        with open(session_path(key), encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def save_session(key, token, player_id, role):
    entry = {"server_and_name": key, "token": token, "player_id": player_id, "role": role}
    if load_session(key) == entry:
        return
    path = session_path(key)
    try:
        os.makedirs(SESSION_DIR, exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(entry, f, indent=2)
        os.replace(tmp, path)
    except OSError:
        pass  # reconnecting by saved token just won't be available


def forget_session(key):
    try:
        os.remove(session_path(key))
    except OSError:
        pass


def resolve_hostname(hostname):
    """Resolve the server name via DNS, exiting cleanly (status 1) on failure."""
    try:
        return socket.gethostbyname(hostname)
    except (socket.gaierror, socket.herror, UnicodeError) as exc:
        print(f"[ERROR] Unable to resolve DNS hostname '{hostname}'.")
        print("Please check your Cisco router DNS configuration ('ip dns server' / 'ip host') "
              "or verify domain spelling.")
        print(f"        Details: {exc}")
        sys.exit(1)


def connect_to_server(server_ip, port, hostname):
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(CONNECT_TIMEOUT)
    try:
        sock.connect((server_ip, port))
    except ConnectionRefusedError:
        print(f"[ERROR] Connection refused by {hostname} ({server_ip}:{port}). "
              "Is server.py running on that port?")
        sys.exit(1)
    except socket.timeout:
        print(f"[ERROR] Timed out connecting to {hostname} ({server_ip}:{port}). "
              "Check routing between the subnets and any firewalls.")
        sys.exit(1)
    except OSError as exc:
        print(f"[ERROR] Could not connect to {hostname} ({server_ip}:{port}): {exc}")
        sys.exit(1)
    sock.settimeout(None)
    return sock


def ask(prompt):
    """input() that treats end-of-input like Ctrl+C."""
    try:
        return input(prompt)
    except EOFError:
        raise KeyboardInterrupt from None


# ---------------------------------------------------------------------- #
# Board rendering
# ---------------------------------------------------------------------- #
def clear_screen():
    if os.name == "nt":
        os.system("cls")
    else:
        print("\033[2J\033[H", end="")


def role_title(role):
    return "ZOMBIES" if role == ZOMBIE else "SURVIVORS"


def cell_text(zombies):
    regular = sum(1 for z in zombies if z["type"] == "regular")
    parts = []
    if regular:
        parts.append("z" if regular == 1 else f"{regular}z")
    parts.extend(f"Z{z['hp']}" for z in zombies if z["type"] == "special")
    text = " ".join(parts) or "."
    return text if len(text) <= CELL_WIDTH else text[:CELL_WIDTH - 1] + "+"


def window_text(window):
    if window["broken"]:
        return "[  ] OPEN"
    filled = "#" * window["health"] + "." * (window["max_health"] - window["health"])
    return f"[{filled}] {window['health']}/{window['max_health']}"


def render_board(state, my_role, player_id, opponent_name, opponent_away_seconds=None):
    depth = state["yard_depth"]
    lines = []
    bar = "=" * 78
    lines.append(bar)
    lines.append(f"  ZOMBIE HOUSE   |   Round {state['round']}/{state['max_rounds']}   |   "
                 f"You: {role_title(my_role)} ({player_id})   |   vs {opponent_name}")
    lines.append(bar)

    cols = [str(n) for n in range(depth, 0, -1)] + ["@WIN"]
    header = " " * 9 + "".join(c.center(CELL_WIDTH) for c in cols)
    lines.append(" " * 9 + "YARD  (zombies walk this way -->)".ljust(CELL_WIDTH * depth)
                 + "        WINDOW      HOUSE")
    lines.append(header)

    for window in state["windows"]:
        lane = window["lane"]
        cells = []
        for position in list(range(depth, 0, -1)) + [0]:
            here = [z for z in state["zombies"] if z["lane"] == lane and z["position"] == position]
            cells.append(cell_text(here).center(CELL_WIDTH))
        defenders = " ".join(f"S{s['id']}" for s in state["survivors"] if s["lane"] == lane)
        lines.append(f" Lane {lane} |" + "".join(cells) + f"| {window_text(window):<10} | {defenders}")

    lines.append("")
    lines.append(" Legend: z = zombie, 3z = three zombies, Z5 = special zombie with 5 HP, "
                 "S1/S2 = survivors")
    lines.append("-" * 78)

    stats = state["stats"]
    lines.append(f" SCORE  Zombies spawned: {stats['zombies_spawned']} "
                 f"(specials {stats['specials_spawned']})   Killed: {stats['zombies_killed']}   "
                 f"Shots: {stats['shots_fired']}   Repairs: {stats['repairs']}   "
                 f"Windows broken: {stats['windows_broken']}")
    lines.append(f"        Zombie cash: {state['zombie_cash']}/{state['special_cost']}   "
                 f"Rounds left after this one: {state['max_rounds'] - state['round']}")
    lines.append("-" * 78)
    lines.append(" Recent events:")
    for entry in state["log"][-5:]:
        lines.append(f"   {entry}")
    lines.append("-" * 78)

    if state["phase"] != "GAME_OVER":
        active = state["active_role"]
        if opponent_away_seconds is not None:
            lines.append(f" !!! {opponent_name} is DISCONNECTED. They have about "
                         f"{opponent_away_seconds}s to reconnect or they forfeit.")
        if active == my_role:
            lines.append(f" >>> YOUR TURN ({role_title(my_role)}) - {state['moves_left']} move(s) left. "
                         "Type 'help' for commands.")
        else:
            lines.append(f" Waiting for {opponent_name} ({role_title(active)}) - "
                         f"{state['moves_left']} move(s) left...")
    clear_screen()
    print("\n".join(lines), flush=True)


# ---------------------------------------------------------------------- #
# Command parsing
# ---------------------------------------------------------------------- #
class CommandError(Exception):
    pass


class QuitGame(Exception):
    """The player typed 'quit': leave on purpose and forfeit."""


def parse_number(token, name, low, high):
    try:
        value = int(token)
    except ValueError:
        raise CommandError(f"{name} must be a number from {low} to {high}.") from None
    if not low <= value <= high:
        raise CommandError(f"{name} must be from {low} to {high}.")
    return value


def parse_command(text, role, rules):
    """Turn a typed command into an ACT payload, or a local keyword string."""
    words = text.strip().lower().split()
    if not words:
        raise CommandError("Type a command, or 'help'.")
    cmd, args = words[0], words[1:]
    if cmd in ("help", "?", "h"):
        return "help"
    if cmd in ("quit", "exit", "q"):
        return "quit"
    if cmd in ("board", "b", "refresh"):
        return "board"
    if cmd in ("end", "pass"):
        return {"action": "end_turn"}

    lanes, survivors = rules["lanes"], rules["survivors"]
    if role == ZOMBIE:
        if cmd == "spawn" and len(args) == 1:
            return {"action": "spawn", "lane": parse_number(args[0], "Lane", 1, lanes)}
        if cmd == "special" and len(args) == 1:
            return {"action": "spawn_special", "lane": parse_number(args[0], "Lane", 1, lanes)}
        if cmd == "cash" and not args:
            return {"action": "cash"}
    else:
        if cmd == "move" and len(args) == 2:
            return {"action": "move",
                    "survivor": parse_number(args[0], "Survivor", 1, survivors),
                    "lane": parse_number(args[1], "Lane", 1, lanes)}
        if cmd in ("shoot", "repair") and len(args) == 1:
            return {"action": cmd, "survivor": parse_number(args[0], "Survivor", 1, survivors)}
    raise CommandError(f"Unrecognised command '{text.strip()}'. Type 'help' for commands.")


# ---------------------------------------------------------------------- #
# Client
# ---------------------------------------------------------------------- #
class GameClient:
    def __init__(self, sock, hostname, session_key):
        self.sock = sock
        self.hostname = hostname
        self.session_key = session_key
        self.reader = LineReader(sock)
        self.inbox = queue.Queue()
        self.player_id = None
        self.role = None
        self.opponent_name = "opponent"
        self.opponent_deadline = None   # time.monotonic() when a dropped opponent forfeits
        self.rules = None
        self.state = None
        self.awaiting_input = False
        self.pending_act = False        # an ACT was sent and its reply has not arrived yet
        self.print_lock = threading.Lock()

    def send(self, msg_type, payload=None):
        data = encode_message(msg_type, payload, self.player_id, self.role)
        try:
            self.sock.sendall(data)
        except OSError:
            pass  # the reader thread will report the lost connection

    # Background thread ------------------------------------------------- #
    def reader_loop(self):
        try:
            while True:
                line = self.reader.read_line()
                if line is None:
                    break
                try:
                    message = decode_message(line)
                except ProtocolError:
                    continue  # ignore a garbled frame rather than crash
                if self.awaiting_input:
                    # The user is sitting at a prompt; handle notices here.
                    msg_type, payload = message["msg_type"], message["payload"]
                    if msg_type == GAME_OVER:
                        self.show_game_over(payload)
                        self.sock.close()
                        os._exit(0)
                    if msg_type == PLAYER_STATUS:
                        self.note_player_status(payload)
                        with self.print_lock:
                            print(f"\n  [!] {self.status_line()}", flush=True)
                        continue
                    if msg_type == STATE_RESUME:
                        # It is our turn, so nothing changed except the opponent is back.
                        self.load_resume(payload)
                        with self.print_lock:
                            print(f"\n  [!] {self.opponent_name} reconnected. Continue your turn.",
                                  flush=True)
                        continue
                self.inbox.put(message)
        except (OSError, ProtocolError):
            pass
        if self.awaiting_input:
            print("\n[ERROR] Lost connection to the server.", flush=True)
            os._exit(1)
        self.inbox.put(None)

    # Main thread ------------------------------------------------------- #
    def next_message(self):
        while True:
            try:
                return self.inbox.get(timeout=0.5)  # timeout keeps Ctrl+C responsive
            except queue.Empty:
                continue

    def run(self, player_name, preferred_role, resume_token=None):
        threading.Thread(target=self.reader_loop, daemon=True).start()
        payload = {"player_name": player_name, "preferred_role": preferred_role}
        if resume_token:
            payload["resume_token"] = resume_token
        self.send(CONNECT, payload)
        print(f"Connected to {self.hostname}. "
              f"{'Rejoining' if resume_token else 'Joining'} game...", flush=True)

        while True:
            message = self.next_message()
            if message is None:
                print("[ERROR] Lost connection to the server.")
                return 1
            msg_type, payload = message["msg_type"], message["payload"]

            if msg_type == LOBBY_WAIT:
                self.player_id = payload.get("player_id")
                self.role = payload.get("role")
                self.remember_session(payload)
                print(f"You are {self.player_id}, playing the {role_title(self.role)}.")
                print(payload.get("message", "Waiting for Player 2..."), flush=True)

            elif msg_type == GAME_START:
                self.player_id = payload["player_id"]
                self.role = payload["role"]
                self.rules = payload["rules"]
                self.opponent_name = payload.get("opponent_name", "opponent")
                self.remember_session(payload)
                print(f"Game starting! You are the {role_title(self.role)}.", flush=True)

            elif msg_type == STATE_UPDATE:
                self.pending_act = False
                self.state = payload
                self.show_board()
                if self.is_my_turn():
                    self.take_turn()

            elif msg_type == STATE_RESUME:
                self.load_resume(payload)
                self.show_board()
                if payload.get("resumed_player_id") == self.player_id:
                    print(" Reconnected! The match continues where it left off.", flush=True)
                else:
                    print(f" {self.opponent_name} reconnected. The match continues.", flush=True)
                if self.is_my_turn() and not self.pending_act:
                    self.take_turn()

            elif msg_type == PLAYER_STATUS:
                self.note_player_status(payload)
                if self.state is not None:
                    self.show_board()
                else:
                    print(self.status_line(), flush=True)

            elif msg_type == ERROR:
                self.pending_act = False
                print(f"[SERVER] {payload.get('message', 'Unknown error')}", flush=True)
                if payload.get("session_expired"):
                    forget_session(self.session_key)
                if payload.get("fatal"):
                    return 1
                if self.is_my_turn():
                    self.take_turn()  # state is unchanged; try again

            elif msg_type == GAME_OVER:
                self.show_game_over(payload)
                return 0

    # Reconnection helpers --------------------------------------------- #
    def remember_session(self, payload):
        token = payload.get("session_token")
        if token:
            save_session(self.session_key, token, self.player_id, self.role)

    def load_resume(self, payload):
        """Adopt identity and full state from a STATE_RESUME message."""
        self.player_id = payload["player_id"]
        self.role = payload["role"]
        self.rules = payload["rules"]
        self.opponent_name = payload.get("opponent_name") or "opponent"
        self.state = payload["state"]
        status = payload.get("opponent_status") or {}
        self.note_player_status(status)
        self.remember_session(payload)

    def note_player_status(self, status):
        if status.get("player_id") in (None, self.player_id):
            return
        if status.get("status") == TEMPORARILY_DISCONNECTED:
            seconds = status.get("grace_seconds_left", 0)
            self.opponent_deadline = time.monotonic() + seconds
        else:
            self.opponent_deadline = None

    def opponent_away_seconds(self):
        if self.opponent_deadline is None:
            return None
        return max(0, round(self.opponent_deadline - time.monotonic()))

    def status_line(self):
        away = self.opponent_away_seconds()
        if away is None:
            return f"{self.opponent_name} is connected."
        return (f"{self.opponent_name} lost connection. Holding the match for up to {away}s "
                "while they reconnect.")

    def is_my_turn(self):
        return (self.state is not None and self.state["phase"] != "GAME_OVER"
                and self.state["active_role"] == self.role)

    def show_board(self):
        with self.print_lock:
            render_board(self.state, self.role, self.player_id, self.opponent_name,
                         self.opponent_away_seconds())

    def show_game_over(self, payload):
        forget_session(self.session_key)  # the match is finished; nothing to resume
        with self.print_lock:
            final = payload.get("final_state")
            if final:
                render_board(final, self.role, self.player_id, self.opponent_name)
            winner = payload.get("winner")
            print()
            print("*" * 78)
            print(f"  GAME OVER - {role_title(winner)} WIN!")
            print(f"  {'You won!' if winner == self.role else 'You lost.'}  {payload.get('reason', '')}")
            print("*" * 78, flush=True)

    def take_turn(self):
        """Prompt until the player issues a valid command, then send one ACT."""
        help_text = ZOMBIE_HELP if self.role == ZOMBIE else SURVIVOR_HELP
        while True:
            self.awaiting_input = True
            try:
                text = ask(f"{self.role} ({self.state['moves_left']} moves left) > ")
            finally:
                self.awaiting_input = False
            try:
                command = parse_command(text, self.role, self.rules)
            except CommandError as exc:
                print(f"  {exc}")
                continue
            if command == "help":
                print(help_text)
            elif command == "board":
                self.show_board()
            elif command == "quit":
                raise QuitGame
            else:
                self.pending_act = True
                self.send(ACT, command)
                return

    def disconnect(self):
        """Intentional quit: tell the server (opponent wins) and drop the saved session."""
        self.send(DISCONNECT, {"reason": "player quit"})
        forget_session(self.session_key)
        try:
            self.sock.close()
        except OSError:
            pass


def prompt_setup(hostname, port, resume_token=None):
    """Return (name, preferred_role, resume_token_or_None)."""
    name = ask("Your name: ").strip() or "Player"
    saved = load_session(session_key(hostname, port, name))
    if resume_token:
        role = saved.get("role") if saved else None
        return name, role, resume_token
    if saved and saved.get("token"):
        print(f"Found a saved session for '{name}' ({saved.get('player_id')}, "
              f"{role_title(saved.get('role'))}). Trying to rejoin it...")
        return name, saved.get("role"), saved["token"]
    while True:
        choice = ask("If you are the first to join, play as [z]ombies or [s]urvivors? ").strip().lower()
        if choice in ("z", "zombie", "zombies"):
            return name, ZOMBIE, None
        if choice in ("s", "survivor", "survivors"):
            return name, SURVIVOR, None
        print("  Please type z or s.")


def main(argv=None):
    args = parse_args(argv)
    server_ip = resolve_hostname(args.hostname)
    print(f"Resolved {args.hostname} -> {server_ip}")
    sock = connect_to_server(server_ip, args.port, args.hostname)

    client = None
    try:
        name, role, token = prompt_setup(args.hostname, args.port, args.resume)
        client = GameClient(sock, args.hostname, session_key(args.hostname, args.port, name))
        status = client.run(name, role, token)
    except QuitGame:
        print("\nLeaving the game. Your opponent wins by forfeit.")
        client.disconnect()
        status = 0
    except KeyboardInterrupt:
        # Not a forfeit: just drop the connection so the match can be resumed.
        if client is not None and client.rules is not None:
            print("\nDisconnected. Run client.py again and enter the same name within "
                  "the grace period to rejoin this match. (Type 'quit' in game to forfeit.)")
        else:
            print("\nDisconnected.")
        status = 0
    try:
        sock.close()
    except OSError:
        pass
    sys.exit(status)


if __name__ == "__main__":
    main()
