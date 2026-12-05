# Veille de niche — prototype agence

Application web locale pour suivre les statistiques publiques de comptes VA, organiser des profils par niche et tenir un statut de suivi propre à chaque VA. La collecte utilise la bibliothèque `instagrapi` du dépôt et un compte Instagram dédié. Aucun like, abonnement ou commentaire n’est automatisé.

## Limites

`instagrapi` utilise des interfaces Instagram non officielles : elles peuvent changer, demander une vérification ou restreindre le compte de veille. Les synchronisations quotidiennes ne sont donc pas garanties. Commence avec un compte dédié et des profils publics; les profils privés peuvent ne pas être consultables. N’essaie pas de contourner les vérifications ou les limites d’Instagram.

Les profils de niche sont ajoutés manuellement. La plateforme n’obtient pas la liste des abonnements de chaque VA; la VA doit déclarer dans le tableau de bord si un profil est déjà suivi.

## Installation locale (PowerShell)

Depuis la racine du dépôt :

```powershell
python -m venv .\platform\.venv
.\platform\.venv\Scripts\python.exe -m pip install -r .\platform\requirements.txt
Copy-Item .\platform\.env.example .\platform\.env
```

Le fichier `requirements.txt` installe également le package local `instagrapi`.

Génère les clés puis renseigne-les dans `platform\.env` :

```powershell
.\platform\.venv\Scripts\python.exe -c 'import secrets; print(secrets.token_hex(32))'
.\platform\.venv\Scripts\python.exe -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'
notepad .\platform\.env
```

Colle la première valeur sur `PLATFORM_SECRET_KEY=` et la seconde sur `SESSION_ENCRYPTION_KEY=`. Tu peux aussi renseigner `IG_USERNAME`; sinon le programme le demandera. Ne partage jamais le mot de passe ni les clés. Le mot de passe est demandé dans le terminal, masqué, et n’est pas écrit dans le fichier de session. La session enregistrée est chiffrée dans `platform\instance\instagram-session.enc`; si tu perds la clé de chiffrement, reconnecte le compte.

### Notifications Telegram

Crée un bot avec `@BotFather`, ouvre-le dans Telegram et envoie-lui `/start`. Dans « Gestion & paramètres » → « Bot Telegram », colle le token, clique sur « Rechercher mes chats », copie le chat ID retourné, puis enregistre la configuration. Le token n’est jamais réaffiché et est chiffré dans la base locale avec `SESSION_ENCRYPTION_KEY`. Les variables `TELEGRAM_BOT_TOKEN` et `TELEGRAM_CHAT_ID` de `platform\.env` restent prises en charge si aucune configuration n’a été enregistrée dans l’interface.

Le bouton « Envoyer un message de test » vérifie le bot et le chat configurés. Laisse le champ token vide pour conserver le token enregistré lors d’une modification du chat ID.

Dans « Gestion & paramètres » → « Conclusion IA Gemini », tu peux enregistrer une clé Gemini; elle est chiffrée avec `SESSION_ENCRYPTION_KEY` et n’est jamais réaffichée. La variable `GEMINI_API_KEY` dans `platform\.env` est aussi prise en charge. Pour préparer les tâches quotidiennes du tableau de bord, Gemini reçoit des statistiques agrégées du compte et des niches, sans pseudo ni identifiant de compte. Les vues et l’engagement des carrousels (likes/commentaires) restent deux signaux séparés. Si l’IA échoue ou n’est pas configurée, l’application produit un plan de secours transparent fondé sur les mesures.

