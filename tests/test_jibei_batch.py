import unittest
from pmos.jibei_batch import approved
class BatchTest(unittest.TestCase):
    def test_only_frozen_unprotected_unconsumed_file_set(self):
        listed=[dict(review='validator_available',sourceHold=None,identity=str(n),fileId='f'+str(n),state='pending',consumed=False) for n in range(24)]
        extra=dict(listed[0],identity='held',sourceHold='unknown')
        self.assertEqual(approved({'items':listed+[extra]}),listed)
        for bad in ({'fileId':'f1'},{'identity':'1'},{'consumed':True},{'state':'held'},{'sourceHold':'unknown'}):
            with self.assertRaises(ValueError):approved({'items':[{**listed[0],**bad},*listed[1:]]})
