-- =====================================================================
-- NBA PHOTO VO : schéma Supabase
-- Copier TOUT le contenu de ce fichier dans Supabase > SQL Editor > New query, puis Run.
-- Peut être relancé sans risque (rien n'est supprimé).
-- =====================================================================

create extension if not exists pgcrypto;

-- ---------- Profils (nom affiché + rôle) ----------
-- Rôles : preparateur (prise de vue) · vendeur (validation + export) · admin
create table if not exists public.photo_profils (
  user_id uuid primary key references auth.users(id) on delete cascade,
  nom     text not null,
  role    text not null default 'preparateur' check (role in ('preparateur','vendeur','admin'))
);

-- ---------- Véhicules (une séance photo = un véhicule) ----------
create table if not exists public.photo_vehicules (
  id               uuid primary key,                      -- généré par le téléphone (fonctionne hors ligne)
  immat            text not null,
  marque_modele    text,
  couleur          text,
  ref_stock        text,                                  -- référence Spider-VO (facultatif)
  statut           text not null default 'en_cours' check (statut in ('en_cours','a_valider','a_refaire','valide')),
  mode             text not null default 'guide' check (mode in ('guide','import')),   -- guide = photos dans l'app ; import = appareil photo de l'iPhone
  nb_requises      int,
  checklist        jsonb,                                 -- {checks:{0:true,…}, na:{code:"raison"}}
  commentaire      text,
  prepare_par      uuid default auth.uid() references auth.users(id) on delete set null,
  prepare_par_nom  text,
  fini_le          timestamptz,
  valide_par_nom   text,
  valide_le        timestamptz,
  notifie_le       timestamptz,                           -- e-mail « photos prêtes » envoyé
  created_at       timestamptz not null default now(),
  updated_at       timestamptz not null default now()
);
create index if not exists photo_vehicules_immat_idx  on public.photo_vehicules (immat);
create index if not exists photo_vehicules_statut_idx on public.photo_vehicules (statut, updated_at desc);

-- ---------- Photos ----------
create table if not exists public.photo_images (
  id                 uuid primary key default gen_random_uuid(),
  vehicule_id        uuid not null references public.photo_vehicules(id) on delete cascade,
  shot_code          text not null,                       -- ex. ext_34avg, int_compteur, def_1712…
  shot_label         text,
  ordre              int not null,                        -- ordre d'export (= ordre Spider-VO)
  categorie          text check (categorie in ('exterieur','interieur','detail','equipement','defaut','serie')),
  obligatoire        boolean not null default false,
  path_source        text not null,                       -- photo corrigée par le téléphone
  path_thumb         text,
  path_final         text,                                -- photo publiable (plaque masquée)
  path_thumb_final   text,
  path_studio        text,                                -- détourée sur fond studio
  path_thumb_studio  text,
  need_plate         boolean not null default false,
  need_studio        boolean not null default false,
  plaque             text check (plaque in ('non_concernee','masquee','non_detectee','manuelle','demo')),
  plaque_manuelle    jsonb,                               -- zone tracée par un vendeur {x,y,w,h} (0-1)
  traitement         text not null default 'en_attente' check (traitement in ('en_attente','en_cours','termine','erreur')),
  traitement_debut   timestamptz,
  traite_le          timestamptz,
  essais             int not null default 0,
  erreur             text,
  qualite            jsonb,                               -- netteté, luminosité, alertes, inclinaison…
  commentaire        text,
  validation         text not null default 'en_attente' check (validation in ('en_attente','ok','refaire')),
  validation_note    text,
  pris_par_nom       text,
  created_at         timestamptz not null default now(),
  updated_at         timestamptz not null default now(),
  unique (vehicule_id, shot_code)
);
create index if not exists photo_images_traitement_idx on public.photo_images (traitement, created_at);
create index if not exists photo_images_vehicule_idx   on public.photo_images (vehicule_id, ordre);

-- ---------- updated_at automatique ----------
create or replace function public.photo_touch() returns trigger language plpgsql as $$
begin new.updated_at = now(); return new; end $$;
drop trigger if exists photo_vehicules_touch on public.photo_vehicules;
create trigger photo_vehicules_touch before update on public.photo_vehicules for each row execute function public.photo_touch();
drop trigger if exists photo_images_touch on public.photo_images;
create trigger photo_images_touch before update on public.photo_images for each row execute function public.photo_touch();

-- une photo ajoutée ou modifiée fait remonter le véhicule en tête de liste
create or replace function public.photo_bump_vehicule() returns trigger language plpgsql security definer set search_path = public as $$
begin update public.photo_vehicules set updated_at = now() where id = new.vehicule_id; return new; end $$;
drop trigger if exists photo_images_bump on public.photo_images;
create trigger photo_images_bump after insert or update on public.photo_images for each row execute function public.photo_bump_vehicule();

-- ---------- Droits (RLS) ----------
create or replace function public.photo_is_vendeur() returns boolean language sql stable security definer set search_path = public as $$
  select exists (select 1 from public.photo_profils where user_id = auth.uid() and role in ('vendeur','admin'));
$$;

grant usage on schema public to authenticated;
grant select, insert, update, delete on public.photo_profils, public.photo_vehicules, public.photo_images to authenticated;

alter table public.photo_profils   enable row level security;
alter table public.photo_vehicules enable row level security;
alter table public.photo_images    enable row level security;

drop policy if exists "profils lecture" on public.photo_profils;
create policy "profils lecture" on public.photo_profils for select to authenticated using (true);

drop policy if exists "vehicules lecture"     on public.photo_vehicules;
drop policy if exists "vehicules ajout"       on public.photo_vehicules;
drop policy if exists "vehicules modif"       on public.photo_vehicules;
drop policy if exists "vehicules suppression" on public.photo_vehicules;
create policy "vehicules lecture"     on public.photo_vehicules for select to authenticated using (true);
create policy "vehicules ajout"       on public.photo_vehicules for insert to authenticated with check (true);
create policy "vehicules modif"       on public.photo_vehicules for update to authenticated using (true) with check (true);
create policy "vehicules suppression" on public.photo_vehicules for delete to authenticated using (public.photo_is_vendeur());

drop policy if exists "images lecture"     on public.photo_images;
drop policy if exists "images ajout"       on public.photo_images;
drop policy if exists "images modif"       on public.photo_images;
drop policy if exists "images suppression" on public.photo_images;
create policy "images lecture"     on public.photo_images for select to authenticated using (true);
create policy "images ajout"       on public.photo_images for insert to authenticated with check (true);
create policy "images modif"       on public.photo_images for update to authenticated using (true) with check (true);
create policy "images suppression" on public.photo_images for delete to authenticated using (public.photo_is_vendeur());

-- ---------- Stockage des photos (privé, 10 Mo max, JPEG) ----------
insert into storage.buckets (id, name, public, file_size_limit, allowed_mime_types)
values ('photos-vo', 'photos-vo', false, 10485760, array['image/jpeg'])
on conflict (id) do nothing;

drop policy if exists "photos-vo lecture"     on storage.objects;
drop policy if exists "photos-vo ajout"       on storage.objects;
drop policy if exists "photos-vo modif"       on storage.objects;
drop policy if exists "photos-vo suppression" on storage.objects;
create policy "photos-vo lecture"     on storage.objects for select to authenticated using (bucket_id = 'photos-vo');
create policy "photos-vo ajout"       on storage.objects for insert to authenticated with check (bucket_id = 'photos-vo');
create policy "photos-vo modif"       on storage.objects for update to authenticated using (bucket_id = 'photos-vo') with check (bucket_id = 'photos-vo');
create policy "photos-vo suppression" on storage.objects for delete to authenticated using (bucket_id = 'photos-vo' and public.photo_is_vendeur());

-- =====================================================================
-- Après création des comptes (Authentication > Users > Add user, « Auto Confirm User » coché),
-- donner un nom et un rôle à chacun. Exemple :
--
-- insert into public.photo_profils (user_id, nom, role)
-- select id, 'Julien', 'preparateur' from auth.users where email = 'julien@photo.nba.local'
-- on conflict (user_id) do update set nom = excluded.nom, role = excluded.role;
--
-- insert into public.photo_profils (user_id, nom, role)
-- select id, 'Stevan', 'admin' from auth.users where email = 'stevan@photo.nba.local'
-- on conflict (user_id) do update set nom = excluded.nom, role = excluded.role;
-- =====================================================================
