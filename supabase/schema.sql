-- Schéma initial Supabase pour wil-app-backend.
-- À coller tel quel dans l'éditeur SQL du dashboard Supabase (SQL Editor
-- > New query > Run), une seule fois à la création du projet.
--
-- Remplace les stockages en mémoire actuels du backend :
--   _sessions                 -> sessions
--   (rien avant)               -> account_snapshots
--   _trending_hashtags_cache
--   _trending_ideas_cache      -> trending_cache
--   (rien avant)               -> niche_benchmarks

-- Sessions utilisateur (remplace le dict _sessions en mémoire). Le vrai
-- access_token TikTok reste ici, jamais transmis au client (app/web) qui
-- ne reçoit que le session_id.
create table if not exists sessions (
    session_id text primary key,
    access_token text not null,
    open_id text not null,
    created_at timestamptz not null default now(),
    expires_at timestamptz
);
create index if not exists idx_sessions_open_id on sessions (open_id);

-- Historique des analyses de compte, une ligne par analyse. Nécessaire
-- pour comparer un compte à lui-même dans le temps (diagnostic de
-- plateau, rapport de progression mensuel).
create table if not exists account_snapshots (
    id bigint generated always as identity primary key,
    open_id text not null,
    username text,
    niche_category text,
    lang text,
    total_videos_analyzed int,
    average_engagement_rate numeric,
    viral_percentage numeric,
    viral_count int,
    non_viral_count int,
    created_at timestamptz not null default now()
);
create index if not exists idx_account_snapshots_open_id on account_snapshots (open_id);
create index if not exists idx_account_snapshots_niche_lang on account_snapshots (niche_category, lang);

-- Cache des tendances (hashtags + idées), remplace les dicts en mémoire
-- _trending_hashtags_cache / _trending_ideas_cache. Le TTL de 24h reste
-- géré côté code applicatif via "cached_at", pas par SQL.
create table if not exists trending_cache (
    cache_key text not null,
    cache_type text not null check (cache_type in ('hashtags', 'ideas')),
    data jsonb not null,
    cached_at timestamptz not null default now(),
    primary key (cache_key, cache_type)
);

-- Benchmarks agrégés par catégorie de niche + langue, recalculés
-- périodiquement depuis account_snapshots (job à créer séparément).
-- Permet de comparer un compte à la moyenne des comptes similaires
-- plutôt que d'afficher un chiffre isolé. sample_size DOIT être vérifié
-- côté appli avant tout affichage (seuil minimum, ex. 20) pour ne jamais
-- montrer une moyenne peu fiable calculée sur trop peu de comptes.
create table if not exists niche_benchmarks (
    niche_category text not null,
    lang text not null,
    sample_size int not null,
    avg_engagement_rate numeric,
    avg_viral_percentage numeric,
    updated_at timestamptz not null default now(),
    primary key (niche_category, lang)
);

-- States OAuth en attente (protection anti-CSRF du flow TikTok Login).
-- Remplace le set() en mémoire : sans ça, un redémarrage du serveur
-- (redéploiement Render, veille du plan gratuit) pile pendant qu'un
-- utilisateur est en train de se connecter fait échouer sa connexion
-- avec une erreur 400 "Code ou state invalide/manquant".
create table if not exists pending_states (
    state text primary key,
    created_at timestamptz not null default now()
);

