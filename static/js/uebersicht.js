/* =====================================================================
   Aufgaben-Übersicht (nur Schüleransicht)
   ---------------------------------------------------------------------
   Baut aus den Aufgaben des ABs automatisch:
   - Kacheln „Deine Aufgaben auf einen Blick“ mit Fortschrittsring je Aufgabe,
   - eine Nummernleiste, die beim Scrollen oben stehen bleibt,
   - und zeigt darunter immer nur EINE Aufgabe (mit „‹ zurück / Weiter ›“).
   Grün mit ✓ = fertig · gelb = angefangen · gelber Rahmen = hier bist du gerade.
   Marken auf den Kacheln: ✋ möchte vorstellen · 🙋 braucht Hilfe · 💬 Kommentar der Lehrkraft.

   Was eine Kachel wird (in der Reihenfolge im Dokument):
   - jede <section class="aufgabe" data-aufgabe="N">
   - jedes Element mit data-kachel="Titel" (z. B. Startkarte eines Labors/einer Modellwelt),
     optional data-kachel-icon="🧪" und data-kachel-info="5 Versuche". Es gilt als erledigt,
     sobald darin ein Knopf angetippt wurde.
   Alles VOR der ersten Kachel (Einleitung, Film-Startkarte …) bleibt immer sichtbar.
   Abschalten: irgendwo im AB <div data-uebersicht="aus"></div>. Unter 3 Kacheln: aus.

   Die Felder bleiben im Dokument (nur ausgeblendet): Speichern, Feld-IDs, Tafel und Dashboard
   bleiben unverändert.

   Lehreransicht (Detail einer Person, window.AB_MITSCHAUEN = true): dieselben Kacheln zeigen den
   Fortschritt dieser Person; 📍 markiert, wo sie gerade ist. schueler_detail.html steuert das über
   window.UE (zeige, index, hier, aktiv, el) und läuft beim „Mitschauen“ automatisch mit.
   ===================================================================== */
