from pathlib import Path
from tempfile import TemporaryDirectory
import sqlite3
import unittest
from pmos.jibei_once import reserve,validate_rar
class Pilot(unittest.TestCase):
    def test_spent_file_id_cannot_be_given_to_a_second_menu(self):
        with TemporaryDirectory() as tmp:
            p=Path(tmp); c=sqlite3.connect(':memory:')
            c.executescript("create table work(identity text,status text,error text);create table events(identity text,action text,evidence_json text);insert into work values('a','pending',null),('b','pending',null);")
            reserve(c,p,'a','shared',p)
            with self.assertRaises(FileExistsError): reserve(c,p,'b','shared',p)
            self.assertEqual(list(c.execute('select status from work order by identity')),[('held',),('pending',)])
    def test_error_envelope_is_not_original(self):
        with TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(ValueError,'not_rar'): validate_rar(b'{"status":2}',tmp)
