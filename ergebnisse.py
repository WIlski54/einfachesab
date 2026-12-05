"""Ergebnisse sichern – lesbare Ergebnisbögen für die Lehrkraft.

Am Stundenende erzeugt das Dashboard auf Knopfdruck:
  - je Schüler:in einen Ergebnisbogen (HTML, sieht aus wie das AB, Eingaben in „Handschrift“,
    Kommentare der Lehrkraft unter der Aufgabe),
  - eine Klassenübersicht (HTML, wer hat wo wie viel bearbeitet),
  - alle Antworten als Tabelle (CSV, öffnet in Excel/Numbers).
Alles entsteht nur im Arbeitsspeicher und wird entweder als ZIP heruntergeladen oder per WebDAV
in einen neuen Ordner auf IServ hochgeladen (danach geprüft: Dateien und Größen). Auf dem Server
wird nichts davon gespeichert.

Themenunabhängig: Die Feldreihenfolge entspricht static/js/ab.js (aN.fk = k-tes input/textarea der
Aufgabe N ohne „vorstellen“/„Hilfe“, aN.wj = j-tes Schalenmodell).
"""
import base64
import csv
import datetime
import html
import io
import json
import math
import mimetypes
import os
import posixpath
import re
import socket
import ssl
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from urllib.parse import quote, unquote, urlsplit

RADIEN = [50, 88, 124]
SCHALEN = ['K', 'L', 'M']
MAX_BILD = 600_000            # Bilder bis zu dieser Größe kommen eingebettet in die Ergebnisbögen

_SEKTION_RE = re.compile(r'<section\b[^>]*\bdata-aufgabe="(\d+)"[^>]*>.*?</section>', re.S)
_FELD_RE = re.compile(r'<textarea\b([^>]*)>.*?</textarea>|<input\b([^>]*)>|<div\b([^>]*\bdata-widget="bohr"[^>]*)>', re.S)
_STYLE_RE = re.compile(r'<style\b[^>]*>.*?</style>', re.S)
_IMG_SRC_RE = re.compile(r'(<img\b[^>]*?\bsrc=")(/static/[^"?#]+)(?:\?[^"]*)?(")')
_H2_RE = re.compile(r'<h2\b[^>]*>(.*?)</h2>', re.S)


def _attr(attrs, name):
    m = re.search(r'\b' + name + r'\s*=\s*"([^"]*)"', attrs or '')
    return html.unescape(m.group(1)) if m else None


def _hat(attrs, name):
    return re.search(r'(?:^|\s)' + name + r'(?:\s|=|$)', attrs or '') is not None


def _text(fragment):
    return re.sub(r'\s+', ' ', html.unescape(re.sub(r'<[^>]+>', ' ', fragment))).strip()


def bohr_punkte(wert):
    try:
        arr = json.loads(wert or '[]')
    except (ValueError, TypeError):
        return []
    if not isinstance(arr, list):
        return []
    aus = []
    for p in arr[:40]:
        if isinstance(p, dict) and isinstance(p.get('r'), int) and 0 <= p['r'] < len(RADIEN):
            try:
                w = float(p.get('w'))
            except (TypeError, ValueError):
                continue
            if math.isfinite(w):
                aus.append((p['r'], w))
    return aus


def bohr_text(wert):
    n = [0, 0, 0]
    for r, _ in bohr_punkte(wert):
        n[r] += 1
    return ' · '.join(f'{SCHALEN[i]} {n[i]}' for i in range(3)) + f' (zusammen {sum(n)})'


def lies_aufgaben(blatt_html):
    """Aufgaben aus dem gerenderten AB: Nummer, Titel, HTML und die Felder in ab.js-Reihenfolge."""
    aufgaben = []
    for m in _SEKTION_RE.finditer(blatt_html):
        nr, sek = m.group(1), m.group(0)
        h2 = _H2_RE.search(sek)
        titel = re.sub(r'^\s*\d+\s*', '', _text(h2.group(1))) if h2 else f'Aufgabe {nr}'
        felder, f, w = [], 0, 0
        for fm in _FELD_RE.finditer(sek):
            ta, inp, bohr = fm.group(1), fm.group(2), fm.group(3)
            if bohr is not None:
                w += 1
                kern = re.search(r'>\s*(\d+)\s*p', sek[fm.end():fm.end() + 1500])   # z. B. „17p⁺“ → 17 Elektronen
                felder.append({'id': f'a{nr}.w{w}', 'art': 'bohr', 'ziel': int(kern.group(1)) if kern else 1})
                continue
            attrs = ta if ta is not None else inp
            if _hat(attrs, 'data-vorstellen') or _hat(attrs, 'data-hilfe'):
                continue
            f += 1
            art = 'text' if ta is not None else ('checkbox' if (_attr(attrs, 'type') or 'text') == 'checkbox' else 'eingabe')
            felder.append({'id': f'a{nr}.f{f}', 'art': art})
        aufgaben.append({'nr': nr, 'titel': titel, 'html': sek, 'felder': felder})
    return aufgaben


