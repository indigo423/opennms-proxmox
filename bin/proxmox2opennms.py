#!/usr/bin/env python3
"""
proxmox2opennms - Import des VM (QEMU), conteneurs (LXC) et hyperviseurs Proxmox VE dans OpenNMS.

Equivalent pour Proxmox du handler vmware:// d'OpenNMS :
  1. interroge l'API Proxmox VE avec un token en lecture seule ;
  2. recupere les IP via le QEMU Guest Agent / les interfaces LXC (repli : cloud-init / netX,
     puis derniere IP connue) ;
  3. construit une requisition OpenNMS (model-import XML) ;
  4. la pousse via l'API REST d'OpenNMS et lance l'import (mode "rest", par defaut),
     ou l'ecrit dans un fichier (mode "file").

Garde-fous : aucune requisition vide n'est poussee, une chute brutale du nombre de noeuds
bloque le push (max_removal_pct) et une VM qui perd temporairement son IP garde la derniere connue.

Python 3.6+ - bibliotheque standard uniquement.

  proxmox2opennms.py -c /opt/opennms/etc/proxmox2opennms.ini     # synchronise tous les clusters
  proxmox2opennms.py -c ... --dry-run -v                         # affiche le XML, ne pousse rien
  proxmox2opennms.py -c ... --only DLA                           # une seule section [cluster:DLA]
  proxmox2opennms.py -c ... --init-foreign-source                # cree/maj les foreign sources
"""

import argparse
import base64
import configparser
import csv
import datetime
import fnmatch
import io
import ipaddress
import json
import logging
import os
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
from xml.dom import minidom
from xml.etree import ElementTree as ET

__version__ = "1.1.0"
NS = "http://xmlns.opennms.org/xsd/config/model-import"
FS_NS = "http://xmlns.opennms.org/xsd/config/foreign-source"
log = logging.getLogger("proxmox2opennms")


# --------------------------------------------------------------------------- utilitaires
def as_bool(value, default=False):
    if value is None or str(value).strip() == "":
        return default
    return str(value).strip().lower() in ("1", "true", "yes", "oui", "on")


def as_list(value):
    if not value:
        return []
    return [v.strip() for v in str(value).split(",") if v.strip()]


def ssl_context(verify, cafile=None):
    if not verify:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx
    return ssl.create_default_context(cafile=cafile or None)


# --------------------------------------------------------------------------- client Proxmox
class ProxmoxUnreachable(Exception):
    """Aucun noeud Proxmox n'a repondu (erreur reseau sur tous les points d'entree)."""


class ProxmoxAPI:
    """Client de l'API Proxmox VE avec bascule automatique entre plusieurs noeuds.

    hosts : liste de noeuds (configures + decouverts). Une erreur reseau (refus, timeout)
    fait passer au noeud suivant ; une reponse HTTP (401, 403, 500...) ne declenche pas
    de bascule : le noeud a repondu, le probleme est ailleurs.
    """

    def __init__(self, hosts, port, token_id, token_secret, verify=True, cafile=None, timeout=15):
        if isinstance(hosts, str):
            hosts = as_list(hosts)
        self.hosts = list(dict.fromkeys(h for h in hosts if h))
        if not self.hosts:
            raise ValueError("aucun noeud Proxmox (parametre host)")
        self.port = port
        self.current = 0
        self.headers = {"Authorization": f"PVEAPIToken={token_id}={token_secret}"}
        self.ctx = ssl_context(verify, cafile)
        self.timeout = timeout

    @property
    def host(self):
        return self.hosts[self.current]

    def _url(self, host, path, params):
        h = f"[{host}]" if ":" in host and not host.startswith("[") else host
        url = f"https://{h}:{self.port}/api2/json{path}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        return url

    def _request(self, path, params=None):
        last = None
        n = len(self.hosts)
        for k in range(n):
            idx = (self.current + k) % n
            host = self.hosts[idx]
            req = urllib.request.Request(self._url(host, path, params), headers=self.headers)
            try:
                with urllib.request.urlopen(req, context=self.ctx, timeout=self.timeout) as r:
                    data = json.load(r).get("data")
            except urllib.error.HTTPError:
                raise  # le noeud a repondu : pas de bascule
            except urllib.error.URLError as e:
                if isinstance(e.reason, ssl.SSLCertVerificationError):
                    raise  # erreur de configuration TLS, identique sur tous les noeuds
                last = e
            except (OSError, TimeoutError) as e:  # timeout de lecture, connexion coupee
                last = e
            else:
                if idx != self.current:
                    log.warning("Proxmox : %s injoignable, bascule sur %s", self.hosts[self.current], host)
                    self.current = idx
                return data
            log.debug("Proxmox : %s injoignable (%s)", host, last)
        raise ProxmoxUnreachable(f"aucun noeud Proxmox joignable ({', '.join(self.hosts)}) : {last}")

    def get(self, path, params=None, quiet=False):
        try:
            return self._request(path, params)
        except urllib.error.HTTPError as e:
            # Ex. : 500 "QEMU guest agent is not running" -> pas bloquant
            if quiet:
                log.debug("GET %s -> HTTP %s", path, e.code)
                return None
            raise

    def try_get(self, path, params=None):
        """(data, None) si OK, (None, message d'erreur Proxmox) si le noeud repond en erreur."""
        try:
            return self._request(path, params), None
        except urllib.error.HTTPError as e:
            msg = None
            try:
                msg = (json.loads(e.read().decode("utf-8", "replace")) or {}).get("message")
            except (ValueError, OSError):
                pass
            return None, f"HTTP {e.code} {(msg or e.reason or '').strip()}".strip()


