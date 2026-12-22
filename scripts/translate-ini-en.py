#!/usr/bin/env python3
"""
Translate the French comments of an existing proxmox2opennms.ini into English.

Only the comments change: sections, keys, values (passwords and tokens included) are kept
byte for byte. Works with every version of the file shipped since v0.1.

  translate-ini-en.py /opt/opennms/etc/proxmox2opennms.ini           # preview (secrets masked)
  translate-ini-en.py /opt/opennms/etc/proxmox2opennms.ini --write   # backup + rewrite in place
"""
import argparse
import datetime
import re
import shutil
import sys

# French comment (as written in the shipped files) -> English
TRANSLATIONS = {
    # headers / full-line comments
    "/opt/opennms/etc/proxmox2opennms.ini   (proprietaire opennms, chmod 600)":
        "/opt/opennms/etc/proxmox2opennms.ini   (owner opennms, chmod 600)",
    "/opt/opennms/etc/proxmox2opennms.ini  (proprietaire opennms, chmod 600)":
        "/opt/opennms/etc/proxmox2opennms.ini  (owner opennms, chmod 600)",
    "proxmox2opennms.ini - a placer dans /etc/proxmox2opennms.ini (chmod 600)":
        "proxmox2opennms.ini - to be placed in /etc/proxmox2opennms.ini (chmod 600)",
    "Configuration de proxmox2opennms - import Proxmox VE -> OpenNMS":
        "proxmox2opennms configuration - Proxmox VE -> OpenNMS import",
    "Import Proxmox VE -> OpenNMS (equivalent du handler vmware://)":
        "Proxmox VE -> OpenNMS import (equivalent of the vmware:// handler)",
    "rest : pousse la requisition via l'API REST et lance l'import (recommande)":
        "rest: push the requisition through the REST API and trigger the import (recommended)",
    "file : ecrit seulement le XML dans output_dir (pour un import gere autrement)":
        "file: only write the XML into output_dir (for an import handled otherwise)",
    "rest = le script pousse la requisition via l'API REST et lance l'import":
        "rest = the script pushes the requisition through the REST API and triggers the import",
    "file = le script ecrit la requisition dans output_dir et Provisiond l'importe":
        "file = the script writes the requisition into output_dir and Provisiond imports it",
    "selon le <cron-schedule> de provisiond-configuration.xml (mode natif)":
        "according to the <cron-schedule> of provisiond-configuration.xml (native mode)",
    "--- utilise seulement en mode rest ---": "--- used in rest mode only ---",
    "Une section [cluster:<nom>] par cluster Proxmox = une requisition OpenNMS":
        "One [cluster:<name>] section per Proxmox cluster = one OpenNMS requisition",
    "--- decouverte (v1.1) ---": "--- discovery (v1.1) ---",
    "--- garde-fous ---": "--- safeguards ---",
    # inline comments
    "roles ROLE_REST + ROLE_PROVISION": "roles ROLE_REST + ROLE_PROVISION",
    "utilisateur dedie, roles ROLE_REST + ROLE_PROVISION": "dedicated user, roles ROLE_REST + ROLE_PROVISION",
    "true | false | dbonly": "true | false | dbonly",
    "true | false | dbonly (dbonly = pas de rescan des noeuds existants)":
        "true | false | dbonly (dbonly = no rescan of existing nodes)",
    "{name} remplace": "{name} is replaced",
    "utilise en mode file": "used in file mode",
    "copie XML locale (optionnel)": "local XML copy (optional)",
    "n'importe quel noeud du cluster": "any node of the cluster",
    "un ou plusieurs noeuds, separes par des virgules": "one or more nodes, comma-separated",
    "memorise les noeuds du cluster et bascule si host ne repond pas":
        "remember the cluster nodes and fail over when host does not answer",
    "secondes par requete avant de passer au noeud suivant": "seconds per request before trying the next node",
    "true + ca_file si le certificat PVE est signe": "true + ca_file if the PVE certificate is CA-signed",
    "location Minion (ex. SITE-DLA) ; vide = Default": "Minion location (e.g. SITE-DLA); empty = Default",
    "ex. EXTERNAL-SERVICES (Minion) ; vide = Default": "e.g. EXTERNAL-SERVICES (Minion); empty = Default",
    "ex. EXTERNAL-SERVICES ; vide = Default": "e.g. EXTERNAL-SERVICES; empty = Default",
    "seules les VM taguees sont importees ; vide = toutes": "only tagged VMs are imported; empty = all",
    'seules les VM taguees "opennms" sont importees ; vide = toutes':
        'only VMs tagged "opennms" are imported; empty = all',
    "importe aussi les hyperviseurs": "also import the hypervisors",
    "ajoute aussi les hyperviseurs PVE": "also add the PVE hypervisors",
    "reseaux autorises pour l'IP primaire ; vide = tous": "networks allowed for the primary IP; empty = all",
    "reseaux de management autorises (IP primaire) ; vide = tous":
        "allowed management networks (primary IP); empty = all",
    "true = toutes les IP retenues (1re = primaire)": "true = keep every IP (first one = primary)",
    "tags Proxmox -> categories OpenNMS": "Proxmox tags -> OpenNMS categories",
    "tags Proxmox -> categories surveillance OpenNMS": "Proxmox tags -> OpenNMS surveillance categories",
    "OS et nom d'hote via le guest agent (repli : type declare dans Proxmox)":
        "OS and host name from the guest agent (fallback: OS type declared in Proxmox)",
    "ajoute la categorie Linux / Windows": "add the Linux / Windows category",
    "tag Proxmox svc-http -> service HTTP declare sur la VM ; vide = desactive":
        "Proxmox tag svc-http -> HTTP service declared on the VM; empty = disabled",
    "ne jamais pousser une requisition vide": "never push an empty requisition",
    "garde-fou : n'efface jamais une requisition par erreur": "safeguard: never wipe a requisition by mistake",
    "bloque si le nb de noeuds baisse de plus de 50 % (0 = desactive)":
        "block if the node count drops by more than 50 % (0 = disabled)",
    "suffixe des node-label si homonymes entre clusters": "node-label suffix when names collide between clusters",
}

