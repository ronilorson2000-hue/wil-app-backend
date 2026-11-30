/*
 * Bandeau de consentement + Microsoft Clarity (mesure d'audience).
 * Clarity n'est chargé QU'APRÈS un « Accepter » du visiteur ; un « Refuser » ne charge rien et ne dépose aucun cookie.
 * Le choix est gardé dans le navigateur (localStorage). On peut le modifier à tout moment via /privacy#cookies.
 * L'identifiant du projet Clarity arrive par l'attribut data-clarity de la balise <script> (ajoutée par le serveur).
 */
(function () {
  var tag = document.currentScript;
  var CLARITY_ID = tag && tag.getAttribute('data-clarity');
  if (!CLARITY_ID) return;

  var KEY = 'wilConsent';
  var TEXTS = {
    fr: { msg: "Nous utilisons Microsoft Clarity pour comprendre comment le site est utilisé (pages vues, clics) et l'améliorer. Il n'est activé qu'avec votre accord.", yes: 'Accepter', no: 'Refuser', more: 'En savoir plus' },
    en: { msg: 'We use Microsoft Clarity to understand how the site is used (page views, clicks) and improve it. It is only turned on if you agree.', yes: 'Accept', no: 'Decline', more: 'Learn more' },
    de: { msg: 'Wir nutzen Microsoft Clarity, um zu verstehen, wie die Website genutzt wird (Seitenaufrufe, Klicks), und sie zu verbessern. Es wird nur mit deiner Zustimmung aktiviert.', yes: 'Akzeptieren', no: 'Ablehnen', more: 'Mehr erfahren' },
    es: { msg: 'Usamos Microsoft Clarity para entender cómo se usa el sitio (páginas vistas, clics) y mejorarlo. Solo se activa si lo aceptas.', yes: 'Aceptar', no: 'Rechazar', more: 'Más información' },
    pt: { msg: 'Usamos o Microsoft Clarity para entender como o site é usado (páginas vistas, cliques) e melhorá-lo. Só é ativado com o seu consentimento.', yes: 'Aceitar', no: 'Recusar', more: 'Saiba mais' },
    it: { msg: 'Usiamo Microsoft Clarity per capire come viene usato il sito (pagine viste, clic) e migliorarlo. Viene attivato solo con il tuo consenso.', yes: 'Accetta', no: 'Rifiuta', more: 'Scopri di più' }
  };
  var lang = String(document.documentElement.getAttribute('lang') || 'fr').slice(0, 2).toLowerCase();
  var T = TEXTS[lang] || TEXTS.fr;

  function readChoice() { try { return localStorage.getItem(KEY); } catch (e) { return null; } }
  function saveChoice(v) { try { localStorage.setItem(KEY, v); } catch (e) {} }

  // Zones où l'on affiche des données de l'utilisateur (rapports, profil TikTok, textes saisis) : cachées dans les enregistrements.
  var MASKED = '#step-results, #analysis-result, #report-loading, #locked-report, #full-report, #profile-card, .card.profile, ' +
    '#step-script, textarea, input[type="text"], input[type="number"], .history-item, #library-content, #discover-stage';
  function maskPrivateAreas() {
    try {
      document.querySelectorAll(MASKED).forEach(function (el) { el.setAttribute('data-clarity-mask', 'True'); });
    } catch (e) {}
  }

  function loadClarity() {
    if (window.__wilClarityLoaded) return;
    window.__wilClarityLoaded = true;
    (function (c, l, a, r, i, t, y) {
      c[a] = c[a] || function () { (c[a].q = c[a].q || []).push(arguments); };
      t = l.createElement(r); t.async = 1; t.src = 'https://www.clarity.ms/tag/' + i;
      y = l.getElementsByTagName(r)[0]; y.parentNode.insertBefore(t, y);
    })(window, document, 'clarity', 'script', CLARITY_ID);
    // Signal de consentement (mode Clarity) : mesure d'audience acceptée, publicité refusée.
    try { window.clarity('consentv2', { ad_Storage: 'denied', analytics_Storage: 'granted' }); } catch (e) {}
    maskPrivateAreas();
  }

  function stopClarity() {
    // Retrait du consentement : Clarity arrête l'enregistrement et efface ses cookies.
    try { if (window.clarity) window.clarity('consent', false); } catch (e) {}
  }

  function closeBanner() {
    var el = document.getElementById('wil-consent');
    if (el && el.parentNode) el.parentNode.removeChild(el);
  }

  function showBanner() {
    if (document.getElementById('wil-consent')) return;
    var box = document.createElement('div');
    box.id = 'wil-consent';
    box.setAttribute('role', 'dialog');
    box.setAttribute('aria-live', 'polite');
    box.style.cssText = 'position:fixed;left:12px;right:12px;bottom:12px;z-index:2147483000;max-width:560px;margin:0 auto;' +
      'background:#211932;color:#fff;border:1px solid #3A2F55;border-radius:16px;padding:16px 18px;' +
      "box-shadow:0 10px 30px rgba(0,0,0,0.35);font-family:Inter,system-ui,sans-serif;font-size:13.5px;line-height:1.5;text-align:left;";

    var text = document.createElement('p');
    text.style.cssText = 'margin:0 0 12px;color:#fff;';
    text.appendChild(document.createTextNode(T.msg + ' '));
    var link = document.createElement('a');
    link.href = '/privacy#cookies';
    link.textContent = T.more;
    link.style.cssText = 'color:#C4B5FD;text-decoration:underline;';
    text.appendChild(link);

    var row = document.createElement('div');
    row.style.cssText = 'display:flex;gap:8px;';
    function button(label, filled, onClick) {
      var b = document.createElement('button');
      b.type = 'button';
      b.textContent = label;
      var base = 'flex:1;padding:10px 12px;border-radius:10px;font-weight:700;font-size:13.5px;cursor:pointer;transition:background .15s ease;font-family:inherit;';
      if (filled) {
        b.style.cssText = base + 'background:#2563EB;color:#fff;border:1px solid #2563EB;';
        b.onmouseover = function () { b.style.background = '#7C3AED'; b.style.borderColor = '#7C3AED'; };
        b.onmouseout = function () { b.style.background = '#2563EB'; b.style.borderColor = '#2563EB'; };
      } else {
        b.style.cssText = base + 'background:transparent;color:#fff;border:1px solid #6B5B95;';
        b.onmouseover = function () { b.style.background = 'rgba(255,255,255,0.1)'; };
        b.onmouseout = function () { b.style.background = 'transparent'; };
      }
      b.onclick = onClick;
      return b;
    }
    row.appendChild(button(T.no, false, function () { saveChoice('denied'); stopClarity(); closeBanner(); }));
    row.appendChild(button(T.yes, true, function () { saveChoice('granted'); loadClarity(); closeBanner(); }));

    box.appendChild(text);
    box.appendChild(row);
    document.body.appendChild(box);
  }

  var choice = readChoice();
  if (choice === 'granted') loadClarity();
  // Première visite (aucun choix) ou page /privacy#cookies (modifier son choix) : on affiche le bandeau.
  if (!choice || location.hash === '#cookies') showBanner();
  window.addEventListener('hashchange', function () { if (location.hash === '#cookies') showBanner(); });
})();