Après chaque synchronisation (bouton du tableau de bord ou commande planifiée), un plan de cinq tâches est enregistré pour chaque VA, même si Telegram n’est pas configuré. Le rapport Telegram reste limité à la synthèse du compte (abonnés, publications, statut et activité récente) et aux horaires à tester, avec l’heure de Paris, les pistes à confirmer et le prochain créneau conseillé; il n’inclut pas les tâches quotidiennes ni le coaching. Pour chaque VA, il indique l’heure de publication du dernier Reel, l’âge du compteur au moment de la synchronisation et les vues publiques du dernier carrousel lorsqu’Instagram les fournit, ainsi que ses likes et commentaires lorsqu’ils sont disponibles. La collecte reste limitée aux dix publications déjà récupérées par profil; les compteurs publics de carrousel peuvent être indisponibles. Une alerte rouge apparaît si le dernier Reel a moins de 100 vues sur une mesure faite au moins cinq heures après sa publication; avant cinq heures, il est encore en observation. L’âge affiché est celui du dernier relevé, pas nécessairement une mesure prise exactement à la cinquième heure. Cette alerte signale une portée faible à vérifier et ne prouve pas un shadowban. Les tâches sont des consignes à réaliser manuellement, sans publication, like, abonnement, commentaire ou message automatisé. Le tableau de bord « Profils observés & conseils » conserve les tâches du jour et permet de les marquer comme faites.

Le rapport propose des créneaux simples en heure de Paris et indique le prochain test conseillé. Une tendance exige trois mesures comparables à environ 48 heures; avant cela, les horaires sont présentés comme des pistes à confirmer. Les statistiques utilisent les profils marqués « déjà suivis » pour la VA; si aucun profil n’est marqué ainsi, le rapport utilise les niches avec profils configurés et l’indique. L’engagement des carrousels reste distinct des vues et ne s’affiche pas comme un classement dans le rapport. Chaque synchronisation actualise les compteurs des publications déjà récupérées et conserve au plus une observation par publication et par jour parisien; elle ne déclenche pas de récupération supplémentaire. Les résultats restent indicatifs, pas une garantie de performance. Envoie un rapport à la demande avec :

```powershell
.\platform\.venv\Scripts\python.exe .\platform\app.py report
```

Si Telegram n’est pas configuré, la synchronisation locale continue sans envoyer de rapport.

## Connexion et lancement

Crée la session une fois depuis le terminal :

```powershell
.\platform\.venv\Scripts\python.exe .\platform\app.py login
```

Le terminal te demande le mot de passe et, si nécessaire, le code 2FA. Puis démarre le tableau de bord :

```powershell
.\platform\.venv\Scripts\python.exe .\platform\app.py
```

Ouvre <http://127.0.0.1:5000>, ajoute les comptes VA, les niches et les profils publics à observer, puis marque pour chaque VA les profils « déjà suivis » ou « à examiner ».

La vue d’ensemble affiche les statistiques enregistrées dans la plateforme, un classement des comptes VA par nombre d’abonnés et deux courbes par compte VA : l’évolution des abonnés et celle des publications cumulées sur les 14 derniers jours. Les courbes utilisent le dernier relevé de chaque jour et se remplissent au fil des synchronisations. La vue « Comptes VA » affiche l’heure locale des Reels des trois derniers jours, l’âge de leur compteur au dernier relevé, et les vues du dernier carrousel si elles sont publiques. Le rouge s’active uniquement sous 100 vues après au moins cinq heures; ce signal n’est pas un diagnostic de shadowban.

La vue « Profils & conseils » regroupe les profils par niche, avec des boutons vers chaque compte Instagram et ses publications récentes. Elle présente aussi cinq tâches simples par VA et par jour, générées par Gemini à partir des résultats du compte et des niches suivies; si Gemini est indisponible, un plan de secours déterministe est affiché. Les tâches restent des recommandations manuelles et peuvent être cochées dans le tableau de bord. La page analyse les créneaux des 30 derniers jours avec vues brutes et ratio vues/abonnés; une tendance n’est confirmée qu’avec trois mesures prises entre 24 et 72 heures après la publication. Les compteurs des carrousels sans vues publiques restent dans un bloc séparé de likes/commentaires. La synchronisation garde les dix publications les plus récentes par profil et enregistre localement au plus une observation par jour parisien pour ces publications; il faut la lancer quotidiennement pour construire l’historique comparable. Aucun appel de collecte supplémentaire n’est effectué pour l’historique. Avant d’avoir cet historique, la page présente les vues disponibles comme des pistes provisoires. Ces indications ne sont ni une écoute en temps réel ni une garantie de performance.