def try_get(api, path, params=None):
    """try_get tolerant : accepte aussi un client sans try_get (tests, anciens clients)."""
    if hasattr(api, "try_get"):
        return api.try_get(path, params)
    return api.get(path, params, quiet=True), None


# --------------------------------------------------------------------------- extraction des IP et de l'OS
def _cidr_ip(value):
    """'10.1.2.3/24' -> '10.1.2.3' ; 'dhcp' / 'manual' -> None"""
    if not value or value in ("dhcp", "manual", "auto"):
        return None
    return value.split("/")[0]


def _parse_kv(s):
    """'name=eth0,bridge=vmbr0,ip=10.0.0.5/24,gw=10.0.0.1' -> dict"""
    out = {}
    for part in (s or "").split(","):
        if "=" in part:
            k, v = part.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def agent_state(error):
    """Traduit l'erreur de l'API sur le guest agent en etat lisible."""
    if error is None:
        return "ok"
    e = error.lower()
    if "no qemu guest agent configured" in e or "not configured" in e:
        return "desactive"
    if "not running" in e or "timeout" in e or "got timeout" in e:
        return "ne repond pas"
    if "403" in e or "permission" in e:
        return "droits insuffisants"
    return "erreur"


def qemu_ips(api, node, vmid):
    """(liste de (interface, ip), source, etat de l'agent) pour une VM QEMU."""
    ips = []
    data, err = try_get(api, f"/nodes/{node}/qemu/{vmid}/agent/network-get-interfaces")
    agent = agent_state(err) if (data or err) else "inconnu"
    if data and isinstance(data, dict):
        for iface in data.get("result", []):
            for a in iface.get("ip-addresses", []) or []:
                if a.get("ip-address-type") == "ipv4":
                    ips.append((iface.get("name", "?"), a.get("ip-address")))
    if ips:
        return ips, "guest-agent", agent
    # Repli : configuration cloud-init (ipconfigN)
    cfg = api.get(f"/nodes/{node}/qemu/{vmid}/config", quiet=True) or {}
    for k in sorted(cfg):
        if k.startswith("ipconfig"):
            ip = _cidr_ip(_parse_kv(cfg[k]).get("ip"))
            if ip:
                ips.append((k.replace("ipconfig", "net"), ip))
    return ips, "cloud-init" if ips else "none", agent


def lxc_ips(api, node, vmid):
    """(liste de (interface, ip), source, etat de l'agent) pour un conteneur LXC (pas d'agent)."""
    ips = []
    data = api.get(f"/nodes/{node}/lxc/{vmid}/interfaces", quiet=True)
    if data and isinstance(data, list):
        for iface in data:
            ip = _cidr_ip(iface.get("inet"))
            if ip:
                ips.append((iface.get("name", "?"), ip))
    if ips:
        return ips, "lxc-interfaces", "n/a"
    cfg = api.get(f"/nodes/{node}/lxc/{vmid}/config", quiet=True) or {}
    for k in sorted(cfg):
        if k.startswith("net") and k[3:].isdigit():
            kv = _parse_kv(cfg[k])
            ip = _cidr_ip(kv.get("ip"))
            if ip:
                ips.append((kv.get("name", k), ip))
    return ips, "lxc-config" if ips else "none", "n/a"


# ostype Proxmox (config de la VM) -> famille
_QEMU_OSTYPES = {"l24": "Linux", "l26": "Linux", "solaris": "Solaris", "other": None}


