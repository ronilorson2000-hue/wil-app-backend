"""
Forfaits mensuels à crédits (remplace l'abonnement unique).

  Gratuit      2 analyses par mois (vidéo ou compte TikTok), rapport complet
  Découverte   crédits mensuels + tout l'essentiel
  Pro          Découverte + plus de crédits + scripts, accroches, historique, niches tendances, Bibliothèque, Découvrir, formation
  Élite        Pro + encore plus de crédits + groupe VIP / accompagnement personnalisé / audits

Chaque forfait existe en mensuel et en annuel (annuel = 12 mois avec 20 % de remise). Les crédits se renouvellent le 1er de
chaque mois (UTC) et ne sont pas reportés. Les prix dépendent du pays (paliers, voir geo_pricing.py).

Tout est réglable sans toucher au code (variables d'environnement, facultatives) :
  WIL_PRICE_<NIVEAU>_T<PALIER>     prix MENSUEL en euros, ex. WIL_PRICE_PRO_T4=12   (niveaux : DISCOVERY, PRO, ELITE ; paliers 1 à 4)
  WIL_YEARLY_DISCOUNT_PCT          remise annuelle en %, 20 par défaut
  WIL_CREDITS_<NIVEAU>             crédits par mois, ex. WIL_CREDITS_PRO=60
  WIL_COST_<SERVICE>               coût en crédits (VIDEO, ACCOUNT, VIDEOSTATS, TRANSCRIPT, SCRIPT, IMPROVE)
  FREE_ANALYSES_TOTAL              analyses gratuites par mois (2 par défaut)
"""

import os

LEVELS = ("discovery", "pro", "elite")  # du plus petit au plus grand
FREE_MONTHLY_DEFAULT = 2

# Prix mensuels par défaut (euros) : palier 4 (pays à bas revenus) = prix annoncés ; les autres paliers suivent les mêmes
# écarts qu'avant (≈ 0,5 × et 0,7 × le plein tarif, plein tarif ≈ 3,3 × le palier 4).
_MONTHLY = {
    "discovery": {1: 15.0, 2: 11.0, 3: 8.0, 4: 5.0},
    "pro": {1: 40.0, 2: 28.0, 3: 20.0, 4: 12.0},
    "elite": {1: 65.0, 2: 45.0, 3: 33.0, 4: 20.0},
}
_CREDITS = {"discovery": 30, "pro": 100, "elite": 250}
# Coût d'un service en crédits (ce qui est « illimité » pour un abonné — niches tendances, Bibliothèque, Découvrir,
# historique — ne coûte rien).
_COSTS = {"video": 4, "account": 4, "videostats": 2, "transcript": 2, "script": 2, "improve": 1}


def _num(name: str, default: float, minimum: float = 0.0) -> float:
    try:
        value = float(os.getenv(name, "").strip() or default)
    except ValueError:
        return default
    return value if value >= minimum else default


def is_level(level) -> bool:
    return level in LEVELS


def clean_level(level, default: str = "pro") -> str:
    return level if level in LEVELS else default


def credits_for(level: str) -> int:
    return int(_num(f"WIL_CREDITS_{level.upper()}", _CREDITS.get(level, 0)))


def cost_of(service: str) -> int:
    return int(_num(f"WIL_COST_{service.upper()}", _COSTS.get(service, 1)))


def free_monthly() -> int:
    return int(_num("FREE_ANALYSES_TOTAL", FREE_MONTHLY_DEFAULT))


def yearly_discount_pct() -> int:
    return int(_num("WIL_YEARLY_DISCOUNT_PCT", 20, 0))


def monthly_price(level: str, tier: int) -> float:
    default = _MONTHLY[level][tier if tier in (1, 2, 3, 4) else 1]
    value = _num(f"WIL_PRICE_{level.upper()}_T{tier}", default, 0.01)
    return value


def yearly_price(level: str, tier: int) -> float:
    """12 mois avec la remise annuelle, arrondi à l'euro."""
    return float(round(monthly_price(level, tier) * 12 * (100 - yearly_discount_pct()) / 100))