Dans « Niches », configure jusqu’à trois hashtags publics par niche. La synchronisation quotidienne examine jusqu’à 12 Reels récents par hashtag et actualise les statistiques de leurs auteurs publics. Le bouton « Analyser le flux Explorer » lance aussi, à la demande, un scan ponctuel d’au plus 10 Reels du flux personnalisé du compte de veille et classe les auteurs dans la niche choisie. Ce flux peut contenir des sujets hors niche : vérifie la pertinence avant d’ajouter un profil. Aucun compte n’est ajouté automatiquement à la veille.

Un profil actif (Reel dans les 7 derniers jours) est proposé s’il montre au moins 10 % de croissance d’abonnés sur 7 jours ou une portée récente d’au moins deux fois son nombre d’abonnés; les deux signaux réunis sont prioritaires. La mesure de croissance nécessite plusieurs synchronisations espacées d’au moins 7 jours. L’algorithme est indicatif, ne simule pas de navigation humaine et ne réalise aucune interaction; tu peux examiner puis ajouter manuellement les recommandations.

« Gestion & paramètres » permet de modifier ou supprimer les VA, niches et profils; supprimer une niche supprime aussi ses hashtags, recommandations et données de suivi locales, mais ne touche jamais aux comptes Instagram eux-mêmes. La section « Modèles et groupes de VA » crée un dossier par compte modèle (nom et pseudo Instagram), puis permet d’y rattacher plusieurs VA. Une VA peut appartenir à plusieurs dossiers. Configure un chat Telegram commun à chaque dossier, puis le username à mentionner et le thread ID facultatif de chaque VA; les threads nécessitent un groupe Telegram avec les sujets activés. Après synchronisation, le bot envoie un rapport personnalisé dans le thread de chaque VA, basé sur ses niches marquées « déjà suivies »; si aucune n’est marquée, il utilise les niches ayant des profils configurés et signale ce repli dans le rapport. Le chat Telegram par défaut sert aux VA sans dossier et de repli pour les dossiers sans chat configuré; le token du bot est global. Ces fiches servent à organiser l’équipe et ne sont pas ajoutées à la synchronisation Instagram.

## Synchronisation quotidienne

La synchronisation automatique se configure depuis « Gestion & paramètres » → « Synchronisation quotidienne » : active-la et choisis l’heure en heure de Paris. Elle lance une synchronisation globale de tous les comptes VA et profils observés, puis envoie les rapports si Telegram est configuré. Elle est désactivée par défaut. La plateforme doit rester ouverte avec `.\platform\.venv\Scripts\python.exe .\platform\app.py`; si elle est arrêtée à l’heure prévue, l’exécution est rattrapée au prochain démarrage. Le planificateur empêche une deuxième exécution le même jour parisien.

Lance aussi une synchronisation manuelle à la demande :

```powershell
.\platform\.venv\Scripts\python.exe .\platform\app.py sync
```

Si tu préfères ne pas laisser le tableau de bord ouvert, planifie la commande `sync` avec le Planificateur de tâches Windows, en utilisant la racine du dépôt comme répertoire de démarrage; dans ce cas, laisse la synchronisation automatique de l’interface désactivée pour éviter un doublon. Si Instagram invalide la session, relance la commande `login` depuis le terminal.

## Comptes et espaces de travail

Au premier lancement, ouvre `/setup` pour créer le compte administrateur. Celui-ci peut inviter des gestionnaires depuis « Administration »; l’invitation est envoyée par e-mail, expire après 48 heures et ne peut être utilisée qu’une fois. Chaque gestionnaire dispose de son propre espace de travail privé. L’administrateur peut consulter et sélectionner tous les espaces. Les connexions utilisent des mots de passe hachés, une limitation des tentatives et des jetons CSRF.