def discover_os(api, vtype, node, vmid, agent):
    """(systeme, famille, nom d'hote) : guest agent d'abord, puis type declare dans Proxmox."""
    if vtype == "qemu":
        if agent == "ok":
            info, _ = try_get(api, f"/nodes/{node}/qemu/{vmid}/agent/get-osinfo")
            res = (info or {}).get("result") or {}
            host, _ = try_get(api, f"/nodes/{node}/qemu/{vmid}/agent/get-host-name")
            hostname = ((host or {}).get("result") or {}).get("host-name", "")
            if res:
                name = res.get("pretty-name") or " ".join(x for x in (res.get("name"), res.get("version")) if x)
                family = "Windows" if res.get("id") == "mswindows" else ("Linux" if res.get("kernel-release") else None)
                return name or "", family, hostname
        cfg = api.get(f"/nodes/{node}/qemu/{vmid}/config", quiet=True) or {}
        ostype = cfg.get("ostype", "")
        if ostype.startswith("w"):
            return f"Windows ({ostype})", "Windows", ""
        fam = _QEMU_OSTYPES.get(ostype)
        return (f"{fam} ({ostype})" if fam else ""), fam, ""
    cfg = api.get(f"/nodes/{node}/lxc/{vmid}/config", quiet=True) or {}
    ostype = cfg.get("ostype", "")
    return (ostype.capitalize() if ostype else ""), ("Linux" if ostype else None), cfg.get("hostname", "")


# Tags "svc-xxx" -> service OpenNMS declare sur l'interface principale
SERVICE_ALIASES = {
    "http": "HTTP", "https": "HTTPS", "ssh": "SSH", "icmp": "ICMP", "snmp": "SNMP", "dns": "DNS",
    "smtp": "SMTP", "imap": "IMAP", "pop3": "POP3", "ftp": "FTP", "ntp": "NTP", "ldap": "LDAP",
    "rdp": "MS-RDP", "mysql": "MySQL", "mariadb": "MySQL", "postgres": "PostgreSQL",
    "postgresql": "PostgreSQL", "oracle": "Oracle", "mssql": "MSSQL", "redis": "Redis",
}


def tag_services(tags, prefix):
    out = []
    if not prefix:
        return out
    for t in tags:
        if t.lower().startswith(prefix.lower()) and len(t) > len(prefix):
            key = t[len(prefix):]
            out.append(SERVICE_ALIASES.get(key.lower(), key.upper()))
    return list(dict.fromkeys(out))


def select_ips(candidates, networks, exclude_ifaces, all_ips):
    """Filtre les IP candidates ; la 1re retenue devient l'interface primaire."""
    nets = [ipaddress.ip_network(n, strict=False) for n in networks]
    kept, seen = [], set()
    for iface, ip in candidates:
        if any(fnmatch.fnmatch(iface, pat) for pat in exclude_ifaces):
            continue
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            continue
        if addr.is_loopback or addr.is_link_local or addr.is_unspecified or ip in seen:
            continue
        if nets and not any(addr in n for n in nets):
            continue
        seen.add(ip)
        kept.append((iface, ip))
    return kept if all_ips else kept[:1]


# --------------------------------------------------------------------------- decouverte
def cluster_info(api):
    """Nom du cluster (None si noeud seul) et liste des noeuds [{name, ip, online}]."""
    status = api.get("/cluster/status") or []
    name, nodes = None, []
    for item in status:
        if item.get("type") == "cluster":
            name = item.get("name")
        elif item.get("type") == "node":
            nodes.append({"name": item.get("name"), "ip": item.get("ip", ""), "online": bool(item.get("online"))})
    return name, nodes


