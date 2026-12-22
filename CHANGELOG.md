# Changelog

## 1.1.0 - 2026-12-21
- Rapport d'inventaire `--inventory` (table, CSV, JSON) : toutes les VM/CT du cluster, état de l'agent, OS, IP, décision d'import et sa raison, commandes de correction. Rien n'est envoyé ni écrit.
- Découverte des nœuds du cluster et bascule automatique : `host` accepte une liste ; les nœuds découverts sont mémorisés ; bascule sur erreur réseau uniquement (`discover_nodes`, `timeout`).
- Découverte de l'OS (guest agent, puis `ostype`) : asset `operatingSystem`, catégorie `Linux`/`Windows`, métadonnée `pve-hostname` (`discover_os`, `os_categories`).
- Services déclarés par tags Proxmox `svc-…` (`service_tag_prefix`).
- Métadonnées `pve-agent` et `pve-cluster` sur chaque nœud.
- Modèle de configuration en anglais (copie française `etc/proxmox2opennms.ini.example.fr`) et `scripts/translate-ini-en.py` pour traduire les commentaires d'une configuration existante sans toucher aux valeurs.

## 1.0.0 - 2026-12-16
- Mode `rest` par défaut : envoi de la requisition par l'API REST, puis import.
- Garde-fou `max_removal_pct` (et option `--force`) contre les suppressions massives.
- Conservation de la dernière IP connue quand l'agent ne renvoie plus d'adresse.
- `--init-foreign-source` : foreign source avec détecteurs adaptés et politique qui écarte les IP découvertes.
- Timer systemd (cron en repli), `install.sh --init`, `uninstall.sh`.
- `scripts/pve-create-token.sh` : rôle lecture seule adapté à PVE 7/8/9.
- `scripts/pve-tag-vms.sh` : tags sans écraser les tags existants, activation du guest agent.
- Tests unitaires et d'intégration, CI GitHub Actions et GitLab CI.

## 0.x
- Première version : génération de la requisition et import `file://` par Provisiond.