def amount(level: str, tier: int, period: str) -> float:
    """Montant facturé en euros (jamais lu depuis le navigateur : toujours recalculé d'après le pays détecté)."""
    return yearly_price(level, tier) if period == "yearly" else monthly_price(level, tier)


def fmt_eur(value: float) -> str:
    text = f"{value:.2f}".rstrip("0").rstrip(".")
    return f"{text} €"


def catalog(tier: int, cur: str | None = None) -> list[dict]:
    """
    Les trois forfaits payants avec leurs prix au palier du visiteur (pour l'affichage).
    `cur` = devise locale (pays couverts par le mobile money, voir currency.py) ; sans elle, les prix sont en euros.
    """
    from app import currency

    def show(eur: float) -> str:
        return currency.price_label(eur, cur) if cur else fmt_eur(eur)

    out = []
    for level in LEVELS:
        yearly = yearly_price(level, tier)
        out.append({
            "key": level, "credits": credits_for(level),
            "monthly": show(monthly_price(level, tier)), "yearly": show(yearly),
            "yearlyPerMonth": show(yearly / 12) if cur else fmt_eur(round(yearly / 12, 2)),
        })
    return out


# Fonctionnalités réservées à partir d'un certain forfait (tout ce qui n'est pas listé est ouvert dès Découverte).
# Découverte : analyse de compte / de vidéo, diagnostic des hashtags, rapports complets. Pro : scripts, accroches, niches
# tendances, Bibliothèque, Découvrir, historique, formation.
FEATURE_LEVEL = {"script": "pro", "improve": "pro", "trending": "pro", "library": "pro", "discover": "pro", "history": "pro"}


def allows(level, feature: str) -> bool:
    """Le forfait `level` donne-t-il accès à `feature` ? (forfait inconnu = pas de blocage, comme un ancien abonné)"""
    need = FEATURE_LEVEL.get(feature)
    if not need or level not in LEVELS:
        return True
    return LEVELS.index(level) >= LEVELS.index(need)


def cost_note_values() -> dict:
    return {"video": cost_of("video"), "account": cost_of("account"), "script": cost_of("script"), "improve": cost_of("improve"),
            "transcript": cost_of("transcript")}