SECRET_KEYS = {"password", "token_secret"}
OPTION = re.compile(r"^\s*\[?[A-Za-z0-9_.:-]+\]?\s*(=.*)?$")   # "key = value", "[section]", bare word
SEPARATOR = re.compile(r"^[-=~\s]*$")


def translate_comment(text):
    """English text, or None when unknown. text = comment content without the leading ';'."""
    t = text.strip()
    if t in TRANSLATIONS:
        return text.replace(t, TRANSLATIONS[t])
    return None


def split_inline(line):
    """(code, comment) for 'key = value   ; comment' ; inline comments need whitespace before ';'."""
    m = re.search(r"\s[;#]", line)
    if not m:
        return line, None
    return line[: m.start() + 1], line[m.start() + 1:]


def translate_line(line, unknown):
    raw = line.rstrip("\n")
    nl = line[len(raw):]
    stripped = raw.lstrip()
    if stripped.startswith((";", "#")):
        prefix = raw[: len(raw) - len(stripped)] + stripped[0]
        body = stripped[1:]
        tr = translate_comment(body)
        if tr is not None:
            return prefix + tr + nl
        # commented-out option ("; ca_file = ...  ; comment"): translate its inline comment only
        code, comment = split_inline(body)
        if comment is not None:
            tr = translate_comment(comment[1:])
            if tr is not None:
                return prefix + code + comment[0] + tr + nl
            unknown.append(comment[1:].strip())
        elif not (SEPARATOR.match(body) or OPTION.match(body)):
            unknown.append(body.strip())
        return line
    code, comment = split_inline(raw)
    if comment is None:
        return line
    tr = translate_comment(comment[1:])
    if tr is None:
        unknown.append(comment[1:].strip())
        return line
    return code + comment[0] + tr + nl


def mask(line):
    m = re.match(r"^(\s*)([A-Za-z0-9_]+)(\s*=\s*)(\S+)(.*)$", line)
    if m and m.group(2).lower() in SECRET_KEYS:
        return f"{m.group(1)}{m.group(2)}{m.group(3)}********{m.group(5)}"
    return line


def main():
    p = argparse.ArgumentParser(description="Translate the French comments of proxmox2opennms.ini into English")
    p.add_argument("file")
    p.add_argument("--write", action="store_true", help="back the file up, then rewrite it in place")
    a = p.parse_args()

    with open(a.file, encoding="utf-8") as f:
        lines = f.readlines()
    unknown = []
    out = [translate_line(line, unknown) for line in lines]
    changed = [(i + 1, o, n) for i, (o, n) in enumerate(zip(lines, out)) if o != n]

    for no, old, new in changed:
        print(f"{no:4d} - {mask(old.rstrip())}")
        print(f"     + {mask(new.rstrip())}")
    for u in dict.fromkeys(unknown):
        print(f"not translated (unknown comment, kept as is): {u}", file=sys.stderr)
    print(f"{len(changed)} line(s) translated, {len(set(unknown))} comment(s) left as is.", file=sys.stderr)

    if a.write and changed:
        backup = f"{a.file}.bak-{datetime.datetime.now():%Y%m%d-%H%M%S}"
        shutil.copy2(a.file, backup)          # keeps mode; the original keeps its owner (rewritten in place)
        with open(a.file, "w", encoding="utf-8") as f:
            f.writelines(out)
        print(f"Written. Backup: {backup}", file=sys.stderr)
    elif not a.write and changed:
        print("Preview only: add --write to apply.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
