"""Ergebnisse sichern – je Schüler:in genau eine PDF für die Lehrkraft.

Am Stundenende erzeugt das Dashboard auf Knopfdruck je Schüler:in eine PDF:
  - Kopf mit Pseudonym, Datum und einer Übersicht aller Aufgaben (wie viel ausgefüllt, Kommentar ja/nein),
  - danach jede bearbeitete Aufgabe mit Aufgabentext und den Antworten (blau eingesetzt, wie im AB),
    Tabellen, Ankreuzfeldern, Schalenmodell, Bildern und den Kommentaren der Lehrkraft.
    Unbearbeitete Aufgaben stehen nur als Zeile „nicht bearbeitet“ darin.
Alles entsteht nur im Arbeitsspeicher und wird entweder als ZIP heruntergeladen oder per WebDAV
in einen neuen Ordner auf IServ hochgeladen (danach geprüft: Dateien und Größen). Auf dem Server
wird nichts davon gespeichert.

Themenunabhängig: Die Aufgaben werden aus dem gerenderten AB gelesen. Die Feldreihenfolge entspricht
static/js/ab.js (aN.fk = k-tes input/textarea der Aufgabe N ohne „vorstellen“/„Hilfe“, aN.wj = j-tes Schalenmodell).
Schrift: DejaVu Sans (fonts/, freie Lizenz) – kann Indizes und Ladungen wie H₂O, Na⁺, SO₄²⁻.
"""
import base64
import datetime
import html
import io
import json
import math
import os
import posixpath
import re
import socket
import ssl
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from html.parser import HTMLParser
from urllib.parse import quote, unquote, urlsplit

RADIEN = [50, 88, 124]
SCHALEN = ['K', 'L', 'M']
MAX_BILD = 2_000_000          # größere Bilddateien kommen nicht in die PDF
BILD_PX = 900                 # Bilder werden für die PDF auf diese Kantenlänge verkleinert (JPEG)

_SEKTION_RE = re.compile(r'<section\b[^>]*\bdata-aufgabe="(\d+)"[^>]*>.*?</section>', re.S)
_FONT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'fonts')


# ── Hilfen ──────────────────────────────────────────────────────────────────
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


# ── AB lesen: kleiner HTML-Baum ─────────────────────────────────────────────
_LEER = {'input', 'img', 'br', 'hr', 'meta', 'link', 'source', 'wbr', 'col', 'area', 'base', 'embed', 'param', 'track'}


class _K:
    __slots__ = ('tag', 'attrs', 'kinder', 'feld')

    def __init__(self, tag, attrs):
        self.tag, self.attrs, self.kinder, self.feld = tag, attrs, [], None

    def klassen(self):
        return set((self.attrs.get('class') or '').split())

    def elemente(self):
        return [k for k in self.kinder if isinstance(k, _K)]

    def alle(self):
        for k in self.kinder:
            if isinstance(k, _K):
                yield k
                yield from k.alle()

    def text(self):
        return ''.join(k if isinstance(k, str) else k.text() for k in self.kinder)