def discover(api, cfg, state=None, inventory=False):
    """Evalue chaque VM/CT du cluster.

    Retourne (cluster, hotes, records) ; chaque record decrit une VM, la decision (import ou non)
    et sa raison. inventory=True interroge aussi les VM en marche non retenues (agent, IP, OS),
    pour le rapport ; l'import ne les interroge pas.
    """
    state = state if state is not None else {}
    networks = as_list(cfg.get("networks"))
    exclude = as_list(cfg.get("exclude_ifaces", "lo,docker*,veth*,br-*,cni*,flannel*,cali*,virbr*,tun*,tap*"))
    all_ips = as_bool(cfg.get("all_ips"), False)
    require_tag = (cfg.get("require_tag") or "").strip().lower()
    only_running = as_bool(cfg.get("only_running"), True)
    include_lxc = as_bool(cfg.get("include_lxc"), True)
    keep_without_ip = as_bool(cfg.get("keep_without_ip"), False)
    discover_os_on = as_bool(cfg.get("discover_os"), True)
    svc_prefix = cfg.get("service_tag_prefix", "svc-")

    cname, hosts = cluster_info(api)
    records = []
    for r in sorted(api.get("/cluster/resources", {"type": "vm"}) or [], key=lambda x: x.get("vmid", 0)):
        vtype, vmid, node = r.get("type"), r.get("vmid"), r.get("node")
        tags = [t for t in (r.get("tags") or "").replace(",", ";").split(";") if t]
        rec = {
            "vmid": vmid, "name": r.get("name") or f"vm{vmid}", "type": vtype, "node": node,
            "status": r.get("status", ""), "tags": tags, "pool": r.get("pool", ""),
            "maxcpu": r.get("maxcpu"), "maxmem": r.get("maxmem"),
            "agent": "n/a" if vtype == "lxc" else "", "os": "", "os_family": None, "hostname": "",
            "candidates": [], "ips": [], "ip_source": "", "services": tag_services(tags, svc_prefix),
            "fid": f"{vtype}-{vmid}", "imported": False, "reason": "",
        }
        records.append(rec)
        running = rec["status"] == "running"
        if r.get("template"):
            rec["reason"] = "template"
            continue
        if vtype == "lxc" and not include_lxc:
            rec["reason"] = "conteneur LXC exclu (include_lxc)"
        elif require_tag and require_tag not in [t.lower() for t in tags]:
            rec["reason"] = f"pas de tag '{require_tag}'"
        elif only_running and not running:
            rec["reason"] = "arretee (only_running)"
        if rec["reason"] and not (inventory and running):
            continue  # l'import n'interroge pas les VM ecartees

        if running or not only_running:
            if vtype == "qemu":
                cand, src, rec["agent"] = qemu_ips(api, node, vmid)
            else:
                cand, src, _ = lxc_ips(api, node, vmid)
            rec["candidates"], rec["ip_source"] = cand, src
            if discover_os_on:
                rec["os"], rec["os_family"], rec["hostname"] = discover_os(api, vtype, node, vmid, rec["agent"])
            ips = select_ips(cand, networks, exclude, all_ips)
        else:
            cand, ips = [], []

        if rec["reason"]:
            rec["ips"] = ips
            continue  # VM ecartee : interrogee seulement pour le rapport

        fid = rec["fid"]
        if ips:
            state[fid] = [list(x) for x in ips]
        elif fid in state:
            # VM toujours presente mais IP momentanement introuvable (agent pas pret, reboot...) :
            # on garde la derniere IP connue pour ne PAS supprimer le noeud dans OpenNMS
            ips = [tuple(x) for x in state[fid]]
            log.warning("%s %s (%s) : pas d'IP actuellement (source=%s, candidates=%s) -> derniere IP connue %s conservee",
                        vtype, vmid, rec["name"], rec["ip_source"], cand, ips[0][1])
            rec["ip_source"] = "cache"
        else:
            rec["reason"] = ("IP hors des reseaux autorises (networks)" if cand and networks
                             else "aucune IP exploitable (agent : %s)" % (rec["agent"] or "n/a"))
            log.warning("%s %s (%s) : %s (source=%s, candidates=%s)",
                        vtype, vmid, rec["name"], rec["reason"], rec["ip_source"], cand)
            if not keep_without_ip:
                continue
        rec["ips"] = ips
        rec["imported"] = True
    return cname, hosts, records