def _fuelle(sek_html, nr, werte):
    """Eingabefelder einer Aufgabe durch die (escapten) Antworten ersetzen."""
    zaehler = {'f': 0, 'w': 0}
    bohr_werte = []

    def ersetze(fm):
        ta, inp, bohr = fm.group(1), fm.group(2), fm.group(3)
        if bohr is not None:
            zaehler['w'] += 1
            bohr_werte.append(werte.get(f"a{nr}.w{zaehler['w']}", ''))
            return fm.group(0)
        attrs = ta if ta is not None else inp
        if _hat(attrs, 'data-vorstellen') or _hat(attrs, 'data-hilfe'):
            return fm.group(0)
        zaehler['f'] += 1
        wert = werte.get(f"a{nr}.f{zaehler['f']}", '')
        klassen = html.escape(_attr(attrs, 'class') or '')
        if ta is not None:
            inhalt = html.escape(wert) if wert.strip() else '&nbsp;'
            return f'<div class="{klassen} wert frei{"" if wert.strip() else " leer"}">{inhalt}</div>'
        if (_attr(attrs, 'type') or 'text') == 'checkbox':
            an = wert == 'true'
            return f'<span class="kreuz{" an" if an else ""}" aria-label="{"angekreuzt" if an else "leer"}">{"✕" if an else ""}</span>'
        inhalt = html.escape(wert) if wert.strip() else '&nbsp;'
        return f'<span class="{klassen} wert{"" if wert.strip() else " leer"}">{inhalt}</span>'

    sek_html = _FELD_RE.sub(ersetze, sek_html)

    teile = iter(bohr_werte)

    def kreise(_m):
        punkte = bohr_punkte(next(teile, ''))
        k = ''.join(
            f'<circle class="e" r="7" cx="{150 + RADIEN[r] * math.cos(w):.1f}" cy="{150 + RADIEN[r] * math.sin(w):.1f}"/>'
            for r, w in punkte)
        return f'<g class="elektronen">{k}</g>'

    sek_html = re.sub(r'<g class="elektronen">\s*</g>', kreise, sek_html)
    teile2 = iter(bohr_werte)
    sek_html = re.sub(r'<strong class="zaehler">[^<]*</strong>',
                      lambda _m: f'<strong class="zaehler">{html.escape(bohr_text(next(teile2, "")))}</strong>', sek_html)
    return sek_html


def _bilder_einbetten(fragment, static_dir):
    def ersetze(m):
        rel = m.group(2)[len('/static/'):]
        pfad = os.path.normpath(os.path.join(static_dir, rel))
        if not pfad.startswith(os.path.normpath(static_dir)) or not os.path.isfile(pfad) \
                or os.path.getsize(pfad) > MAX_BILD:
            return m.group(1) + '' + m.group(3)
        typ = mimetypes.guess_type(pfad)[0] or ('image/webp' if pfad.endswith('.webp') else 'application/octet-stream')
        with open(pfad, 'rb') as f:
            daten = base64.b64encode(f.read()).decode('ascii')
        return f'{m.group(1)}data:{typ};base64,{daten}{m.group(3)}'
    return _IMG_SRC_RE.sub(ersetze, fragment)


