# Template `modify_song.html`

## Rôle

Page d’édition d’un chant (`/songs/<song_id>/modify/`).

Cette page sert :

- à l’édition directe des chants non validés pour les utilisateurs authentifiés
- à l’édition directe des chants validés pour les modérateurs/admins

## Responsabilité front

- affiche le panneau d’actions partagé
- ajoute les actions `Enregistrer` et `Enregistrer et quitter`
- dans les panneaux outils et mobile, affiche aux modérateurs et admins `Valider` ou `Dévalider` selon le statut, et `Supprimer la licence` pour un chant sous licence
- `Valider` et `Supprimer la licence` enregistrent aussi les modifications en cours dans le formulaire principal
- ajoute les deux actions de copie texte brut
- affiche `2️⃣` à la suite du titre principal quand `slide_display_mode != single`
- pour modérateur/admin et s’il existe des messages visibles, affiche le lien `Voir toutes les demandes de modification`
- ce lien ouvre une popup Markdown de tous les messages, avec non lus d’abord, séparateur avant les lus, et action `Marquer lu / Marquer non lu`
- affiche le résumé de description avec popup de description complète
- affiche toujours dans l’encadré résumé les règles non bloquantes de longueur de bloc :
  - nombre maximal de lignes par bloc
  - nombre maximal de caractères par ligne
- si des blocs dépassent ces règles, l’encadré résumé ajoute un lien par bloc en alerte vers son ancre HTML
- affiche les cartes `# Tags` et `Liens associés` en lecture
- expose un bouton `Modifier le titre, sous-titre, la description et la validation`
- ce bouton ouvre ou referme deux cartes d’édition masquées par défaut :
  - titre, sous-titre, validation et case `Chant sous licence` sous la validation
  - description, `slide_display_mode`
- le bouton de fermeture referme les mêmes cartes. Les valeurs saisies sont conservées jusqu’à l’enregistrement.
- les cases `Chant validé` et `Chant sous licence` sont réservées aux modérateurs et admins
- si le chant est en `status=2`, la case `Chant validé` reste cochée, désactivée, et un champ caché conserve `status_validated=1`
- porte le formulaire principal `#modify-song-form`
- affiche la liste des blocs de paroles
- pour chaque bloc éditable :
  - expose une ancre HTML stable
  - affiche en haut du bloc une alerte non bloquante si le texte dépasse `verse_max_lines` ou `verse_max_characters_for_line`
  - ouverture inline du préfixe ou du texte
  - options `Refrain`, `Suivi`, `Not C. num`, `Comme un refrain`
  - pour un bloc `comme un refrain`, le champ libre `Préfixe` reste présent
  - si des préfixes officiels existent, le bloc `comme un refrain` expose un bouton `Choisir un préfixe officiel`
  - cette popup a pour titre `Préfixes`
  - cette popup liste les préfixes officiels triés par ordre alphabétique dans le corps principal
  - chaque entrée de popup affiche le préfixe en dominant, et le commentaire en aide courte s’il existe
  - un clic sur une entrée remplace immédiatement la valeur courante du champ `Préfixe`
  - la popup conserve la croix de fermeture et un seul bouton de footer `Fermer`
  - pour modérateur/admin, ce même bloc expose en plus un lien direct vers la gestion des préfixes officiels
  - si aucun préfixe officiel n’existe, le bouton de choix n’est pas affiché
  - bouton `OK`
  - bouton `Supprimer`
- affiche l’action `Ajouter un couplet/refrain`
- expose le mode `Réorganiser les blocs` avec drag-and-drop
- transporte les valeurs des blocs via `blocks[<row_key>][field]`

## Contrat d’interface (variables attendues)

- `song`
- `song_blocks`
- `can_edit`
- `can_devalidate`
- `is_favorite`
- `show_double_slide_marker`
- `chorus_prefix`
- `slide_display_mode_options`
- `slide_display_mode_value`
- `show_all_messages_link`
- `all_messages_popup_markdown`
- `popup_single_plain_url`
- `popup_full_plain_url`
- `verse_max_lines`
- `verse_max_characters_for_line`
- `official_prefixes`
- `can_manage_prefix_catalog`
- `modify_prefixes_url`

## Notes

- les cartes d’édition titre/description sont cachées au chargement et synchronisent leurs champs vers des inputs hidden du formulaire principal
- le champ `slide_display_mode` fait partie de l’édition actuelle et remplace l’ancienne doc parlant d’une simple option “affichage double”
- la logique de sauvegarde, de recalcul de numérotation et de permissions est décrite dans `functional_requirements.md`
- la popup de choix des préfixes officiels passe par `window.LSSMessageBox` et sa `actionList`
- la saisie libre du champ `Préfixe` ne crée jamais d’entrée dans le référentiel officiel