# ----------------------------------------------------------------- textes (6 langues), fusionnés dans translations.py
TEXTS: dict[str, dict[str, str]] = {
    "fr": {
        "plan_change": "Changer de forfait",
        "plan_section_title": "Tarifs",
        "plan_section_sub": "Choisis le forfait qui te convient. Sans engagement : annulable à tout moment.",
        "plan_toggle_monthly": "Mensuel",
        "plan_toggle_yearly": "Annuel",
        "plan_yearly_badge": "-{pct} %",
        "plan_per_month": "/ mois",
        "plan_per_year": "/ an",
        "plan_equiv": "soit {price} / mois",
        "plan_popular": "Le plus choisi",
        "plan_free_name": "Gratuit",
        "plan_free_price": "0 €",
        "plan_free_f1": "2 analyses gratuites par mois, au choix : vidéo ou compte TikTok",
        "plan_free_f2": "Rapport complet pour chaque analyse offerte",
        "plan_free_cta": "Essayer gratuitement",
        "plan_disc_name": "Découverte",
        "plan_pro_name": "Pro",
        "plan_elite_name": "Élite",
        "plan_credits": "{n} crédits par mois",
        "plan_includes_disc": "Tout le plan Découverte, plus :",
        "plan_includes_pro": "Tout le plan Pro, plus :",
        "plan_cta": "Choisir {name}",
        "plan_disc_f1": "Analyse de compte TikTok",
        "plan_disc_f2": "Diagnostic complet des hashtags, adapté à ta niche et à ta langue",
        "plan_disc_f3": "Rapports complets : score, points forts et faibles, accroches réécrites, plan de tournage",
        "plan_pro_f1": "Écriture de scripts viraux",
        "plan_pro_f2": "Historique de tes rapports et de tes scripts",
        "plan_pro_f3": "Rédaction d'accroches (hooks) virales",
        "plan_pro_f4": "Niches tendances et virales illimitées",
        "plan_pro_f5": "Bibliothèque et Découvrir : idées, accroches et hashtags du moment",
        "plan_pro_f6": "Formation sur la monétisation TikTok",
        "plan_history_locked": "L'historique de tes rapports et de tes scripts est disponible avec le plan Pro.",
        "plan_elite_f1": "Accès à mon groupe privé VIP",
        "plan_elite_f2": "Accès à mon accompagnement personnalisé",
        "plan_elite_f3": "Analyses personnelles pour suivre les performances de ton contenu",
        "plan_elite_f4": "Audits approfondis pour suivre la stratégie de tes comptes TikTok",
        "plan_pay_methods": "Paiement par Orange Money, MTN Mobile Money, Wave ou carte bancaire.",
        "plan_plus_inclus": "Voir ce qui est inclus",
        "plan_credits_left": "{left} crédits restants ce mois-ci",
        "plan_free_left": "{left} analyse(s) gratuite(s) restante(s) ce mois-ci",
        "err_no_credits": "Tu n'as plus assez de crédits ce mois-ci. Passe à un forfait supérieur, ou reviens le mois prochain : tes crédits se renouvellent.",
        "pw_locked_sub_credits": "Choisis un forfait pour débloquer ce rapport et toutes les fonctionnalités de Wil App.",
    },
    "en": {
        "plan_change": "Change plan",
        "plan_section_title": "Pricing",
        "plan_section_sub": "Pick the plan that suits you. No commitment: cancel any time.",
        "plan_toggle_monthly": "Monthly",
        "plan_toggle_yearly": "Yearly",
        "plan_yearly_badge": "-{pct}%",
        "plan_per_month": "/ month",
        "plan_per_year": "/ year",
        "plan_equiv": "that's {price} / month",
        "plan_popular": "Most popular",
        "plan_free_name": "Free",
        "plan_free_price": "€0",
        "plan_free_f1": "2 free analyses per month, your choice: a video or a TikTok account",
        "plan_free_f2": "Full report for every free analysis",
        "plan_free_cta": "Try for free",
        "plan_disc_name": "Discovery",
        "plan_pro_name": "Pro",
        "plan_elite_name": "Elite",
        "plan_credits": "{n} credits per month",
        "plan_includes_disc": "Everything in Discovery, plus:",
        "plan_includes_pro": "Everything in Pro, plus:",
        "plan_cta": "Choose {name}",
        "plan_disc_f1": "TikTok account analysis",
        "plan_disc_f2": "Full hashtag diagnosis, tailored to your niche and language",
        "plan_disc_f3": "Full reports: score, strengths and weaknesses, rewritten hooks, shooting plan",
        "plan_pro_f1": "Viral script writing",
        "plan_pro_f2": "History of your reports and scripts",
        "plan_pro_f3": "Viral hook writing",
        "plan_pro_f4": "Unlimited trending and viral niches",
        "plan_pro_f5": "Library and Discover: this moment's ideas, hooks and hashtags",
        "plan_pro_f6": "TikTok monetization training",
        "plan_history_locked": "The history of your reports and scripts is available with the Pro plan.",
        "plan_elite_f1": "Access to my private VIP group",
        "plan_elite_f2": "Access to my personal coaching",
        "plan_elite_f3": "Personal analyses to track your content's performance",
        "plan_elite_f4": "In-depth audits to follow the strategy of your TikTok accounts",
        "plan_pay_methods": "Pay with Orange Money, MTN Mobile Money, Wave or bank card.",
        "plan_plus_inclus": "See what's included",
        "plan_credits_left": "{left} credits left this month",
        "plan_free_left": "{left} free analysis(es) left this month",
        "err_no_credits": "You don't have enough credits left this month. Move up to a higher plan, or come back next month: your credits renew.",
        "pw_locked_sub_credits": "Choose a plan to unlock this report and every Wil App feature.",
    },
    "de": {
        "plan_change": "Paket wechseln",
        "plan_section_title": "Preise",
        "plan_section_sub": "Wähle das passende Paket. Ohne Bindung: jederzeit kündbar.",
        "plan_toggle_monthly": "Monatlich",
        "plan_toggle_yearly": "Jährlich",
        "plan_yearly_badge": "-{pct} %",
        "plan_per_month": "/ Monat",
        "plan_per_year": "/ Jahr",
        "plan_equiv": "also {price} / Monat",
        "plan_popular": "Am beliebtesten",
        "plan_free_name": "Kostenlos",
        "plan_free_price": "0 €",
        "plan_free_f1": "2 kostenlose Analysen pro Monat, nach Wahl: ein Video oder ein TikTok-Konto",
        "plan_free_f2": "Vollständiger Bericht für jede kostenlose Analyse",
        "plan_free_cta": "Kostenlos testen",
        "plan_disc_name": "Entdecker",
        "plan_pro_name": "Pro",
        "plan_elite_name": "Elite",
        "plan_credits": "{n} Credits pro Monat",
        "plan_includes_disc": "Alles aus Entdecker, plus:",
        "plan_includes_pro": "Alles aus Pro, plus:",
        "plan_cta": "{name} wählen",
        "plan_disc_f1": "TikTok-Konto-Analyse",
        "plan_disc_f2": "Vollständige Hashtag-Diagnose, passend zu deiner Nische und Sprache",
        "plan_disc_f3": "Vollständige Berichte: Score, Stärken und Schwächen, umgeschriebene Hooks, Drehplan",
        "plan_pro_f1": "Virale Skripte schreiben",
        "plan_pro_f2": "Verlauf deiner Berichte und Skripte",
        "plan_pro_f3": "Virale Hooks formulieren",
        "plan_pro_f4": "Unbegrenzt Trend- und Viral-Nischen",
        "plan_pro_f5": "Bibliothek und Entdecken: aktuelle Ideen, Hooks und Hashtags",
        "plan_pro_f6": "Schulung zur TikTok-Monetarisierung",
        "plan_history_locked": "Der Verlauf deiner Berichte und Skripte ist mit dem Pro-Paket verfügbar.",
        "plan_elite_f1": "Zugang zu meiner privaten VIP-Gruppe",
        "plan_elite_f2": "Zugang zu meiner persönlichen Betreuung",
        "plan_elite_f3": "Persönliche Analysen, um die Leistung deiner Inhalte zu verfolgen",
        "plan_elite_f4": "Ausführliche Audits, um die Strategie deiner TikTok-Konten zu begleiten",
        "plan_pay_methods": "Zahlung per Orange Money, MTN Mobile Money, Wave oder Bankkarte.",
        "plan_plus_inclus": "Enthaltenes anzeigen",
        "plan_credits_left": "Noch {left} Credits in diesem Monat",
        "plan_free_left": "Noch {left} kostenlose Analyse(n) in diesem Monat",
        "err_no_credits": "Du hast in diesem Monat nicht mehr genug Credits. Wechsle zu einem höheren Paket oder komm nächsten Monat wieder: deine Credits erneuern sich.",
        "pw_locked_sub_credits": "Wähle ein Paket, um diesen Bericht und alle Funktionen von Wil App freizuschalten.",
    },
    "es": {
        "plan_change": "Cambiar de plan",
        "plan_section_title": "Precios",
        "plan_section_sub": "Elige el plan que te convenga. Sin compromiso: cancela cuando quieras.",
        "plan_toggle_monthly": "Mensual",
        "plan_toggle_yearly": "Anual",
        "plan_yearly_badge": "-{pct} %",
        "plan_per_month": "/ mes",
        "plan_per_year": "/ año",
        "plan_equiv": "es decir, {price} / mes",
        "plan_popular": "El más elegido",
        "plan_free_name": "Gratis",
        "plan_free_price": "0 €",
        "plan_free_f1": "2 análisis gratis al mes, a elegir: un vídeo o una cuenta de TikTok",
        "plan_free_f2": "Informe completo en cada análisis gratuito",
        "plan_free_cta": "Probar gratis",
        "plan_disc_name": "Descubrimiento",
        "plan_pro_name": "Pro",
        "plan_elite_name": "Élite",
        "plan_credits": "{n} créditos al mes",
        "plan_includes_disc": "Todo el plan Descubrimiento, más:",
        "plan_includes_pro": "Todo el plan Pro, más:",
        "plan_cta": "Elegir {name}",
        "plan_disc_f1": "Análisis de cuenta de TikTok",
        "plan_disc_f2": "Diagnóstico completo de hashtags, adaptado a tu nicho y a tu idioma",
        "plan_disc_f3": "Informes completos: puntuación, puntos fuertes y débiles, ganchos reescritos, plan de rodaje",
        "plan_pro_f1": "Redacción de guiones virales",
        "plan_pro_f2": "Historial de tus informes y guiones",
        "plan_pro_f3": "Redacción de ganchos (hooks) virales",
        "plan_pro_f4": "Nichos tendencia y virales ilimitados",
        "plan_pro_f5": "Biblioteca y Descubrir: ideas, ganchos y hashtags del momento",
        "plan_pro_f6": "Formación sobre monetización en TikTok",
        "plan_history_locked": "El historial de tus informes y guiones está disponible con el plan Pro.",
        "plan_elite_f1": "Acceso a mi grupo privado VIP",
        "plan_elite_f2": "Acceso a mi acompañamiento personalizado",
        "plan_elite_f3": "Análisis personales para seguir el rendimiento de tu contenido",
        "plan_elite_f4": "Auditorías en profundidad para seguir la estrategia de tus cuentas de TikTok",
        "plan_pay_methods": "Pago con Orange Money, MTN Mobile Money, Wave o tarjeta bancaria.",
        "plan_plus_inclus": "Ver qué incluye",
        "plan_credits_left": "Te quedan {left} créditos este mes",
        "plan_free_left": "Te quedan {left} análisis gratuito(s) este mes",
        "err_no_credits": "Ya no tienes suficientes créditos este mes. Pasa a un plan superior o vuelve el mes que viene: tus créditos se renuevan.",
        "pw_locked_sub_credits": "Elige un plan para desbloquear este informe y todas las funciones de Wil App.",
    },
    "pt": {
        "plan_change": "Mudar de plano",
        "plan_section_title": "Preços",
        "plan_section_sub": "Escolhe o plano que te convém. Sem compromisso: cancela quando quiseres.",
        "plan_toggle_monthly": "Mensal",
        "plan_toggle_yearly": "Anual",
        "plan_yearly_badge": "-{pct}%",
        "plan_per_month": "/ mês",
        "plan_per_year": "/ ano",
        "plan_equiv": "ou seja, {price} / mês",
        "plan_popular": "O mais escolhido",
        "plan_free_name": "Grátis",
        "plan_free_price": "0 €",
        "plan_free_f1": "2 análises grátis por mês, à escolha: um vídeo ou uma conta do TikTok",
        "plan_free_f2": "Relatório completo em cada análise gratuita",
        "plan_free_cta": "Experimentar grátis",
        "plan_disc_name": "Descoberta",
        "plan_pro_name": "Pro",
        "plan_elite_name": "Elite",
        "plan_credits": "{n} créditos por mês",
        "plan_includes_disc": "Todo o plano Descoberta, mais:",
        "plan_includes_pro": "Todo o plano Pro, mais:",
        "plan_cta": "Escolher {name}",
        "plan_disc_f1": "Análise de conta do TikTok",
        "plan_disc_f2": "Diagnóstico completo de hashtags, adaptado ao teu nicho e idioma",
        "plan_disc_f3": "Relatórios completos: pontuação, pontos fortes e fracos, ganchos reescritos, plano de gravação",
        "plan_pro_f1": "Escrita de guiões virais",
        "plan_pro_f2": "Histórico dos teus relatórios e guiões",
        "plan_pro_f3": "Escrita de ganchos (hooks) virais",
        "plan_pro_f4": "Nichos em tendência e virais ilimitados",
        "plan_pro_f5": "Biblioteca e Descobrir: ideias, ganchos e hashtags do momento",
        "plan_pro_f6": "Formação sobre monetização no TikTok",
        "plan_history_locked": "O histórico dos teus relatórios e roteiros está disponível com o plano Pro.",
        "plan_elite_f1": "Acesso ao meu grupo privado VIP",
        "plan_elite_f2": "Acesso ao meu acompanhamento personalizado",
        "plan_elite_f3": "Análises pessoais para acompanhar o desempenho do teu conteúdo",
        "plan_elite_f4": "Auditorias aprofundadas para acompanhar a estratégia das tuas contas do TikTok",
        "plan_pay_methods": "Pagamento por Orange Money, MTN Mobile Money, Wave ou cartão bancário.",
        "plan_plus_inclus": "Ver o que está incluído",
        "plan_credits_left": "Restam-te {left} créditos este mês",
        "plan_free_left": "Restam-te {left} análise(s) grátis este mês",
        "err_no_credits": "Já não tens créditos suficientes este mês. Passa para um plano superior ou volta no mês que vem: os teus créditos renovam-se.",
        "pw_locked_sub_credits": "Escolhe um plano para desbloquear este relatório e todas as funcionalidades da Wil App.",
    },
    "it": {
        "plan_change": "Cambia piano",
        "plan_section_title": "Prezzi",
        "plan_section_sub": "Scegli il piano che fa per te. Senza impegno: disdici quando vuoi.",
        "plan_toggle_monthly": "Mensile",
        "plan_toggle_yearly": "Annuale",
        "plan_yearly_badge": "-{pct}%",
        "plan_per_month": "/ mese",
        "plan_per_year": "/ anno",
        "plan_equiv": "cioè {price} / mese",
        "plan_popular": "Il più scelto",
        "plan_free_name": "Gratis",
        "plan_free_price": "0 €",
        "plan_free_f1": "2 analisi gratuite al mese, a scelta: un video o un account TikTok",
        "plan_free_f2": "Report completo per ogni analisi gratuita",
        "plan_free_cta": "Prova gratis",
        "plan_disc_name": "Scoperta",
        "plan_pro_name": "Pro",
        "plan_elite_name": "Elite",
        "plan_credits": "{n} crediti al mese",
        "plan_includes_disc": "Tutto il piano Scoperta, più:",
        "plan_includes_pro": "Tutto il piano Pro, più:",
        "plan_cta": "Scegli {name}",
        "plan_disc_f1": "Analisi dell'account TikTok",
        "plan_disc_f2": "Diagnosi completa degli hashtag, adatta alla tua nicchia e alla tua lingua",
        "plan_disc_f3": "Report completi: punteggio, punti di forza e di debolezza, hook riscritti, piano di ripresa",
        "plan_pro_f1": "Scrittura di script virali",
        "plan_pro_f2": "Cronologia dei tuoi report e dei tuoi script",
        "plan_pro_f3": "Scrittura di hook virali",
        "plan_pro_f4": "Nicchie di tendenza e virali illimitate",
        "plan_pro_f5": "Libreria e Scopri: idee, hook e hashtag del momento",
        "plan_pro_f6": "Formazione sulla monetizzazione su TikTok",
        "plan_history_locked": "La cronologia dei tuoi report e script è disponibile con il piano Pro.",
        "plan_elite_f1": "Accesso al mio gruppo privato VIP",
        "plan_elite_f2": "Accesso al mio accompagnamento personalizzato",
        "plan_elite_f3": "Analisi personali per seguire le prestazioni dei tuoi contenuti",
        "plan_elite_f4": "Audit approfonditi per seguire la strategia dei tuoi account TikTok",
        "plan_pay_methods": "Pagamento con Orange Money, MTN Mobile Money, Wave o carta bancaria.",
        "plan_plus_inclus": "Vedi cosa è incluso",
        "plan_credits_left": "Ti restano {left} crediti questo mese",
        "plan_free_left": "Ti restano {left} analisi gratuite questo mese",
        "err_no_credits": "Non hai più crediti sufficienti questo mese. Passa a un piano superiore o torna il mese prossimo: i tuoi crediti si rinnovano.",
        "pw_locked_sub_credits": "Scegli un piano per sbloccare questo report e tutte le funzioni di Wil App.",
    },
}
