# bulksplit

Commandes groupées entre amis, ajustées à la caisse près.

1. **Commandes** : chacun indique ce qu'il aimerait.
2. **Ajustement** : chacun ajoute ou retire pour remplir les caisses. Une caisse pleine se verrouille.
3. **Paiement** : virement avec référence unique ou espèces, coché par l'organisateur.
4. **Commandée** : l'organisateur passe la commande chez le producteur.

Chaque étape a une date de début et de fin (incluses, heure de Paris). L'ajustement et le
paiement s'ouvrent seuls à leur date ; le paiement attend que toutes les caisses soient pleines.

Un produit peut avoir plusieurs formats de caisse (2, 6 et 9 kg). Le site choisit la combinaison
la moins chère qui tombe juste. Il verrouille quand le total remplit exactement des caisses du plus
grand format ; les autres combinaisons sont acceptées à la fin de l'ajustement.

## Essayer

```sh
ADMIN_NAME=Kevin ADMIN_PHONE=0600000000 uv run uvicorn app.main:app --reload
```

Ouvre http://localhost:8000. Le code de connexion s'affiche dans le terminal.

## Mettre en ligne

Fais pointer un sous-domaine vers le serveur, puis :

```sh
cp .env.example .env   # à compléter
docker compose up -d --build
```

Caddy obtient le certificat HTTPS. Les données sont dans le volume `data`.

## Paiement

`PAY_URL` ajoute un bouton « Payer » vers ta Page Lydia ou un autre service. Si l'adresse contient
`{montant}` ou `{reference}`, ils sont remplis pour chacun. Le virement (`IBAN`), Wero
(`WERO_PHONE`) et les espèces restent proposés dessous. « C'est fait » prévient l'organisateur, qui
confirme à la réception.

## Nom du site

`SITE_NAME=Les fruits du quartier` dans `.env` donne un nom fixe au site (40 caractères maximum) ;
la campagne en cours devient alors le titre de la page. Sans cette variable, le site s'appelle
« Commande "nom de la campagne" ». Relance `docker compose up -d` après un changement.

## SMS OVHcloud

Crée une clé sur https://eu.api.ovh.com/createToken/ avec deux droits seulement :
`GET /auth/time` et `POST /sms/*/jobs`. Complète `.env`, puis passe `SMS_MODE=ovh`.

- `OVH_SENDER` vide : le SMS part d'un numéro court à 5 chiffres. OVH y interdit les liens, il ne contient donc qu'un code.
- `OVH_SENDER` rempli : nom de 11 caractères maximum, à faire valider par OVH. Le SMS contient aussi un lien.

Les textes des SMS se modifient dans Gérer > SMS.

## E-mail et données personnelles

Gérer > Messages permet de choisir « SMS et e-mail », « SMS seulement » ou « E-mail seulement ». Pour
une installation sans SMS dès le départ, remplis `ADMIN_EMAIL`, laisse `ADMIN_PHONE` vide et règle `MAIL_MODE`.

Avec `MAIL_MODE=smtp`, chacun peut choisir l'e-mail à la place du SMS ; l'adresse est vérifiée par un
code. La page `/confidentialite` décrit les données gardées. Chacun peut télécharger ou effacer les
siennes dans « Compte ». Les campagnes trop anciennes sont supprimées chaque jour. Texte, contact et
durées se règlent dans Gérer > Utilisateurs > Données personnelles.

## Ajustements simultanés

Chaque clic est une transaction `BEGIN IMMEDIATE` SQLite : elles passent une par une et
relisent le total. Voir `tests/test_app.py`, avec 30 personnes pour une seule place.

## Limites

- Quantités entières (pas de demi-kilo).
- Paiements confirmés à la main : le site ne lit aucun compte bancaire.

Interface : [Basecoat](https://basecoatui.com) (MIT, licence dans `app/static`).
