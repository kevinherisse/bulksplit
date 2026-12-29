# bulksplit

**Des commandes groupées entre amis, ajustées à la caisse près.**

Vous commandez des fruits en gros à plusieurs, mais les caisses font 9 kg et vous en voulez 16 ?
bulksplit affiche en direct ce qu'il manque, et chacun ajuste sa part jusqu'à remplir les caisses.

*English: a small self-hosted web app for group-buying in bulk. Friends pick quantities, then adjust
them together until every crate is full. The interface is in French only for now.*

| Remplir les caisses | Faire l'avance | Gérer |
|---|---|---|
| ![Caisses à compléter](docs/ajustement.png) | ![Avance à l'organisateur](docs/avance.png) | ![Moyens d'envoi](docs/messages.png) |

## Comment ça marche

1. **Commandes** : chacun indique ce qu'il aimerait.
2. **Ajustement** : chacun ajoute ou retire. Une caisse pleine se verrouille.
3. **Paiement** : chacun avance sa part, l'organisateur confirme la réception.
4. **Commandée** : possible seulement quand tout le monde a payé. Une liste à cocher sert le jour du retrait.

## Ce que ça sait faire

- Plusieurs formats de caisse par produit (2, 6, 9 kg) : la combinaison la moins chère est trouvée toute seule.
- Clics simultanés sans conflit : deux personnes ne peuvent pas prendre la même dernière place.
- **Aucun compte à créer** : un lien d'invitation pour tout le groupe, chacun donne son prénom et commande.
- Un lien personnel, facultatif, pour revenir depuis un autre appareil.
- Ou connexion sans mot de passe, par code reçu en **SMS** ou par **e-mail**. C'est toujours le cas pour les admins.
- Messages automatiques et rappels, aux textes modifiables.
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
Aucun message n'est envoyé dans ce mode.

## Mettre en ligne

Il faut un petit serveur avec Docker et un nom de domaine qui pointe dessus.

```sh
cp .env.example .env     # à compléter
docker compose up -d --build
docker compose logs app  # ouvre le lien /installation pour créer ton compte
```

Caddy obtient le certificat HTTPS. Les données sont dans le volume Docker `data` (une base SQLite) :
**pense à le sauvegarder**, rien n'est automatique pour l'instant.

Lance un seul processus de l'application : les envois automatiques tournent dedans.

## Réglages

Le fichier [`.env.example`](.env.example) documente toutes les variables. Le reste se règle dans
l'interface, avec le bouton « Gérer » : produits, dates, personnes, textes des messages, données personnelles.

### Accès par lien

Dans « Utilisateurs », crée le lien d'invitation et colle-le dans votre discussion. À savoir :

- Qui a le lien peut entrer tant que la commande est ouverte. S'il circule trop, remplace-le : les inscrits gardent leur accès.
- Un prénom déjà pris est refusé, pour que personne ne prenne la place d'un autre.
- Nouveau téléphone, lien personnel perdu ? « C'est moi » affiche un code à t'envoyer. Tu acceptes dans « Utilisateurs » si c'est bien cette personne, et sa commande s'ouvre sur son appareil.
- Un lien personnel ouvre le compte de quelqu'un, comme une clé. Il reste le même jusqu'à son remplacement et n'ouvre jamais un compte admin. Il est enregistré dans la base : protège tes sauvegardes.
- Sans contact, pas de rappel automatique : le bouton « Partager dans votre discussion » prépare le message.

### Audiences

Dans « Utilisateurs », crée des listes (famille, collègues…) et choisis-en une pour la campagne. Les autres ne la voient pas et ne reçoivent rien.
Qui entre par le lien d'invitation rejoint l'audience de la campagne en cours.

### SMS depuis ton iPhone

« Messages > SMS depuis ton iPhone » donne une clé et les étapes d'un raccourci Apple. Il demande la campagne et le message, puis envoie les SMS de ton numéro, avec le lien personnel de chacun.

- Tout passe par `POST /api/sms`, en JSON : `{}` donne les campagnes, `{"campagne"}` les messages, `{"campagne", "etape"}` les SMS, `{"envoye"}` note un envoi.
- La clé ne change ni les étapes ni les commandes, mais elle lit les numéros et les liens des personnes à prévenir. Ne partage pas le raccourci.
- Qui a un numéro ne reçoit plus les messages automatiques du site, pour éviter les doublons.

### E-mail

Remplis `MAIL_MODE=smtp` et les variables `SMTP_*`. Fais-le avant de créer ton
compte : le site fonctionne alors par e-mail seulement, sans aucun SMS.

### SMS avec OVHcloud

Crée une clé sur https://eu.api.ovh.com/createToken/ avec seulement `GET /auth/time` et
`POST /sms/*/jobs`, puis passe `SMS_MODE=ovh`.

- Sans `OVH_SENDER`, les SMS partent d'un numéro court à 5 chiffres. OVH y interdit les liens.
- Avec un nom d'expéditeur validé par OVH (11 caractères maximum), les liens sont possibles.

`SMS_DAILY_LIMIT` plafonne les envois quotidiens.

### Paiement

`PAY_URL` ajoute un bouton vers ta page de paiement. Si l'adresse contient `{montant}` ou
`{reference}`, ils sont remplis pour chacun. `IBAN` et `WERO_PHONE` ajoutent ces moyens.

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
| `app/jobs.py` | envois automatiques |
| `app/privacy.py`, `app/policy.py` | données personnelles |
| `app/main.py` | pages et formulaires |

Chaque appui sur + ou − est une transaction SQLite `BEGIN IMMEDIATE`, qui relit le total avant
d'écrire. Un test lance 30 personnes à la fois sur une seule place restante.

Les idées et corrections sont bienvenues, par ticket ou pull request. Ajoute un test quand tu changes une règle.

## Limites

- Quantités entières, sans demi-kilo.
- Paiements confirmés à la main : aucun compte bancaire n'est lu.
- Une seule campagne à la fois.
- Interface en français.

Si tu l'héberges, tu es responsable des données de ton groupe. Le texte de la page « Tes données »
est un point de départ, pas un conseil juridique.

## Licence

[AGPL-3.0](LICENSE) : tu peux utiliser, modifier et partager ce code. Si tu mets en ligne une version
modifiée, ses utilisateurs doivent pouvoir en obtenir le code source. Indique alors ton dépôt dans
`SOURCE_URL` : le lien « Code source » en bas des pages y mènera.

Basecoat est sous licence MIT ([texte](app/static/basecoat-LICENSE.md)).