ERGEBNIS_CSS = """
body{background:#fff}
.blatt{box-shadow:none;margin:0 auto}
.aufgabe{grid-template-columns:1fr!important}
.rand,.ki-box,.lehrer-ebene,.bohr-reset,.aufgabe button,.vorstellen-aktionen,.hilfe-aktionen{display:none!important}
.wert{display:inline-block;min-width:3em;white-space:pre-wrap;word-break:break-word}
.wert.leer{color:#94a3b8}
.wert.luecke,.wert.kurz{width:auto!important;min-width:64px;white-space:nowrap}
.wert.luecke{min-width:110px}
.wert.frei{display:block;min-height:48px;padding:6px 8px;border:1.5px dotted var(--linie,#cbd5e1);border-radius:6px;line-height:1.45}
table.ab td .wert{display:block}
.kreuz{display:inline-grid;place-items:center;width:22px;height:22px;border:2px solid #64748b;border-radius:4px;
  font:bold 16px/1 system-ui,sans-serif;color:#1d4ed8;vertical-align:middle}
.lk-notiz{margin:8px 0 0;padding:8px 10px;border-left:4px solid #0d9488;background:#f0fdfa;border-radius:6px;font-size:14px}
.stand{font-size:12px;color:#64748b;margin:-14px 0 18px}
@media print{.aufgabe{break-inside:avoid}}
"""


def _seite(titel, css, koerper):
    return ('<!DOCTYPE html><html lang="de"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            f'<title>{html.escape(titel)}</title><style>{css}</style></head>'
            f'<body class="lehrer-ansicht ergebnis">{koerper}</body></html>')


def _zeit(iso):
    try:
        return datetime.datetime.fromisoformat(iso).strftime('%d.%m.%Y, %H:%M Uhr')
    except (TypeError, ValueError):
        return ''


def _gefuellt(feld, wert):
    if feld['art'] == 'checkbox':
        return wert == 'true'
    if feld['art'] == 'bohr':
        return len(bohr_punkte(wert)) / max(1, feld.get('ziel', 1))
    return bool((wert or '').strip())


def dateiname(text, endung):
    t = re.sub(r'[^0-9A-Za-zÄÖÜäöüß_-]+', '_', (text or '').strip()).strip('_') or 'ohne_Name'
    return t[:50] + endung


