"""
Page d'accueil (landing) : thème sombre, barre de navigation flottante, grande vitrine de l'application sous le titre,
fonctionnalités en carrousel, « comment ça marche » en 3 étapes cliquables, témoignages, tarifs, FAQ, appel final.
(Organisation inspirée de sandcastles.ai ; les textes viennent de translations.py, aucune statistique inventée.)
"""

import html as _html

TESTIMONIAL_PROOF_IMAGE_COUNT = 7
TESTIMONIAL_TOTAL_COUNT = 13
_GRADIENTS = [
    "from-blue-600 to-sky-400", "from-purple-500 to-pink-400", "from-emerald-500 to-teal-400",
    "from-orange-500 to-amber-400", "from-rose-500 to-red-400", "from-indigo-500 to-blue-400",
]

_ICONS = {
    "account": '<path stroke-linecap="round" stroke-linejoin="round" d="M15.75 6a3.75 3.75 0 11-7.5 0 3.75 3.75 0 017.5 0zM4.5 20.25a7.5 7.5 0 0115 0"/>',
    "video": '<path stroke-linecap="round" stroke-linejoin="round" d="M15.75 10.5l4.72-4.72a.75.75 0 011.28.53v11.38a.75.75 0 01-1.28.53l-4.72-4.72M4.5 18.75h9a2.25 2.25 0 002.25-2.25v-9a2.25 2.25 0 00-2.25-2.25h-9A2.25 2.25 0 002.25 7.5v9a2.25 2.25 0 002.25 2.25z"/>',
    "script": '<path stroke-linecap="round" stroke-linejoin="round" d="M16.862 4.487l1.687-1.688a1.875 1.875 0 112.652 2.652L10.582 16.07a4.5 4.5 0 01-1.897 1.13L6 18l.8-2.685a4.5 4.5 0 011.13-1.897l8.932-8.931z"/>',
    "ideas": '<path stroke-linecap="round" stroke-linejoin="round" d="M12 18v-5.25m0 0a6.01 6.01 0 001.5-.189m-1.5.189a6.01 6.01 0 01-1.5-.189m3.75 7.478a12.06 12.06 0 01-4.5 0m3.75 2.383a14.406 14.406 0 01-3 0M14.25 18v-.192c0-.983.658-1.823 1.508-2.316a7.5 7.5 0 10-7.517 0c.85.493 1.509 1.333 1.509 2.316V18"/>',
    "hash": '<path stroke-linecap="round" stroke-linejoin="round" d="M5.25 8.25h15m-16.5 7.5h15m-1.8-13.5l-3.9 19.5m-2.1-19.5l-3.9 19.5"/>',
    "library": '<path stroke-linecap="round" stroke-linejoin="round" d="M12 6.042A8.967 8.967 0 006 3.75c-1.052 0-2.062.18-3 .512v14.25A8.987 8.987 0 016 18c2.305 0 4.408.867 6 2.292m0-14.25a8.966 8.966 0 016-2.292c1.052 0 2.062.18 3 .512v14.25A8.987 8.987 0 0018 18a8.967 8.967 0 00-6 2.292m0-14.25v14.25"/>',
}


def _icon(name: str, cls: str = "w-6 h-6") -> str:
    return f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" class="{cls}">{_ICONS[name]}</svg>'


def _bars(*widths: int) -> str:
    """Lignes grises (texte factice) pour les maquettes : aucune fausse phrase affichée."""
    return "".join(f'<div class="h-2 rounded-full bg-white/15 mb-2" style="width:{w}%"></div>' for w in widths)


def _ring(score: int, label: str) -> str:
    circ = 2 * 3.14159 * 34
    off = circ * (1 - score / 100)
    return (
        f'<div class="relative w-24 h-24 shrink-0"><svg viewBox="0 0 80 80" class="w-24 h-24 -rotate-90">'
        f'<circle cx="40" cy="40" r="34" fill="none" stroke="rgba(255,255,255,.12)" stroke-width="8"/>'
        f'<circle cx="40" cy="40" r="34" fill="none" stroke="url(#lpg)" stroke-width="8" stroke-linecap="round" stroke-dasharray="{circ:.1f}" stroke-dashoffset="{off:.1f}"/>'
        f'<defs><linearGradient id="lpg" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#60A5FA"/><stop offset="1" stop-color="#A78BFA"/></linearGradient></defs></svg>'
        f'<div class="absolute inset-0 flex flex-col items-center justify-center"><span class="text-2xl font-extrabold">{score}</span>'
        f'<span class="text-[9px] text-slate-400 -mt-0.5">/100</span></div></div>'
    )