class _Baum(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.wurzel = _K('#', {})
        self.stapel = [self.wurzel]

    def handle_starttag(self, tag, attrs):
        k = _K(tag, {a: (v if v is not None else '') for a, v in attrs})
        self.stapel[-1].kinder.append(k)
        if tag not in _LEER:
            self.stapel.append(k)

    def handle_startendtag(self, tag, attrs):
        self.stapel[-1].kinder.append(_K(tag, {a: (v if v is not None else '') for a, v in attrs}))

    def handle_endtag(self, tag):
        for i in range(len(self.stapel) - 1, 0, -1):
            if self.stapel[i].tag == tag:
                del self.stapel[i:]
                break

    def handle_data(self, d):
        self.stapel[-1].kinder.append(d)


def _baum(fragment):
    b = _Baum()
    b.feed(fragment)
    b.close()
    return b.wurzel


def lies_aufgaben(blatt_html):
    """Aufgaben aus dem gerenderten AB: Nummer, Titel, Baum und die Felder in ab.js-Reihenfolge."""
    aufgaben = []
    for m in _SEKTION_RE.finditer(blatt_html):
        nr = m.group(1)
        wurzel = _baum(m.group(0))
        h2 = next((k for k in wurzel.alle() if k.tag == 'h2'), None)
        titel = re.sub(r'^\s*\d+\s*', '', re.sub(r'\s+', ' ', h2.text()).strip()) if h2 else f'Aufgabe {nr}'
        felder, f, w = [], 0, 0
        for k in wurzel.alle():
            if k.tag == 'div' and k.attrs.get('data-widget') == 'bohr':
                w += 1
                kern = re.search(r'(\d+)\s*p', k.text())                 # z. B. „17p⁺“ → 17 Elektronen
                k.feld = f'a{nr}.w{w}'
                felder.append({'id': k.feld, 'art': 'bohr', 'ziel': int(kern.group(1)) if kern else 1})
            elif k.tag in ('input', 'textarea'):
                if 'data-vorstellen' in k.attrs or 'data-hilfe' in k.attrs:
                    continue
                f += 1
                k.feld = f'a{nr}.f{f}'
                art = 'text' if k.tag == 'textarea' else (
                    'checkbox' if (k.attrs.get('type') or 'text').lower() in ('checkbox', 'radio') else 'eingabe')
                felder.append({'id': k.feld, 'art': art})
        aufgaben.append({'nr': nr, 'titel': titel or f'Aufgabe {nr}', 'baum': wurzel, 'felder': felder})
    return aufgaben


def stand_der_aufgabe(a, werte):
    """('voll' | 'teil' | 'leer', Text wie „3/5 · ✕2“)."""
    gesamt = [f for f in a['felder'] if f['art'] != 'checkbox']
    kreuze = [f for f in a['felder'] if f['art'] == 'checkbox']
    teile_g = [min(1.0, float(_gefuellt(f, werte.get(f['id'], '')))) for f in gesamt]
    n_g = sum(teile_g)
    n_k = sum(_gefuellt(f, werte.get(f['id'], '')) for f in kreuze)
    if gesamt:
        cls = 'voll' if n_g >= len(gesamt) - 1e-9 else ('teil' if n_g or n_k else 'leer')
        txt = f'{sum(1 for t in teile_g if t >= 1 - 1e-9)}/{len(gesamt)} Felder' + (f' · ✕ {n_k}' if kreuze else '')
    else:
        cls = 'voll' if n_k else 'leer'
        txt = f'✕ {n_k} Kreuze' if n_k else ''
    if cls == 'leer':
        txt = 'nicht bearbeitet'
    return cls, txt


# ── PDF ─────────────────────────────────────────────────────────────────────
BLAU = '#1d4ed8'
GRAU = '#64748b'
HELLGRAU = '#94a3b8'
LINIE = '#cbd5e1'
TUERKIS = '#0f766e'
_WEG_TAGS = {'script', 'style', 'button', 'video', 'audio', 'iframe', 'canvas', 'template', 'noscript', 'select',
             'object', 'dialog', 'svg', 'h2'}
_WEG_KLASSEN = {'rand', 'ki-box', 'lehrer-ebene', 'lehrer-notizen', 'bohr-reset', 'bohr-tools', 'vorstellen-aktionen',
                'hilfe-aktionen', 'nr'}
_INLINE = {'span', 'strong', 'b', 'em', 'i', 'u', 'sub', 'sup', 'small', 'a', 'label', 'abbr', 'code', 'mark',
           'input', 'br', 'q', 's', 'cite', 'time', 'var', 'kbd', 'data', 'font', 'big'}
_schriften = {}


def _schriften_laden():
    if _schriften:
        return _schriften
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.lib.fonts import addMapping
    for name, datei in (('DV', 'DejaVuSans.ttf'), ('DV-B', 'DejaVuSans-Bold.ttf'),
                        ('DV-I', 'DejaVuSans-Oblique.ttf'), ('DV-BI', 'DejaVuSans-BoldOblique.ttf')):
        if name not in pdfmetrics.getRegisteredFontNames():
            pdfmetrics.registerFont(TTFont(name, os.path.join(_FONT_DIR, datei)))
    for b, i, n in ((0, 0, 'DV'), (1, 0, 'DV-B'), (0, 1, 'DV-I'), (1, 1, 'DV-BI')):
        addMapping('DV', b, i, n)
    _schriften['zeichen'] = set(pdfmetrics.getFont('DV').face.charToGlyph)
    return _schriften


class _Pdf:
    """Baut die PDF für eine Person. Bilder werden über alle Personen hinweg zwischengespeichert."""

    def __init__(self, static_dir, bildcache):
        from reportlab.lib.styles import ParagraphStyle
        from reportlab.lib.enums import TA_CENTER
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.units import mm
        self.zeichen = _schriften_laden()['zeichen']
        self.static_dir = static_dir
        self.bilder = bildcache
        self.mm = mm
        self.seite = A4
        self.breite = A4[0] - 36 * mm
        g = dict(fontName='DV', fontSize=10.5, leading=14.5, textColor='#1e293b', spaceAfter=5, splitLongWords=1)
        self.st = {
            'p': ParagraphStyle('p', **g),
            'luecke': ParagraphStyle('luecke', **dict(g, leading=19)),
            'klein': ParagraphStyle('klein', **dict(g, fontSize=8.5, leading=11, textColor=GRAU)),
            'hinweis': ParagraphStyle('hinweis', **dict(g, fontSize=9.5, leading=13, textColor='#475569')),
            'zelle': ParagraphStyle('zelle', **dict(g, fontSize=9.5, leading=12.5, spaceAfter=0)),
            'zelle_m': ParagraphStyle('zelle_m', **dict(g, fontSize=9.5, leading=12.5, spaceAfter=0, alignment=TA_CENTER)),
            'kopfzelle': ParagraphStyle('kopfzelle', **dict(g, fontName='DV-B', fontSize=9, leading=11.5, spaceAfter=0)),
            'unterschrift': ParagraphStyle('unterschrift', **dict(g, fontSize=8.5, leading=11, alignment=TA_CENTER,
                                                                  textColor='#475569', spaceAfter=0)),
            'h': ParagraphStyle('h', **dict(g, fontName='DV-B', fontSize=13, leading=17, spaceBefore=10, spaceAfter=6)),
            'h3': ParagraphStyle('h3', **dict(g, fontName='DV-B', fontSize=11, leading=14.5, spaceBefore=4)),
            'titel': ParagraphStyle('titel', **dict(g, fontName='DV-B', fontSize=19, leading=23, spaceAfter=2)),
            'antwort': ParagraphStyle('antwort', **dict(g, fontName='DV-I', textColor=BLAU, spaceAfter=0)),
        }

    # Text für reportlab: nur Zeichen, die die Schrift hat (Emojis fallen weg), Sonderzeichen escapen
    def t(self, s):
        s = ''.join(c for c in s.replace('­', '') if ord(c) in self.zeichen or c in '\n\t')
        return html.escape(s, quote=False)

    # ── inline ──
    def antwort(self, k, werte, ort):
        wert = werte.get(k.feld, '') if k.feld else ''
        if k.tag == 'textarea':
            return self.antwort_box_text(wert)
        if (k.attrs.get('type') or 'text').lower() in ('checkbox', 'radio'):
            return f'<font name="DV-B" color="{BLAU}" size="12">☒</font>' if wert == 'true' \
                else f'<font color="{GRAU}" size="12">☐</font>'
        if wert.strip():
            return f'<u><font name="DV-I" color="{BLAU}"> {self.t(wert.strip())} </font></u>'
        n = 6 if ort == 'zelle' or 'kurz' in k.klassen() else 10
        return f'<font color="{HELLGRAU}">{"_" * n}</font>'

    def antwort_box_text(self, wert):
        if not wert.strip():
            return f'<font color="{HELLGRAU}">(leer)</font>'
        return f'<font name="DV-I" color="{BLAU}">' + self.t(wert.strip()).replace('\n', '<br/>') + '</font>'

    def weg(self, k):
        return (k.tag in _WEG_TAGS or (k.klassen() & _WEG_KLASSEN) or 'hidden' in k.attrs
                or k.attrs.get('aria-hidden') == 'true' or 'display:none' in (k.attrs.get('style') or '').replace(' ', '')
                or 'data-vorstellen' in k.attrs or 'data-hilfe' in k.attrs)

    def inline(self, k, werte, ort):
        if isinstance(k, str):
            return self.t(k)
        if self.weg(k):
            return ''
        if k.tag in ('input', 'textarea'):
            return self.antwort(k, werte, ort)
        if k.tag == 'br':
            return '<br/>'
        if k.tag == 'img':
            return ''
        innen = ''.join(self.inline(c, werte, ort) for c in k.kinder)
        if k.tag in ('strong', 'b'):
            return f'<b>{innen}</b>'
        if k.tag in ('em', 'i', 'cite', 'var'):
            return f'<i>{innen}</i>'
        if k.tag == 'u':
            return f'<u>{innen}</u>'
        if k.tag == 'sub':
            return f'<sub>{innen}</sub>'
        if k.tag == 'sup':
            return f'<super>{innen}</super>'
        if k.tag == 'small':
            return f' <font size="8.5" color="{GRAU}">{innen}</font>'
        return innen

    # ── Blöcke ──
    def bloecke(self, knoten, werte, out, stil='p', ort='text'):
        puffer = []

        def leeren():
            txt = ''.join(puffer).strip()
            puffer.clear()
            if re.sub(r'<[^>]+>|\s| ', '', txt) or '<font' in txt:
                self.absatz(txt, stil, out)

        for k in knoten.kinder:
            if isinstance(k, str):
                puffer.append(self.t(k))
            elif self.weg(k):
                continue
            elif k.tag in _INLINE:
                puffer.append(self.inline(k, werte, ort))
            else:
                leeren()
                self.block(k, werte, out, stil, ort)
        leeren()

    def absatz(self, txt, stil, out):
        from reportlab.platypus import Paragraph
        try:
            out.append(Paragraph(txt, self.st[stil]))
        except ValueError:                                     # sollte nicht vorkommen – dann eben ohne Auszeichnung
            out.append(Paragraph(self.t(re.sub(r'<[^>]+>', ' ', txt)), self.st[stil]))

    def block(self, k, werte, out, stil, ort):
        from reportlab.platypus import Spacer
        from reportlab.platypus.flowables import HRFlowable
        kl = k.klassen()
        tag = k.tag
        if tag in ('h1', 'h3', 'h4', 'h5', 'h6'):
            self.absatz(f'<b>{"".join(self.inline(c, werte, ort) for c in k.kinder)}</b>', 'h3', out)
        elif tag == 'textarea':
            out.append(self.textbox(werte.get(k.feld, '') if k.feld else ''))
        elif tag == 'div' and k.attrs.get('data-widget') == 'bohr':
            out.extend(self.bohr(k, werte))
        elif tag == 'div' and 'wortbank' in kl:
            woerter = [re.sub(r'\s+', ' ', c.text()).strip() for c in k.elemente()]
            woerter = [w for w in woerter if w] or [re.sub(r'\s+', ' ', k.text()).strip()]
            out.append(self.kasten(f'<font color="{GRAU}">Wortspeicher:</font> ' + ' · '.join(self.t(w) for w in woerter),
                                   '#f8fafc', LINIE))
        elif tag == 'table':
            tab = self.tabelle(k, werte)
            if tab is not None:
                out.append(tab)
                out.append(Spacer(1, 6))
        elif tag == 'figure':
            out.extend(self.figur(k, self.breite * 0.5, 130))
            out.append(Spacer(1, 6))
        elif tag == 'img':
            bild = self.bild(k.attrs.get('src', ''), self.breite * 0.5, 130)
            if bild is not None:
                out.append(bild)
        elif tag == 'div' and k.elemente() and all(c.tag == 'figure' for c in k.elemente()):
            out.append(self.figurreihe(k.elemente()))
        elif tag in ('ul', 'ol'):
            for i, li in enumerate((c for c in k.elemente() if c.tag == 'li'), 1):
                txt = ''.join(self.inline(c, werte, ort) for c in li.kinder if not isinstance(c, _K) or c.tag != 'ul')
                self.absatz(f'{i}. {txt}' if tag == 'ol' else f'• {txt}', stil, out)
        elif tag == 'hr':
            out.append(HRFlowable(width='100%', thickness=0.5, color=LINIE, spaceBefore=4, spaceAfter=4))
        elif tag == 'p':
            s = 'luecke' if 'lueckentext' in kl else ('hinweis' if kl & {'hinweis', 'satzhilfe', 'tipp'} else stil)
            self.bloecke(k, werte, out, s, ort)
        else:                                                   # div, section, figcaption, … : einfach hinein
            self.bloecke(k, werte, out, stil, ort)

    def kasten(self, txt, hinter, rand, links=None):
        from reportlab.platypus import Paragraph, Table, TableStyle
        t = Table([[Paragraph(txt, self.st['zelle'])]], colWidths=[self.breite])
        stil = [('BACKGROUND', (0, 0), (-1, -1), hinter), ('LEFTPADDING', (0, 0), (-1, -1), 8),
                ('RIGHTPADDING', (0, 0), (-1, -1), 8), ('TOPPADDING', (0, 0), (-1, -1), 5),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 6)]
        stil.append(('LINEBEFORE', (0, 0), (0, -1), 3, links) if links else ('BOX', (0, 0), (-1, -1), 0.6, rand))
        t.setStyle(TableStyle(stil))
        t.spaceAfter = 6
        return t

    def textbox(self, wert):
        from reportlab.platypus import Paragraph, Table, TableStyle
        t = Table([[Paragraph(self.antwort_box_text(wert), self.st['zelle'])]], colWidths=[self.breite],
                  rowHeights=None if wert.strip() else [34])
        t.setStyle(TableStyle([('BOX', (0, 0), (-1, -1), 0.8, LINIE), ('LEFTPADDING', (0, 0), (-1, -1), 8),
                               ('RIGHTPADDING', (0, 0), (-1, -1), 8), ('TOPPADDING', (0, 0), (-1, -1), 6),
                               ('BOTTOMPADDING', (0, 0), (-1, -1), 7), ('VALIGN', (0, 0), (-1, -1), 'TOP')]))
        t.spaceAfter = 6
        return t

    def tabelle(self, k, werte):
        from reportlab.pdfbase.pdfmetrics import stringWidth
        from reportlab.platypus import Table, TableStyle
        zeilen = [tr for tr in k.alle() if tr.tag == 'tr']
        if not zeilen:
            return None
        daten, spans, kopf, mitte, natur, mindest = [], [], set(), [], {}, {}
        for r, tr in enumerate(zeilen):
            zeile, c = [], 0
            for zelle in (z for z in tr.elemente() if z.tag in ('td', 'th')):
                if self.weg(zelle):
                    continue
                inhalt = []
                stil = 'kopfzelle' if zelle.tag == 'th' else ('zelle_m' if 'mitte' in zelle.klassen() else 'zelle')
                self.bloecke(zelle, werte, inhalt, stil, 'zelle')
                if zelle.tag == 'th':
                    kopf.add(r)
                try:
                    breit = max(1, min(6, int(zelle.attrs.get('colspan') or 1)))
                except ValueError:
                    breit = 1
                zeile.append(inhalt or '')
                if 'mitte' in zelle.klassen():
                    mitte.append((c, r))
                # natürliche Breite (für die Spaltenaufteilung)
                roh = re.sub(r'\s+', ' ', zelle.text()).strip()
                for f in zelle.alle():
                    if f.tag in ('input', 'textarea') and f.feld:
                        roh += ' ' + (werte.get(f.feld, '') or '______')[:40]
                if breit == 1:
                    schrift, gr = ('DV-B', 9) if zelle.tag == 'th' else ('DV', 9.5)
                    wort = max((stringWidth(w, schrift, gr) for w in roh.split()), default=0) + 14
                    natur[c] = max(natur.get(c, 0), min(stringWidth(roh, schrift, gr) + 14, 220), 34)
                    mindest[c] = max(mindest.get(c, 0), min(wort, 160))
                else:
                    spans.append(('SPAN', (c, r), (c + breit - 1, r)))
                zeile.extend([''] * (breit - 1))
                c += breit
            daten.append(zeile)
        n = max(len(z) for z in daten)
        for z in daten:
            z.extend([''] * (n - len(z)))
        nat = [max(natur.get(i, 60), mindest.get(i, 0)) for i in range(n)]
        mind = [min(mindest.get(i, 34), nat[i]) for i in range(n)]
        summe = sum(nat) or 1
        if summe <= self.breite:
            breiten = [w + (self.breite - summe) * w / summe for w in nat]
        else:                                    # zu breit: jede Spalte behält ihr längstes Wort, der Rest wird geteilt
            rest = max(0, self.breite - sum(mind))
            ueber = sum(w - m for w, m in zip(nat, mind)) or 1
            breiten = [m + rest * (w - m) / ueber for w, m in zip(nat, mind)]
            if sum(breiten) > self.breite:
                breiten = [b * self.breite / sum(breiten) for b in breiten]
        t = Table(daten, colWidths=breiten, repeatRows=1 if 0 in kopf else 0)
        stil = [('GRID', (0, 0), (-1, -1), 0.5, LINIE), ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
                ('LEFTPADDING', (0, 0), (-1, -1), 5), ('RIGHTPADDING', (0, 0), (-1, -1), 5),
                ('TOPPADDING', (0, 0), (-1, -1), 4), ('BOTTOMPADDING', (0, 0), (-1, -1), 5)] + spans
        for r in kopf:
            stil.append(('BACKGROUND', (0, r), (-1, r), '#f1f5f9'))
        for c, r in mitte:
            stil.append(('ALIGN', (c, r), (c, r), 'CENTER'))
        t.setStyle(TableStyle(stil))
        return t

    def bild(self, src, max_b, max_h):
        from PIL import Image as PILImage
        from reportlab.platypus import Image
        pfad_url = src.split('?')[0].split('#')[0]
        if not pfad_url.startswith('/static/'):
            return None
        if pfad_url not in self.bilder:
            pfad = os.path.normpath(os.path.join(self.static_dir, pfad_url[len('/static/'):]))
            eintrag = None
            if pfad.startswith(os.path.normpath(self.static_dir) + os.sep) and os.path.isfile(pfad) \
                    and os.path.getsize(pfad) <= MAX_BILD:
                try:
                    with PILImage.open(pfad) as im:
                        im.thumbnail((BILD_PX, BILD_PX))
                        if im.mode in ('RGBA', 'LA', 'P'):
                            im = im.convert('RGBA')
                            weiss = PILImage.new('RGB', im.size, 'white')
                            weiss.paste(im, mask=im.split()[-1])
                            im = weiss
                        else:
                            im = im.convert('RGB')
                        puffer = io.BytesIO()
                        im.save(puffer, 'JPEG', quality=82)
                        eintrag = (puffer.getvalue(), im.size)
                except Exception:                              # kaputtes oder unbekanntes Bild: weglassen
                    eintrag = None
            self.bilder[pfad_url] = eintrag
        eintrag = self.bilder[pfad_url]
        if not eintrag:
            return None
        daten, (w, h) = eintrag
        f = min(max_b / w, max_h / h)
        bild = Image(io.BytesIO(daten), width=w * f, height=h * f)
        bild.hAlign = 'LEFT'
        return bild

    def figur(self, k, max_b, max_h):
        teile = []
        img = next((c for c in k.alle() if c.tag == 'img'), None)
        if img is not None:
            b = self.bild(img.attrs.get('src', ''), max_b, max_h)
            if b is not None:
                b.hAlign = 'CENTER'
                teile.append(b)
        cap = next((c for c in k.alle() if c.tag == 'figcaption'), None)
        if cap is not None:
            self.absatz(''.join(self.inline(c, {}, 'text') for c in cap.kinder), 'unterschrift', teile)
        return teile

    def figurreihe(self, figuren):
        from reportlab.platypus import Table, TableStyle
        n = len(figuren)
        b = self.breite / n
        zellen = [self.figur(f, b - 10, 110) for f in figuren]
        t = Table([zellen], colWidths=[b] * n)
        t.setStyle(TableStyle([('VALIGN', (0, 0), (-1, -1), 'TOP'), ('ALIGN', (0, 0), (-1, -1), 'CENTER')]))
        t.spaceAfter = 6
        return t

    def bohr(self, k, werte):
        from reportlab.graphics.shapes import Circle, Drawing, String
        from reportlab.platypus import Paragraph
        wert = werte.get(k.feld, '') if k.feld else ''
        groesse = 165.0
        s = groesse / 300
        d = Drawing(groesse, groesse)
        for r in RADIEN:
            d.add(Circle(150 * s, 150 * s, r * s, strokeColor=LINIE, strokeWidth=1.2, fillColor=None))
        d.add(Circle(150 * s, 150 * s, 22 * s, strokeColor='#b45309', fillColor='#fde68a', strokeWidth=1))
        kern = re.search(r'(\d+)\s*p\S*', k.text())
        if kern:
            d.add(String(150 * s, 150 * s - 3, self.t(kern.group(0)), fontName='DV-B', fontSize=7.5,
                         textAnchor='middle', fillColor='#1e293b'))
        for r, w in bohr_punkte(wert):
            # SVG-y zeigt nach unten, PDF-y nach oben
            d.add(Circle((150 + RADIEN[r] * math.cos(w)) * s, (150 - RADIEN[r] * math.sin(w)) * s, 7 * s,
                         fillColor=BLAU, strokeColor='white', strokeWidth=0.6))
        d.hAlign = 'LEFT'
        txt = (f'Gesetzte Elektronen: <font name="DV-I" color="{BLAU}">{self.t(bohr_text(wert))}</font>'
               if bohr_punkte(wert) else f'<font color="{HELLGRAU}">Noch keine Elektronen gesetzt.</font>')
        return [d, Paragraph(txt, self.st['p'])]

    # ── ganze Datei ──
    def datei(self, meta, aufgaben, p, jetzt):
        from reportlab.platypus import KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
        mm = self.mm
        werte = p['werte']
        titel = meta.get('titel', '')
        stand = jetzt.strftime('%d.%m.%Y, %H:%M Uhr')
        fuss = f"{p['pseudonym']} · {titel} · gesichert am {stand}"

        def seitenfuss(canvas, doc):
            canvas.saveState()
            canvas.setFont('DV', 7.5)
            canvas.setFillColor(GRAU)
            canvas.drawString(18 * mm, 10 * mm, ''.join(c for c in fuss if ord(c) in self.zeichen))
            canvas.drawRightString(self.seite[0] - 18 * mm, 10 * mm, f'Seite {doc.page}')
            canvas.restoreState()

        out = [Paragraph(self.t(meta.get('schule', '')), self.st['klein']),
               Paragraph(self.t(titel), self.st['titel']),
               Paragraph(self.t(' · '.join(x for x in (meta.get('fach', ''), meta.get('klasse', ''), 'Ergebnis') if x)),
                         self.st['hinweis'])]
        info = [f'Name: <font name="DV-I" color="{BLAU}">{self.t(p["pseudonym"])}</font>']
        if p.get('klasse'):
            info.append(f'Klasse: <font name="DV-I" color="{BLAU}">{self.t(p["klasse"])}</font>')
        info.append(f'Datum: {jetzt:%d.%m.%Y}')
        if _zeit(p.get('last_active')):
            info.append(f'zuletzt aktiv: {self.t(_zeit(p.get("last_active")))}')
        out.append(self.kasten('  ·  '.join(info), '#f8fafc', LINIE))

        # Übersicht
        kommentare = {}
        for k in p.get('kommentare', []):
            if k.get('text'):
                kommentare.setdefault(str(k.get('aufgabe')), []).append(k['text'])
        zeilen = [[Paragraph('Nr', self.st['kopfzelle']), Paragraph('Aufgabe', self.st['kopfzelle']),
                   Paragraph('Bearbeitet', self.st['kopfzelle']), Paragraph('Kommentar', self.st['kopfzelle'])]]
        farben = []
        staende = {}
        for i, a in enumerate(aufgaben, 1):
            cls, txt = stand_der_aufgabe(a, werte)
            staende[a['nr']] = cls
            zeilen.append([Paragraph(a['nr'], self.st['zelle_m']), Paragraph(self.t(a['titel']), self.st['zelle']),
                           Paragraph(self.t(txt), self.st['zelle']),
                           Paragraph('ja' if a['nr'] in kommentare else '', self.st['zelle_m'])])
            farben.append(('BACKGROUND', (2, i), (2, i),
                           {'voll': '#dcfce7', 'teil': '#fef9c3'}.get(cls, '#ffffff')))
            if cls == 'leer':
                farben.append(('TEXTCOLOR', (0, i), (-1, i), HELLGRAU))
        t = Table(zeilen, colWidths=[11 * mm, self.breite - 74 * mm, 35 * mm, 28 * mm], repeatRows=1)
        t.setStyle(TableStyle([('GRID', (0, 0), (-1, -1), 0.5, LINIE), ('BACKGROUND', (0, 0), (-1, 0), '#f1f5f9'),
                               ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'), ('TOPPADDING', (0, 0), (-1, -1), 3),
                               ('BOTTOMPADDING', (0, 0), (-1, -1), 4)] + farben))
        out += [Spacer(1, 4), Paragraph('Übersicht', self.st['h']), t, Spacer(1, 8)]

        # Aufgaben
        # Aufgaben: nur bearbeitete (oder kommentierte) – die übrigen stehen in der Übersicht als „nicht bearbeitet“
        gezeigt = 0
        for a in aufgaben:
            if staende[a['nr']] == 'leer' and a['nr'] not in kommentare:
                continue
            gezeigt += 1
            kopf = Paragraph(f'<font color="{TUERKIS}">{a["nr"]}</font>\u00a0\u00a0{self.t(a["titel"])}', self.st['h'])
            teile = []
            if staende[a['nr']] == 'leer':
                self.absatz(f'<font color="{HELLGRAU}">Nicht bearbeitet.</font>', 'p', teile)
            else:
                self.bloecke(a['baum'], werte, teile)
            for text in kommentare.get(a['nr'], []):
                teile.append(self.kasten('<b>Kommentar der Lehrkraft:</b> ' + self.t(text).replace('\n', '<br/>'),
                                         '#f0fdfa', LINIE, links=TUERKIS))
            out.append(KeepTogether([kopf] + teile))      # passt die Aufgabe auf eine Seite, wird sie nicht zerteilt
        if not gezeigt:
            self.absatz(f'<font color="{GRAU}">Noch keine Aufgabe bearbeitet.</font>', 'p', out)

        puffer = io.BytesIO()
        doc = SimpleDocTemplate(puffer, pagesize=self.seite, leftMargin=18 * mm, rightMargin=18 * mm,
                                topMargin=16 * mm, bottomMargin=18 * mm,
                                title=f"{p['pseudonym']} – {titel}", author=meta.get('schule', ''),
                                subject='Ergebnis', creator='Einfaches digitales AB')
        doc.build(out, onFirstPage=seitenfuss, onLaterPages=seitenfuss)
        return puffer.getvalue()


def baue_dateien(meta, blatt_html, personen, static_dir, jetzt):
    """personen: Liste von Dicts {pseudonym, klasse, last_active, werte{feld: wert}, kommentare[{aufgabe, text}]}.
    Gibt ein Dict Dateiname -> Bytes zurück: je Person genau eine PDF, nach Pseudonym sortiert."""
    aufgaben = lies_aufgaben(blatt_html)
    bildcache = {}
    dateien, namen = {}, set()
    for p in sorted(personen, key=lambda x: (x['pseudonym'] or '').lower()):
        name = dateiname(f"{p['pseudonym']}_{p.get('klasse') or ''}".rstrip('_'), '.pdf')
        n = 2
        while name.lower() in namen:
            name = dateiname(f"{p['pseudonym']}_{p.get('klasse') or ''}_{n}", '.pdf')
            n += 1
        namen.add(name.lower())
        dateien[name] = _Pdf(static_dir, bildcache).datei(meta, aufgaben, p, jetzt)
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
            typ = {'.pdf': 'application/pdf', '.csv': 'text/csv; charset=utf-8'}.get(posixpath.splitext(dname)[1].lower(), 'text/html; charset=utf-8')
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