# --------------------------------------------------------------------------- construction requisition
def build_requisition(api, cfg, name, state=None, discovered=None):
    """Requisition XML (et nombre de noeuds). state : dernieres IP connues, mis a jour en place."""
    state = state if state is not None else {}
    include_hosts = as_bool(cfg.get("include_hosts"), False)
    tags_as_cat = as_bool(cfg.get("tags_as_categories"), True)
    os_cats = as_bool(cfg.get("os_categories"), True)
    require_tag = (cfg.get("require_tag") or "").strip().lower()
    svc_prefix = (cfg.get("service_tag_prefix", "svc-") or "").lower()
    static_cats = as_list(cfg.get("categories"))
    location = (cfg.get("location") or "").strip()
    label_suffix = cfg.get("label_suffix", "")

    cname, hosts, records = discovered or discover(api, cfg, state)
    nodes = []  # dicts prets a serialiser

    # --- hyperviseurs Proxmox eux-memes
    if include_hosts:
        for h in hosts:
            if h["ip"]:
                nodes.append({
                    "foreign_id": f"host-{h['name']}",
                    "label": h["name"] + label_suffix,
                    "ips": [("mgmt", h["ip"])],
                    "categories": static_cats + ["Proxmox-Host"],
                    "assets": {"description": "Hyperviseur Proxmox VE", "vendor": "Proxmox"},
                    "meta": {"pve-type": "host", "pve-online": "1" if h["online"] else "0", "pve-cluster": cname or ""},
                    "services": [],
                })

    # --- VM et conteneurs retenus
    kept = [r for r in records if r["imported"]]
    for r in kept:
        tags = r["tags"]
        cats = list(static_cats) + ["Proxmox-VM" if r["type"] == "qemu" else "Proxmox-LXC"]
        if os_cats and r["os_family"]:
            cats.append(r["os_family"])
        if tags_as_cat:
            cats += [t for t in tags if t.lower() != require_tag and not (svc_prefix and t.lower().startswith(svc_prefix))]
        nodes.append({
            "foreign_id": r["fid"],
            "label": r["name"] + label_suffix,
            "ips": r["ips"],
            "categories": cats,
            "assets": {
                "description": f"Proxmox {r['type'].upper()} {r['vmid']} sur {r['node']}",
                "cpu": str(r["maxcpu"] or ""),
                "ram": f"{int(r['maxmem']) // (1024 * 1024)} MB" if r["maxmem"] else "",
                "operatingSystem": r["os"],
                "comment": ";".join(tags),
                "vendor": "Proxmox",
            },
            "meta": {
                "pve-vmid": str(r["vmid"]), "pve-node": r["node"], "pve-type": r["type"],
                "pve-pool": r["pool"], "pve-tags": ";".join(tags), "pve-ip-source": r["ip_source"],
                "pve-hostname": r["hostname"], "pve-agent": r["agent"], "pve-cluster": cname or "",
            },
            "services": r["services"],
        })

    skipped = [r for r in records if not r["imported"]]
    log.info("[%s] VM/CT vues=%d retenues=%d ignorees(tag)=%d ignorees(etat)=%d sans IP=%d | hotes=%d",
             name, len(records), len(kept),
             sum(1 for r in skipped if r["reason"].startswith("pas de tag")),
             sum(1 for r in skipped if r["reason"].startswith("arretee")),
             sum(1 for r in skipped if "IP" in r["reason"]),
             len(nodes) - len(kept))

    # --- serialisation XML (ordre XSD : interface[monitored-service], category, asset, meta-data)
    stamp = datetime.datetime.now().astimezone().isoformat(timespec="milliseconds")
    root = ET.Element("model-import", {"xmlns": NS, "foreign-source": name, "date-stamp": stamp})
    for n in nodes:
        attrs = {"foreign-id": n["foreign_id"], "node-label": n["label"]}
        if location:
            attrs["location"] = location
        el = ET.SubElement(root, "node", attrs)
        for i, (iface, ip) in enumerate(n["ips"]):
            ie = ET.SubElement(el, "interface", {"ip-addr": ip, "descr": iface,
                                                 "snmp-primary": "P" if i == 0 else "N", "status": "1"})
            if i == 0:
                for svc in n["services"]:
                    ET.SubElement(ie, "monitored-service", {"service-name": svc})
        for c in dict.fromkeys(n["categories"]):  # dedoublonnage, ordre conserve
            ET.SubElement(el, "category", {"name": c})
        for k, v in n["assets"].items():
            if v:
                ET.SubElement(el, "asset", {"name": k, "value": v[:255]})
        for k, v in n["meta"].items():
            if v:
                ET.SubElement(el, "meta-data", {"context": "requisition", "key": k, "value": v})
    raw = ET.tostring(root, encoding="unicode")
    return minidom.parseString(raw).toprettyxml(indent="  ", encoding="UTF-8").decode("utf-8"), len(nodes)


DEFAULT_DETECTORS = [
    ("ICMP", "org.opennms.netmgt.provision.detector.icmp.IcmpDetector", {}),
    ("SNMP", "org.opennms.netmgt.provision.detector.snmp.SnmpDetector", {}),
    ("SSH", "org.opennms.netmgt.provision.detector.ssh.SshDetector", {}),
    ("HTTP", "org.opennms.netmgt.provision.detector.simple.HttpDetector", {}),
    ("HTTPS", "org.opennms.netmgt.provision.detector.simple.HttpsDetector", {}),
    ("MS-RDP", "org.opennms.netmgt.provision.detector.simple.TcpDetector", {"port": "3389"}),
    ("Proxmox-API", "org.opennms.netmgt.provision.detector.simple.TcpDetector", {"port": "8006"}),
]