def _app_mock(tt) -> str:
    """
    Maquette animée de l'application sous le titre : les 4 outils du menu s'affichent tour à tour (profil, vidéo, script,
    idées tendance) avec des chiffres d'EXEMPLE (aucune donnée réelle).
    """
    e = lambda key: _html.escape(tt(key))  # noqa: E731
    nav = [("account", tt("services_1_title")), ("video", tt("services_2_title")), ("script", tt("services_3_title")), ("ideas", tt("services_4_title"))]
    side = "".join(
        f'<button type="button" class="lp-hbtn w-full flex items-center gap-2 px-3 py-2 rounded-lg text-xs font-semibold text-left {"is-on" if i == 0 else ""}" data-hv="{i}">'
        f'{_icon(ic, "w-4 h-4 shrink-0")}<span class="truncate">{_html.escape(label)}</span></button>' for i, (ic, label) in enumerate(nav))
    tabs = "".join(
        f'<button type="button" class="lp-hbtn flex-1 flex items-center justify-center py-2 rounded-lg {"is-on" if i == 0 else ""}" data-hv="{i}" aria-label="{_html.escape(label, quote=True)}">'
        f'{_icon(ic, "w-4 h-4")}</button>' for i, (ic, label) in enumerate(nav))
    card = "rounded-xl border border-white/10 bg-white/[0.04] p-4"
    hook = _html.escape(tt("lp_d_demo_hook"), quote=True)
    pen = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="#7DD3FC" stroke-width="2" stroke-linecap="round" '
           'stroke-linejoin="round" class="lp-pen" aria-hidden="true"><path d="M17 3a2.828 2.828 0 1 1 4 4L7.5 20.5 2 22l1.5-5.5L17 3z"/></svg>')
    hook_card = (f'<div class="{{cls}}"><p class="text-xs font-bold text-sky-300 mb-2">🎯 {e("lp_mock_hook")}</p>'
                 f'<p class="text-[13px] leading-relaxed text-slate-100" data-type="{hook}"><span class="lp-t-out">{hook}</span>{pen}</p></div>')
    scene = lambda n, rng, w: (  # noqa: E731
        f'<div class="lp-seq {card} !py-3"><div class="flex justify-between text-[11px] mb-1.5"><span class="font-bold text-violet-300">🎬 {e("lp_mock_scene")} {n}</span>'
        f'<span class="text-slate-400">{rng}</span></div><div class="h-1.5 rounded-full bg-white/10 overflow-hidden"><div class="h-full rounded-full bg-gradient-to-r from-violet-400 to-sky-400" data-w="{w}" style="width:{w}%"></div></div></div>')
    tag = f'<p class="text-[10px] uppercase tracking-wider text-slate-500 text-right -mt-1 mb-2">{e("lp_d_example")}</p>'

    # 1 — compte TikTok
    v1 = f"""<div class="lp-hv is-on" data-i="0"><div class="relative overflow-hidden rounded-xl"><div class="grid gap-3 sm:grid-cols-3">
      <div class="{card} flex items-center gap-4">{_ring_demo(78, "lpg-h1")}
        <div class="min-w-0"><p class="text-xs text-slate-400 mb-1">{e("lp_mock_score")}</p>
          <p class="text-lg font-extrabold leading-tight"><span data-count="728.7" data-dec="1" data-suf="K">728,7K</span></p><p class="text-[10px] text-slate-400">{e("lp_d_followers")}</p></div></div>
      <div class="{card}"><p class="text-xs font-bold text-emerald-400 mb-3">✓ {e("lp_mock_strengths")}</p>{_meter(tt("lp_d_hook"), 86)}{_meter(tt("lp_d_engagement"), 79)}{_meter(tt("lp_d_flow"), 74)}</div>
      <div class="{card}"><p class="text-xs font-bold text-amber-400 mb-3">▲ {e("lp_mock_weak")}</p>{_meter(tt("lp_d_rhythm"), 42, True)}{_meter(tt("lp_d_consistency"), 38, True)}{_meter(tt("lp_d_hashtags"), 35, True)}</div>
      {hook_card.format(cls=card + " sm:col-span-2")}
      <div class="{card}"><p class="text-xs font-bold text-violet-300 mb-2">🎬 {e("lp_mock_scene")} 1</p>
        <div class="h-1.5 rounded-full bg-white/10 overflow-hidden mb-2"><div class="h-full rounded-full bg-gradient-to-r from-violet-400 to-sky-400" data-w="14" style="width:14%"></div></div>
        <p class="text-lg font-extrabold leading-tight"><span data-count="3" data-suf=" s">3 s</span></p><p class="text-[10px] text-slate-400">{e("lp_d_duration")}</p></div>
    </div><span class="lp-laser" aria-hidden="true"></span></div></div>"""

    # 2 — vidéo
    v2 = f"""<div class="lp-hv" data-i="1"><div class="grid gap-3 grid-cols-5 sm:grid-cols-3">
      <div class="col-span-2 sm:col-span-1 relative rounded-xl overflow-hidden border border-white/10 aspect-[9/14] bg-black">
        <video class="w-full h-full object-cover" style="object-position:50% 20%" src="/static/video-demo.mp4" poster="/static/video-demo-poster.jpg" muted loop playsinline preload="metadata" aria-hidden="true"></video>
        <span class="lp-laser" aria-hidden="true"></span>
        <span class="absolute bottom-2 left-2 text-[10px] font-bold bg-black/60 rounded px-1.5 py-0.5">0:25</span></div>
      <div class="col-span-3 sm:col-span-2 space-y-3">
        <div class="{card} flex items-center gap-4">{_ring_demo(72, "lpg-h2")}
          <div class="min-w-0"><p class="text-[10px] text-slate-400">{e("lp_d_retention")}</p><p class="text-xl font-extrabold"><span data-count="64">64</span>%</p></div></div>
        <div class="{card}">{_meter(tt("lp_d_hook"), 85)}{_meter(tt("lp_d_rhythm"), 70)}{_meter(tt("lp_d_flow"), 64)}</div>
        <div class="grid grid-cols-2 gap-3">
          <div class="rounded-xl border border-white/10 bg-white/[0.04] px-3 py-2"><p class="text-[10px] font-bold text-emerald-400 leading-tight">✓ {e("lp_mock_strengths")}</p><p class="text-lg font-extrabold"><span data-count="3">3</span></p></div>
          <div class="rounded-xl border border-white/10 bg-white/[0.04] px-3 py-2"><p class="text-[10px] font-bold text-amber-400 leading-tight">▲ {e("lp_mock_weak")}</p><p class="text-lg font-extrabold"><span data-count="2">2</span></p></div>
        </div></div></div></div>"""

    # 3 — script
    v3 = f"""<div class="lp-hv" data-i="2"><div class="grid gap-3 sm:grid-cols-3">
      {hook_card.format(cls=card + " sm:col-span-3")}
      {scene(1, "0–3 s", 14)}{scene(2, "3–15 s", 52)}{scene(3, "15–25 s", 100)}
      <div class="sm:col-span-3 grid grid-cols-3 gap-3">{_stat(tt("lp_d_duration"), 25, 0, " s")}{_stat("Hashtags", 8)}{_stat(tt("lp_d_hook"), 91, 0, "/100")}</div></div></div>"""

    # 4 — idées tendance : hashtags du moment (valeurs d'exemple)
    rows = "".join(
        f'<div class="flex items-center gap-2 mb-2.5 last:mb-0"><span class="text-xs font-bold text-sky-300 w-[5.5rem] shrink-0 truncate">{tag_}</span>'
        f'<div class="flex-1 h-1.5 rounded-full bg-white/10 overflow-hidden"><div class="h-full rounded-full bg-gradient-to-r from-sky-400 to-violet-400" data-w="{w}" style="width:{w}%"></div></div>'
        f'<span class="text-[11px] font-bold w-11 text-right"><span data-count="{val}" data-dec="1" data-suf="M">{val}M</span></span>'
        f'<span class="text-[10px] font-bold text-emerald-400 w-9 text-right">{gr}</span></div>'
        for tag_, w, val, gr in (("#storytime", 100, 2.4, "+38%"), ("#viral", 79, 1.9, "+27%"), ("#animation", 50, 1.2, "+22%"),
                                 ("#histoire", 38, 0.9, "+17%"), ("#fyp", 25, 0.6, "+9%")))
    v4 = f"""<div class="lp-hv" data-i="3"><div class="grid gap-3 sm:grid-cols-3">
      <div class="{card} flex items-center gap-4 sm:flex-col sm:justify-center sm:text-center">{_ring_demo(87, "lpg-h4")}<div class="min-w-0"><p class="text-xs text-slate-400">{e("lp_mock_score")}</p></div></div>
      <div class="{card} sm:col-span-2"><p class="text-xs font-bold text-sky-300 mb-3">🔥 {e("lp_d_hashtags")}</p>{rows}</div>
      <div class="sm:col-span-3 grid grid-cols-3 gap-3">{_stat("Hashtags", 12)}{_stat(tt("lp_d_engagement"), 8.4, 1, "%")}{_stat(tt("lp_d_followers"), 728.7, 1, "K")}</div></div></div>"""

    return f"""
    <div class="relative mx-auto max-w-5xl px-4 sm:px-6 -mt-2" id="lp-hero-mock">
      <div class="absolute inset-x-10 -top-6 h-24 rounded-full blur-3xl opacity-60" style="background:linear-gradient(90deg,#2563EB,#7C3AED)"></div>
      <div class="relative text-left">
        <div class="flex">
          <div class="hidden sm:block w-48 shrink-0 p-3 space-y-1">{side}</div>
          <div class="flex-1 min-w-0 p-4 sm:p-6">
            <div class="sm:hidden flex gap-2 mb-3">{tabs}</div>{tag}
            <div class="rounded-2xl p-2 sm:p-3 bg-[#0B0918]/75 backdrop-blur-md border border-white/5"><div class="lp-hviews">{v1}{v2}{v3}{v4}</div></div>
          </div>
        </div>
      </div>
    </div>"""


def _feature_cards(tt) -> str:
    items = [
        ("account", tt("services_1_title"), tt("services_1_desc")),
        ("video", tt("services_2_title"), tt("services_2_desc")),
        ("script", tt("services_3_title"), tt("services_3_desc")),
        ("ideas", tt("services_4_title"), tt("services_4_desc")),
        ("hash", tt("plan_disc_f2"), ""),
        ("library", tt("plan_pro_f5"), ""),
    ]
    out = []
    for i, (ic, title, desc) in enumerate(items):
        if ic in ("account", "video"):  # capture / vidéo de démonstration à la place de l'icône, avec un laser de « scan »
            if ic == "account":
                inner = '<img class="w-full h-full object-cover" src="/static/account-profile.jpg" alt="" loading="lazy">'
            else:
                inner = ('<video class="w-full h-full object-cover" style="object-position:50% 20%" src="/static/video-demo.mp4" '
                         'poster="/static/video-demo-poster.jpg" autoplay muted loop playsinline preload="metadata" aria-hidden="true"></video>')
            media = f'<div class="lp-scan relative aspect-[4/5] overflow-hidden bg-black">{inner}<span class="lp-laser" aria-hidden="true"></span></div>'
        elif ic == "script":  # texte de présentation de la formation, écrit au fur et à mesure par un stylo (voir le script en bas de page)
            pitch = _html.escape(tt("lp_script_pitch"), quote=True)
            media = (f'<div class="relative aspect-[4/5]" style="background:linear-gradient(160deg,rgba(99,102,241,.22),rgba(14,11,28,.95) 70%)">'
                     f'<p class="invisible p-4 text-[11px] sm:text-[12px] leading-relaxed" aria-hidden="true">{pitch}</p>'
                     f'<p id="lp-pen-text" data-full="{pitch}" class="absolute inset-0 p-4 text-[11px] sm:text-[12px] leading-relaxed text-slate-100">'
                     f'<span class="lp-pen-out">{pitch}</span>'
                     f'<svg id="lp-pen" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="#7DD3FC" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" class="lp-pen" aria-hidden="true">'
                     f'<path d="M17 3a2.828 2.828 0 1 1 4 4L7.5 20.5 2 22l1.5-5.5L17 3z"/></svg></p></div>')
        else:
            media = f'''<div class="relative h-44 flex items-center justify-center" style="background:radial-gradient(circle at 50% 40%,rgba(99,102,241,.35),rgba(14,11,28,0) 70%)">
            <div class="absolute inset-x-6 bottom-5 opacity-60">{_bars(80, 55)}</div>
            <div class="relative w-16 h-16 rounded-2xl bg-gradient-to-br from-blue-500 to-violet-500 flex items-center justify-center text-white shadow-lg shadow-violet-900/40">{_icon(ic, "w-8 h-8")}</div>
          </div>'''
        out.append(f"""
        <div class="lp-feat snap-start shrink-0 w-[78%] sm:w-[320px] rounded-2xl border border-white/10 bg-white/[0.04] overflow-hidden flex flex-col">
          {media}
          <div class="p-5 flex-1">
            <h3 class="font-bold text-base text-sky-300 mb-1.5">{_html.escape(title)}</h3>
            {f'<p class="text-[9.8px] text-slate-300 leading-relaxed">{_html.escape(desc)}</p>' if desc and ic not in ("account", "video") else ''}
          </div>
        </div>""")
    return "".join(out)


_CIRC = 2 * 3.14159 * 34


