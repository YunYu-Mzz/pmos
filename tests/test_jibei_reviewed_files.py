import io,tempfile,zipfile,unittest
from pmos.adapters.jibei_reviewed_files import candidate,validate
class TestReviewedFiles(unittest.TestCase):
    def test_multi_name_and_placeholder_cannot_be_dispatched(self):
        s=lambda n,i='l'+'a'*32:{'filename':n,'fileId':i}
        self.assertEqual(candidate(s('a.docx;b.docx;'))[0],'multiple_names_one_id')
        self.assertEqual(candidate(s('undefined','l'))[0],'invalid_listing_identity')
        self.assertEqual(candidate(s('a.docx;'))[1],'.docx')
    def test_ofd_references_and_content_required(self):
        def content(ref):
            out=io.BytesIO()
            with zipfile.ZipFile(out,'w') as z:
                x=' xmlns="http://www.ofdspec.org/2016"'
                z.writestr('OFD.xml','<OFD'+x+'><DocBody><DocRoot>D/Document.xml</DocRoot></DocBody></OFD>')
                z.writestr('D/Document.xml','<Document'+x+'><Pages><Page BaseLoc="'+ref+'"/></Pages></Document>')
                z.writestr('D/Page.xml','<Page'+x+'/>')
            return out.getvalue()
        s={'filename':'a.ofd','fileId':'l'+'a'*32}
        self.assertEqual(validate(s,content('Page.xml'),None)['pages'],1)
        with self.assertRaisesRegex(ValueError,'ofd_ref_unsafe'): validate(s,content('../Page.xml'),None)
