"""Le script translate-ini-en.py traduit tous les commentaires sans toucher aux valeurs."""
import configparser
import importlib.util
import os
import shutil
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
spec = importlib.util.spec_from_file_location("tr", os.path.join(ROOT, "scripts", "translate-ini-en.py"))
tr = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tr)


def load(path):
    c = configparser.ConfigParser(inline_comment_prefixes=(";", "#"), interpolation=None)
    c.read(path, encoding="utf-8")
    return {s: dict(c[s]) for s in c.sections()}


class TestTraductionIni(unittest.TestCase):

    def test_exemple_francais_entierement_traduit_valeurs_identiques(self):
        src = os.path.join(ROOT, "etc", "proxmox2opennms.ini.example.fr")
        unknown = []
        with open(src, encoding="utf-8") as f:
            out = [tr.translate_line(line, unknown) for line in f]
        self.assertEqual(unknown, [], "commentaire francais sans traduction dans TRANSLATIONS")
        tmp = os.path.join(tempfile.mkdtemp(), "p.ini")
        with open(tmp, "w", encoding="utf-8") as f:
            f.writelines(out)
        self.assertEqual(load(src), load(tmp))

    def test_ligne_avec_secret_et_commentaire(self):
        u = []
        line = "password        = S3cr3t;x   ; utilisateur dedie, roles ROLE_REST + ROLE_PROVISION\n"
        self.assertEqual(tr.translate_line(line, u),
                         "password        = S3cr3t;x   ; dedicated user, roles ROLE_REST + ROLE_PROVISION\n")
        self.assertEqual(tr.mask(line.rstrip()).split("=")[1].split(";")[0].strip(), "********")

    def test_commentaire_inconnu_conserve(self):
        u = []
        self.assertEqual(tr.translate_line("foo = 1 ; mon commentaire perso\n", u), "foo = 1 ; mon commentaire perso\n")
        self.assertEqual(u, ["mon commentaire perso"])

    def test_write_cree_une_sauvegarde(self):
        d = tempfile.mkdtemp()
        p = os.path.join(d, "p.ini")
        shutil.copy(os.path.join(ROOT, "etc", "proxmox2opennms.ini.example.fr"), p)
        import sys
        old = sys.argv
        sys.argv = ["x", p, "--write"]
        try:
            with open(os.devnull, "w") as null:
                so, se = sys.stdout, sys.stderr
                sys.stdout = sys.stderr = null
                try:
                    tr.main()
                finally:
                    sys.stdout, sys.stderr = so, se
        finally:
            sys.argv = old
        self.assertEqual(len([f for f in os.listdir(d) if ".bak-" in f]), 1)
        self.assertIn("(owner opennms, chmod 600)", open(p, encoding="utf-8").read())


if __name__ == "__main__":
    unittest.main()