def _ring_demo(score: int, gid: str) -> str:
    """Anneau de score qui se remplit (voir lpPlay) ; sans JavaScript il s'affiche déjà rempli."""
    off = _CIRC * (1 - score / 100)
    return (
        f'<div class="relative w-20 h-20 shrink-0"><svg viewBox="0 0 80 80" class="w-20 h-20 -rotate-90">'
        f'<circle cx="40" cy="40" r="34" fill="none" stroke="rgba(255,255,255,.12)" stroke-width="8"/>'
        f'<circle cx="40" cy="40" r="34" fill="none" stroke="url(#{gid})" stroke-width="8" stroke-linecap="round" '
        f'stroke-dasharray="{_CIRC:.1f}" stroke-dashoffset="{off:.1f}" data-ring="{score}" data-circ="{_CIRC:.1f}"/>'
        f'<defs><linearGradient id="{gid}" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#60A5FA"/><stop offset="1" stop-color="#A78BFA"/></linearGradient></defs></svg>'
        f'<div class="absolute inset-0 flex flex-col items-center justify-center"><span class="text-xl font-extrabold" data-count="{score}">{score}</span>'
        f'<span class="text-[9px] text-slate-400 -mt-0.5">/100</span></div></div>'
    )


def _meter(label: str, pct: int, weak: bool = False) -> str:
    """Ligne « libellé — pourcentage » avec une barre qui se remplit (weak : barre orange, point à améliorer)."""
    tone = "from-amber-400 to-orange-400" if weak else "from-sky-400 to-violet-400"
    return (f'<div class="mb-2.5 last:mb-0"><div class="flex justify-between text-[11px] mb-1"><span class="text-slate-300">{_html.escape(label)}</span>'
            f'<span class="font-bold text-white"><span data-count="{pct}">{pct}</span>%</span></div>'
            f'<div class="h-1.5 rounded-full bg-white/10 overflow-hidden"><div class="h-full rounded-full bg-gradient-to-r {tone}" data-w="{pct}" style="width:{pct}%"></div></div></div>')


def _stat(label: str, value: float, dec: int = 0, suffix: str = "", fmt: str | None = None) -> str:
    shown = fmt if fmt is not None else f"{value:.{dec}f}{suffix}"
    return (f'<div class="rounded-xl border border-white/10 bg-white/[0.05] px-3 py-2.5"><p class="text-[10px] text-slate-400 truncate">{_html.escape(label)}</p>'
            f'<p class="text-lg font-extrabold leading-tight"><span data-count="{value}" data-dec="{dec}" data-suf="{_html.escape(suffix)}">{shown}</span></p></div>')


def _step_panels(tt) -> list[str]:
    """
    Les trois étapes de « Comment ça marche » : maquettes animées (compteurs, anneaux, barres, laser de scan, stylo) avec des
    chiffres d'EXEMPLE (aucune donnée réelle), inspirées de l'exemple d'analyse présenté plus haut.
    """
    e = lambda key: _html.escape(tt(key))  # noqa: E731
    card = "rounded-xl border border-white/10 bg-white/[0.05] p-4"
    tag = f'<p class="text-[10px] uppercase tracking-wider text-slate-500 text-right mb-2">{e("lp_d_example")}</p>'
    pen_svg = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="#7DD3FC" stroke-width="2" stroke-linecap="round" '
               'stroke-linejoin="round" class="lp-pen" aria-hidden="true"><path d="M17 3a2.828 2.828 0 1 1 4 4L7.5 20.5 2 22l1.5-5.5L17 3z"/></svg>')

    # 1 — Connecte ton compte : profil, statistiques et notes par catégorie
    p1 = f"""{tag}<div class="relative overflow-hidden rounded-2xl border border-white/10 bg-white/[0.05]">
      <div class="p-4 flex items-center gap-3">
        <img src="/static/demo-avatar.jpg" alt="" width="48" height="48" class="w-12 h-12 rounded-full object-cover ring-2 ring-violet-400/60" loading="lazy">
        <div class="min-w-0 flex-1"><p class="font-bold truncate">hastag24</p><p class="text-xs text-slate-400 truncate">@hastag2492</p></div>
        <span class="shrink-0 text-[11px] font-bold text-emerald-400 bg-emerald-400/10 rounded-full px-2.5 py-1">✓ {e("lp_d_connected")}</span>
      </div>
      <div class="grid grid-cols-3 gap-2 px-4">
        {_stat(tt("lp_d_followers"), 728.7, 1, "K")}{_stat(tt("lp_d_likes"), 339.8, 1, "K")}{_stat(tt("lp_d_engagement"), 8.4, 1, "%")}
      </div>
      <div class="p-4 flex items-center gap-4">
        {_ring_demo(78, "lpg-a")}
        <div class="flex-1 min-w-0">{_meter(tt("lp_d_hook"), 82)}{_meter(tt("lp_d_consistency"), 64)}{_meter(tt("lp_d_hashtags"), 71)}</div>
      </div>
      <span class="lp-laser" aria-hidden="true"></span></div>"""

    # 2 — Analyse une vidéo : la vidéo en lecture avec le laser, score et notes
    p2 = f"""{tag}<div class="grid grid-cols-5 gap-3">
      <div class="col-span-2 relative rounded-xl overflow-hidden border border-white/10 aspect-[9/14] bg-black">
        <video class="w-full h-full object-cover" style="object-position:50% 20%" src="/static/video-demo.mp4" poster="/static/video-demo-poster.jpg" muted loop playsinline preload="metadata" aria-hidden="true"></video>
        <span class="lp-laser" aria-hidden="true"></span>
        <span class="absolute bottom-2 left-2 text-[10px] font-bold bg-black/60 rounded px-1.5 py-0.5">0:25</span>
      </div>
      <div class="col-span-3 space-y-3">
        <div class="{card} flex items-center gap-3">{_ring_demo(72, "lpg-b")}<div class="min-w-0"><p class="text-[10px] text-slate-400">{e("lp_d_retention")}</p><p class="text-xl font-extrabold"><span data-count="64">64</span>%</p></div></div>
        <div class="{card}">{_meter(tt("lp_d_hook"), 85)}{_meter(tt("lp_d_rhythm"), 70)}{_meter(tt("lp_d_flow"), 64)}</div>
        <div class="grid grid-cols-2 gap-2">
          <div class="rounded-xl border border-white/10 bg-white/[0.05] px-3 py-2"><p class="text-[10px] font-bold text-emerald-400 leading-tight">✓ {e("lp_mock_strengths")}</p><p class="text-lg font-extrabold"><span data-count="3">3</span></p></div>
          <div class="rounded-xl border border-white/10 bg-white/[0.05] px-3 py-2"><p class="text-[10px] font-bold text-amber-400 leading-tight">▲ {e("lp_mock_weak")}</p><p class="text-lg font-extrabold"><span data-count="2">2</span></p></div>
        </div></div></div>"""

    # 3 — Écris le script : l'accroche s'écrit au stylo, puis les scènes apparaissent une à une
    hook = _html.escape(tt("lp_d_demo_hook"), quote=True)
    scenes = "".join(
        f'<div class="lp-seq {card} !py-3"><div class="flex justify-between text-[11px] mb-1.5"><span class="font-bold text-violet-300">🎬 {e("lp_mock_scene")} {n}</span>'
        f'<span class="text-slate-400">{rng}</span></div><div class="h-1.5 rounded-full bg-white/10 overflow-hidden"><div class="h-full rounded-full bg-gradient-to-r from-violet-400 to-sky-400" data-w="{w}" style="width:{w}%"></div></div></div>'
        for n, rng, w in ((1, "0–3 s", 14), (2, "3–15 s", 52), (3, "15–25 s", 100)))
    p3 = f"""{tag}<div class="space-y-3">
      <div class="{card}"><p class="text-xs font-bold text-sky-300 mb-2">🎯 {e("lp_mock_hook")}</p>
        <p class="text-[13px] leading-relaxed text-slate-100" data-type="{hook}"><span class="lp-t-out">{hook}</span>{pen_svg}</p></div>
      {scenes}
      <div class="grid grid-cols-3 gap-2">{_stat(tt("lp_d_duration"), 25, 0, " s")}{_stat("Hashtags", 8)}{_stat(tt("lp_d_hook"), 91, 0, "/100")}</div></div>"""
    return [p1, p2, p3]


def _testimonial_card(tt, i: int) -> str:
    gradient = _GRADIENTS[(i - 1) % len(_GRADIENTS)]
    name = tt(f"testimonial_{i}_name")
    image = (f'<img src="/static/testimonials/{i}.png" alt="" class="w-full h-28 sm:h-40 object-cover object-top" loading="lazy" />'
             if i <= TESTIMONIAL_PROOF_IMAGE_COUNT else "")
    return f'''<div class="testimonial-card bg-white/[0.05] border border-white/10 rounded-2xl overflow-hidden">
              {image}
              <div class="p-4 sm:p-6">
                <p class="text-xs sm:text-sm text-slate-200 leading-relaxed mb-3 sm:mb-4">"{tt(f"testimonial_{i}_quote")}"</p>
                <div class="flex items-center gap-2 sm:gap-3">
                  <div class="w-8 h-8 sm:w-10 sm:h-10 rounded-full bg-gradient-to-br {gradient} flex items-center justify-center text-white font-bold text-xs sm:text-sm flex-shrink-0">{name[0]}</div>
                  <div>
                    <p class="font-semibold text-xs sm:text-sm text-white">{name}</p>
                    <p class="text-[11px] sm:text-xs text-slate-400">{tt(f"testimonial_{i}_role")}</p>
                  </div>
                </div>
              </div>
            </div>'''