-- Retours utilisateurs sur les estimations de /tools/analyze-video (vidéos
-- déjà publiées ailleurs) : "ces estimations sont-elles proches des
-- résultats réels ?". Mesure interne pour recalibrer les multiplicateurs
-- PERFORMANCE_BAND_MULTIPLIERS (app/main.py) ; une ligne est créée à
-- l'analyse, "verdict" reste null tant que l'utilisateur n'a pas répondu.
-- Aucune vidéo ni identité stockée (ce flux n'a pas de session).
create table if not exists video_estimate_feedback (
    id uuid primary key,
    lang text,
    niche_category text,
    virality_score int,
    performance_band text,
    account_avg_views int,
    estimated_views_low int,
    estimated_views_high int,
    verdict text check (verdict in ('yes', 'no', 'roughly')),
    created_at timestamptz not null default now()
);
create index if not exists idx_video_estimate_feedback_verdict on video_estimate_feedback (verdict);

-- Rapports d'analyse conservés côté serveur pour le paywall (app/paywall.py) :
-- un non-abonné ne reçoit que les titres des sections ; le rapport complet est
-- relu ici par son identifiant (non devinable) après l'abonnement. Aucune
-- identité stockée : le rapport est juste lié à un uuid.
create table if not exists analysis_results (
    id uuid primary key,
    kind text not null check (kind in ('video', 'account')),
    payload jsonb not null,
    created_at timestamptz not null default now()
);
create index if not exists idx_analysis_results_created_at on analysis_results (created_at);

-- Note sécurité : ce backend accède à ces tables uniquement via la clé
-- service_role (jamais exposée au client Flutter/web), donc Row Level
-- Security n'est pas activé par défaut ici. Si un jour le client accède
-- directement à Supabase (sans passer par notre API), activer RLS sur
-- chaque table avant.

-- ---------------------------------------------------------------------------
-- SÉCURITÉ : Row Level Security activé sur toutes les tables, SANS politique.
-- Résultat : la clé publique "anon" de Supabase (et toute personne qui la trouverait) ne peut
-- ni lire ni écrire ces tables. Le backend utilise la clé service_role, qui ignore RLS : il
-- continue donc de fonctionner normalement. À exécuter une fois dans le SQL Editor.
-- ---------------------------------------------------------------------------
alter table sessions enable row level security;
alter table account_snapshots enable row level security;
alter table trending_cache enable row level security;
alter table niche_benchmarks enable row level security;
alter table pending_states enable row level security;
alter table video_estimate_feedback enable row level security;
alter table analysis_results enable row level security;

-- ---------------------------------------------------------------------------
-- COMPTEUR DE VISITES (anonyme, sans cookie, sans IP) : un total par jour / page ou événement / pays / provenance.
-- À exécuter une fois dans le SQL Editor de Supabase.
-- ---------------------------------------------------------------------------
create table if not exists visit_counts (
    day date not null,
    kind text not null check (kind in ('page', 'event')),
    name text not null,
    country text not null default '',
    source text not null default '',
    n bigint not null default 0,
    primary key (day, kind, name, country, source)
);
alter table visit_counts enable row level security;

create or replace function bump_visits(rows jsonb) returns void
language plpgsql security definer set search_path = public as $$
begin
    insert into visit_counts (day, kind, name, country, source, n)
    select (r->>'day')::date, r->>'kind', r->>'name', coalesce(r->>'country', ''), coalesce(r->>'source', ''), (r->>'n')::bigint
    from jsonb_array_elements(rows) as r
    on conflict (day, kind, name, country, source) do update set n = visit_counts.n + excluded.n;
end $$;
revoke all on function bump_visits(jsonb) from public, anon, authenticated;

-- ---------------------------------------------------------------------------
-- PAIEMENT MOBILE MONEY (SasPay) : comptes créés au paiement par e-mail, et leur durée d'accès.
-- À exécuter une fois dans le SQL Editor de Supabase.
-- ---------------------------------------------------------------------------
create table if not exists mobile_access (
    uid text primary key,
    email text not null,
    paid_until timestamptz not null,
    created_at timestamptz not null default now()
);
create table if not exists mobile_payments (
    session_id text primary key,
    ref text not null unique,
    uid text not null,
    email text not null,
    plan text not null,  -- « niveau:période », ex. pro:monthly (ancien format : monthly / yearly)
    amount numeric not null,
    currency text not null,
    status text not null default 'pending' check (status in ('pending', 'paid', 'failed')),
    created_at timestamptz not null default now(),
    applied_at timestamptz
);
create index if not exists idx_mobile_payments_pending on mobile_payments (status, created_at);
alter table mobile_access enable row level security;
alter table mobile_payments enable row level security;

-- ---------------------------------------------------------------------------
-- CONNEXION PAR CODE E-MAIL (comptes créés au paiement par mobile money).
-- À exécuter une fois dans le SQL Editor de Supabase.
-- ---------------------------------------------------------------------------
create table if not exists login_codes (
    email text primary key,
    code_hash text not null,
    expires_at timestamptz not null,
    attempts int not null default 0,
    created_at timestamptz not null default now()
);
alter table login_codes enable row level security;


-- ---------------------------------------------------------------------------
-- Forfaits à crédits (Découverte / Pro / Élite)
-- member_plans : forfait acheté en dernier par chaque abonné (Whop ou mobile money).
-- credit_usage : crédits dépensés pendant un mois (« AAAA-MM »), remis à zéro chaque 1er du mois.
-- add_credit_usage : ajoute des crédits dépensés de façon atomique.
-- ---------------------------------------------------------------------------
create table if not exists member_plans (
  uid text primary key,
  level text not null,
  period text not null default 'monthly',
  updated_at timestamptz not null default now()
);
alter table member_plans enable row level security;

create table if not exists credit_usage (
  uid text not null,
  period text not null,
  used integer not null default 0,
  primary key (uid, period)
);
alter table credit_usage enable row level security;

create or replace function add_credit_usage(p_uid text, p_period text, p_cost integer)
returns integer
language plpgsql
security definer
as $$
declare
  total integer;
begin
  insert into credit_usage (uid, period, used) values (p_uid, p_period, p_cost)
  on conflict (uid, period) do update set used = credit_usage.used + p_cost
  returning used into total;
  return total;
end;
$$;


-- ---------------------------------------------------------------------------
-- Correctif mobile money : la colonne plan contient désormais « niveau:période » (ex. pro:monthly).
-- À lancer une fois dans le SQL Editor si la table existe déjà (sans effet sinon).
-- ---------------------------------------------------------------------------
alter table mobile_payments drop constraint if exists mobile_payments_plan_check;
