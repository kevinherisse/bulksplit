#!/bin/bash
# À lancer sur un Mac, dans le dossier qui contient bulksplit-non-signe.shortcut.
# Crée « Bulksplit.shortcut », prêt à installer sur l'iPhone.
set -euo pipefail
cd "$(dirname "$0")"
command -v shortcuts >/dev/null || { echo "La commande « shortcuts » manque : il faut un Mac récent (macOS 12 ou plus)."; exit 1; }
# Le fichier ne contient pas de clé : l'iPhone la demande à l'installation.
shortcuts sign --mode anyone --input bulksplit-non-signe.shortcut --output "Bulksplit.shortcut"
echo "Prêt : Bulksplit.shortcut. Il remplace app/raccourci/bulksplit.shortcut."