def render_home(lang: str, tt, lang_menu: str, pricing_html: str, site_url: str, violet_css: str) -> str:
    esc = _html.escape
    steps = [(tt("hiw_1_title"), tt("hiw_1_desc")), (tt("hiw_2_title"), tt("hiw_2_desc")), (tt("hiw_3_title"), tt("hiw_3_desc"))]
    panels = _step_panels(tt)
    steps_html = "".join(f"""
          <button type="button" class="lp-step w-full text-left py-5 border-b border-white/10 {'is-on' if i == 0 else ''}" data-i="{i}">
            <span class="block text-[11px] font-bold tracking-widest text-sky-400 mb-1">{i + 1:02d}</span>
            <span class="lp-step-title block text-xl sm:text-2xl font-bold">{esc(title)}</span>
            <span class="lp-step-desc block text-sm text-slate-300 leading-relaxed mt-2">{esc(desc)}</span>
          </button>""" for i, (title, desc) in enumerate(steps))
    panels_html = "".join(f'<div class="lp-panel {"is-on" if i == 0 else ""}" data-i="{i}">{p}</div>' for i, p in enumerate(panels))
    testimonials = "".join(_testimonial_card(tt, i) for i in list(range(1, TESTIMONIAL_TOTAL_COUNT + 1)) * 2)
    faq_keys = [("faq_q1", "faq_a1"), ("faq_q4", "faq_a4"), ("faq_q8", "faq_a8"), ("faq_q9", "faq_a9"),
                ("faq_q10", "faq_a10"), ("faq_q13", "faq_a13"), ("faq_q5", "faq_a5")]
    faq_html = ""
    for q, a in faq_keys:
        extra = ' <a href="mailto:contact.wilapp@proton.me" class="text-sky-300 font-medium hover:text-white">contact.wilapp@proton.me</a>.' if q == "faq_q5" else ""
        faq_html += f"""
              <details class="group rounded-2xl border border-white/10 bg-white/[0.04] p-5 sm:p-6">
                <summary class="font-semibold cursor-pointer list-none flex items-center justify-between gap-4">{tt(q)}
                  <span class="flex-shrink-0 text-sky-300 text-xl leading-none group-open:rotate-45 transition-transform">+</span></summary>
                <p class="text-slate-300 text-sm leading-relaxed mt-3">{tt(a)}{extra}</p>
              </details>"""

    nav_links = f"""
              <a href="#features" class="hover:text-white">{tt("nav_services")}</a>
              <a href="#how-it-works" class="hover:text-white">{tt("nav_how_it_works")}</a>
              <a href="#pricing" class="hover:text-white">{tt("nav_pricing")}</a>
              <a href="#faq" class="hover:text-white">{tt("nav_faq")}</a>"""

    return f"""
    <html lang="{lang}">
      <head>
        <meta charset="utf-8">
        <title>{esc(tt("seo_title"))}</title>
        <meta name="description" content="{esc(tt("seo_desc"), quote=True)}">
        <link rel="canonical" href="{site_url}/">
        <meta property="og:type" content="website">
        <meta property="og:site_name" content="Wil App">
        <meta property="og:title" content="{esc(tt("seo_title"), quote=True)}">
        <meta property="og:description" content="{esc(tt("seo_desc"), quote=True)}">
        <meta property="og:url" content="{site_url}/">
        <meta property="og:image" content="{site_url}/static/logo-mark.png">
        <link rel="icon" type="image/x-icon" href="/favicon.ico?v=2">
        <link rel="icon" type="image/png" sizes="192x192" href="/static/favicon-192.png?v=2">
        <link rel="apple-touch-icon" href="/static/favicon-192.png?v=2">
        <meta name="viewport" content="width=device-width, initial-scale=1">
        <link rel="preconnect" href="https://fonts.googleapis.com">
        <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800&display=swap" rel="stylesheet">
        <script src="https://cdn.tailwindcss.com"></script>
        <script>
          tailwind.config = {{ theme: {{ extend: {{ fontFamily: {{ sans: ['Inter', 'system-ui', 'sans-serif'] }} }} }} }};
        </script>
        <script src="https://cdnjs.cloudflare.com/ajax/libs/three.js/r128/three.min.js" defer></script>
        <script src="/static/hero3d.js" defer></script>
        <style>
          html {{ overflow-x: hidden; scroll-behavior: smooth; }}
          body {{ font-family: 'Inter', system-ui, sans-serif; -webkit-font-smoothing: antialiased; -moz-osx-font-smoothing: grayscale; }}
          {violet_css}
          #hero-3d {{ opacity: 0; transition: opacity 1.2s ease; }}
          #hero-3d.ready {{ opacity: .4; }}
          section[id] {{ scroll-margin-top: 90px; }}
          .reveal {{ opacity: 0; transform: translateY(28px); transition: opacity 0.7s ease, transform 0.7s ease; }}
          .reveal.is-visible {{ opacity: 1; transform: translateY(0); }}
          @media (prefers-reduced-motion: reduce) {{ .reveal {{ opacity: 1; transform: none; transition: none; }} html {{ scroll-behavior: auto; }} }}
          .testimonial-track, .lp-track {{ display: flex; gap: 1rem; overflow-x: auto; scroll-behavior: smooth; -webkit-overflow-scrolling: touch; scrollbar-width: none; padding: 0 0.25rem; }}
          .testimonial-track::-webkit-scrollbar, .lp-track::-webkit-scrollbar {{ display: none; }}
          .lp-track {{ scroll-snap-type: x mandatory; }}
          .testimonial-card {{ flex-shrink: 0; width: 220px; }}
          @media (min-width: 640px) {{ .testimonial-card {{ width: 270px; }} }}
          .lp-step {{ opacity: .45; transition: opacity .25s; cursor: pointer; }}
          .lp-step:hover, .lp-step.is-on {{ opacity: 1; }}
          .lp-step .lp-step-desc {{ display: none; }}
          .lp-step.is-on .lp-step-desc {{ display: block; }}
          .lp-panel {{ display: none; }}
          .lp-panel.is-on {{ display: block; animation: lpIn .45s ease; }}
          .lp-laser {{ position: absolute; left: 0; right: 0; top: 0; height: 2px; pointer-events: none; background: linear-gradient(90deg, transparent, #38BDF8 20%, #A78BFA 50%, #38BDF8 80%, transparent); box-shadow: 0 0 10px 2px rgba(56,189,248,.85), 0 0 26px 8px rgba(139,92,246,.45); animation: lpScan 2.4s ease-in-out infinite alternate; }}
          .lp-laser::before {{ content: ""; position: absolute; left: 0; right: 0; bottom: 2px; height: 46px; background: linear-gradient(to top, rgba(56,189,248,.22), transparent); }}
          @keyframes lpScan {{ from {{ top: 0; }} to {{ top: calc(100% - 2px); }} }}
          @media (prefers-reduced-motion: reduce) {{ .lp-laser {{ animation: none; display: none; }} }}
          .lp-pen {{ display: inline-block; width: 17px; height: 17px; vertical-align: -3px; margin-left: 2px; transform: rotate(-6deg); filter: drop-shadow(0 0 4px rgba(56,189,248,.7)); }}
          .lp-pen.is-writing {{ animation: lpWrite .32s ease-in-out infinite alternate; }}
          @keyframes lpWrite {{ from {{ transform: translate(0, 1px) rotate(-10deg); }} to {{ transform: translate(2px, -2px) rotate(-2deg); }} }}
          .lp-seq {{ transition: opacity .45s ease, transform .45s ease; }}
          .lp-seq.is-hidden {{ opacity: 0; transform: translateY(8px); }}
          .lp-hbtn {{ color: #94A3B8; transition: background .2s, color .2s; cursor: pointer; }}
          .lp-hbtn:hover {{ color: #fff; }}
          .lp-hbtn.is-on {{ background: rgba(255,255,255,.1); color: #fff; }}
          .lp-hviews {{ display: grid; }}
          .lp-hv {{ grid-area: 1 / 1; visibility: hidden; opacity: 0; pointer-events: none; transition: opacity .35s ease, visibility .35s; }}
          .lp-hv.is-on {{ visibility: visible; opacity: 1; pointer-events: auto; }}
          @media (max-width: 639px) {{ .lp-hviews {{ display: block; }} .lp-hv {{ display: none; }} .lp-hv.is-on {{ display: block; }} }}
          @keyframes lpIn {{ from {{ opacity: 0; transform: translateY(10px); }} to {{ opacity: 1; transform: none; }} }}
          .lp-pill {{ background: rgba(255,255,255,.06); border: 1px solid rgba(255,255,255,.12); backdrop-filter: blur(14px); -webkit-backdrop-filter: blur(14px); }}
        </style>
      </head>
      <body class="text-white antialiased overflow-x-hidden" style="background:#07060F;">

        <!-- Barre flottante -->
        <div class="fixed top-3 sm:top-4 inset-x-3 sm:inset-x-6 z-40">
          <nav class="lp-pill max-w-5xl mx-auto rounded-full flex items-center justify-between pl-4 pr-2 py-2">
            <a href="/" class="flex items-center gap-2 shrink-0">
              <img src="/static/logo-mark.png" alt="" width="32" height="32" class="w-8 h-8 rounded-full">
              <span class="font-bold text-lg">Wil App</span>
            </a>
            <div class="hidden md:flex items-center gap-7 text-sm font-medium text-slate-200">{nav_links}
              {lang_menu}
            </div>
            <div class="flex items-center gap-1.5">
              <a href="/app" class="hidden sm:inline-block px-3 py-2 text-sm font-semibold text-slate-200 hover:text-white">{tt("nav_login")}</a>
              <a href="/app" class="px-4 py-2 rounded-full bg-blue-600 text-white text-sm font-bold hover:bg-violet-600 transition whitespace-nowrap">{tt("lp_cta_try")}</a>
              <details class="md:hidden relative">
                <summary class="list-none cursor-pointer p-2 text-white">
                  <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" class="w-6 h-6"><path stroke-linecap="round" stroke-linejoin="round" d="M3.75 6.75h16.5M3.75 12h16.5M3.75 17.25h16.5" /></svg>
                </summary>
                <div class="fixed right-4 top-20 w-56 bg-white border border-slate-200 rounded-xl shadow-lg py-2 z-50 text-sm font-medium text-slate-600">
                  <a href="#features" class="block px-4 py-2 hover:bg-slate-50 hover:text-slate-900">{tt("nav_services")}</a>
                  <a href="#how-it-works" class="block px-4 py-2 hover:bg-slate-50 hover:text-slate-900">{tt("nav_how_it_works")}</a>
                  <a href="#pricing" class="block px-4 py-2 hover:bg-slate-50 hover:text-slate-900">{tt("nav_pricing")}</a>
                  <a href="#faq" class="block px-4 py-2 hover:bg-slate-50 hover:text-slate-900">{tt("nav_faq")}</a>
                  <a href="/app" class="block px-4 py-2 hover:bg-slate-50 hover:text-slate-900">{tt("nav_login")}</a>
                  <div class="border-t border-slate-100 mt-2 pt-2">{lang_menu}</div>
                </div>
              </details>
            </div>
          </nav>
        </div>

        <!-- Hero -->
        <div class="relative overflow-hidden" style="background: radial-gradient(ellipse 80% 60% at 50% 0%, rgba(37,99,235,.35) 0%, rgba(76,29,149,.25) 40%, #07060F 75%);">
          <canvas id="hero-3d" class="absolute inset-0 w-full h-full" aria-hidden="true"></canvas>
          <header class="relative z-10 max-w-4xl mx-auto text-center px-6 pt-32 sm:pt-40 pb-12 sm:pb-16">
            <div class="lp-pill inline-block px-3 sm:px-4 py-1.5 rounded-full text-sky-200 text-[11px] sm:text-xs font-semibold mb-5 sm:mb-6">{tt("hero_badge")}</div>
            <h1 class="text-[1.65rem] sm:text-6xl font-extrabold tracking-tight leading-[1.12] sm:leading-[1.08] mb-4 sm:mb-5">
              {tt("hero_title_1")}<span class="bg-gradient-to-r from-sky-400 to-blue-500 bg-clip-text text-transparent" style="padding-right:.1em">{tt("hero_title_2")}</span>
            </h1>
            <p class="text-sm sm:text-lg text-slate-300 mb-9 leading-relaxed max-w-2xl mx-auto">{tt("hero_subtitle")}</p>
            <div class="flex flex-col items-center gap-3">
              <a href="/app" class="inline-flex items-center justify-center px-10 py-4 rounded-full bg-blue-600 text-white text-base sm:text-lg font-bold shadow-lg shadow-blue-600/30 hover:bg-violet-600 hover:-translate-y-0.5 transition-all duration-200">{tt("hero_cta_start")}</a>
              <p class="text-xs text-slate-400 max-w-md">{tt("trust_line")}</p>
            </div>
          </header>
          <div class="relative z-10 pb-16 sm:pb-24">{_app_mock(tt)}</div>
        </div>

        <div class="max-w-6xl mx-auto px-4 sm:px-6">

          <!-- Fonctionnalités (carrousel) -->
          <section id="features" class="py-14 sm:py-20">
            <div class="flex items-end justify-between gap-4 mb-8 sm:mb-10">
              <h2 class="text-2xl sm:text-4xl font-bold leading-tight max-w-2xl">{tt("lp_features_title")}</h2>
              <div class="flex gap-2 shrink-0">
                <button type="button" onclick="lpScroll(-1)" aria-label="{tt("results_prev")}" class="w-10 h-10 rounded-full lp-pill hover:bg-white/15 transition">‹</button>
                <button type="button" onclick="lpScroll(1)" aria-label="{tt("results_next")}" class="w-10 h-10 rounded-full lp-pill hover:bg-white/15 transition">›</button>
              </div>
            </div>
            <div id="lp-feats" class="lp-track pb-2">{_feature_cards(tt)}</div>
          </section>

          <!-- Comment ça marche -->
          <section id="how-it-works" class="py-12 sm:py-20 border-t border-white/10">
            <h2 class="text-2xl sm:text-4xl font-bold mb-3">{tt("hiw_title")}</h2>
            <div class="grid md:grid-cols-2 gap-8 md:gap-14 items-start mt-8">
              <div class="border-t border-white/10">{steps_html}</div>
              <div class="rounded-2xl border border-white/10 p-4 sm:p-6 md:sticky md:top-28" style="background:radial-gradient(circle at 70% 0%,rgba(99,102,241,.25),rgba(14,11,28,.9) 60%)">{panels_html}</div>
            </div>
          </section>

          <!-- Résultats & témoignages -->
          <section id="results" class="py-12 sm:py-20 border-t border-white/10">
            <h2 class="text-2xl sm:text-4xl font-bold text-center mb-3">{tt("results_title")}</h2>
            <p class="text-sm sm:text-base text-slate-400 text-center mb-10 sm:mb-12">{tt("results_subtitle")}</p>
          </section>
          <div class="relative w-screen left-1/2 -translate-x-1/2 py-2 -mt-10 sm:-mt-12 mb-10 sm:mb-20">
            <button onclick="scrollTestimonials(-1)" aria-label="{tt("results_prev")}" type="button"
                    class="absolute left-2 sm:left-6 top-1/2 -translate-y-1/2 z-10 w-9 h-9 rounded-full lp-pill flex items-center justify-center text-white hover:bg-white/20 active:scale-90 transition">‹</button>
            <div id="testimonial-track" class="testimonial-track">{testimonials}</div>
            <button onclick="scrollTestimonials(1)" aria-label="{tt("results_next")}" type="button"
                    class="absolute right-2 sm:right-6 top-1/2 -translate-y-1/2 z-10 w-9 h-9 rounded-full lp-pill flex items-center justify-center text-white hover:bg-white/20 active:scale-90 transition">›</button>
          </div>

          <!-- Tarifs -->
          <section id="pricing" class="py-12 sm:py-20 border-t border-white/10">
            <h2 class="text-2xl sm:text-4xl font-bold text-center mb-2">{tt("plan_section_title")}</h2>
            <p class="text-sm sm:text-base text-slate-400 text-center mb-10 sm:mb-12">{tt("plan_section_sub")}</p>
            {pricing_html}
          </section>

          <!-- FAQ -->
          <section id="faq" class="py-14 sm:py-20 border-t border-white/10">
            <h2 class="text-2xl sm:text-4xl font-bold text-center mb-10 sm:mb-12">{tt("faq_title")}</h2>
            <div class="max-w-3xl mx-auto space-y-3">{faq_html}
            </div>
            <div class="text-center mt-10">
              <p class="text-slate-400 text-sm mb-3">{tt("lp_faq_more")}</p>
              <a href="/contact" class="inline-block px-6 py-2.5 rounded-full lp-pill text-sm font-bold hover:bg-white/15 transition">{tt("nav_contact")} →</a>
            </div>
          </section>

          <!-- Appel final -->
          <section class="py-10 sm:py-16">
            <div class="rounded-3xl border border-white/10 text-center px-6 py-12 sm:py-16" style="background:radial-gradient(ellipse at 50% 0%,rgba(37,99,235,.4),rgba(76,29,149,.25) 55%,rgba(14,11,28,.9))">
              <h2 class="text-2xl sm:text-4xl font-extrabold mb-3">{tt("lp_cta_title")}</h2>
              <p class="text-slate-300 text-sm sm:text-base mb-8">{tt("lp_cta_sub")}</p>
              <a href="/app" class="inline-flex items-center justify-center px-10 py-4 rounded-full bg-blue-600 text-white text-base sm:text-lg font-bold shadow-lg shadow-blue-600/30 hover:bg-violet-600 hover:-translate-y-0.5 transition-all duration-200">{tt("hero_cta_start")}</a>
            </div>
          </section>
        </div>

        <footer class="border-t border-white/10 mt-6" style="background:#05040B;">
          <div class="max-w-6xl mx-auto px-6 py-10 sm:py-14 grid grid-cols-2 sm:grid-cols-3 gap-6 sm:gap-10">
            <div class="col-span-2 sm:col-span-1">
              <div class="flex items-center gap-2 mb-3">
                <img src="/static/logo-mark.png" alt="" width="36" height="36" class="w-9 h-9 rounded-full">
                <span class="font-bold text-lg">Wil App</span>
              </div>
              <p class="text-sm text-slate-400 leading-relaxed mb-4">{tt("hero_subtitle")}</p>
              <a href="https://wa.me/447446953451" target="_blank" rel="noopener"
                 class="inline-flex items-center gap-2 px-4 py-2 rounded-full lp-pill hover:bg-white/15 transition text-sm font-medium">
                <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="currentColor" class="w-4 h-4">
                  <path d="M12.04 2c-5.52 0-10 4.48-10 10 0 1.77.46 3.44 1.26 4.89L2 22l5.25-1.28A9.96 9.96 0 0012.04 22c5.52 0 10-4.48 10-10s-4.48-10-10-10zm0 18.2c-1.6 0-3.14-.43-4.47-1.24l-.32-.19-3.12.76.79-3.04-.2-.31A8.18 8.18 0 013.84 12c0-4.53 3.68-8.2 8.2-8.2s8.2 3.68 8.2 8.2-3.67 8.2-8.2 8.2zm4.5-6.13c-.25-.12-1.45-.72-1.68-.8-.23-.08-.39-.12-.56.12-.16.25-.64.8-.78.96-.14.16-.29.18-.53.06-.25-.12-1.05-.39-1.99-1.23-.74-.66-1.23-1.47-1.38-1.72-.14-.25-.02-.38.11-.51.11-.11.25-.29.37-.43.12-.14.16-.25.25-.41.08-.16.04-.31-.02-.43-.06-.12-.56-1.35-.77-1.85-.2-.48-.41-.42-.56-.43h-.48c-.16 0-.43.06-.65.31-.23.25-.86.84-.86 2.05s.88 2.38 1 2.55c.12.16 1.73 2.64 4.19 3.7.59.25 1.05.4 1.41.52.59.19 1.13.16 1.55.1.47-.07 1.45-.59 1.66-1.16.2-.57.2-1.06.14-1.16-.06-.1-.22-.16-.47-.28z"/>
                </svg>
                {tt("footer_whatsapp")}
              </a>
            </div>
            <div>
              <h4 class="font-semibold mb-3 text-sm">{tt("footer_col_product")}</h4>
              <ul class="space-y-2 text-sm text-slate-400">
                <li><a href="/services" class="hover:text-white transition">{tt("nav_services")}</a></li>
                <li><a href="/pricing" class="hover:text-white transition">{tt("nav_pricing")}</a></li>
                <li><a href="#faq" class="hover:text-white transition">{tt("nav_faq")}</a></li>
              </ul>
            </div>
            <div>
              <h4 class="font-semibold mb-3 text-sm">{tt("footer_col_info")}</h4>
              <ul class="space-y-2 text-sm text-slate-400">
                <li><a href="/about" class="hover:text-white transition">{tt("nav_about")}</a></li>
                <li><a href="/contact" class="hover:text-white transition">{tt("nav_contact")}</a></li>
                <li><a href="/terms" class="hover:text-white transition">{tt("footer_terms")}</a></li>
                <li><a href="/privacy" class="hover:text-white transition">{tt("footer_privacy")}</a></li>
              </ul>
            </div>
          </div>
          <div class="border-t border-white/10 text-center py-4 sm:py-6 px-6 text-xs text-slate-500">
            © 2026 Wil App. {tt("footer_rights")}
          </div>
        </footer>

        <script>
          // Cartes en fondu au défilement
          (function () {{
            var els = document.querySelectorAll('.reveal');
            if (!('IntersectionObserver' in window) || !els.length) {{ els.forEach(function (e) {{ e.classList.add('is-visible'); }}); return; }}
            var ob = new IntersectionObserver(function (entries) {{
              entries.forEach(function (en) {{ if (en.isIntersecting) {{ en.target.classList.add('is-visible'); ob.unobserve(en.target); }} }});
            }}, {{ threshold: 0.15, rootMargin: '0px 0px -40px 0px' }});
            els.forEach(function (e) {{ ob.observe(e); }});
          }})();

          // Fonctionnalités : flèches du carrousel
          window.lpScroll = function (dir) {{
            var t = document.getElementById('lp-feats'); if (!t) return;
            var c = t.querySelector('.lp-feat');
            t.scrollBy({{ left: dir * ((c ? c.offsetWidth : 300) + 16), behavior: 'smooth' }});
          }};

          // « Rédaction de script » : le texte de la formation s'écrit au fur et à mesure, avec un stylo, en boucle
          (function () {{
            var box = document.getElementById('lp-pen-text');
            if (!box) return;
            var out = box.querySelector('.lp-pen-out'), pen = document.getElementById('lp-pen');
            var full = box.getAttribute('data-full') || '';
            if (!full || (window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches)) return;  // texte complet, sans animation
            var i = 0, timer = null, visible = false;
            function step() {{
              timer = null;
              if (!visible) return;
              if (i <= full.length) {{
                out.textContent = full.slice(0, i); i++;
                pen.classList.add('is-writing');
                timer = setTimeout(step, 12 + Math.random() * 22);
              }} else {{
                pen.classList.remove('is-writing');
                timer = setTimeout(function () {{ i = 0; step(); }}, 3800);
              }}
            }}
            out.textContent = '';
            if ('IntersectionObserver' in window) {{
              new IntersectionObserver(function (es) {{
                visible = es[0].isIntersecting;
                if (visible && !timer) step();
              }}, {{ threshold: 0.3 }}).observe(box);
            }} else {{ visible = true; step(); }}
          }})();

          // Animations des maquettes (compteurs, anneaux, barres, scènes, stylo, vidéo) : partagées par le héros et « Comment ça marche »
          (function () {{
            var lang = document.documentElement.lang || 'fr';
            var reduce = !!(window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches);
            function nf(v, d) {{
              try {{ return new Intl.NumberFormat(lang, {{ minimumFractionDigits: d, maximumFractionDigits: d }}).format(v); }} catch (e) {{ return v.toFixed(d); }}
            }}
            function stopPanel(p) {{
              p.querySelectorAll('[data-type]').forEach(function (b) {{ if (b._t) {{ clearTimeout(b._t); b._t = null; }} }});
              p.querySelectorAll('[data-count]').forEach(function (el) {{ if (el._raf) {{ cancelAnimationFrame(el._raf); el._raf = null; }} }});
              p.querySelectorAll('.lp-seq').forEach(function (el) {{ if (el._t) {{ clearTimeout(el._t); el._t = null; }} }});
              var v = p.querySelector('video'); if (v) v.pause();
            }}
            function playPanel(p) {{
              stopPanel(p);
              if (reduce) {{ var rv = p.querySelector('video'); if (rv) {{ var rp = rv.play(); if (rp && rp.catch) rp.catch(function () {{}}); }} return; }}
              p.querySelectorAll('[data-count]').forEach(function (el) {{
                var to = parseFloat(el.getAttribute('data-count')), d = +(el.getAttribute('data-dec') || 0), suf = el.getAttribute('data-suf') || '', t0 = null;
                function f(ts) {{
                  if (t0 === null) t0 = ts;
                  var k = Math.min(1, (ts - t0) / 1100); k = 1 - Math.pow(1 - k, 3);
                  el.textContent = nf(to * k, d) + suf;
                  if (k < 1) el._raf = requestAnimationFrame(f);
                }}
                el.textContent = nf(0, d) + suf; el._raf = requestAnimationFrame(f);
              }});
              p.querySelectorAll('[data-w]').forEach(function (el) {{
                el.style.transition = 'none'; el.style.width = '0%'; void el.offsetWidth;
                el.style.transition = 'width 1s ease-out'; el.style.width = el.getAttribute('data-w') + '%';
              }});
              p.querySelectorAll('[data-ring]').forEach(function (c) {{
                var circ = parseFloat(c.getAttribute('data-circ')), score = +c.getAttribute('data-ring');
                c.style.transition = 'none'; c.style.strokeDashoffset = circ; void c.getBoundingClientRect();
                c.style.transition = 'stroke-dashoffset 1.1s ease-out'; c.style.strokeDashoffset = circ * (1 - score / 100);
              }});
              p.querySelectorAll('.lp-seq').forEach(function (el, k) {{
                el.classList.add('is-hidden'); el._t = setTimeout(function () {{ el.classList.remove('is-hidden'); }}, 700 + k * 450);
              }});
              p.querySelectorAll('[data-type]').forEach(function (box) {{
                var out = box.querySelector('.lp-t-out'), pen = box.querySelector('.lp-pen'), full = box.getAttribute('data-type') || '', i = 0;
                function step() {{
                  if (i <= full.length) {{
                    out.textContent = full.slice(0, i++); if (pen) pen.classList.add('is-writing');
                    box._t = setTimeout(step, 16 + Math.random() * 24);
                  }} else {{ if (pen) pen.classList.remove('is-writing'); box._t = null; }}
                }}
                out.textContent = ''; step();
              }});
              var v = p.querySelector('video'); if (v) {{ var pr = v.play(); if (pr && pr.catch) pr.catch(function () {{}}); }}
            }}
            window.lpAnim = {{ play: playPanel, stop: stopPanel }};
          }})();

          // Comment ça marche : étape cliquable + défilement automatique doux ; chaque maquette s'anime à son affichage
          (function () {{
            var steps = document.querySelectorAll('.lp-step'), panels = document.querySelectorAll('.lp-panel');
            if (!steps.length) return;
            var playPanel = window.lpAnim.play, stopPanel = window.lpAnim.stop;
            var cur = 0, timer = null, inView = false;
            function show(i) {{
              cur = i;
              steps.forEach(function (s, k) {{ s.classList.toggle('is-on', k === i); }});
              panels.forEach(function (p, k) {{ p.classList.toggle('is-on', k === i); if (k !== i) stopPanel(p); }});
              if (inView) playPanel(panels[i]);
            }}
            function start() {{ stop(); timer = setInterval(function () {{ show((cur + 1) % steps.length); }}, 8000); }}
            function stop() {{ if (timer) {{ clearInterval(timer); timer = null; }} }}
            steps.forEach(function (s) {{ s.addEventListener('click', function () {{ show(+s.getAttribute('data-i')); start(); }}); }});
            start();
            if ('IntersectionObserver' in window) {{
              new IntersectionObserver(function (es) {{
                inView = es[0].isIntersecting;
                if (inView) playPanel(panels[cur]); else stopPanel(panels[cur]);
              }}, {{ threshold: 0.3 }}).observe(panels[0].parentNode);
            }} else {{ inView = true; playPanel(panels[0]); }}
          }})();

          // Maquette du héros : les 4 outils défilent tout seuls (ou au clic)
          (function () {{
            var root = document.getElementById('lp-hero-mock');
            if (!root) return;
            var btns = root.querySelectorAll('.lp-hbtn'), views = root.querySelectorAll('.lp-hv');
            var cur = 0, timer = null, inView = false;
            function show(i) {{
              cur = i;
              btns.forEach(function (b) {{ b.classList.toggle('is-on', +b.getAttribute('data-hv') === i); }});
              views.forEach(function (v, k) {{ v.classList.toggle('is-on', k === i); if (k !== i) window.lpAnim.stop(v); }});
              if (inView) window.lpAnim.play(views[i]);
            }}
            function start() {{ stop(); timer = setInterval(function () {{ show((cur + 1) % views.length); }}, 7000); }}
            function stop() {{ if (timer) {{ clearInterval(timer); timer = null; }} }}
            btns.forEach(function (b) {{ b.addEventListener('click', function () {{ show(+b.getAttribute('data-hv')); start(); }}); }});
            start();
            if ('IntersectionObserver' in window) {{
              new IntersectionObserver(function (es) {{
                inView = es[0].isIntersecting;
                if (inView) window.lpAnim.play(views[cur]); else window.lpAnim.stop(views[cur]);
              }}, {{ threshold: 0.2 }}).observe(root);
            }} else {{ inView = true; window.lpAnim.play(views[cur]); }}
          }})();

          // Témoignages : défilement horizontal continu + flèches
          (function () {{
            var track = document.getElementById('testimonial-track');
            if (!track) return;
            var reduce = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
            var timer = null, resume = null;
            function tick() {{ track.scrollLeft += 1; var half = track.scrollWidth / 2; if (track.scrollLeft >= half) {{ track.scrollLeft -= half; }} }}
            function startAuto() {{ if (reduce || timer) return; timer = setInterval(tick, 30); }}
            function stopAuto() {{ clearInterval(timer); timer = null; }}
            function pauseThenResume() {{ stopAuto(); clearTimeout(resume); resume = setTimeout(startAuto, 4000); }}
            window.scrollTestimonials = function (dir) {{
              pauseThenResume();
              var c = track.querySelector('.testimonial-card');
              track.scrollBy({{ left: dir * ((c ? c.offsetWidth : 260) + 16) * 2, behavior: 'smooth' }});
            }};
            track.addEventListener('pointerdown', pauseThenResume);
            track.addEventListener('touchstart', pauseThenResume, {{ passive: true }});
            track.addEventListener('mouseenter', stopAuto);
            track.addEventListener('mouseleave', startAuto);
            startAuto();
          }})();
        </script>
      </body>
    </html>
    """