def baue_dateien(meta, blatt_html, personen, ab_css, static_dir, jetzt):
    """personen: Liste von Dicts {pseudonym, klasse, last_active, werte{feld: wert}, kommentare[{aufgabe, text}]}.
    Gibt ein Dict Dateiname -> Bytes zurück (Reihenfolge: Übersicht, CSV, Bögen)."""
    aufgaben = lies_aufgaben(blatt_html)
    stile = ''.join(_bilder_einbetten(s, static_dir) for s in _STYLE_RE.findall(blatt_html))
    css = ab_css + ERGEBNIS_CSS
    kopf_titel = f"{meta.get('titel', '')}"
    stand = jetzt.strftime('%d.%m.%Y, %H:%M Uhr')

    namen, boegen = set(), []
    for p in sorted(personen, key=lambda x: (x['pseudonym'] or '').lower()):
        name = dateiname(f"{p['pseudonym']}_{p.get('klasse') or ''}".rstrip('_'), '.html')
        n = 2
        while name.lower() in namen:
            name = dateiname(f"{p['pseudonym']}_{p.get('klasse') or ''}_{n}", '.html')
            n += 1
        namen.add(name.lower())
        boegen.append((name, p))

    # ── Klassenübersicht ──
    mit_klasse = any(p.get('klasse') for _n, p in boegen)        # die Vorlage fragt die Klasse nicht ab
    zeilen = []
    for name, p in boegen:
        zellen = []
        for a in aufgaben:
            gesamt = [f for f in a['felder'] if f['art'] != 'checkbox']
            kreuze = [f for f in a['felder'] if f['art'] == 'checkbox']
            teile_g = [min(1.0, float(_gefuellt(f, p['werte'].get(f['id'], '')))) for f in gesamt]
            n_g = sum(teile_g)
            n_k = sum(_gefuellt(f, p['werte'].get(f['id'], '')) for f in kreuze)
            if gesamt:
                cls = 'voll' if n_g >= len(gesamt) - 1e-9 else ('teil' if n_g or n_k else 'leer')
                txt = f'{sum(1 for t in teile_g if t >= 1 - 1e-9)}/{len(gesamt)}' + (f' · ✕{n_k}' if kreuze else '')
            else:
                cls = 'voll' if n_k else 'leer'
                txt = f'✕ {n_k}' if n_k else '–'
            zellen.append(f'<td class="{cls}">{html.escape(txt)}</td>')
        zeilen.append(f'<tr><th><a href="{quote(name)}">{html.escape(p["pseudonym"])}</a></th>'
                      + (f'<td class="kl">{html.escape(p.get("klasse") or "")}</td>' if mit_klasse else '') + f'{"".join(zellen)}'
                      f'<td class="kl">{html.escape(_zeit(p.get("last_active")))}</td></tr>')
    kopfzellen = ''.join(f'<th title="{html.escape(a["titel"])}">{a["nr"]}<small>{html.escape(a["titel"][:30])}</small></th>'
                         for a in aufgaben)
    ueb_css = """body{font:15px/1.4 system-ui,-apple-system,"Segoe UI",sans-serif;color:#1e293b;margin:24px}
h1{margin:0 0 4px;font-size:22px}p{margin:0 0 16px;color:#475569}
table{border-collapse:collapse;width:100%}th,td{border:1px solid #e2e8f0;padding:7px 8px;text-align:center}
thead th{background:#f1f5f9;font-size:13px;vertical-align:bottom}thead th small{display:block;font-weight:400;color:#64748b}
tbody th{text-align:left}tbody th a{color:#1e3a5f}td.kl{font-size:13px;color:#475569;white-space:nowrap}
td.voll{background:#dcfce7;color:#166534;font-weight:600}td.teil{background:#fef9c3;color:#854d0e}td.leer{color:#94a3b8}
.legende{margin-top:12px;font-size:13px;color:#64748b}"""
    uebersicht = _seite(
        f'Übersicht – {kopf_titel}', ueb_css,
        f'<h1>{html.escape(kopf_titel)} – Klassenübersicht</h1>'
        f'<p>{html.escape(meta.get("schule", ""))} · {html.escape(meta.get("fach", ""))} · {html.escape(meta.get("klasse", ""))}'
        f' · gesichert am {stand} · {len(boegen)} Schüler:innen</p>'
        f'<table><thead><tr><th>Pseudonym</th>{"<th>Klasse</th>" if mit_klasse else ""}{kopfzellen}<th>zuletzt aktiv</th></tr></thead>'
        f'<tbody>{"".join(zeilen) or "<tr><td colspan=99>Niemand angemeldet.</td></tr>"}</tbody></table>'
        '<p class="legende">Zahl = ausgefüllte Felder / alle Felder der Aufgabe (Schalenmodell: fertig bei so vielen Elektronen wie Protonen) · ✕ = gesetzte Kreuze · '
        'grün = alles ausgefüllt · gelb = angefangen. Der Name führt zum Ergebnisbogen (Datei im selben Ordner).</p>')

    # ── CSV (Semikolon + BOM, damit Excel Umlaute richtig zeigt) ──
    puffer = io.StringIO()
    w = csv.writer(puffer, delimiter=';', lineterminator='\r\n')
    w.writerow(['Pseudonym', 'Klasse', 'Aufgabe', 'Titel', 'Feld', 'Antwort'])
    for _name, p in boegen:
        for a in aufgaben:
            for f in a['felder']:
                wert = p['werte'].get(f['id'], '')
                if f['art'] == 'checkbox':
                    wert = 'x' if wert == 'true' else ''
                elif f['art'] == 'bohr':
                    wert = bohr_text(wert) if bohr_punkte(wert) else ''
                w.writerow([p['pseudonym'], p.get('klasse') or '', a['nr'], a['titel'], f['id'], wert])

    dateien = {'00_Uebersicht.html': uebersicht.encode('utf-8'),
               'Antworten.csv': ('﻿' + puffer.getvalue()).encode('utf-8')}

    # ── Ergebnisbögen ──
    for name, p in boegen:
        teile = []
        for a in aufgaben:
            sek = _fuelle(a['html'], a['nr'], p['werte'])
            notizen = ''.join(f'<div class="lk-notiz">💬 Kommentar der Lehrkraft: {html.escape(k["text"])}</div>'
                              for k in p.get('kommentare', []) if str(k.get('aufgabe')) == a['nr'] and k.get('text'))
            if notizen:
                sek = sek[:-len('</section>')] + f'<div class="lk-notizen-export" style="grid-column:1/-1">{notizen}</div></section>'
            teile.append(_bilder_einbetten(sek, static_dir))
        koerper = (
            '<main class="blatt"><header class="kopf"><div>'
            f'<div class="schule">{html.escape(meta.get("schule", ""))}</div><h1>{html.escape(kopf_titel)}</h1>'
            f'<div class="fach">{html.escape(meta.get("fach", ""))} · {html.escape(meta.get("klasse", ""))} · Ergebnis</div>'
            '</div></header>'
            f'<div class="personalien"><div class="pers">Name: <span class="schrift">{html.escape(p["pseudonym"])}</span></div>'
            + (f'<div class="pers">Klasse: <span class="schrift">{html.escape(p["klasse"])}</span></div>' if p.get('klasse') else '') +
            f'<div class="pers">Datum: <span class="schrift">{jetzt.strftime("%d.%m.%Y")}</span></div></div>'
            f'<p class="stand">Stand: {stand} · zuletzt aktiv: {html.escape(_zeit(p.get("last_active")))}</p>'
            + ''.join(teile) + '</main>')
        dateien[name] = _seite(f'{p["pseudonym"]} – {kopf_titel}', css + stile, koerper).encode('utf-8')
    return dateien


