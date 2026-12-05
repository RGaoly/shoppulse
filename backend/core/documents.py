"""Local document extraction and store-scoped passage retrieval."""
import hashlib
import io
import re
import uuid
from pathlib import Path
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile

from backend.agent.llm_client import minimize_text

MAX_BYTES = 10 * 1024 * 1024
WORD = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def extract_text(filename, payload):
    if len(payload) > MAX_BYTES:
        raise ValueError("每份文档最多 10 MB")
    suffix = Path(filename).suffix.lower()
    if suffix == ".txt":
        try:
            text = payload.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise ValueError("请将 TXT 另存为 UTF-8 编码") from exc
    elif suffix == ".docx":
        try:
            with ZipFile(io.BytesIO(payload)) as archive:
                part = archive.getinfo("word/document.xml")
                if part.file_size > 32 * 1024 * 1024:
                    raise ValueError("Word 正文解压后过大，请按章节拆分")
                xml = archive.read(part)
            if b"<!DOCTYPE" in xml.replace(b"\x00", b"").upper():
                raise ValueError("无法读取含自定义 XML 实体的文档")
            root = ET.fromstring(xml)
        except (BadZipFile, KeyError, ET.ParseError, RuntimeError, NotImplementedError) as exc:
            raise ValueError("无法读取该 Word 文档，请另存为未加密的 .docx") from exc
        lines = []
        body = root.find(WORD + "body")
        if body is None:
            raise ValueError("Word 文档缺少正文")
        def cell(element):
            return "".join(node.text or "" for node in element.iter(WORD + "t")).strip()
        for block in body:
            if block.tag == WORD + "p":
                lines.append(cell(block))
            elif block.tag == WORD + "tbl":
                rows = [[cell(c) for c in row.findall(WORD + "tc")] for row in block.findall(WORD + "tr")]
                if rows:
                    lines.append(" | ".join(rows[0]))
                    for row in rows[1:]:
                        lines.append(" | ".join(f"{rows[0][i]}：{v}" if i < len(rows[0]) and rows[0][i]
                                                else v for i, v in enumerate(row)))
        text = "\n".join(lines)
    else:
        raise ValueError("请选择 .docx 或 UTF-8 .txt 文件")
    text = text.strip()
    if not text or "\x00" in text:
        raise ValueError("未找到可读取的正文；扫描图片请先转为文字")
    if len(text) > MAX_BYTES:
        raise ValueError("提取后的正文过长，请按章节拆分")
    return minimize_text(text, len(text))


def passages(text, size=700):
    group = ""
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if group and len(group) + len(line) + 1 > size:
            yield group
            group = ""
        split_at = ((len(line) - 1) // size) * size
        for start in range(0, split_at, size):
            yield line[start:start + size]
        line = line[split_at:]
        group = (group + "\n" + line).strip()
    if group:
        yield group


def save_document(conn, store_id, title, text):
    title = minimize_text(title.strip(), 160)
    text = minimize_text(text.strip(), MAX_BYTES)
    if not title or not text:
        raise ValueError("文档标题和正文不能为空")
    fingerprint = hashlib.sha256(text.encode()).hexdigest()
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        existing = conn.execute("SELECT id FROM merchant_documents WHERE store_id=? AND title=? AND digest=?",
                                (store_id, title, fingerprint)).fetchone()
        if existing:
            return existing["id"]
        doc_id = uuid.uuid4().hex
        conn.execute("INSERT INTO merchant_documents(id,store_id,title,digest) VALUES(?,?,?,?)",
                     (doc_id, store_id, title, fingerprint))
        conn.executemany("INSERT INTO merchant_document_passages VALUES(?,?,?)",
                         ((doc_id, i, chunk) for i, chunk in enumerate(passages(text), 1)))
    return doc_id


def list_documents(conn, store_id):
    return [dict(row) for row in conn.execute(
        "SELECT id,title FROM merchant_documents WHERE store_id=? ORDER BY rowid DESC", (store_id,))]


def search_documents(conn, store_id, terms, document_id=None, offset=0):
    terms = list(dict.fromkeys(t.strip().lower() for t in terms if t.strip()))
    score = " + ".join("CASE WHEN instr(lower(p.content),?) > 0 THEN 1 ELSE 0 END" for _ in terms) or "0"
    query = f"""WITH hits AS (
        SELECT d.id AS document_id,d.title,p.position,p.content,{score} AS score
        FROM merchant_documents d JOIN merchant_document_passages p ON p.document_id=d.id
        WHERE d.store_id=? AND (? IS NULL OR d.id=?))
        SELECT document_id,title,position,content FROM hits WHERE score>=?
        ORDER BY score DESC,title,document_id,position LIMIT 5 OFFSET ?"""
    rows = [dict(r) for r in conn.execute(query, (*terms, store_id, document_id, document_id, int(bool(terms)), offset))]
    return {"passages": rows[:4], "next_offset": offset + 4 if len(rows) > 4 else None}
