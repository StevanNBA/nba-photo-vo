# NBA Photo VO : prise de vue guidée par les préparateurs

Les préparateurs esthétiques photographient chaque véhicule en suivant la **procédure photo NBA**, intégrée à l'app : ordre de prise par position, zooms, check-lists extérieur et intérieur, « si équipé » à ne jamais oublier. La plaque est remplacée automatiquement par le cache DISTINXION, en perspective. Les vendeurs reçoivent un e-mail avec un lien : ils valident et téléchargent un ZIP à glisser dans Spider-VO.

**Deux façons de photographier**, au choix après la check-list :

- **🍏 Avec l'appareil photo de l'iPhone (recommandé).** C'est la seule façon d'avoir le mode Portrait et les zooms ×0,5 / ×2 / ×3 de la procédure : l'app web n'y a pas accès sur iPhone. Le préparateur suit la **feuille de route** à l'écran, qu'il peut cocher au fur et à mesure, puis il **importe toute la série** en une fois. L'app remet les photos dans l'ordre de prise de vue, quel que soit l'ordre de sélection, et signale les photos floues, sombres, surexposées ou verticales. Le préparateur supprime les ratées, ajuste l'ordre et envoie.
- **📷 Photos guidées dans l'app.** Repères dans le viseur, niveau qui bloque le déclencheur, une photo après l'autre. Le zoom conseillé s'applique tout seul sur Android ; sur iPhone, le zoom n'est pas disponible dans ce mode.

**La série** compte 60 photos, dont 30 obligatoires. Les autres sont « si équipé », et le préparateur les passe d'un tap si l'équipement est absent :

- **Extérieur** (zoom ×2 minimum, feux en plein phares si LED) : 3/4 avant gauche, face avant, profil droit, 3/4 arrière droit, hayon ouvert, optiques avant et arrière, détail phare et jante. En « si équipé » : face arrière, profil gauche, et les 4 jantes, seulement si elles ne sont pas rayées.
- **Depuis la porte avant droite** : sièges avant (après la check-list intérieur), détails des sièges, toit ouvrant, réglage du siège passager.
- **Depuis la porte arrière droite** : tableau de bord de biais, central et grand angle (×0,5), volant entre les sièges, toit ouvrant vu de l'extérieur, sièges arrière, accoudoir, climatisation arrière, tablettes, modularité.
- **Depuis le coffre** : coffre, double plancher, roue de secours, boutons du hayon et de l'attelage, attelage, configurations 7 places.
- **Depuis la porte avant gauche** : tableau de bord, boutons des vitres et rétros, pack visibilité, bouton du hayon, volant par la fenêtre, réglage du siège conducteur.
- **Au poste de conduite** : volant (de face, zoomé à gauche, zoomé à droite), monogramme, compteur, commodos, démarrage, tête haute, écran sur le GPS, CarPlay, climatisation, boutons, rangements, induction, levier, frein de parking.

En mode guidé s'ajoutent les **équipements** en nombre libre (menus de l'écran, détails extérieurs, autres positions du toit, configurations de sièges…) et les **défauts**. Les photos de défauts restent internes : elles ne sont pas dans le ZIP par défaut.

```
 Téléphone du préparateur            Supabase (même projet que NBA Gestion)          Traitement automatique
 ─────────────────────────           ──────────────────────────────────────          ──────────────────────
 index.html                    ──▶   photo_vehicules / photo_images          ◀──▶   worker/studio_worker.py
 • check-list avant photos           stockage privé « photos-vo »                    • plaque masquée
 • viseur 4:3 + repères                                                              • détourage + fond studio
 • niveau : bloque si penché                         ▲                               • e-mail aux vendeurs
 • alerte flou / sombre / reflets                    │                               (GitHub Actions ou PC)
 • redressement + exposition                         │
 • envoi en file d'attente           Espace vendeurs (même index.html, sur PC)
   (fonctionne sans réseau)          • galerie, OK / à refaire, masquage manuel
                                     • ZIP nommé IMMAT_01.jpg… dans l'ordre Spider-VO
```

## Contenu

| Fichier | Rôle |
|---|---|
| `index.html` | L'application (préparateurs + vendeurs), un seul fichier |
| `manifest.webmanifest`, `sw.js`, `icon-512.png` | Installation sur l'écran d'accueil, fonctionnement hors réseau |
| `supabase/setup.sql` | Tables, stockage, droits : à exécuter une fois |
| `worker/studio_worker.py` | Traitement automatique (plaque, fond studio, e-mail) |
| `worker/requirements.txt`, `worker/.env.example` | Dépendances et réglages du traitement |
| `worker/cache_distinxion.png` | Cache-plaque DISTINXION posé sur les photos |
| `.github/workflows/photo-vo-worker.yml` | Lancement automatique toutes les 30 min sur GitHub |