Configure le serveur SMTP avant d’inviter des gestionnaires. Les comptes n’ont pas de fonction de réinitialisation de mot de passe par e-mail pour le moment; l’administrateur peut désactiver un accès depuis « Administration ».

## Déploiement Railway

L’application peut être hébergée sur Railway avec PostgreSQL. Dans le dépôt, crée un service web depuis le projet puis configure :

- **Build Command** : `pip install -r platform/requirements.txt`
- **Start Command** : `gunicorn --chdir platform --workers 2 --bind 0.0.0.0:$PORT wsgi:app`
- Ajoute un service PostgreSQL Railway et référence son URL comme `DATABASE_URL` (par exemple `${{Postgres.DATABASE_URL}}`).
- Monte un volume persistant sur `/app/platform/instance` et définis `PLATFORM_INSTANCE_DIR=/app/platform/instance`.

Définis aussi les variables suivantes dans Railway, sans les ajouter au dépôt :

- `PLATFORM_SECRET_KEY` : valeur aléatoire longue utilisée pour signer les sessions web.
- `SESSION_ENCRYPTION_KEY` : clé Fernet valide utilisée pour chiffrer les secrets Telegram/Gemini et la session Instagram. Pour conserver des données déjà chiffrées, utilise la même clé que l’installation source.
- `PUBLIC_BASE_URL` : URL HTTPS publique du service, sans barre oblique finale.
- `SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD`, `SMTP_FROM` et `SMTP_STARTTLS` : paramètres du fournisseur d’e-mail pour les invitations.
- `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `GEMINI_API_KEY` et `IG_USERNAME` si ces intégrations sont utilisées.

Sur Railway, `/setup` ne crée le premier administrateur que tant qu’aucun administrateur n’existe. Crée ce compte dès le premier déploiement et invite ensuite les gestionnaires depuis l’interface.

### Données locales et session Instagram

Avant le déploiement, sauvegarde tes données locales. Pour importer la base SQLite existante, transfère `platform/instance/agency.sqlite3` dans le volume Railway à `/app/platform/instance/agency.sqlite3` avant le premier démarrage avec PostgreSQL. L’application importe les tables de l’espace administrateur une seule fois; elle ne supprime pas le fichier source. Garde également la même `SESSION_ENCRYPTION_KEY` pour pouvoir lire les secrets chiffrés.

La session Instagram est stockée séparément dans `platform/instance/instagram-session.enc`. Transfère-la de façon sécurisée dans le même volume si tu souhaites réutiliser la session de veille. Ne mets jamais la base, cette session ou les clés dans Git. Si la session n’est pas présente ou est invalide, les synchronisations Instagram échoueront jusqu’à ce qu’une nouvelle session soit créée; l’authentification Instagram interactive doit être réalisée hors du processus web.

### Synchronisation planifiée

Le service web Railway n’exécute pas de planificateur en mémoire : les instances web peuvent redémarrer ou être multipliées. Crée un service Cron Railway séparé avec le même dépôt, le même environnement et le même volume, puis configure :

- **Cron Schedule** : `*/5 * * * *`
- **Command** : `python platform/app.py sync-all`

Cette commande vérifie les réglages de synchronisation de chaque espace et ne lance que les synchronisations activées dont l’heure (Europe/Paris) est arrivée. Elle protège contre plusieurs exécutions le même jour. Le contrôle toutes les cinq minutes permet de respecter les heures configurées indépendamment du fuseau horaire du conteneur. Vérifie les journaux du service Cron après son premier passage.

Les connexions et espaces de travail sont stockés dans PostgreSQL; les fichiers sensibles et la session Instagram persistent dans le volume Railway. La configuration de l’hébergement, du fournisseur e-mail, des secrets et du compte Instagram reste à effectuer dans ton compte Railway : le dépôt ne peut pas créer ou déployer ces ressources à ta place.
