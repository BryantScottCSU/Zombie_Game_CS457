#!/usr/bin/env python3
"""Zombie House game server.

Concurrency model (Sprint 2): one thread per client connection. All shared
match state (the player list and the ZombieHouseGame) is only read or changed
while holding GameServer.lock, so actions from the two clients are applied one
at a time and every broadcast reflects a consistent state.

Reconnection (see reconnection_design.md): each player in a match has a
PlayerSession that outlives its socket. If the socket drops unexpectedly the
session is marked TEMPORARILY_DISCONNECTED and the match is held for a grace
period. A client that sends CONNECT with the session's resume_token gets the
session back and both players receive STATE_RESUME.

Usage:
    python3 server.py -p 8080 [--grace 60]
"""

import argparse
import secrets
import socket
import sys
import threading
import time

from game import (
    ROLES, ZOMBIE, ActionError, Phase, ZombieHouseGame, other_role,
)
from protocol import (
    ACT, CONNECT, CONNECTED, DISCONNECT, ERROR, GAME_OVER, GAME_START,
    LOBBY_WAIT, PLAYER_STATUS, STATE_RESUME, STATE_UPDATE,
    TEMPORARILY_DISCONNECTED, FrameTooLargeError, LineReader, ProtocolError,
    decode_message, encode_message,
)

MAX_NAME_LENGTH = 20
DEFAULT_GRACE_SECONDS = 60


def log(text):
    print(f"[{time.strftime('%H:%M:%S')}] {text}", flush=True)


def port_number(value):
    try:
        port = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"'{value}' is not a number") from None
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError("port must be between 1 and 65535")
    return port


def grace_seconds(value):
    try:
        seconds = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"'{value}' is not a number") from None
    if seconds < 1:
        raise argparse.ArgumentTypeError("grace period must be at least 1 second")
    return seconds


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Zombie House game server. Hosts one 2-player match at a time "
                    "(zombies vs. survivors) using newline-delimited JSON over TCP.",
        epilog="Example: python3 server.py -p 8080",
    )
    parser.add_argument("-p", "--port", type=port_number, required=True,
                        help="TCP port to listen on (binds to 0.0.0.0)")
    parser.add_argument("-g", "--grace", type=grace_seconds, default=DEFAULT_GRACE_SECONDS,
                        help="seconds a dropped player has to reconnect before forfeiting "
                             f"(default {DEFAULT_GRACE_SECONDS})")
    return parser.parse_args(argv)


class PlayerConnection:
    """One TCP socket. A socket may be attached to a PlayerSession (conn.session)."""

    def __init__(self, sock, address):
        self.sock = sock
        self.address = address
        self.send_lock = threading.Lock()
        self.closed = False
        self.session = None

    @property
    def label(self):
        where = f"{self.address[0]}:{self.address[1]}"
        return f"{self.session.label} @ {where}" if self.session else f"unjoined @ {where}"

    def send(self, msg_type, payload=None):
        data = encode_message(msg_type, payload)
        with self.send_lock:
            if self.closed:
                return False
            try:
                self.sock.sendall(data)
                return True
            except OSError:  # ConnectionResetError, BrokenPipeError, ...
                return False

    def close(self):
        with self.send_lock:
            if self.closed:
                return
            self.closed = True
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.sock.close()


class PlayerSession:
    """A player's seat in the current match. Survives socket drops."""

    def __init__(self, player_id, role, name):
        self.player_id = player_id
        self.role = role
        self.name = name
        self.token = secrets.token_hex(8)  # secret; proves identity on reconnect
        self.conn = None
        self.status = CONNECTED
        self.grace_timer = None
        self.reconnect_deadline = None    # time.time() when the grace period ends

    @property
    def label(self):
        return f"{self.player_id} ({self.name}, {self.role})"

    def send(self, msg_type, payload=None):
        if self.conn is None:
            return False  # temporarily disconnected; they get STATE_RESUME on return
        return self.conn.send(msg_type, payload)

    def cancel_grace_timer(self):
        if self.grace_timer is not None:
            self.grace_timer.cancel()
            self.grace_timer = None
        self.reconnect_deadline = None

    def status_payload(self):
        payload = {
            "player_id": self.player_id,
            "name": self.name,
            "role": self.role,
            "status": self.status,
        }
        if self.reconnect_deadline is not None:
            payload["grace_seconds_left"] = max(0, round(self.reconnect_deadline - time.time()))
        return payload


