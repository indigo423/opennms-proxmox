# Découverte du cluster Proxmox (v1.1)

La version 1.1 du script ajoute trois fonctions de découverte. Elles se configurent dans
`/opt/opennms/etc/proxmox2opennms.ini` (voir `etc/proxmox2opennms.ini.example`).

## 1. Rapport d'inventaire

Liste **toutes** les VM et tous les conteneurs du cluster, avec la décision d'import et sa raison.
**Rien n'est envoyé à OpenNMS et aucun fichier n'est modifié.**

```bash
sudo -u opennms /opt/opennms/bin/proxmox2opennms.py -c /opt/opennms/etc/proxmox2opennms.ini --inventory
```

Exemple :

```
=== [DLA] Cluster C1 - API interrogee via 10.0.0.11
Noeuds : pve1 (10.0.0.11, en ligne), pve2 (10.0.0.12, HORS LIGNE)

VMID    NOM        TYPE   NOEUD   ETAT      TAGS            AGENT       OS                   IP          DECISION
101     srv-db     qemu   pve1    running   opennms;prod    ok          Ubuntu 22.04.4 LTS   10.0.1.5    IMPORTEE (guest-agent)
102     srv-app    qemu   pve1    running   opennms         desactive   Windows (win11)      10.0.2.7    IMPORTEE (cloud-init)
103     no-tag     qemu   pve1    running                   ok                               10.0.3.33   - pas de tag 'opennms'
104     stopped    qemu   pve1    stopped   opennms         -                                            - arretee (only_running)

Total : 4 VM/CT, 2 importee(s), 2 ignoree(s)
- En marche sans tag 'opennms' : 103  -> scripts/pve-tag-vms.sh 103
- Guest agent desactive : 102  -> qm set <vmid> --agent enabled=1, puis Shutdown/Start depuis Proxmox
```

Les VM en marche sont interrogées même si elles ne seront pas importées : vous voyez à l'avance
leur IP et l'état de leur agent, et le rapport propose la commande pour les taguer.

| Colonne `AGENT` | Signification | Action |
|---|---|---|
| `ok` | l'agent répond | — |
| `desactive` | option « QEMU Guest Agent » décochée dans Proxmox | `qm set <vmid> --agent enabled=1`, puis Shutdown/Start |
| `ne repond pas` | option activée mais agent absent ou arrêté dans la VM | installer et démarrer `qemu-guest-agent` |
| `droits insuffisants` | le token n'a pas `VM.Monitor` (PVE 8) / `VM.GuestAgent.Audit` (PVE 9) | `scripts/pve-create-token.sh` |
| `n/a` | conteneur LXC (pas d'agent) | — |

Autres formats, pour un tableur ou un traitement automatique :

```bash
proxmox2opennms.py -c <ini> --inventory --format csv  > inventaire.csv   # séparateur ;
proxmox2opennms.py -c <ini> --inventory --format json > inventaire.json
proxmox2opennms.py -c <ini> --inventory --only DLA                        # un seul cluster
```

## 2. Découverte des nœuds et bascule automatique

À chaque synchronisation, le script lit la liste des nœuds du cluster (`/cluster/status`) et la
mémorise dans son fichier d'état. Si le nœud configuré dans `host` ne répond plus (arrêt,
maintenance, panne), le passage suivant interroge automatiquement un autre nœud du cluster :

```
WARNING Proxmox : pve01 injoignable, bascule sur 10.0.0.12
WARNING [Proxmox-DLA] noeud(s) configure(s) pve01 injoignable(s) : synchronisation faite via 10.0.0.12
```

```ini
host           = pve01.exemple.local, pve02.exemple.local   ; plusieurs points d'entree possibles
discover_nodes = true                                         ; ajoute les noeuds decouverts (defaut)
timeout        = 15                                           ; secondes avant de passer au suivant
```

Règles de bascule :

- **erreur réseau** (refus de connexion, délai dépassé) → nœud suivant ;
- **réponse HTTP** (401 token refusé, 403 droits, 500…) → **pas de bascule** : le nœud a répondu,
  le problème n'est pas sa disponibilité ;
- **certificat refusé** → pas de bascule (même configuration TLS sur tous les nœuds).

⚠️ Les adresses découvertes sont celles de `/cluster/status`, c'est-à-dire du réseau **corosync**.
Si corosync utilise un réseau dédié que le serveur OpenNMS ne joint pas, listez vous-même les
adresses d'administration des nœuds dans `host`.

## 3. Découverte de l'OS et des services

**Système d'exploitation** (`discover_os = true`)

| Source | Utilisée pour |
|---|---|
| guest agent (`get-osinfo`, `get-host-name`) | VM avec agent : « Ubuntu 22.04.4 LTS », nom d'hôte |
| type déclaré dans Proxmox (`ostype`) | VM sans agent : « Windows (win11) », « Linux (l26) » |
| `ostype` / `hostname` du conteneur | conteneurs LXC : « Debian », « Alpine »… |

Résultat dans OpenNMS : l'asset **`operatingSystem`**, la catégorie **`Linux`** ou **`Windows`**
(`os_categories = true`) et la métadonnée `requisition:pve-hostname`. Les catégories permettent de
filtrer les vues, les notifications et les politiques de la foreign source par famille d'OS.

**Services déclarés par tags** (`service_tag_prefix = svc-`)

Un tag Proxmox `svc-<nom>` déclare un service sur l'interface principale de la VM :

| Tag Proxmox | Service OpenNMS |
|---|---|
| `svc-http`, `svc-https`, `svc-ssh`, `svc-dns`, `svc-smtp`, `svc-ldap`, `svc-ntp` | HTTP, HTTPS, SSH, DNS, SMTP, LDAP, NTP |
| `svc-rdp` | MS-RDP |
| `svc-mysql`, `svc-mariadb` | MySQL |
| `svc-postgres`, `svc-postgresql` | PostgreSQL |
| `svc-oracle`, `svc-mssql`, `svc-redis` | Oracle, MSSQL, Redis |
| `svc-<autre>` | `<AUTRE>` en majuscules |

```bash
qm set 101 --tags "opennms;prod;svc-http;svc-postgres"
```

Les tags `svc-…` ne deviennent pas des catégories. Un service déclaré n'est surveillé que s'il
existe dans un paquet de `poller-configuration.xml` (c'est le cas des services standards).

**Et les ports ouverts ?** Le guest agent ne peut les lister qu'en exécutant des commandes dans la
VM, ce qui demande des droits bien plus larges que la lecture seule. Ce travail reste confié aux
**détecteurs de la foreign source** d'OpenNMS (ICMP, SSH, HTTP, RDP…), qui testent les ports depuis
le réseau sans aucun accès à la VM. Les tags servent à **imposer** un service important même si
le détecteur ne le trouve pas (port non standard, scan pas encore passé).

## Droits Proxmox

Aucun nouveau privilège : `get-osinfo` et `get-host-name` utilisent les mêmes droits que la lecture
des IP par le guest agent (`VM.Monitor` en PVE 7/8, `VM.GuestAgent.Audit` en PVE 9).