def build_foreign_source(name, template=None, scan_interval="1d"):
    """Foreign source : depuis un modele XML ({name} remplace) ou les detecteurs par defaut."""
    if template:
        with open(template, encoding="utf-8") as f:
            return f.read().replace("{name}", name)
    stamp = datetime.datetime.now().astimezone().isoformat(timespec="milliseconds")
    root = ET.Element("foreign-source", {"xmlns": FS_NS, "name": name, "date-stamp": stamp})
    ET.SubElement(root, "scan-interval").text = scan_interval
    dets = ET.SubElement(root, "detectors")
    for dname, cls, params in DEFAULT_DETECTORS:
        d = ET.SubElement(dets, "detector", {"name": dname, "class": cls})
        for k, v in params.items():
            ET.SubElement(d, "parameter", {"key": k, "value": v})
    pols = ET.SubElement(root, "policies")
    # Seules les IP de la requisition sont gardees (pas docker0, veth... decouverts par SNMP)
    pol = ET.SubElement(pols, "policy", {"name": "Pas-IP-decouvertes",
                                         "class": "org.opennms.netmgt.provision.persist.policies.MatchingIpInterfacePolicy"})
    ET.SubElement(pol, "parameter", {"key": "action", "value": "DO_NOT_PERSIST"})
    ET.SubElement(pol, "parameter", {"key": "matchBehavior", "value": "NO_PARAMETERS"})
    raw = ET.tostring(root, encoding="unicode")
    return minidom.parseString(raw).toprettyxml(indent="  ", encoding="UTF-8").decode("utf-8")


def removal_blocked(previous, current, max_pct):
    """True si le nombre de noeuds chute de plus de max_pct % par rapport au dernier push."""
    if not previous or max_pct <= 0 or current >= previous:
        return False
    return (previous - current) * 100.0 / previous > max_pct


def save_state(path, state):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=1, sort_keys=True)
    os.replace(tmp, path)


# --------------------------------------------------------------------------- client OpenNMS
class OpenNMS:
    def __init__(self, url, user, password, verify=True, cafile=None, timeout=30):
        self.base = url.rstrip("/") + "/rest"
        token = base64.b64encode(f"{user}:{password}".encode()).decode()
        self.auth = {"Authorization": f"Basic {token}"}
        self.ctx = ssl_context(verify, cafile) if url.startswith("https") else None
        self.timeout = timeout

    def _call(self, method, path, body=None, ctype="application/xml"):
        headers = dict(self.auth)
        data = None
        if body is not None:
            data = body.encode("utf-8")
            headers["Content-Type"] = ctype
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=headers)
        with urllib.request.urlopen(req, context=self.ctx, timeout=self.timeout) as r:
            return r.status

    def push_requisition(self, xml):
        return self._call("POST", "/requisitions", xml)

    def push_foreign_source(self, xml):
        return self._call("POST", "/foreignSources", xml)

    def import_requisition(self, name, rescan="dbonly"):
        q = urllib.parse.urlencode({"rescanExisting": rescan})
        return self._call("PUT", f"/requisitions/{urllib.parse.quote(name)}/import?{q}", "")


# --------------------------------------------------------------------------- main
# --------------------------------------------------------------------------- rapport d'inventaire
INVENTORY_FIELDS = ["cluster", "vmid", "name", "type", "node", "status", "tags", "pool", "agent", "os",
                    "hostname", "ip", "ip_source", "all_ips", "services", "decision", "reason"]


def inventory_rows(section, cname, records):
    rows = []
    for r in records:
        rows.append({
            "cluster": cname or section, "vmid": r["vmid"], "name": r["name"], "type": r["type"],
            "node": r["node"], "status": r["status"], "tags": ";".join(r["tags"]), "pool": r["pool"],
            "agent": r["agent"] or "-", "os": r["os"], "hostname": r["hostname"],
            "ip": r["ips"][0][1] if r["ips"] else "", "ip_source": r["ip_source"],
            "all_ips": " ".join(f"{i}={ip}" for i, ip in r["candidates"]),
            "services": ";".join(r["services"]),
            "decision": "IMPORTEE" if r["imported"] else "ignoree", "reason": r["reason"],
        })
    return rows


def _clip(v, n):
    v = str(v)
    return v if len(v) <= n else v[: n - 1] + "~"