def als_zip(dateien):
    puffer = io.BytesIO()
    with zipfile.ZipFile(puffer, 'w', zipfile.ZIP_DEFLATED) as z:
        for name, daten in dateien.items():
            z.writestr(name, daten)
    return puffer.getvalue()


# ── IServ (WebDAV) ──────────────────────────────────────────────────────────
class IServFehler(Exception):
    pass


def pruefe_url(url):
    url = (url or '').strip()
    t = urlsplit(url)
    lokal = t.hostname in ('localhost', '127.0.0.1')          # nur für Tests mit einem lokalen WebDAV
    if t.scheme != 'https' and not (t.scheme == 'http' and lokal):
        raise IServFehler('Die IServ-Adresse muss mit https:// beginnen.')
    if not t.hostname:
        raise IServFehler('In der IServ-Adresse fehlt der Servername.')
    if t.username or t.password or t.query or t.fragment:
        raise IServFehler('Die IServ-Adresse darf keine Zugangsdaten, ? oder # enthalten.')
    return url.rstrip('/')


def pruefe_pfad(pfad):
    roh = (pfad or '').strip().replace('\\', '/')
    teile = [x for x in roh.split('/') if x]
    if not teile or any(x in ('.', '..') or '\0' in x or '?' in x or '#' in x for x in teile):
        raise IServFehler('Der Zielordner ist ungültig (z. B. Files/Ergebnisse_AB).')
    return posixpath.join(*teile)


FEHLER = {
    401: 'IServ hat Benutzername oder Passwort abgelehnt (401).',
    403: 'Keine Berechtigung für diesen Ordner (403).',
    404: 'Ordner auf IServ nicht gefunden (404) – stimmt der Zielordner (z. B. Files/…)?',
    405: 'Diese Aktion erlaubt IServ hier nicht (405).',
    409: 'Der übergeordnete Ordner existiert nicht (409).',
    412: 'Die Datei gibt es auf IServ schon (412).',
    423: 'Die Datei ist auf IServ gesperrt (423).',
    507: 'Kein Speicherplatz mehr auf IServ (507).',
}


def fehlertext(status):
    if status in (301, 302, 307, 308):
        return 'IServ leitet um – stimmt die Adresse? Sie endet meist auf /webdav.'
    return FEHLER.get(status, f'IServ hat mit HTTP {status} geantwortet.')


_PROPFIND = (b'<?xml version="1.0" encoding="utf-8"?><d:propfind xmlns:d="DAV:"><d:prop>'
             b'<d:getcontentlength/><d:resourcetype/></d:prop></d:propfind>')


