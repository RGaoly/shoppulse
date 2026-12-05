CREATE TABLE merchant_documents (
    id TEXT PRIMARY KEY,
    store_id TEXT NOT NULL REFERENCES stores(store_id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    digest TEXT NOT NULL,
    UNIQUE(store_id, title, digest)
);
CREATE TABLE merchant_document_passages (
    document_id TEXT NOT NULL REFERENCES merchant_documents(id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    content TEXT NOT NULL,
    PRIMARY KEY(document_id, position)
);
