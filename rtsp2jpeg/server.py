"""HTTP-Schnittstelle: liefert genau eines -- das Standbild fuer die Anlage.

Es gibt einen einzigen Weg: ``GET /cam/<name>.jpg``. Alles andere wird mit
einer leeren Fehlerantwort abgewiesen, jede Verbindung traegt genau eine
Anfrage und wird danach geschlossen.
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import hmac
import ipaddress
import logging
import re
import secrets
import socket
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs

from .config import Config, im_netz
from .grabber import GrabberPool

log = logging.getLogger(__name__)

_BILDPFAD = re.compile(r"/cam/([A-Za-z0-9][A-Za-z0-9_-]{0,63})\.jpg")
_METHODE = re.compile(r"[A-Z]{1,16}")

# Feste Grenzen. Sie stehen absichtlich nicht in der Konfiguration.
LESEFRIST = 5.0          # Sekunden je Lese- oder Schreibvorgang auf dem Socket
KOPFFRIST = 2.0          # Sekunden bis Anfragezeile und Kopfzeilen vollstaendig sind
MAX_VERBINDUNGEN = 32    # gleichzeitig offene Verbindungen insgesamt
MAX_JE_GEGENSTELLE = 8   # davon je Adresse (der eigene Proxy ausgenommen)
_MAX_ZEILE = 2048        # Anfragezeile
_MAX_KOPF = 8192         # Anfragezeile und Kopfzeilen zusammen
_MAX_PARAMETER = 8       # Abfrageparameter


class _KopfZuGrossError(Exception):
    """Anfragezeile und Kopfzeilen ueberschreiten das Budget."""


class _BegrenzterLeser:
    """Liest hoechstens ``budget`` Bytes; danach bricht die Anfrage ab.

    ``http.client.parse_headers`` liest zeilenweise -- ohne Obergrenze
    duerften Kopfzeilen bis zu 100 x 64 KiB gross werden.
    """

    def __init__(self, raw: Any, budget: int) -> None:
        self._raw = raw
        self._rest = budget

    def readline(self, size: int = -1) -> bytes:
        if self._rest <= 0:
            raise _KopfZuGrossError
        limit = self._rest + 1 if size is None or size < 0 else min(size, self._rest + 1)
        line = self._raw.readline(limit)
        self._rest -= len(line)
        if self._rest < 0:
            raise _KopfZuGrossError
        return line

    def read(self, size: int = -1) -> bytes:  # pragma: no cover - nie benutzt
        raise _KopfZuGrossError

    def close(self) -> None:
        self._raw.close()


class Bremse:
    """Sperrt Gegenstellen, die falsch lagen, fuer eine wachsende Frist.

    Waehrend der Sperre prueft der Dienst nichts, sondern weist sofort ab --
    kein Versuch wartet auf einem Verbindungsplatz. Gleichzeitige Versuche
    derselben Gegenstelle: der erste darf pruefen und belegt dabei schon die
    Frist, die uebrigen werden abgewiesen.

    Ausnahme: Hat die Gegenstelle in den letzten ``vertrauen_fuer`` Sekunden
    ein Bild mit richtigem Token abgerufen, darf der Server ihr Token auch
    waehrend der Sperre pruefen (``kuerzlich_erfolgreich``). Sonst koennte ein
    Fremder hinter derselben oeffentlichen Adresse die Anlage aussperren.
    """

    def __init__(self, max_delay: float = 2.0, reset_after: float = 900.0,
                 max_entries: int = 4096, vertrauen_fuer: float = 900.0) -> None:
        self._max_delay = max_delay
        self._reset_after = reset_after
        self._max_entries = max_entries
        self._lock = threading.Lock()
        # Gegenstelle -> (Fehlversuche, letzter Fehlversuch, gesperrt bis)
        self._fehlversuche: dict[str, tuple[int, float, float]] = {}
        self._vertrauen_fuer = vertrauen_fuer
        # Gegenstelle -> letzter Abruf mit richtigem Token
        self._erfolge: dict[str, float] = {}

    def _delay(self, count: int) -> float:
        return min(self._max_delay, 0.1 * (2 ** min(count, 8)))

    def darf_pruefen(self, client: str) -> bool:
        """Darf dieser Versuch geprueft werden?

        Ein unbekannter Absender darf immer. Der Nullpunkt von monotonic()
        ist beliebig gewaehlt; deshalb zaehlt "kein Eintrag", nicht ein
        Vergleich gegen 0.0.
        """
        now = time.monotonic()
        with self._lock:
            eintrag = self._fehlversuche.get(client)
            if eintrag is None:
                return True
            count, last, gesperrt_bis = eintrag
            if now - last > self._reset_after:
                del self._fehlversuche[client]
                return True
            if now < gesperrt_bis:
                return False
            self._fehlversuche[client] = (count, last, now + self._delay(count))
            return True

    def delay_for(self, client: str) -> float:
        """Sperrfrist dieser Gegenstelle nach dem naechsten Fehlversuch."""
        with self._lock:
            eintrag = self._fehlversuche.get(client)
            if eintrag is None or time.monotonic() - eintrag[1] > self._reset_after:
                return 0.0
            return self._delay(eintrag[0])

    def note_failure(self, client: str) -> int:
        now = time.monotonic()
        with self._lock:
            eintrag = self._fehlversuche.get(client)
            vergessen = eintrag is None or now - eintrag[1] > self._reset_after
            count = 1 if vergessen else eintrag[0] + 1  # type: ignore[index]
            self._fehlversuche[client] = (count, now, now + self._delay(count))
            if len(self._fehlversuche) > self._max_entries:
                # Aeltesten Eintrag verwerfen -- der Speicher darf nicht
                # unbegrenzt wachsen, nur weil jemand die Quell-IP wechselt.
                aeltester = min(self._fehlversuche.items(), key=lambda kv: kv[1][1])[0]
                del self._fehlversuche[aeltester]
            return count

    def note_success(self, client: str) -> None:
        with self._lock:
            self._fehlversuche.pop(client, None)

    def merke_token(self, client: str) -> None:
        """Das Token dieser Gegenstelle war eben richtig."""
        with self._lock:
            self._erfolge[client] = time.monotonic()
            if len(self._erfolge) > self._max_entries:
                del self._erfolge[min(self._erfolge.items(), key=lambda kv: kv[1])[0]]

    def kuerzlich_erfolgreich(self, client: str) -> bool:
        """Kam von dieser Gegenstelle vor kurzem ein richtiges Token?"""
        with self._lock:
            zuletzt = self._erfolge.get(client)
            if zuletzt is None:
                return False
            if time.monotonic() - zuletzt > self._vertrauen_fuer:
                del self._erfolge[client]
                return False
            return True


class Protokollgrenze:
    """Begrenzt Protokollzeilen zu abgewiesenen Anfragen und zu Anfragen ohne Bild.

    Abgewiesenes stammt meist von Fremden. Ohne Grenze schreibt ein einzelner
    Absender ohne Token tausende Zeilen je Sekunde und fuellt die Platte des
    Hosts. Erlaubt sind ``vorrat`` Zeilen am Stueck, danach ``je_sekunde``;
    der Rest wird gezaehlt und mit der naechsten erlaubten Zeile als Summe
    gemeldet. Kommt danach nichts mehr, meldet der Server die Summe, sobald
    wieder eine Zeile frei ist (``nachtrag``), spaetestens beim Beenden.
    Ausgelieferte Bilder zaehlen nicht dazu.
    """

    def __init__(self, je_sekunde: float = 0.2, vorrat: int = 20) -> None:
        self._je_sekunde = je_sekunde
        self._max = float(vorrat)
        self._vorrat = float(vorrat)
        self._zuletzt = time.monotonic()
        self._unterdrueckt = 0
        self._lock = threading.Lock()

    def _auffuellen(self) -> None:
        jetzt = time.monotonic()
        self._vorrat = min(self._max,
                           self._vorrat + (jetzt - self._zuletzt) * self._je_sekunde)
        self._zuletzt = jetzt

    def darf(self) -> tuple[bool, int]:
        """(darf protokollieren, seit der letzten erlaubten Zeile unterdrueckt)."""
        with self._lock:
            self._auffuellen()
            if self._vorrat < 1.0:
                self._unterdrueckt += 1
                return False, 0
            self._vorrat -= 1.0
            unterdrueckt, self._unterdrueckt = self._unterdrueckt, 0
            return True, unterdrueckt

    def nachtrag(self, endgueltig: bool = False) -> int:
        """Noch nicht gemeldete Summe, sofern eine Zeile frei ist (verbraucht sie).

        ``endgueltig`` (beim Beenden) gibt die Summe ohne freie Zeile heraus.
        """
        with self._lock:
            if not self._unterdrueckt:
                return 0
            if not endgueltig:
                self._auffuellen()
                if self._vorrat < 1.0:
                    return 0
                self._vorrat -= 1.0
            unterdrueckt, self._unterdrueckt = self._unterdrueckt, 0
            return unterdrueckt


def _unterdrueckte_melden(anzahl: int) -> None:
    if anzahl:
        log.warning("%d abgewiesene Anfragen nicht einzeln protokolliert", anzahl)


class Handler(BaseHTTPRequestHandler):
    # HTTP/1.0: keine wiederverwendeten Verbindungen, eine Anfrage je Verbindung.
    protocol_version = "HTTP/1.0"
    timeout = LESEFRIST

    config: Config
    pool: GrabberPool
    bremse: Bremse
    protokollgrenze: Protokollgrenze
    kopffrist: float
    verbindungsfrist: float

    # -- Verbindung --------------------------------------------------------

    def setup(self) -> None:
        super().setup()
        self.rfile = _BegrenzterLeser(self.rfile, _MAX_KOPF)  # type: ignore[assignment]
        # Harte Obergrenzen, unabhaengig davon, wie langsam die Gegenstelle
        # Byte fuer Byte liefert: eine kurze bis zum Ende der Kopfzeilen,
        # eine fuer die ganze Verbindung.
        self._kopfwecker = threading.Timer(self.kopffrist, self._abbrechen)
        self._wecker = threading.Timer(self.verbindungsfrist, self._abbrechen)
        for wecker in (self._kopfwecker, self._wecker):
            wecker.daemon = True
            wecker.start()

    def finish(self) -> None:
        self._kopfwecker.cancel()
        self._wecker.cancel()
        with contextlib.suppress(OSError):
            super().finish()

    def _abbrechen(self) -> None:
        with contextlib.suppress(OSError):
            self.connection.shutdown(socket.SHUT_RDWR)

    def handle(self) -> None:
        self.close_connection = True
        self.handle_one_request()

    def handle_one_request(self) -> None:
        self.close_connection = True
        self.command = None  # type: ignore[assignment]
        self.request_version = "HTTP/1.0"
        try:
            try:
                self.raw_requestline = self.rfile.readline(_MAX_ZEILE + 1)
                if not self.raw_requestline:
                    return
                if len(self.raw_requestline) > _MAX_ZEILE:
                    return self._antwort(HTTPStatus.REQUEST_URI_TOO_LONG)
                if not self.parse_request():
                    return
            except _KopfZuGrossError:
                return self._antwort(HTTPStatus.REQUEST_HEADER_FIELDS_TOO_LARGE)
            self._kopfwecker.cancel()
            if self.request_version not in ("HTTP/1.0", "HTTP/1.1"):
                return
            if self.command != "GET":
                return self._antwort(HTTPStatus.METHOD_NOT_ALLOWED, ("Allow", "GET"))
            if self._hat_rumpf():
                return self._antwort(HTTPStatus.BAD_REQUEST)
            self._bild()
            self.wfile.flush()
        except OSError:  # Zeitlimit, abgebrochene Verbindung
            log.debug("Verbindung von %s vorzeitig beendet", self.client_name())
        except Exception as exc:  # pragma: no cover - Notnagel
            log.error("Interner Fehler (%s)", type(exc).__name__)
            with contextlib.suppress(OSError):
                self._antwort(HTTPStatus.INTERNAL_SERVER_ERROR)

    def _hat_rumpf(self) -> bool:
        if self.headers.get_all("Transfer-Encoding"):
            return True
        return any(v.strip() != "0" for v in self.headers.get_all("Content-Length") or [])

    # -- Protokoll ---------------------------------------------------------

    def client_name(self) -> str:
        """Gegenstelle -- hinter einem Proxy die von ihm gemeldete Adresse.

        X-Forwarded-For zaehlt nur, wenn die Verbindung von einem der in
        ``trust_proxy`` genannten Proxys kommt. Massgeblich ist dann der
        letzte Eintrag: den hat der eigene Proxy angehaengt. Alles davor
        stammt vom Absender selbst.
        """
        if (im_netz(self.client_address[0], self.config.server.trust_proxy)
                and getattr(self, "headers", None) is not None):
            forwarded = self.headers.get_all("X-Forwarded-For") or []
            if forwarded:
                letzter = forwarded[-1].split(",")[-1].strip()
                with contextlib.suppress(ValueError):
                    return str(ipaddress.ip_address(letzter))
        return self.client_address[0]

    def _abgewiesen_protokollieren(self) -> bool:
        """Darf eine Zeile zu einer abgewiesenen Anfrage ins Protokoll?"""
        darf, unterdrueckt = self.protokollgrenze.darf()
        _unterdrueckte_melden(unterdrueckt)
        return darf

    def _protokolliere(self, code: int) -> None:
        if not self.config.server.access_log:
            return
        if code != HTTPStatus.OK and not self._abgewiesen_protokollieren():
            return
        methode = self.command if self.command and _METHODE.fullmatch(self.command) else "-"
        pfad = getattr(self, "path", "").partition("?")[0]
        pfad = pfad if _BILDPFAD.fullmatch(pfad) else "-"
        log.info('%s "%s %s" %d', self.client_name(), methode, pfad, code)

    def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
        pass  # eigenes Protokoll in _protokolliere

    def log_message(self, fmt: str, *args: Any) -> None:
        pass  # die Vorlage des Basismoduls enthielte die rohe Anfragezeile

    def send_error(self, code: int, message: str | None = None,
                   explain: str | None = None) -> None:
        """Fehler aus dem Basismodul -- ebenfalls ohne Rumpf und ohne Text."""
        self._antwort(HTTPStatus(code))

    # -- Antworten ---------------------------------------------------------

    def _antwort(self, code: HTTPStatus, *kopf: tuple[str, str]) -> None:
        """Leere Antwort: Statuszeile, wenige Kopfzeilen, kein Inhalt."""
        self.close_connection = True
        self._protokolliere(code)
        self.send_response_only(code)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        for name, wert in kopf:
            self.send_header(name, wert)
        self.send_header("Connection", "close")
        self.end_headers()

    def _bild(self) -> None:
        pfad, _, abfrage = self.path.partition("?")
        client = self.client_name()

        if self._zugang_noetig():
            kopf = [("WWW-Authenticate", 'Basic realm="rtsp2jpeg"')] \
                if self.config.server.basic_auth else []
            if not self.bremse.darf_pruefen(client):
                # Nur das Token, nicht der Basic-Login: Ein kurzes Passwort
                # waere ohne Bremse zu erraten. Die Sperre bleibt bestehen.
                if not (self.bremse.kuerzlich_erfolgreich(client)
                        and self._token_stimmt(abfrage)):
                    log.debug("Abgewiesen: %s (gesperrt)", client)
                    return self._antwort(HTTPStatus.UNAUTHORIZED, *kopf)
                self.bremse.merke_token(client)
            elif not self._authorized(abfrage):
                versuche = self.bremse.note_failure(client)
                if self._abgewiesen_protokollieren():
                    log.warning("Abgewiesen: %s (%d. Fehlversuch)", client, versuche)
                return self._antwort(HTTPStatus.UNAUTHORIZED, *kopf)
            else:
                self.bremse.note_success(client)
                if self._token_stimmt(abfrage):
                    self.bremse.merke_token(client)

        treffer = _BILDPFAD.fullmatch(pfad)
        if treffer is None or treffer.group(1) not in self.pool:
            return self._antwort(HTTPStatus.NOT_FOUND)

        grabber = self.pool[treffer.group(1)]
        try:
            frame = grabber.get_frame()
        except TimeoutError:
            # Begrenzt wie abgewiesene Anfragen: Ohne Bild schriebe sonst jede
            # Anfrage eine Zeile (GHSA-42jm-5fpq-65j5).
            if self._abgewiesen_protokollieren():
                log.warning("Kamera %s: kein aktuelles Bild", grabber.camera.name)
            return self._antwort(HTTPStatus.SERVICE_UNAVAILABLE)

        self._protokolliere(HTTPStatus.OK)
        self.send_response_only(HTTPStatus.OK)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", str(len(frame.data)))
        # Die Anlage soll jedes Mal ein frisches Bild bekommen.
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        self.send_header("Pragma", "no-cache")
        self.send_header("Expires", "0")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(frame.data)

    # -- Zugangsschutz -----------------------------------------------------

    def _zugang_noetig(self) -> bool:
        server = self.config.server
        return bool(server.token or server.basic_auth)

    def _token_stimmt(self, abfrage: str) -> bool:
        server = self.config.server
        if not server.token:
            return False
        try:
            werte = parse_qs(abfrage, keep_blank_values=True,
                             max_num_fields=_MAX_PARAMETER)
        except ValueError:
            return False
        tokens = werte.get("token", [])
        return len(tokens) == 1 and hmac.compare_digest(
            tokens[0].encode("utf-8"), server.token.encode("utf-8")
        )

    def _authorized(self, abfrage: str) -> bool:
        """Prueft den Zugang -- genau ein Versuch je Weg und Anfrage.

        Der Login muss in die URL passen, weil die Anlage nur ein einziges
        URL-Feld anbietet: ``?token=...`` oder ``https://benutzer:passwort@host/...``
        (letzteres schickt der Client als Basic-Kopfzeile).
        """
        server = self.config.server

        if self._token_stimmt(abfrage):
            return True

        if server.basic_auth:
            koepfe = self.headers.get_all("Authorization") or []
            if len(koepfe) == 1 and koepfe[0].startswith("Basic "):
                try:
                    gegeben = base64.b64decode(koepfe[0][len("Basic "):].strip(),
                                               validate=True)
                except (ValueError, binascii.Error):
                    return False
                if hmac.compare_digest(gegeben, server.basic_auth.encode("utf-8")):
                    return True

        return False


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    address_family = socket.AF_INET

    def __init__(self, address: tuple[str, int], handler: type[Handler],
                 max_verbindungen: int = MAX_VERBINDUNGEN,
                 max_je_gegenstelle: int = MAX_JE_GEGENSTELLE,
                 config: Config | None = None) -> None:
        self._max_verbindungen = max_verbindungen
        self._max_je_gegenstelle = max_je_gegenstelle
        self._erlaubt = config.server.allow_from if config else ()
        self._proxys = config.server.trust_proxy if config else ()
        self._platz_lock = threading.Lock()
        self._belegt = 0
        self._je_gegenstelle: dict[str, int] = {}
        super().__init__(address, handler)

    def service_actions(self) -> None:
        """Laeuft in serve_forever nach jeder Runde, also spaetestens je poll_interval.

        Meldet die Summe unterdrueckter Zeilen auch dann, wenn nach einem
        Angriff keine Anfrage mehr kommt.
        """
        super().service_actions()
        self._protokoll_nachtragen()

    def server_close(self) -> None:
        super().server_close()
        self._protokoll_nachtragen(endgueltig=True)

    def _protokoll_nachtragen(self, endgueltig: bool = False) -> None:
        grenze = getattr(self.RequestHandlerClass, "protokollgrenze", None)
        if grenze is not None:
            _unterdrueckte_melden(grenze.nachtrag(endgueltig))

    def _belegen(self, adresse: str) -> bool:
        with self._platz_lock:
            eigene = self._je_gegenstelle.get(adresse, 0)
            if self._belegt >= self._max_verbindungen:
                return False
            if eigene >= self._max_je_gegenstelle and not im_netz(adresse, self._proxys):
                return False
            self._belegt += 1
            self._je_gegenstelle[adresse] = eigene + 1
            return True

    def _freigeben(self, adresse: str) -> None:
        with self._platz_lock:
            self._belegt -= 1
            eigene = self._je_gegenstelle.get(adresse, 0) - 1
            if eigene > 0:
                self._je_gegenstelle[adresse] = eigene
            else:
                self._je_gegenstelle.pop(adresse, None)

    def process_request(self, request: Any, client_address: Any) -> None:
        adresse = client_address[0]
        if self._erlaubt and not im_netz(adresse, self._erlaubt):
            # Nicht in allow_from: schliessen, bevor irgendetwas gelesen wird.
            self.shutdown_request(request)
            return
        if not self._belegen(adresse):
            # Kein Platz frei: Verbindung sofort schliessen, ohne Antwort.
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._freigeben(adresse)
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._freigeben(client_address[0])

    def handle_error(self, request: Any, client_address: Any) -> None:
        log.debug("Verbindung mit Fehler beendet")


def make_server(config: Config, pool: GrabberPool, *,
                max_verbindungen: int = MAX_VERBINDUNGEN,
                max_je_gegenstelle: int = MAX_JE_GEGENSTELLE,
                lesefrist: float = LESEFRIST,
                kopffrist: float = KOPFFRIST,
                bremse: Bremse | None = None,
                protokollgrenze: Protokollgrenze | None = None) -> Server:
    bremse = bremse or Bremse()
    protokollgrenze = protokollgrenze or Protokollgrenze()
    laengste_wartezeit = max(c.timeout for c in config.cameras.values())
    handler = type(
        "BoundHandler", (Handler,),
        {
            "config": config,
            "pool": pool,
            "bremse": bremse,
            "protokollgrenze": protokollgrenze,
            "timeout": lesefrist,
            "kopffrist": kopffrist,
            # Kopfzeilen, Warten auf das Bild, Schreiben der Antwort
            "verbindungsfrist": kopffrist + laengste_wartezeit + lesefrist,
        },
    )
    return Server((config.server.host, config.server.port), handler,
                  max_verbindungen, max_je_gegenstelle, config)


def token_erzeugen(laenge: int = 24) -> str:
    """Erzeugt ein Token, das sich gefahrlos in eine URL schreiben laesst."""
    return secrets.token_hex(laenge)


MIN_TOKEN = 24      # Zeichen
# Kommt in ?token=... unveraendert an, ohne Prozentkodierung.
_URL_SICHER = re.compile(r"[A-Za-z0-9._~-]+")
MIN_PASSWORT = 16   # Zeichen im Passwortteil von basic_auth

_NEU_ERZEUGEN = (
    "Neues Token erzeugen:\n"
    "    docker run --rm ghcr.io/celestial0579/rtsp2jpeg:latest --token-erzeugen"
)


def _zu_schwach(config: Config) -> str | None:
    """Begruendung, wenn ein eingerichteter Zugang zu schwach ist.

    Jeder eingerichtete Weg ist ein Zugang zum Bild; deshalb muss jeder fuer
    sich genuegen. Der Wert selbst wird nie genannt.
    """
    server = config.server
    if server.token:
        if server.token != server.token.strip():
            return (
                "Das Token beginnt oder endet mit Leerraum -- der Dienst startet "
                "nicht.\n\nMeist ist das ein Zeilenende aus einer .env-Datei oder "
                "einem Secret. Den Wert ohne Leerraum eintragen."
            )
        if not _URL_SICHER.fullmatch(server.token):
            return (
                "Das Token enthaelt Zeichen, die in der URL nicht unveraendert "
                "ankommen -- der Dienst startet nicht.\n\nErlaubt sind A-Z, a-z, "
                f"0-9 sowie - _ . ~\n\n{_NEU_ERZEUGEN}"
            )
        if len(server.token) < MIN_TOKEN:
            return (
                f"Das Token ist zu kurz ({len(server.token)} Zeichen, mindestens "
                f"{MIN_TOKEN}) -- der Dienst startet nicht.\n\n"
                f"Ein kurzes Token laesst sich erraten. {_NEU_ERZEUGEN}"
            )
    if server.basic_auth:
        passwort = server.basic_auth.partition(":")[2]
        if server.basic_auth != server.basic_auth.strip():
            return (
                "basic_auth beginnt oder endet mit Leerraum -- der Dienst "
                "startet nicht.\n\nMeist ist das ein Zeilenende aus einer "
                ".env-Datei oder einem Secret. Den Wert ohne Leerraum eintragen."
            )
        if len(passwort) < MIN_PASSWORT:
            return (
                f"Das Passwort in basic_auth ist zu kurz ({len(passwort)} Zeichen, "
                f"mindestens {MIN_PASSWORT}) -- der Dienst startet nicht.\n\n"
                f"Laengeres Passwort waehlen oder auf das Token wechseln. "
                f"{_NEU_ERZEUGEN}"
            )
    return None


def fehlt_der_zugangsschutz(config: Config) -> str | None:
    """Begruendung, warum der Dienst nicht starten darf -- sonst None.

    Ohne Zugangsschutz zu starten hiesse, das Kamerabild der Haustuer jedem
    zu zeigen, der den Port findet. Das muss ausdruecklich gewollt sein, und
    zwar mit einem echten Wahrheitswert. Ein zu schwacher Zugang zaehlt wie
    ein fehlender: eine Warnzeile im Protokoll uebersieht man.
    """
    server = config.server
    if server.token or server.basic_auth:
        return _zu_schwach(config)
    if server.allow_anonymous is True:
        return None
    return (
        "Kein Zugangsschutz eingerichtet -- der Dienst startet nicht.\n"
        "\n"
        "Ohne Token saehe jeder das Kamerabild, der den Port erreicht.\n"
        "\n"
        "Token erzeugen und eintragen:\n"
        "    docker run --rm ghcr.io/celestial0579/rtsp2jpeg:latest --token-erzeugen\n"
        "  danach als Umgebungsvariable TOKEN oder als 'token' in der\n"
        "  Konfigurationsdatei setzen.\n"
        "\n"
        "Nur wenn der Dienst wirklich offen sein soll -- etwa in einem\n"
        "abgeschotteten Netz -- laesst sich das ausdruecklich abschalten:\n"
        "    ALLOW_ANONYMOUS=1   bzw.   server.allow_anonymous: true"
    )


def warn_ueber_die_absicherung(config: Config) -> list[str]:
    """Sammelt Hinweise, die vor dem Betrieb im offenen Netz wichtig sind."""
    hinweise = []
    server = config.server

    if not server.token and not server.basic_auth and server.allow_anonymous is True:
        hinweise.append(
            "Der Dienst laeuft ohne Zugangsschutz (allow_anonymous). Jeder, "
            "der den Port erreicht, sieht das Kamerabild. Aus dem Internet "
            "darf er so nicht erreichbar sein."
        )
    for camera in config.cameras.values():
        # ffmpeg prueft das Zertifikat einer TLS-Quelle von sich aus nicht.
        if camera.url.startswith(("https://", "rtsps://")) \
                and "-tls_verify" not in camera.input_args:
            hinweise.append(
                f"Kamera {camera.name!r}: ffmpeg prueft das TLS-Zertifikat der "
                "Kamera nicht. Wer den Weg zur Kamera mitlesen kann, bekommt "
                "die Zugangsdaten und kann ein falsches Bild einspielen. Die "
                "Kamera nur ueber ein vertrautes Netz anbinden; bei https:// "
                "schaltet input_args die Pruefung ein: "
                "-tls_verify 1 -ca_file <CA-Datei>."
            )
    return hinweise


def serve_forever(config: Config, pool: GrabberPool) -> None:  # pragma: no cover
    server = make_server(config, pool)
    for hinweis in warn_ueber_die_absicherung(config):
        log.warning("%s", hinweis)
    log.info("Hoere auf http://%s:%d", config.server.host, config.server.port)
    for camera in config.cameras.values():
        mode = ("dauerhaft" if camera.idle_timeout <= 0
                else f"bei Bedarf, Leerlauf {camera.idle_timeout:g}s")
        log.info("  /cam/%s.jpg  <- %s  (%s)",
                 camera.name, camera.redacted_url, mode)
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        server.shutdown()
        server.server_close()


__all__ = ["Bremse", "Handler", "Protokollgrenze", "Server", "make_server", "serve_forever"]
