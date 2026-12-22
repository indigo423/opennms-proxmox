# Dépannage

Commencez toujours par :

```bash
sudo -u opennms /opt/opennms/bin/proxmox2opennms.py -c /opt/opennms/etc/proxmox2opennms.ini --dry-run -v 2>&1 | grep -v '^\s*<'
```

puis lisez la ligne `VM/CT vues=… retenues=… ignorees(tag)=… ignorees(etat)=… sans IP=…`.

| Symptôme | Cause | Correction |
|---|---|---|
| Erreur de connexion ou timeout | Le serveur OpenNMS ne joint pas `host:8006` | Pare-feu ou routage ; test : `curl -k https://<host>:8006` |
| HTTP 401 côté Proxmox | `token_id` ou `token_secret` incorrect | Recréer le token (`scripts/pve-create-token.sh`) |
| `vues=0` | Le token n'a pas `VM.Audit` sur `/` | `pveum acl modify / -user opennms@pve -role OpenNMS-Import` |
| `ignorees(tag)` élevé | Les VM n'ont pas le tag | `scripts/pve-tag-vms.sh <vmid…>`, ou `require_tag =` vide |
| `ignorees(etat)` élevé | Les VM sont arrêtées | Les démarrer, ou `only_running = false` |
| `sans IP`, avec `source=none` et l'API qui renvoie `No QEMU guest agent configured` | Option agent désactivée sur la VM | `qm set <vmid> --agent enabled=1`, puis Shutdown/Start |
| `sans IP`, avec `source=none` et HTTP 500 sur `agent/network-get-interfaces` | Agent pas installé ou pas démarré dans la VM | `apt/dnf install qemu-guest-agent`, `systemctl enable --now qemu-guest-agent` |
| `sans IP` avec `candidates=[('lo', '127.0.0.1')]` | L'agent répond avant que le réseau soit prêt, ou l'interface est tombée | Vérifier `ip -br a` dans la VM, puis `systemctl restart qemu-guest-agent` |
| `sans IP` alors que des candidates sont listées | IP en dehors de `networks` | Ajuster `networks` |
| `invalid privilege 'VM.GuestAgent.Audit'` | Proxmox 8.x | Utiliser `VM.Monitor` (le script de création le fait tout seul) |
| `-bash: !import=…: event not found` | Le `!` du token entre guillemets doubles dans bash | Utiliser des guillemets **simples** |
| `push bloque` (`max_removal_pct`) | Baisse brutale du nombre de nœuds | Vérifier les tags et les VM, puis relancer avec `--force` si c'est voulu |
| HTTP 401 ou 403 côté OpenNMS | Compte ou rôles incorrects | Rôles `ROLE_REST` + `ROLE_PROVISION` ; test : `curl -u provision-proxmox http://127.0.0.1:8980/opennms/rest/requisitions/count` |
| Détecteurs WS-Man ou par défaut sur les nœuds | Foreign source absente | `proxmox2opennms.py -c <ini> --init-foreign-source`, puis relancer la synchronisation |

## Découverte (v1.1)

| Symptôme | Cause | Correction |
|---|---|---|
| Voir pourquoi une VM n'est pas importée | — | `proxmox2opennms.py -c <ini> --inventory` : colonne DECISION |
| `AGENT = desactive` | Option « QEMU Guest Agent » décochée | `qm set <vmid> --agent enabled=1`, puis Shutdown/Start |
| `AGENT = ne repond pas` | Agent absent ou arrêté dans la VM | `apt/dnf install qemu-guest-agent`, `systemctl enable --now qemu-guest-agent` |
| `AGENT = droits insuffisants` | Privilège `VM.Monitor` (PVE 8) / `VM.GuestAgent.Audit` (PVE 9) absent | `scripts/pve-create-token.sh` |
| `bascule sur <ip>` dans les journaux | Le nœud configuré dans `host` ne répond plus | Normal si le nœud est en maintenance ; sinon vérifier le nœud |
| `aucun noeud Proxmox joignable` | Tous les nœuds connus sont injoignables (ou réseau corosync non routé) | Vérifier le réseau ; lister les IP d'administration dans `host` |
| OS vide pour une VM | Agent inactif et aucun `ostype` déclaré | Activer l'agent, ou renseigner le type d'OS dans Proxmox |
| Service `svc-…` déclaré mais jamais surveillé | Service absent de `poller-configuration.xml` | L'ajouter dans un paquet de polling |

## Vérifier côté OpenNMS

```bash
# Nœuds en base
sudo -u postgres psql opennms -c "select nodeid,nodelabel,foreignid,location from node where foreignsource='Proxmox-DLA';"

# Résultat des derniers imports (Horizon récents : paramètres dans event_parameters)
sudo -u postgres psql opennms -c "select e.eventtime, e.eventuei, p.name, left(p.value,200)
  from events e left join event_parameters p on p.eventid=e.eventid
  where e.eventuei like '%importer%' order by e.eventtime desc limit 12;"
```

Par défaut, `provisiond.log` n'enregistre qu'à partir du niveau WARN : l'ajout d'un nœud n'y apparaît pas. Vérifiez en base.

## Pourquoi le mode `file` n'est plus recommandé

La v0.x déclarait une `requisition-def` en `file://` dans `provisiond-configuration.xml`. En test, Provisiond a importé le fichier avec `NodeCount: 1` alors qu'il contenait 2 nœuds, tandis que le même XML passait correctement par l'API REST. Le mode `rest` est donc le mode par défaut, et `install.sh` retire automatiquement l'ancienne `requisition-def`.
