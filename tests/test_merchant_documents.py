import io
from zipfile import ZipFile

import pytest
from fastapi.testclient import TestClient

from backend.core import documents
from backend.core.db import get_connection, migrate_db
from backend.main import app


def word_sample():
    xml = '''<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>
    <w:p><w:r><w:t>合成测试资料</w:t></w:r></w:p><w:tbl>
    <w:tr><w:tc><w:p><w:r><w:t>菜名</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>标价</w:t></w:r></w:p></w:tc></w:tr>
    <w:tr><w:tc><w:p><w:r><w:t>青柚气泡饮</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>37元</w:t></w:r></w:p></w:tc></w:tr>
    </w:tbl></w:body></w:document>'''
    buf = io.BytesIO()
    with ZipFile(buf, 'w') as z:
        z.writestr('word/document.xml', xml.encode())
    return buf.getvalue()


def test_document_preview_consent_search_isolation_and_removal(tmp_path, monkeypatch):
    db_path = str(tmp_path/'docs.sqlite')
    monkeypatch.setenv('SHOPPULSE_DB_PATH', db_path)
    with TestClient(app) as client, TestClient(app) as stranger:
        store = client.post('/api/merchant').json()['store_id']
        base = f'/api/merchant/{store}/documents'
        preview = client.post(base+'/preview', files={'file':('菜单.docx',word_sample())})
        text = preview.json()['text']
        assert '菜名：青柚气泡饮 | 标价：37元' in text
        assert client.get(base).json()['documents'] == []
        doc = {'title':'菜单', 'text':text}
        assert client.post(base,json=doc).status_code == 422
        doc['allow_model_access'] = True
        key = client.post(base,json=doc).json()['id']
        assert client.post(base,json=doc).json()['id'] == key
        assert stranger.get(base).status_code == 403
        assert stranger.delete(base+'/'+key).status_code == 403
        with get_connection(db_path) as conn:
            assert documents.search_documents(conn,store,['气泡'])['passages'][0]['title'] == '菜单'
            assert not documents.search_documents(conn,'sandbox_store',[],key)['passages']
            assert not documents.search_documents(conn,store,['不存在'])['passages']
        assert client.delete(base+'/'+key).is_success
        with get_connection(db_path) as conn:
            assert not documents.search_documents(conn,store,[])['passages']
            migrate_db(conn, target=5)
            migrate_db(conn)
            assert documents.list_documents(conn,store) == []


def test_document_size_invalid_content_and_text():
    with pytest.raises(ValueError,match='10 MB'):
        documents.extract_text('big.txt', b'a' * (documents.MAX_BYTES + 1))
    for filename, content in [('bad.docx', b'bad'), ('notes.pdf', b'body'), ('notes.txt', b'\xff')]:
        with pytest.raises(ValueError):
            documents.extract_text(filename,content)
    assert '[已脱敏]' in documents.extract_text('notes.txt','联系 13912345678'.encode())