def render_inventory_table(section, cname, hosts, api_host, records, require_tag):
    out = io.StringIO()
    title = f"Cluster {cname}" if cname else "Noeud Proxmox seul (pas de cluster)"
    out.write(f"\n=== [{section}] {title} - API interrogee via {api_host}\n")
    out.write("Noeuds : " + ", ".join(f"{h['name']} ({h['ip'] or '?'}, {'en ligne' if h['online'] else 'HORS LIGNE'})"
                                      for h in hosts) + "\n\n")
    cols = [("VMID", 6), ("NOM", 20), ("TYPE", 5), ("NOEUD", 10), ("ETAT", 8), ("TAGS", 16), ("AGENT", 14),
            ("OS", 24), ("IP", 15), ("DECISION", 40)]
    out.write("  ".join(c.ljust(w) for c, w in cols).rstrip() + "\n")
    for r in records:
        dec = "IMPORTEE" + (f" ({r['ip_source']})" if r["ip_source"] else "") if r["imported"] else "- " + r["reason"]
        vals = [r["vmid"], r["name"], r["type"], r["node"], r["status"], ";".join(r["tags"]), r["agent"] or "-",
                r["os"], r["ips"][0][1] if r["ips"] else "", dec]
        out.write("  ".join(_clip(v, w).ljust(w) for v, (_, w) in zip(vals, cols)).rstrip() + "\n")

    imported = [r for r in records if r["imported"]]
    out.write(f"\nTotal : {len(records)} VM/CT, {len(imported)} importee(s), {len(records) - len(imported)} ignoree(s)\n")
    # conseils actionnables
    untagged = [str(r["vmid"]) for r in records if r["status"] == "running" and r["reason"].startswith("pas de tag")]
    if untagged and require_tag:
        out.write(f"- En marche sans tag '{require_tag}' : {', '.join(untagged)}"
                  f"  -> scripts/pve-tag-vms.sh {' '.join(untagged)}\n")
    noagent = [str(r["vmid"]) for r in records if r["status"] == "running" and r["agent"] == "desactive"]
    if noagent:
        out.write(f"- Guest agent desactive : {', '.join(noagent)}  -> qm set <vmid> --agent enabled=1, "
                  "puis Shutdown/Start depuis Proxmox\n")
    deadagent = [str(r["vmid"]) for r in records if r["status"] == "running" and r["agent"] == "ne repond pas"]
    if deadagent:
        out.write(f"- Guest agent active mais muet : {', '.join(deadagent)}  -> installer/demarrer qemu-guest-agent dans la VM\n")
    offnet = [str(r["vmid"]) for r in records if "networks" in r["reason"]]
    if offnet:
        out.write(f"- IP hors du parametre networks : {', '.join(offnet)}\n")
    return out.getvalue()