class IServ:
    def __init__(self, url, benutzer, passwort, pfad, timeout=25):
        self.url = pruefe_url(url)
        self.pfad = pruefe_pfad(pfad)
        if not benutzer or not passwort:
            raise IServFehler('Benutzername oder Passwort fehlt.')
        self.auth = 'Basic ' + base64.b64encode(f'{benutzer}:{passwort}'.encode('utf-8')).decode('ascii')
        self.timeout = timeout

    def _adresse(self, *teile):
        segmente = self.pfad.split('/') + [t for t in teile if t]
        return self.url + '/' + '/'.join(quote(s, safe='') for s in segmente)

    def _anfrage(self, methode, adresse, daten=None, kopf=None):
        h = {'Authorization': self.auth, 'User-Agent': 'einfaches-ab'}
        h.update(kopf or {})
        req = urllib.request.Request(adresse, data=daten, headers=h, method=methode)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()
        except urllib.error.URLError as e:
            if isinstance(e.reason, ssl.SSLError):
                raise IServFehler('Das Zertifikat von IServ konnte nicht geprüft werden.') from e
            if isinstance(e.reason, (socket.timeout, TimeoutError)):
                raise IServFehler('IServ antwortet nicht (Zeitüberschreitung).') from e
            raise IServFehler('Keine Verbindung zu IServ – stimmt die Adresse?') from e
        except (socket.timeout, TimeoutError) as e:
            raise IServFehler('IServ antwortet nicht (Zeitüberschreitung).') from e

    def _propfind(self, adresse, tiefe):
        return self._anfrage('PROPFIND', adresse, _PROPFIND,
                             {'Depth': str(tiefe), 'Content-Type': 'application/xml; charset=utf-8'})

    def test(self):
        """Zugang und Zielordner prüfen. Fehlt nur der letzte Ordner, ist das in Ordnung (wird angelegt)."""
        status, _ = self._propfind(self._adresse(), 0)
        if status in (200, 207):
            return {'ok': True, 'ordner_da': True}
        if status == 404 and '/' in self.pfad:
            eltern = self.url + '/' + '/'.join(quote(s, safe='') for s in self.pfad.split('/')[:-1])
            s2, _ = self._propfind(eltern, 0)
            if s2 in (200, 207):
                return {'ok': True, 'ordner_da': False}
            raise IServFehler(fehlertext(s2))
        raise IServFehler(fehlertext(status))

    def _liste(self, adresse):
        status, body = self._propfind(adresse, 1)
        if status not in (200, 207):
            raise IServFehler(fehlertext(status))
        try:
            root = ET.fromstring(body)
        except ET.ParseError as e:
            raise IServFehler('Die Antwort von IServ war nicht lesbar.') from e
        ns = {'d': 'DAV:'}
        aus = {}
        for r in root.findall('d:response', ns):
            href = (r.findtext('d:href', default='', namespaces=ns) or '').rstrip('/')
            if r.find('.//d:resourcetype/d:collection', ns) is not None:
                continue
            try:
                groesse = int(r.findtext('.//d:getcontentlength', default='0', namespaces=ns) or 0)
            except ValueError:
                groesse = -1
            aus[unquote(href.rsplit('/', 1)[-1])] = groesse
        return aus

    def hochladen(self, ordnername, dateien):
        """Neuen Unterordner anlegen, alle Dateien hineinladen und danach Namen + Größen prüfen."""
        if self.test()['ordner_da'] is False:
            status, _ = self._anfrage('MKCOL', self._adresse())
            if status not in (201, 405):
                raise IServFehler(fehlertext(status))
        name = ordnername
        for n in range(2, 30):
            status, _ = self._anfrage('MKCOL', self._adresse(name))
            if status == 201:
                break
            if status != 405:                     # 405 = gibt es schon → anderer Name
                raise IServFehler(fehlertext(status))
            name = f'{ordnername}_{n}'
        else:
            raise IServFehler('Es konnte kein neuer Ordner angelegt werden.')
        for dname, daten in dateien.items():
            typ = 'text/csv; charset=utf-8' if dname.endswith('.csv') else 'text/html; charset=utf-8'
            status, _ = self._anfrage('PUT', self._adresse(name, dname), daten,
                                      {'Content-Type': typ, 'If-None-Match': '*'})
            if status not in (200, 201, 204):
                raise IServFehler(f'„{dname}“: ' + fehlertext(status))
        liste = self._liste(self._adresse(name) + '/')
        fehlen = [d for d, b in dateien.items() if liste.get(d) not in (len(b),)]
        if fehlen:
            raise IServFehler(f'Prüfung fehlgeschlagen: {len(fehlen)} Datei(en) fehlen oder sind unvollständig '
                              f'(z. B. {fehlen[0]}). Bitte zusätzlich als ZIP herunterladen.')
        return {'ordner': f'{self.pfad}/{name}', 'dateien': len(dateien),
                'bytes': sum(len(b) for b in dateien.values())}