**Essai immédiat :** tant que `SUPABASE_URL` est vide dans `index.html`, l'app tourne en **mode démo**. Tout reste sur l'appareil : pas d'envoi, pas de plaque masquée ni de fond studio, mais tout le parcours est utilisable, y compris l'espace vendeurs et le ZIP.

---

## Installation (environ 1 h)

### 1. Supabase (10 min)
1. Dans le projet Supabase (celui de NBA Gestion convient, tout est préfixé `photo_`), ouvrir **SQL Editor**, coller `supabase/setup.sql` puis cliquer sur **Run**.
2. Dans **Authentication > Providers > Email**, désactiver « Confirm email ».
3. Pour chaque personne : **Authentication > Users > Add user**, avec l'adresse `prenom@photo.nba.local` (adresse fictive, rien n'est envoyé), un mot de passe et « Auto Confirm User » coché. Sur le téléphone, le préparateur tape simplement `prenom`.
4. Donner un nom et un rôle à chacun (exemple en bas de `setup.sql`). Les rôles sont `preparateur`, `vendeur` (validation et export) et `admin`.

### 2. L'application (15 min)
1. Dans `index.html`, bloc `CONFIG` : renseigner `SUPABASE_URL` et `SUPABASE_ANON_KEY` (**Settings > API**, clé *anon public*).
2. L'héberger en **HTTPS**, sinon la caméra est refusée par les téléphones. Le plus simple est GitHub Pages : créer un dépôt privé, y déposer le dossier, puis **Settings > Pages > Deploy from branch**. Un sous-domaine du type `photos.nba.fr` peut y être pointé.
3. Sur chaque téléphone, ouvrir l'adresse puis l'ajouter à l'écran d'accueil (Safari : *Partager > Sur l'écran d'accueil* ; Chrome : *Installer l'application*).

### 3. Le traitement automatique (20 min) : au choix

**A. GitHub Actions (rien à installer)**
1. Mettre tout le dossier dans un dépôt GitHub **privé**.
2. Dans **Settings > Secrets and variables > Actions** :
   - *Secrets* : `SUPABASE_URL`, `SUPABASE_SERVICE_KEY` (clé **service_role**), et si vous voulez l'e-mail : `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASS`, `MAIL_FROM`.
   - *Variables* : `MAIL_TO` (adresses des vendeurs, séparées par des virgules) et `APP_URL` (adresse de l'app).
3. Le traitement tourne toutes les 30 min, du lundi au samedi de 7 h à 20 h. Le bouton **Actions > Run workflow** le lance à la main. Comptez environ 6 s par vue extérieure. Les passages sans travail s'arrêtent en quelques secondes, mais GitHub facture chaque passage au moins 1 minute. Prévoyez donc environ 700 à 900 minutes par mois, dans les 2 000 minutes gratuites des dépôts privés, à partager avec nba-pkg.

**B. Un PC de la concession allumé en journée (traitement en continu, quasi instantané)**
```
pip install -r worker/requirements.txt
copier worker/.env.example en worker/.env et le remplir
python worker/studio_worker.py --loop
```
Sous Windows, ajoutez une tâche planifiée « à l'ouverture de session » qui lance cette commande.

> La clé **service_role** donne tous les droits sur la base. Elle reste dans les secrets GitHub ou dans le `.env` du PC, **jamais dans `index.html`**.

---

## Personnaliser

- **Série de photos** : tableau `SHOTS` dans `index.html`. L'ordre du tableau donne l'ordre du ZIP. Pour chaque photo, vous réglez :
  - `req` : obligatoire ;
  - `plate` : plaque à masquer ;
  - `studio` : fond studio ;
  - `hint` : consigne affichée au préparateur ;
  - `guide` : repères du viseur.
- **Check-list avant photos** : tableau `CHECKLIST`.
- **Sévérité** : `TILT_MAX_EXT`, l'inclinaison tolérée, vaut 3° par défaut. `BLUR_MIN` (90) et `LUMA_MIN` (55) ont été calibrés sur les 51 photos de la série X5 : aucune n'est signalée à tort. La valeur mesurée de chaque photo est enregistrée dans `qualite`, pour ajuster après quelques semaines.
- **Zoom** : chaque photo a son zoom conseillé (champ `z` de `SHOTS` : ×2 dehors, ×0,5 pour le grand angle, ×1,1 au minimum dedans). Il est affiché partout. En mode guidé, il s'applique tout seul si le téléphone le permet, avec des boutons ×0,5 / ×1,1 / ×2 / ×3 dans le viseur.
- **Fond studio à vos couleurs** : déposez une photo de votre showroom ou de votre cyclo et indiquez-la dans `STUDIO_BG`.
- **Cache-plaque** : DISTINXION par défaut (`worker/cache_distinxion.png`, reconstitué à partir de la série X5). Pour une version plus nette, remplacez ce fichier par le PNG d'origine, à fond transparent et en grand. Un autre cache se règle avec `PLATE_IMAGE` ; le flou avec `PLATE_STYLE=flou`. Le serveur retrouve les 4 coins de la plaque et déforme le cache en perspective, sur les vues 3/4 comme sur les faces. Il lui applique aussi l'éclairage de la photo.
- **Fond studio** : il est fabriqué automatiquement mais reste **optionnel**. Par défaut, l'espace vendeurs affiche et exporte les vraies photos (plaque remplacée), comme la série de référence. La case « Vues extérieures sur fond studio » permet de basculer.
- **Qualité de détourage supérieure** : `DETOURAGE=photoroom` avec une clé API Photoroom, à environ 0,02 $ par photo. Seules les 8 vues extérieures sont détourées.

Essai du traitement sur vos propres photos, sans Supabase :
```
python worker/studio_worker.py --test photo1.jpg photo2.jpg
```
Cette commande crée `photo1_final.jpg` (plaque masquée) et `photo1_studio.jpg`.

---

## Au quotidien

**Préparateur, mode iPhone.** Il touche *Nouveau véhicule*, saisit l'immatriculation et coche la check-list. Il choisit ensuite *Avec l'appareil photo de l'iPhone*, fait la série dans l'ordre de la feuille de route, touche *Importer les photos de la série*, vérifie, puis envoie. Les photos demandées en reprise se remplacent une par une depuis son accueil.

**Préparateur, mode guidé.** Il touche *Nouveau véhicule*, saisit l'immatriculation, coche la check-list, puis suit les photos une à une. Le téléphone passe à l'horizontale. Pour chaque photo, l'écran affiche une mini-carte indiquant où se placer et des repères dans le viseur. Le déclencheur reste rouge tant que le téléphone n'est pas droit. Après chaque photo, l'app signale un éventuel flou, une photo trop sombre ou des reflets, et propose *Garder* ou *Reprendre*. Il peut aussi :
- ajouter des *Équipements* (écran, commandes au volant, sièges…), autant que le véhicule le mérite ;
- ajouter un *Défaut* (rayure, choc, jante…) avec sa localisation ;
- déclarer une photo *Pas possible*, par exemple sans écran multimédia.

À la fin, il touche *Envoyer aux vendeurs*. Sans réseau, les photos attendent sur le téléphone et partent toutes seules au retour du réseau. Les photos demandées en reprise apparaissent sur son accueil, avec le motif.

**Vendeur.** Il reçoit l'e-mail « Photos prêtes » et clique sur le lien pour arriver sur la galerie du véhicule. Là, il peut :
- marquer chaque photo *OK* ou *À refaire* (avec un motif), puis *Renvoyer* les reprises au préparateur ;
- masquer une plaque non détectée en traçant un rectangle sur la photo : le serveur la retraite ;
- cliquer sur *Télécharger pour Spider-VO* : un ZIP `AB-123-CD_01.jpg`, `_02.jpg`… dans l'ordre, avec ou sans fond studio, à dézipper et glisser dans la fiche Spider-VO ;
- *Valider* le véhicule.

---

## Limites connues

- **Mode guidé sur iPhone** : l'app web n'a accès ni au mode Portrait ni au zoom, et la définition du flux vidéo est limitée. Pour respecter la procédure sur iPhone, utilisez le mode « appareil photo de l'iPhone ». Les photos sont exportées en 2048 × 1536, comme vos séries actuelles.
- **Ordre en mode iPhone** : il suit l'heure de prise de vue. Si une photo est reprise plus tard, ajustez sa place avec ↑ ↓ avant l'envoi.
- **Détourage gratuit** : il est très bon sur une zone photo dégagée, mais moins précis si d'autres voitures ou un poteau touchent le véhicule. D'où le point de la check-list « rien autour ». Le vendeur peut toujours exporter sans fond studio.
- **Plaque** : elle est détectée automatiquement sur les vues avant et arrière. Pour les séries importées, où intérieur et extérieur sont mélangés, la détection est plus stricte. Sur les 51 photos de la série X5, elle a trouvé exactement les 8 photos avec plaque, et aucun bouton ni écran par erreur. En cas d'échec, la photo est signalée « Plaque non détectée » et l'e-mail le mentionne. Le masquage manuel prend 5 secondes.
- **iPhone** : Safari demande l'autorisation « Mouvement et orientation » pour le niveau. Si elle est refusée, le bouton *Activer le niveau* la redemande.
- **Import direct dans Spider-VO** : il n'existe pas d'API publique pour y déposer des photos. Si Weeflow propose un import (FTP ou API), le traitement automatique pourra y pousser les photos sans passer par le ZIP.