# ----------------------------------------------------------------- textes (6 langues), fusionnés dans translations.py
TEXTS: dict[str, dict[str, str]] = {
    "fr": {
        "lp_d_connected": "Connecté",
        "lp_d_followers": "Followers",
        "lp_d_likes": "J'aime",
        "lp_d_engagement": "Engagement",
        "lp_d_hook": "Accroche",
        "lp_d_rhythm": "Rythme",
        "lp_d_flow": "Déroulé",
        "lp_d_consistency": "Régularité",
        "lp_d_hashtags": "Hashtags",
        "lp_d_retention": "Rétention estimée",
        "lp_d_duration": "Durée",
        "lp_d_example": "Exemple",
        "lp_d_demo_hook": "Tu veux créer des vidéos d'histoires virales capables de faire des millions de vues sur TikTok, YouTube, Facebook et Instagram. Mais tu ne sais pas par où commencer ? C'est fini.",
        "lp_script_pitch": "Tu veux créer des vidéos d'histoires virales capables de faire des millions de vues sur TikTok, YouTube, Facebook et Instagram. Mais tu ne sais pas par où commencer ? C'est fini. Avec la formation complète de tiktok kache, tu vas apprendre étape par étape à écrire des scripts de vidéos captivants et émotionnels, créer une voix-off réaliste et engageante, à animer et à monter rapidement. Et ce n'est pas tout. Dans cette formation, tu vas apprendre aussi à créer un compte TikTok et une chaîne YouTube monétisée pour rapidement publier tes contenus afin d'atteindre vite la monétisation. En bonus, avec Wil App, tu analyses ton compte et tes vidéos, et l'IA écrit tes scripts pour que chaque histoire décolle. Lance-toi dès aujourd'hui.",
        "lp_cta_try": "Essayer gratuitement",
        "lp_features_title": "Tout ce qu'il te faut pour créer des vidéos TikTok qui marchent",
        "lp_cta_title": "Prêt à faire décoller ton compte TikTok ?",
        "lp_cta_sub": "Commence gratuitement : 2 analyses offertes chaque mois, sans carte bancaire.",
        "lp_faq_more": "Une autre question ?",
        "lp_mock_score": "Score de viralité",
        "lp_mock_strengths": "Points forts",
        "lp_mock_weak": "À améliorer",
        "lp_mock_hook": "Accroche réécrite",
        "lp_mock_scene": "Scène",
    },
    "en": {
        "lp_d_connected": "Connected",
        "lp_d_followers": "Followers",
        "lp_d_likes": "Likes",
        "lp_d_engagement": "Engagement",
        "lp_d_hook": "Hook",
        "lp_d_rhythm": "Pacing",
        "lp_d_flow": "Flow",
        "lp_d_consistency": "Consistency",
        "lp_d_hashtags": "Hashtags",
        "lp_d_retention": "Estimated retention",
        "lp_d_duration": "Duration",
        "lp_d_example": "Example",
        "lp_d_demo_hook": "Do you want to create viral story videos that can reach millions of views on TikTok, YouTube, Facebook and Instagram? But you don't know where to start? That's over.",
        "lp_script_pitch": "Do you want to create viral story videos that can reach millions of views on TikTok, YouTube, Facebook and Instagram? But you don't know where to start? That's over. With the complete tiktok kache training, you'll learn step by step how to write captivating, emotional video scripts, create a realistic and engaging voice-over, and animate and edit quickly. And that's not all. In this training, you'll also learn how to create a TikTok account and a monetized YouTube channel so you can publish your content fast and reach monetization quickly. As a bonus, with Wil App you analyze your account and your videos, and the AI writes your scripts so every story takes off. Start today.",
        "lp_cta_try": "Try it for free",
        "lp_features_title": "Everything you need to create TikTok videos that work",
        "lp_cta_title": "Ready to grow your TikTok account?",
        "lp_cta_sub": "Start for free: 2 free analyses every month, no credit card.",
        "lp_faq_more": "Still have questions?",
        "lp_mock_score": "Viral score",
        "lp_mock_strengths": "Strengths",
        "lp_mock_weak": "To improve",
        "lp_mock_hook": "Rewritten hook",
        "lp_mock_scene": "Scene",
    },
    "de": {
        "lp_d_connected": "Verbunden",
        "lp_d_followers": "Follower",
        "lp_d_likes": "Likes",
        "lp_d_engagement": "Engagement",
        "lp_d_hook": "Hook",
        "lp_d_rhythm": "Tempo",
        "lp_d_flow": "Ablauf",
        "lp_d_consistency": "Regelmäßigkeit",
        "lp_d_hashtags": "Hashtags",
        "lp_d_retention": "Geschätzte Sehdauer",
        "lp_d_duration": "Dauer",
        "lp_d_example": "Beispiel",
        "lp_d_demo_hook": "Du willst virale Story-Videos erstellen, die auf TikTok, YouTube, Facebook und Instagram Millionen von Aufrufen erreichen können? Aber du weißt nicht, wo du anfangen sollst? Das ist vorbei.",
        "lp_script_pitch": "Du willst virale Story-Videos erstellen, die auf TikTok, YouTube, Facebook und Instagram Millionen von Aufrufen erreichen können? Aber du weißt nicht, wo du anfangen sollst? Das ist vorbei. Mit der kompletten tiktok-kache-Schulung lernst du Schritt für Schritt, fesselnde und emotionale Videoskripte zu schreiben, eine realistische und ansprechende Voice-over zu erstellen und schnell zu animieren und zu schneiden. Und das ist noch nicht alles. In dieser Schulung lernst du auch, ein TikTok-Konto und einen monetarisierten YouTube-Kanal zu erstellen, um deine Inhalte schnell zu veröffentlichen und rasch die Monetarisierung zu erreichen. Als Bonus analysierst du mit Wil App dein Konto und deine Videos, und die KI schreibt deine Skripte, damit jede Geschichte durchstartet. Leg noch heute los.",
        "lp_cta_try": "Kostenlos testen",
        "lp_features_title": "Alles, was du brauchst, um TikTok-Videos zu erstellen, die funktionieren",
        "lp_cta_title": "Bereit, dein TikTok-Konto wachsen zu lassen?",
        "lp_cta_sub": "Starte kostenlos: 2 kostenlose Analysen pro Monat, ohne Kreditkarte.",
        "lp_faq_more": "Noch eine Frage?",
        "lp_mock_score": "Viral-Score",
        "lp_mock_strengths": "Stärken",
        "lp_mock_weak": "Zu verbessern",
        "lp_mock_hook": "Umgeschriebener Hook",
        "lp_mock_scene": "Szene",
    },
    "es": {
        "lp_d_connected": "Conectado",
        "lp_d_followers": "Seguidores",
        "lp_d_likes": "Me gusta",
        "lp_d_engagement": "Interacción",
        "lp_d_hook": "Gancho",
        "lp_d_rhythm": "Ritmo",
        "lp_d_flow": "Desarrollo",
        "lp_d_consistency": "Regularidad",
        "lp_d_hashtags": "Hashtags",
        "lp_d_retention": "Retención estimada",
        "lp_d_duration": "Duración",
        "lp_d_example": "Ejemplo",
        "lp_d_demo_hook": "¿Quieres crear vídeos de historias virales capaces de conseguir millones de visualizaciones en TikTok, YouTube, Facebook e Instagram? Pero no sabes por dónde empezar. Se acabó.",
        "lp_script_pitch": "¿Quieres crear vídeos de historias virales capaces de conseguir millones de visualizaciones en TikTok, YouTube, Facebook e Instagram? Pero no sabes por dónde empezar. Se acabó. Con la formación completa de tiktok kache, aprenderás paso a paso a escribir guiones de vídeo cautivadores y emocionales, a crear una voz en off realista y atractiva, y a animar y editar rápidamente. Y eso no es todo. En esta formación también aprenderás a crear una cuenta de TikTok y un canal de YouTube monetizado para publicar tus contenidos rápidamente y alcanzar pronto la monetización. Como extra, con Wil App analizas tu cuenta y tus vídeos, y la IA escribe tus guiones para que cada historia despegue. Empieza hoy mismo.",
        "lp_cta_try": "Probar gratis",
        "lp_features_title": "Todo lo que necesitas para crear vídeos de TikTok que funcionan",
        "lp_cta_title": "¿Listo para hacer crecer tu cuenta de TikTok?",
        "lp_cta_sub": "Empieza gratis: 2 análisis gratis cada mes, sin tarjeta.",
        "lp_faq_more": "¿Otra pregunta?",
        "lp_mock_score": "Puntuación viral",
        "lp_mock_strengths": "Puntos fuertes",
        "lp_mock_weak": "A mejorar",
        "lp_mock_hook": "Gancho reescrito",
        "lp_mock_scene": "Escena",
    },
    "pt": {
        "lp_d_connected": "Conectado",
        "lp_d_followers": "Seguidores",
        "lp_d_likes": "Gostos",
        "lp_d_engagement": "Interação",
        "lp_d_hook": "Gancho",
        "lp_d_rhythm": "Ritmo",
        "lp_d_flow": "Desenvolvimento",
        "lp_d_consistency": "Regularidade",
        "lp_d_hashtags": "Hashtags",
        "lp_d_retention": "Retenção estimada",
        "lp_d_duration": "Duração",
        "lp_d_example": "Exemplo",
        "lp_d_demo_hook": "Queres criar vídeos de histórias virais capazes de atingir milhões de visualizações no TikTok, YouTube, Facebook e Instagram? Mas não sabes por onde começar? Acabou.",
        "lp_script_pitch": "Queres criar vídeos de histórias virais capazes de atingir milhões de visualizações no TikTok, YouTube, Facebook e Instagram? Mas não sabes por onde começar? Acabou. Com a formação completa do tiktok kache, vais aprender passo a passo a escrever roteiros de vídeo cativantes e emocionais, a criar uma voz off realista e envolvente, e a animar e editar rapidamente. E não é tudo. Nesta formação, vais aprender também a criar uma conta de TikTok e um canal de YouTube monetizado para publicar os teus conteúdos depressa e chegar rapidamente à monetização. Como bónus, com o Wil App analisas a tua conta e os teus vídeos, e a IA escreve os teus roteiros para que cada história descole. Começa hoje mesmo.",
        "lp_cta_try": "Experimentar grátis",
        "lp_features_title": "Tudo o que precisas para criar vídeos de TikTok que funcionam",
        "lp_cta_title": "Pronto para fazer a tua conta de TikTok crescer?",
        "lp_cta_sub": "Começa grátis: 2 análises grátis por mês, sem cartão.",
        "lp_faq_more": "Tens outra pergunta?",
        "lp_mock_score": "Pontuação viral",
        "lp_mock_strengths": "Pontos fortes",
        "lp_mock_weak": "A melhorar",
        "lp_mock_hook": "Gancho reescrito",
        "lp_mock_scene": "Cena",
    },
    "it": {
        "lp_d_connected": "Connesso",
        "lp_d_followers": "Follower",
        "lp_d_likes": "Mi piace",
        "lp_d_engagement": "Engagement",
        "lp_d_hook": "Hook",
        "lp_d_rhythm": "Ritmo",
        "lp_d_flow": "Svolgimento",
        "lp_d_consistency": "Regolarità",
        "lp_d_hashtags": "Hashtag",
        "lp_d_retention": "Retention stimata",
        "lp_d_duration": "Durata",
        "lp_d_example": "Esempio",
        "lp_d_demo_hook": "Vuoi creare video di storie virali capaci di raggiungere milioni di visualizzazioni su TikTok, YouTube, Facebook e Instagram? Ma non sai da dove iniziare? Basta.",
        "lp_script_pitch": "Vuoi creare video di storie virali capaci di raggiungere milioni di visualizzazioni su TikTok, YouTube, Facebook e Instagram? Ma non sai da dove iniziare? Basta. Con la formazione completa di tiktok kache imparerai passo dopo passo a scrivere script video avvincenti ed emozionanti, a creare una voce fuori campo realistica e coinvolgente, e ad animare e montare rapidamente. E non è tutto. In questa formazione imparerai anche a creare un account TikTok e un canale YouTube monetizzato per pubblicare i tuoi contenuti velocemente e raggiungere presto la monetizzazione. Come bonus, con Wil App analizzi il tuo account e i tuoi video, e l'IA scrive i tuoi script perché ogni storia decolli. Inizia oggi stesso.",
        "lp_cta_try": "Prova gratis",
        "lp_features_title": "Tutto ciò che serve per creare video TikTok che funzionano",
        "lp_cta_title": "Pronto a far crescere il tuo account TikTok?",
        "lp_cta_sub": "Inizia gratis: 2 analisi gratuite ogni mese, senza carta.",
        "lp_faq_more": "Un'altra domanda?",
        "lp_mock_score": "Punteggio virale",
        "lp_mock_strengths": "Punti di forza",
        "lp_mock_weak": "Da migliorare",
        "lp_mock_hook": "Hook riscritto",
        "lp_mock_scene": "Scena",
    },
}
