# bulksplit

**Des commandes groupées entre amis, ajustées à la caisse près.**

Vous commandez des fruits en gros à plusieurs, mais les caisses font 9 kg et vous en voulez 16 ?
bulksplit affiche en direct ce qu'il manque, et chacun ajuste sa part jusqu'à remplir les caisses.

*English: a small self-hosted web app for group-buying in bulk. Friends pick quantities, then adjust
them together until every crate is full. The interface is in French only for now.*

| Remplir les caisses | Faire l'avance | Gérer |
|---|---|---|
| ![Caisses à compléter](docs/ajustement.png) | ![Avance à l'organisateur](docs/avance.png) | ![Suivi des SMS](docs/messages.png) |

## Comment ça marche

1. **Commandes** : chacun indique ce qu'il aimerait.
2. **Ajustement** : chacun ajoute ou retire. Dès que le total fait des lots entiers, le produit est noté complet et se verrouille. Un produit que personne n'a pris n'est plus proposé.
3. **Paiement** : chacun avance sa part, l'organisateur confirme la réception.
4. **Commandée** : possible seulement quand tout le monde a payé. Une liste à cocher sert le jour du retrait.

## Ce que ça sait faire

- Plusieurs formats de caisse par produit (2, 6, 9 kg) : la combinaison la moins chère est trouvée toute seule.
- Un pas par produit : on peut partager un paquet en deux, ou un lot de 600 g par 150 g.
- Une note par produit, par exemple « apporte une bouteille vide » pour l'huile.
- Clics simultanés sans conflit : deux personnes ne peuvent pas prendre la même dernière place.
- **Aucun compte à créer** : un lien personnel par SMS, ou un lien de groupe où chacun donne son prénom.
- Un lien personnel, facultatif, pour revenir depuis un autre appareil.
- Messages envoyés depuis **ton téléphone**, de ton propre numéro, aux textes modifiables.
- Les admins se connectent sans mot de passe, par un code reçu par e-mail.
- Paiement par lien (Lydia, PayPal…), virement, Wero ou espèces. Le site ne touche jamais l'argent.
- Frais de port facultatifs, photos ou emojis des produits, dates par étape.
- Respect des données : pas de traceur ni de service tiers dans les pages, export, effacement, durées réglables.
- Sur téléphone d'abord, en clair comme en sombre.

## Essayer en une minute

Avec [uv](https://docs.astral.sh/uv/) :

```sh
git clone https://github.com/kevinherisse/bulksplit && cd bulksplit
ADMIN_NAME=Camille MAIL_MODE=console uv run uvicorn app.main:app
```

Ouvre le lien `/installation` affiché dans le terminal pour créer ton compte avec ton adresse e-mail.
Ensuite, les codes de connexion s'affichent aussi dans le terminal.
Aucun e-mail n'est envoyé dans ce mode.

## Mettre en ligne

Il faut un petit serveur avec Docker et un nom de domaine qui pointe dessus.

```sh
cp .env.example .env     # à compléter
docker compose up -d --build
docker compose logs app  # ouvre le lien /installation pour créer ton compte
```

Caddy obtient le certificat HTTPS. Les données sont dans le volume Docker `data` (une base SQLite) :
**pense à le sauvegarder**, rien n'est automatique pour l'instant.

Lance un seul processus de l'application : les tâches de fond tournent dedans.

## Réglages

Le fichier [`.env.example`](.env.example) documente toutes les variables. Le reste se règle dans
l'interface, avec le bouton « Gérer » : produits, dates, personnes, textes des SMS, données personnelles.

### Accès par lien

Dans « Gérer », ouvre la campagne puis « Réglages », crée le lien de groupe et colle-le dans votre discussion. À savoir :

- Qui a le lien peut entrer tant que la commande est ouverte. S'il circule trop, remplace-le : les inscrits gardent leur accès.
- Un prénom déjà pris est refusé, pour que personne ne prenne la place d'un autre.
- Nouveau téléphone, lien personnel perdu ? « C'est moi » affiche un code à t'envoyer. Tu acceptes dans « Utilisateurs » si c'est bien cette personne, et sa commande s'ouvre sur son appareil.
- Un lien personnel ouvre le compte de quelqu'un, comme une clé. Il reste le même jusqu'à son remplacement et n'ouvre jamais un compte admin. Il est enregistré dans la base : protège tes sauvegardes.
- Le site n'écrit à personne tout seul. Sans numéro, le bouton « Partager dans votre discussion » prépare le message.

### Plusieurs campagnes à la fois

Dans « Gérer », « + Nouvelle campagne » en ajoute une sans toucher aux autres. Chacune a ses produits, son audience, ses dates, ses SMS et son lien.
Avec une seule commande en cours, on y arrive directement. Avec plusieurs, on choisit dans une liste.

### Audiences

Dans « Utilisateurs », crée des listes (famille, collègues…) et choisis-en une pour la campagne. Les autres ne la voient pas et ne reçoivent rien.
Chaque campagne a son lien de groupe, dans ses réglages : qui entre par ce lien rejoint l'audience de cette campagne.

### SMS depuis ton téléphone

Sur iPhone, l'onglet « SMS » donne à chaque admin sa propre clé et un raccourci Apple à installer. Il demande la campagne et le message, puis envoie les SMS de ton numéro, avec le lien personnel de chacun.

- Tout passe par `POST /api/sms`, en JSON : `{}` donne les campagnes, `{"campagne"}` les messages, `{"campagne", "etape"}` les SMS, `{"envoye"}` note un envoi.
- **Android, ou sans rien installer** : dans « Gérer », puis la campagne, « Écrire à… » ouvre chaque SMS tout prêt dans l'appli de messages. Il reste à appuyer sur Envoyer.
- Le raccourci est écrit en [Cherri](https://cherrilang.org) dans `raccourci/`. Change l'adresse du site, compile avec `cherri bulksplit.cherri --skip-sign`, signe sur un Mac avec `signer-sur-mac.sh`, puis remplace `app/raccourci/bulksplit.shortcut`. Il ne contient aucune clé.
- La clé ne change ni les étapes ni les commandes, mais elle lit les numéros et les liens des personnes à prévenir. Ne partage pas le raccourci.

### E-mail

Seuls les admins ont une adresse e-mail : leur code de connexion y arrive. Remplis `MAIL_MODE=smtp` et les
variables `SMTP_*`. Sans cela, le code s'affiche dans les journaux.

### Paiement

`PAY_URL` ajoute un bouton vers ta page de paiement. Si l'adresse contient `{montant}` (25.00),
`{centimes}` (2500) ou `{reference}`, ils sont remplis pour chacun. Pour une page Lydia, ajoute à ton lien
`&hide_lydia=1&a={centimes}&d={reference}` : le montant est fixé, il reste à choisir le virement bancaire. `IBAN` et `WERO_PHONE` ajoutent ces moyens.

## Sécurité

Pensé pour tourner chez soi, avec des amis qui ne sont pas informaticiens : rien à retenir, et peu à craindre.

- **Entrer** : un lien personnel pour les amis, un code par e-mail pour les admins. Aucun mot de passe à voler.
  Le code ne marche que sur l'appareil qui l'a demandé, cinq essais au plus. Un inconnu ne peut ni l'essayer ni bloquer l'admin.
- **Lien partagé ou téléphone perdu** : remplacer le lien d'une personne déconnecte aussi ses appareils.
  Un admin peut se déconnecter partout depuis « Mon compte ».
- **Pages** : aucun script venu d'ailleurs, formulaires refusés s'ils viennent d'un autre site, envois limités en taille,
  photos réencodées, adresses des visites absentes des journaux (elles contiennent les liens personnels).
- **Conteneur** : sans droits, système en lecture seule, mémoire et processus limités. Il n'écrit que dans `/data`.
- **Isolement**, au choix : mets l'application sur un réseau Docker `internal: true`, et lance à côté un second conteneur
  de la même image avec `python -m app.porte`, relié aussi à l'extérieur. Lui seul fait entrer les visites et sortir les
  e-mails : `PORTE="8000=app:8000 465=ton-serveur-smtp:465"` pour lui, `SMTP_VIA=porte:465` pour l'application.

Ce qui reste ouvert : toute personne qui a le lien de groupe peut entrer et voir la commande, adresse de retrait comprise.
Désactive-le quand tout le monde est là. Un lien personnel vaut une clé : il ne se partage pas.

## Développer

```sh
uv sync
uv run pytest
```

FastAPI, SQLite et des gabarits Jinja, avec [Basecoat](https://basecoatui.com) pour l'apparence.
Pas d'étape de construction ni de framework JavaScript.

| Fichier | Rôle |
|---|---|
| `app/core.py` | règles : étapes, caisses, verrouillage, parts |
| `app/invite.py`, `app/audience.py` | liens d'accès, audiences |
| `app/iphone.py` | SMS envoyés par le raccourci |
| `app/jobs.py` | étapes à date fixe, ménage |
| `app/privacy.py`, `app/policy.py` | données personnelles |
| `app/main.py` | pages et formulaires |

Chaque appui sur + ou −, comme chaque quantité écrite à la main, est une transaction SQLite `BEGIN IMMEDIATE`, qui relit le total avant
d'écrire. Un test lance 30 personnes à la fois sur une seule place restante.

Les idées et corrections sont bienvenues, par ticket ou pull request. Ajoute un test quand tu changes une règle.

## Limites

- Paiements confirmés à la main : aucun compte bancaire n'est lu.
- Interface en français.

Si tu l'héberges, tu es responsable des données de ton groupe. Le texte de la page « Tes données »
est un point de départ, pas un conseil juridique.

## Licence

[AGPL-3.0](LICENSE) : tu peux utiliser, modifier et partager ce code. Si tu mets en ligne une version
modifiée, ses utilisateurs doivent pouvoir en obtenir le code source. Indique alors ton dépôt dans
`SOURCE_URL` : le lien « Code source » en bas des pages y mènera.

Basecoat est sous licence MIT ([texte](app/static/basecoat-LICENSE.md)).
