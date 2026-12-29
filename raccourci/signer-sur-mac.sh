#!/bin/bash
# À lancer sur un Mac, dans le dossier qui contient adelfruite-non-signe.shortcut.
# Crée « Adelfruite SMS.shortcut », prêt à installer sur l'iPhone.
set -euo pipefail
cd "$(dirname "$0")"
command -v shortcuts >/dev/null || { echo "La commande « shortcuts » manque : il faut un Mac récent (macOS 12 ou plus)."; exit 1; }
# Le fichier ne contient pas de clé : l'iPhone la demande à l'installation.
shortcuts sign --mode anyone --input adelfruite-non-signe.shortcut --output "Adelfruite SMS.shortcut"
echo "Prêt : Adelfruite SMS.shortcut. Envoie-le sur le site, onglet SMS, « Ajouter le fichier du raccourci »."