(function () {
  'use strict';
  function start() {
    var LEHRER = !document.body.classList.contains('schueler-ansicht');
    if (LEHRER && !window.AB_MITSCHAUEN) { return; }
    if (document.querySelector('[data-uebersicht="aus"]')) { return; }
    var ziele = [].slice.call(document.querySelectorAll('section.aufgabe[data-aufgabe], [data-kachel]'));
    if (ziele.length < 3) { return; }

    var ich = (window.AB_ICH && window.AB_ICH.id) || 'x';
    var pfad = location.pathname.replace(/[^a-z0-9]/gi, '');
    var KEY_AKTIV = 'ue-aktiv-' + pfad + '-' + ich, KEY_BESUCHT = 'ue-besucht-' + pfad + '-' + ich + '-';
    function merke(k, v) { if (LEHRER) { return; } try { localStorage.setItem(k, v); } catch (e) { /* privat/gesperrt */ } }
    function lies(k) { try { return localStorage.getItem(k); } catch (e) { return null; } }
    function esc(s) { return String(s).replace(/[&<>"]/g, function (c) { return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]; }); }

    function info(el, i) {
      if (el.hasAttribute('data-kachel')) {
        var t = el.getAttribute('data-kachel') || 'Station';
        return { nr: el.getAttribute('data-kachel-icon') || '★', name: t, titel: t,
                 typ: el.getAttribute('data-kachel-info') || '', extra: true, key: KEY_BESUCHT + i };
      }
      var h = el.querySelector('h2');
      var titel = h ? h.textContent.replace(/^\s*\d+\s*/, '').trim() : 'Aufgabe';
      var typ = el.querySelector('[data-widget="bohr"]') ? 'Schalenmodell'
              : el.querySelector('textarea.freitext') ? 'Freitext'
              : el.querySelector('.lueckentext, .eingabe.luecke') ? 'Lückentext'
              : el.querySelector('input[type=checkbox]:not([data-vorstellen]):not([data-hilfe])') && !el.querySelector('input.eingabe') ? 'Ankreuzen'
              : el.querySelector('table') ? 'Tabelle'
              : el.querySelector('input.eingabe') ? 'Eintragen' : 'Aufgabe';
      var nr = el.getAttribute('data-aufgabe');
      return { nr: nr, name: 'Aufgabe ' + nr, titel: titel, typ: typ, extra: false };
    }

    // Was zählt als erledigt? (je Einheit 0…1) Textfeld = ausgefüllt · Schalenmodell = Elektronen ÷ Protonen ·
    // Ankreuz-Tabelle = je Spalte mind. ein Kreuz (eine Zeile darf richtigerweise leer bleiben)
    function einheiten(el) {
      var u = [], inhalt = el.querySelector('.aufgabe-inhalt') || el;
      inhalt.querySelectorAll('input.eingabe, textarea.eingabe').forEach(function (f) {
        u.push(function () { return f.value.trim() !== ''; });
      });
      inhalt.querySelectorAll('[data-widget="bohr"]').forEach(function (w) {
        // Ziel = Protonenzahl im Kern (z. B. „17p⁺“ → 17 Elektronen); unbekannt → mind. ein Elektron
        var t = w.querySelector('svg.bohr text'), z = t ? parseInt(t.textContent, 10) : NaN;
        u.push(function () {
          var n = w.querySelectorAll('.elektronen circle').length;
          return isFinite(z) && z > 0 ? Math.min(1, n / z) : (n > 0 ? 1 : 0);
        });
      });
      var spalten = {}, lose = [];
      inhalt.querySelectorAll('input[type=checkbox]:not([data-vorstellen]):not([data-hilfe])').forEach(function (c) {
        var td = c.closest('td'), tr = c.closest('tr');
        if (td && tr) { var i = [].indexOf.call(tr.children, td); (spalten[i] = spalten[i] || []).push(c); }
        else { lose.push(c); }
      });
      Object.keys(spalten).forEach(function (i) { u.push(function () { return spalten[i].some(function (c) { return c.checked; }); }); });
      if (lose.length) { u.push(function () { return lose.some(function (c) { return c.checked; }); }); }
      return u;
    }

    var U = 2 * Math.PI * 16;
    var ueb = document.createElement('div'); ueb.className = 'ue-ueb';
    var NAME = esc(window.AB_NAME || 'die Person');
    ueb.innerHTML = '<div class="ue-kopf"><h3>' + (LEHRER ? 'Fortschritt von ' + NAME : 'Deine Aufgaben auf einen Blick') + '</h3>' +
      '<span class="ges"><i><b></b></i><span class="gz"></span></span></div><div class="ue-kacheln"></div>' +
      '<p class="ue-tipp">' + (LEHRER
        ? '📍 = hier ist ' + NAME + ' gerade · Grün mit ✓ = fertig · gelber Ring = angefangen. Eine Kachel antippen = selbst ansehen (Mitschauen pausiert).'
        : 'Tippe eine Kachel an. Grün mit ✓ = fertig · gelber Ring = angefangen · gelber Rahmen = hier bist du gerade.') + '</p>';
    var navi = document.createElement('nav'); navi.className = 'ue-navi'; navi.setAttribute('aria-label', 'Aufgaben');
    ziele[0].parentNode.insertBefore(ueb, ziele[0]);
    ueb.parentNode.insertBefore(navi, ueb.nextSibling);

    var INFO = ziele.map(info);
    var P = ziele.map(function (el, i) {
      var I = INFO[i];
      var panel = document.createElement('div'); panel.className = 'ue-panel'; panel.hidden = true;
      el.parentNode.insertBefore(panel, el); panel.appendChild(el);
      var vorher = INFO[i - 1], nachher = INFO[i + 1];
      var w = document.createElement('div'); w.className = 'ue-weiter';
      w.innerHTML = (vorher ? '<button type="button" class="zur">‹ ' + esc(vorher.name) + '</button>' : '') +
                    (nachher ? '<button type="button" class="vor">Weiter: ' + esc(nachher.name) + ' ›</button>'
                             : '<button type="button" class="vor">Zur Übersicht ↑</button>');
      panel.appendChild(w);
      var k = document.createElement('button'); k.type = 'button'; k.className = 'ue-kachel';
      k.innerHTML = '<span class="r"><svg viewBox="0 0 38 38"><circle cx="19" cy="19" r="16" fill="none" stroke="rgba(255,255,255,.2)" stroke-width="4"/>' +
        '<circle class="ring" cx="19" cy="19" r="16" fill="none" stroke="#facc15" stroke-width="4" stroke-linecap="round" stroke-dasharray="' + U + '" stroke-dashoffset="' + U + '"/></svg>' +
        '<b>' + esc(I.nr) + '</b></span><span class="t" lang="de"><span class="tt">' + esc(I.titel) + '</span><small>' + esc(I.typ) + '</small></span><span class="marken"></span>';
      k.setAttribute('aria-label', I.name + ': ' + I.titel);
      ueb.querySelector('.ue-kacheln').appendChild(k);
      var n = document.createElement('button'); n.type = 'button'; n.textContent = I.nr; n.title = I.name + ': ' + I.titel;
      navi.appendChild(n);
      k.addEventListener('click', function () { manuell(); zeige(i, true); });
      n.addEventListener('click', function () { manuell(); zeige(i, true); });
      var zur = w.querySelector('.zur'); if (zur) { zur.addEventListener('click', function () { manuell(); zeige(i - 1, true); }); }
      w.querySelector('.vor').addEventListener('click', function () {
        manuell();
        if (nachher) { zeige(i + 1, true); } else { ueb.scrollIntoView({ behavior: 'smooth', block: 'start' }); }
      });
      if (I.extra && !LEHRER) {
        el.addEventListener('click', function (e) {
          if (e.target.closest && e.target.closest('button, a, [role=button]')) { merke(I.key, '1'); setTimeout(aktualisiere, 50); }
        });
      }
      return { el: el, panel: panel, k: k, n: n, I: I, einh: I.extra ? [] : einheiten(el) };
    });

    function manuell() { window.dispatchEvent(new Event('ue-manuell')); }   // Lehreransicht: Mitschauen pausieren
    var aktivI = -1, besuchtL = {};
    function zeige(i, scroll) {
      aktivI = i;
      P.forEach(function (p, j) {
        p.panel.hidden = j !== i;
        p.k.classList.toggle('aktiv', j === i); p.n.classList.toggle('aktiv', j === i);
        p.k.setAttribute('aria-pressed', j === i ? 'true' : 'false');
        p.n.setAttribute('aria-current', j === i ? 'step' : 'false');
      });
      merke(KEY_AKTIV, String(i));
      window.dispatchEvent(new Event('resize'));          // Zeichen-Ebene der sichtbaren Aufgabe neu ausmessen
      if (scroll) {
        setTimeout(function () {                           // neue Aufgabe direkt unter die Nummernleiste
          var leiste = document.querySelector('.leiste');
          var oben = (leiste ? leiste.offsetHeight : 52) + navi.offsetHeight + 14;
          var y = P[i].panel.getBoundingClientRect().top + window.pageYOffset - oben;
          window.scrollTo({ top: Math.max(0, y), behavior: 'smooth' });
        }, 30);
      }
    }

    function aktualisiere() {
      var sn = 0, sm = 0;
      P.forEach(function (p) {
        var ring = p.k.querySelector('.ring'), q = 0, ok = false, teil = false;
        if (p.I.extra) { ok = LEHRER ? !!besuchtL[p.I.titel] : lies(p.I.key) === '1'; q = ok ? 1 : 0; }
        else {
          var n = p.einh.reduce(function (a, f) { return a + Number(f()); }, 0), m = p.einh.length;
          sn += n; sm += m; q = m ? n / m : 0; ok = m > 0 && n >= m - 1e-9; teil = n > 0 && !ok;
        }
        ring.style.strokeDashoffset = U * (1 - q); ring.setAttribute('stroke', ok ? '#4ade80' : '#facc15');
        p.k.classList.toggle('fertig', ok); p.n.classList.toggle('fertig', ok); p.n.classList.toggle('teil', teil);
        if (p.I.extra) { p.k.querySelector('small').textContent = ok ? 'schon besucht ✓' : p.I.typ; }
        var m2 = [], v = p.el.querySelector('[data-vorstellen]'), h = p.el.querySelector('[data-hilfe]'), no = p.el.querySelector('.lehrer-notizen');
        if (v && v.checked) { m2.push('<span title="Möchte ich vorstellen">✋</span>'); }
        if (h && h.checked) { m2.push('<span title="Ich brauche Hilfe">🙋</span>'); }
        if (no && no.querySelector('.lehrer-notiz')) { m2.push('<span title="Kommentar der Lehrkraft">💬</span>'); }
        var mk = p.k.querySelector('.marken'), html = m2.join('');
        if (mk.innerHTML !== html) { mk.innerHTML = html; }
      });
      ueb.querySelector('.ges b').style.width = (sm ? 100 * sn / sm : 0) + '%';
      ueb.querySelector('.gz').textContent = Math.floor(sn + 1e-9) + ' von ' + sm + ' Feldern';
    }
    document.addEventListener('input', aktualisiere);
    document.addEventListener('change', aktualisiere);
    document.addEventListener('click', function () { setTimeout(aktualisiere, 60); });   // z. B. Schalenmodell
    setInterval(aktualisiere, 2500);                     // gespeicherte Werte, Kommentare, Hilfe-Status nachziehen

    // Ganze Ankreuz-Zelle antippbar (Finger treffen das kleine Kästchen oft nicht)
    document.addEventListener('click', function (e) {
      if (LEHRER) { return; }
      var td = e.target.closest && e.target.closest('table.ab td.mitte');
      if (!td || e.target.tagName === 'INPUT' || e.target.closest('label')) { return; }
      var cb = td.querySelectorAll('input[type=checkbox]');
      if (cb.length === 1 && !cb[0].disabled) { cb[0].click(); }
    });

    // Sprungziele in ausgeblendeten Aufgaben (z. B. „Kommentar ansehen“) erst sichtbar machen
    var orig = Element.prototype.scrollIntoView;
    Element.prototype.scrollIntoView = function () {
      var el = this, args = arguments;
      for (var j = 0; j < P.length; j++) {
        if (P[j].panel.hidden && P[j].panel.contains(el)) {
          zeige(j, false);
          return setTimeout(function () { orig.apply(el, args); }, 40);
        }
      }
      return orig.apply(this, arguments);
    };

    // Schnittstelle für die Lehreransicht (Mitschauen)
    function index(ziel) {
      if (!ziel) { return -1; }
      for (var j = 0; j < P.length; j++) {
        if (ziel === 'a' + P[j].I.nr && !P[j].I.extra) { return j; }
        if (P[j].I.extra && ziel === 'k:' + P[j].I.titel.slice(0, 40)) { return j; }
      }
      return -1;
    }
    window.UE = {
      zeige: zeige, index: index,
      aktiv: function () { return aktivI; },
      el: function (j) { return P[j] ? P[j].el : null; },
      ueb: ueb,
      hier: function (ziel) {                              // 📍 an Kachel und Nummer, wo die Person gerade ist
        var j = index(ziel);
        if (j >= 0 && P[j].I.extra && !besuchtL[P[j].I.titel]) { besuchtL[P[j].I.titel] = true; aktualisiere(); }
        P.forEach(function (p, x) { p.k.classList.toggle('hier', x === j); p.n.classList.toggle('hier', x === j); });
      }
    };

    var hm = /^#aufgabe-(\d+)$/.exec(location.hash || ''), s = LEHRER ? (hm ? index('a' + hm[1]) : 0) : parseInt(lies(KEY_AKTIV), 10);
    zeige(isFinite(s) && s >= 0 && s < P.length ? s : 0, false);
    aktualisiere();
    window.addEventListener('load', aktualisiere);
  }
  if (document.readyState === 'loading') { document.addEventListener('DOMContentLoaded', start); } else { start(); }
})();