class GameServer:
    def __init__(self, port, grace=DEFAULT_GRACE_SECONDS):
        self.port = port
        self.grace = grace
        self.lock = threading.Lock()
        self.players = []   # PlayerSessions in the current match (0-2)
        self.game = None    # ZombieHouseGame once two players have joined
        self.match_number = 0

    @property
    def phase(self):
        return Phase.WAITING_FOR_PLAYERS if self.game is None else self.game.phase

    # ------------------------------------------------------------------ #
    # Accept loop
    # ------------------------------------------------------------------ #
    def serve_forever(self):
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            listener.bind(("0.0.0.0", self.port))
        except OSError as exc:
            print(f"[ERROR] Could not listen on port {self.port}: {exc}", file=sys.stderr)
            sys.exit(1)
        listener.listen(5)
        listener.settimeout(1.0)  # wake up periodically so Ctrl+C works on every OS
        log(f"Zombie House server listening on 0.0.0.0:{self.port} "
            f"(reconnect grace {self.grace}s, Ctrl+C to stop)")

        try:
            while True:
                try:
                    sock, address = listener.accept()
                except socket.timeout:
                    continue
                sock.settimeout(None)
                conn = PlayerConnection(sock, address)
                log(f"Connection from {address[0]}:{address[1]}")
                threading.Thread(target=self.handle_client, args=(conn,), daemon=True).start()
        except KeyboardInterrupt:
            log("Shutting down.")
        finally:
            listener.close()
            with self.lock:
                for session in self.players:
                    session.cancel_grace_timer()
                    session.send(ERROR, {"message": "The server is shutting down.", "fatal": True})
                    if session.conn is not None:
                        session.conn.close()

    # ------------------------------------------------------------------ #
    # Per-client thread
    # ------------------------------------------------------------------ #
    def handle_client(self, conn):
        reader = LineReader(conn.sock)
        intentional = False
        try:
            while True:
                try:
                    line = reader.read_line()
                except FrameTooLargeError as exc:
                    conn.send(ERROR, {"message": str(exc), "fatal": True})
                    break
                if line is None:
                    break  # peer closed without DISCONNECT: treated as a drop
                try:
                    message = decode_message(line)
                except ProtocolError as exc:
                    log(f"Bad frame from {conn.label}: {exc}")
                    conn.send(ERROR, {"message": str(exc)})
                    continue

                msg_type = message["msg_type"]
                if msg_type == CONNECT:
                    self.handle_connect(conn, message)
                elif msg_type == ACT:
                    self.handle_act(conn, message)
                elif msg_type == DISCONNECT:
                    intentional = True
                    break
                else:
                    conn.send(ERROR, {"message": f"Clients may not send {msg_type} messages."})
        except OSError:
            pass  # ConnectionResetError / BrokenPipeError / closed by the server
        finally:
            self.handle_disconnect(conn, intentional)
            conn.close()

    # ------------------------------------------------------------------ #
    # Message handlers (each takes the lock for its whole check-and-update)
    # ------------------------------------------------------------------ #
    def handle_connect(self, conn, message):
        payload = message["payload"]
        token = payload.get("resume_token")
        with self.lock:
            if conn.session is not None:
                conn.send(ERROR, {"message": "You have already joined."})
                return

            if token:
                session = self._find_session(token)
                if session is not None:
                    self._resume(conn, session)
                    return
                log(f"{conn.address[0]}:{conn.address[1]} sent an unknown/expired resume token")
                expired_note = "Your saved session is no longer active (the match ended or " \
                               "the reconnect grace period expired)."
                if self.game is not None or len(self.players) >= 2:
                    conn.send(ERROR, {"message": expired_note + " A match is in progress; "
                                                                "please try again later.",
                                      "fatal": True, "session_expired": True})
                    conn.close()
                    return
                conn.send(ERROR, {"message": expired_note + " Joining as a new player.",
                                  "session_expired": True})

            if self.game is not None or len(self.players) >= 2:
                conn.send(ERROR, {"message": "A match is already in progress. Please try again later.",
                                  "fatal": True})
                log(f"Rejected {conn.address[0]}:{conn.address[1]}: match in progress")
                conn.close()
                return

            name = str(payload.get("player_name") or "").strip()[:MAX_NAME_LENGTH]
            if not self.players:
                preferred = payload.get("preferred_role")
                role = preferred if preferred in ROLES else ZOMBIE
                session = PlayerSession("Player_1", role, name or "Player_1")
                self._attach(conn, session)
                self.players.append(session)
                log(f"{conn.label} joined; waiting for Player 2")
                conn.send(LOBBY_WAIT, {
                    "player_id": session.player_id,
                    "role": session.role,
                    "session_token": session.token,
                    "reconnect_grace_seconds": self.grace,
                    "message": "Waiting for Player 2...",
                })
                return

            first = self.players[0]
            session = PlayerSession("Player_2", other_role(first.role), name or "Player_2")
            self._attach(conn, session)
            self.players.append(session)
            self.game = ZombieHouseGame()
            self.match_number += 1
            log(f"{conn.label} joined; match #{self.match_number} starting")

            for player, opponent in ((first, session), (session, first)):
                player.send(GAME_START, {
                    "player_id": player.player_id,
                    "role": player.role,
                    "session_token": player.token,
                    "reconnect_grace_seconds": self.grace,
                    "opponent_name": opponent.name,
                    "opponent_role": opponent.role,
                    "opponent_status": opponent.status,
                    "rules": self.game.rules(),
                })
            self._broadcast(STATE_UPDATE, self.game.to_state())

    def handle_act(self, conn, message):
        with self.lock:
            session = conn.session
            if session is None or session not in self.players:
                conn.send(ERROR, {"message": "Send CONNECT before ACT."})
                return
            if self.game is None:
                conn.send(ERROR, {"message": "The game has not started yet. Waiting for Player 2."})
                return
            # The connection decides who the sender is; claimed fields must match it.
            if message.get("player_id") != session.player_id or message.get("player_role") != session.role:
                conn.send(ERROR, {"message": f"Identity mismatch: this connection is "
                                             f"{session.player_id} ({session.role})."})
                return
            try:
                self.game.apply_action(session.role, message["payload"])
            except ActionError as exc:
                conn.send(ERROR, {"message": str(exc), "moves_left": self.game.moves_left})
                return

            self._broadcast(STATE_UPDATE, self.game.to_state())
            if self.game.phase == Phase.GAME_OVER:
                log(f"Match #{self.match_number} over: {self.game.winner} win ({self.game.win_reason})")
                self._broadcast(GAME_OVER, self._game_over_payload())
                self._end_match()

    def handle_disconnect(self, conn, intentional):
        with self.lock:
            session = conn.session
            conn.session = None
            # Ignore sockets that never joined, were replaced by a newer socket
            # for the same session, or belong to a match that already ended.
            if session is None or session not in self.players or session.conn is not conn:
                return
            session.conn = None

            if self.game is None:
                # Still in the lobby: there is no game state worth holding.
                self.players.remove(session)
                log(f"{session.label} left the lobby")
                return

            if intentional:
                self.players.remove(session)
                log(f"{session.label} left the game")
                self.game.forfeit(session.role, f"{session.name} ({session.role}) left the game. "
                                                "Their opponent wins by forfeit.")
                log(f"Match #{self.match_number} over: {self.game.winner} win by forfeit")
                self._broadcast(GAME_OVER, self._game_over_payload())
                self._end_match()
                return

            # Unexpected drop: hold the seat and the game state for the grace period.
            session.status = TEMPORARILY_DISCONNECTED
            session.reconnect_deadline = time.time() + self.grace
            timer = threading.Timer(self.grace, self._grace_expired, args=(session,))
            timer.daemon = True
            session.grace_timer = timer
            timer.start()
            log(f"{session.label} lost connection; holding match #{self.match_number} "
                f"for {self.grace}s")
            self._broadcast(PLAYER_STATUS, session.status_payload())

    def _grace_expired(self, session):
        with self.lock:
            if (session not in self.players or self.game is None
                    or session.status != TEMPORARILY_DISCONNECTED):
                return  # they came back, or the match already ended
            session.grace_timer = None
            log(f"{session.label} did not reconnect within {self.grace}s")
            self.game.forfeit(session.role, f"{session.name} ({session.role}) did not reconnect "
                                            f"within {self.grace} seconds. Their opponent wins by forfeit.")
            log(f"Match #{self.match_number} over: {self.game.winner} win by forfeit")
            self._broadcast(GAME_OVER, self._game_over_payload())
            self._end_match()

    # ------------------------------------------------------------------ #
    # Helpers (caller must hold self.lock)
    # ------------------------------------------------------------------ #
    def _attach(self, conn, session):
        session.conn = conn
        session.status = CONNECTED
        conn.session = session

    def _find_session(self, token):
        if not isinstance(token, str):
            return None
        for session in self.players:
            if secrets.compare_digest(session.token, token):
                return session
        return None

    def _opponent(self, session):
        for other in self.players:
            if other is not session:
                return other
        return None

    def _resume(self, conn, session):
        """Attach a new socket to an existing session and resync both clients."""
        old = session.conn
        session.cancel_grace_timer()
        self._attach(conn, session)
        if old is not None and old is not conn:
            # The old socket never reported a drop (e.g. half-open TCP). Replace it;
            # its thread will see conn.session is None and do nothing.
            old.session = None
            old.close()
        log(f"{conn.label} reconnected")

        if self.game is None:
            conn.send(LOBBY_WAIT, {
                "player_id": session.player_id,
                "role": session.role,
                "session_token": session.token,
                "reconnect_grace_seconds": self.grace,
                "message": "Rejoined the lobby. Waiting for Player 2...",
            })
            return

        for player in self.players:
            player.send(STATE_RESUME, self._resume_payload(player, session))

    def _resume_payload(self, recipient, resumed):
        opponent = self._opponent(recipient)
        return {
            "player_id": recipient.player_id,
            "role": recipient.role,
            "session_token": recipient.token,
            "reconnect_grace_seconds": self.grace,
            "opponent_name": opponent.name if opponent else None,
            "opponent_role": opponent.role if opponent else None,
            "opponent_status": opponent.status_payload() if opponent else None,
            "resumed_player_id": resumed.player_id,
            "resumed_name": resumed.name,
            "rules": self.game.rules(),
            "state": self.game.to_state(),
        }

    def _broadcast(self, msg_type, payload):
        for session in self.players:
            session.send(msg_type, payload)

    def _game_over_payload(self):
        return {
            "winner": self.game.winner,
            "reason": self.game.win_reason,
            "final_state": self.game.to_state(),
        }

    def _end_match(self):
        """Release both players and reset to WAITING_FOR_PLAYERS for the next match."""
        for session in self.players:
            session.cancel_grace_timer()
            if session.conn is not None:
                session.conn.session = None
                session.conn.close()
                session.conn = None
        self.players = []
        self.game = None
        log("Resources released. Waiting for players for the next match.")


def main(argv=None):
    args = parse_args(argv)
    GameServer(args.port, args.grace).serve_forever()


if __name__ == "__main__":
    main()