def main():
    p = argparse.ArgumentParser(description="Import Proxmox VE -> requisition OpenNMS")
    p.add_argument("-c", "--config", default="/opt/opennms/etc/proxmox2opennms.ini")
    p.add_argument("--only", help="ne traiter que la section [cluster:<nom>]")
    p.add_argument("--dry-run", action="store_true", help="affiche le XML sans pousser ni importer")
    p.add_argument("--no-import", action="store_true", help="pousse la requisition sans lancer l'import")
    p.add_argument("--force", action="store_true", help="ignore le garde-fou max_removal_pct pour ce lancement")
    p.add_argument("--init-foreign-source", action="store_true",
                   help="cree/met a jour la foreign source de chaque requisition puis quitte")
    p.add_argument("--inventory", action="store_true",
                   help="rapport d'inventaire de toutes les VM/CT du cluster (rien n'est pousse)")
    p.add_argument("--format", choices=["table", "csv", "json"], default="table", help="format du rapport d'inventaire")
    p.add_argument("-v", "--verbose", action="store_true")
    p.add_argument("--version", action="version", version="%(prog)s " + __version__)
    a = p.parse_args()

    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")

    if not os.path.exists(a.config):
        log.error("Fichier de configuration introuvable : %s", a.config)
        return 2
    ini = configparser.ConfigParser(inline_comment_prefixes=(";", "#"), interpolation=None)
    ini.read(a.config, encoding="utf-8")

    onms = None
    ocfg = ini["opennms"] if ini.has_section("opennms") else {}
    mode = ocfg.get("mode", "rest").strip().lower() if ocfg else "file"
    if mode not in ("rest", "file"):
        log.error("[opennms] mode doit valoir 'rest' ou 'file'")
        return 2
    if not a.dry_run and not a.inventory and mode == "rest":
        o = ocfg
        onms = OpenNMS(o["url"], o["username"], o["password"],
                       verify=as_bool(o.get("verify_tls"), True), cafile=o.get("ca_file"))
        rescan = o.get("rescan_existing", "dbonly")

    rc = 0
    inventory = []  # (section, cluster, hotes, noeud API, records, tag requis)
    for section in ini.sections():
        if not section.startswith("cluster:"):
            continue
        cname = section.split(":", 1)[1]
        if a.only and a.only != cname:
            continue
        c = ini[section]
        req_name = c.get("requisition", f"Proxmox-{cname}")
        if a.init_foreign_source:
            fs = build_foreign_source(req_name, c.get("foreign_source_template") or ocfg.get("foreign_source_template"))
            if a.dry_run or mode != "rest":
                print(fs)
            else:
                try:
                    onms.push_foreign_source(fs)
                    log.info("[%s] foreign source creee/mise a jour", req_name)
                except Exception as e:  # noqa: BLE001
                    log.error("[%s] foreign source : %s", req_name, e)
                    rc = 1
            continue
        try:
            state_file = c.get("state_file") or os.path.join(
                os.path.dirname(os.path.abspath(a.config)), f".proxmox2opennms-{req_name}.state.json")
            try:
                with open(state_file, encoding="utf-8") as f:
                    state = json.load(f)
            except (FileNotFoundError, ValueError):
                state = {}
            meta = state.setdefault("__meta__", {})
            # Points d'entree : noeuds configures, puis noeuds decouverts lors des passages precedents
            hosts = as_list(c["host"])
            if as_bool(c.get("discover_nodes"), True):
                hosts += [h for h in meta.get("api_nodes", []) if h not in hosts]
            api = ProxmoxAPI(hosts, c.get("port", "8006"), c["token_id"], c["token_secret"],
                             verify=as_bool(c.get("verify_tls"), True), cafile=c.get("ca_file"),
                             timeout=float(c.get("timeout", "15")))

            if a.inventory:
                cname, pve_hosts, records = discover(api, c, dict(state), inventory=True)
                inventory.append((cname, section.split(":", 1)[1], pve_hosts, getattr(api, "host", c["host"]), records,
                                  (c.get("require_tag") or "").strip().lower()))
                continue

            discovered = discover(api, c, state)
            xml, count = build_requisition(api, c, req_name, state, discovered=discovered)
            # Memorise les noeuds du cluster pour basculer automatiquement au prochain passage
            meta["api_nodes"] = [h["ip"] for h in discovered[1] if h["ip"]]
            used = getattr(api, "host", None)
            if used and used not in as_list(c["host"]):
                log.warning("[%s] noeud(s) configure(s) %s injoignable(s) : synchronisation faite via %s",
                            req_name, c["host"], used)

            if a.dry_run:
                print(xml)
                continue
            if count == 0 and not as_bool(c.get("allow_empty"), False):
                # Securite : une requisition vide supprimerait tous les noeuds a l'import
                log.error("[%s] 0 noeud : rien n'est ecrit ni pousse (allow_empty=true pour forcer)", req_name)
                rc = 1
                continue

            max_pct = float(c.get("max_removal_pct", "50"))
            if removal_blocked(meta.get("last_count"), count, max_pct) and not a.force:
                log.error("[%s] %d noeuds au lieu de %d au dernier passage (> %.0f %% de baisse) : push bloque. "
                          "Verifiez Proxmox puis relancez avec --force si c'est voulu.",
                          req_name, count, meta["last_count"], max_pct)
                rc = 1
                continue
            meta["last_count"] = count
            meta["last_run"] = datetime.datetime.now().astimezone().isoformat(timespec="seconds")

            out_dir = c.get("output_dir") or (ocfg.get("output_dir") if mode == "file" else None)
            if out_dir:
                os.makedirs(out_dir, exist_ok=True)
                path = os.path.join(out_dir, f"{req_name}.xml")
                tmp = path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    f.write(xml)
                os.replace(tmp, path)  # ecriture atomique : Provisiond ne lit jamais un fichier partiel
                log.info("[%s] requisition ecrite : %s (%d noeuds)", req_name, path, count)

            if mode == "file":
                save_state(state_file, state)
                continue  # Provisiond importe le fichier selon son cron (provisiond-configuration.xml)
            onms.push_requisition(xml)
            save_state(state_file, state)  # etat enregistre seulement si OpenNMS a accepte la requisition
            log.info("[%s] requisition poussee (%d noeuds)", req_name, count)
            if not a.no_import:
                onms.import_requisition(req_name, rescan)
                log.info("[%s] import lance (rescanExisting=%s)", req_name, rescan)
        except urllib.error.HTTPError as e:
            log.error("[%s] HTTP %s sur %s : %s", req_name, e.code, e.url, e.read()[:300])
            rc = 1
        except ProxmoxUnreachable as e:
            log.error("[%s] %s", req_name, e)
            rc = 1
        except Exception as e:  # noqa: BLE001
            log.error("[%s] echec : %s", req_name, e)
            rc = 1

    if a.inventory:
        if a.format == "json":
            print(json.dumps([{"section": sec, "cluster": cn, "api_host": ah, "nodes": hs,
                               "vms": inventory_rows(sec, cn, recs)}
                              for cn, sec, hs, ah, recs, _ in inventory], indent=2, ensure_ascii=False))
        elif a.format == "csv":
            w = csv.DictWriter(sys.stdout, fieldnames=INVENTORY_FIELDS, delimiter=";")
            w.writeheader()
            for cn, sec, _, _, recs, _ in inventory:
                w.writerows(inventory_rows(sec, cn, recs))
        else:
            for cn, sec, hs, ah, recs, tag in inventory:
                sys.stdout.write(render_inventory_table(sec, cn, hs, ah, recs, tag))
    return rc


if __name__ == "__main__":
    sys.exit(main())
