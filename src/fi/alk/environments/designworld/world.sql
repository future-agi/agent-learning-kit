CREATE TABLE IF NOT EXISTS design_tasks (
    task_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    skin TEXT NOT NULL DEFAULT 'figma',
    theme TEXT NOT NULL DEFAULT 'light',
    width INTEGER NOT NULL DEFAULT 1080,
    height INTEGER NOT NULL DEFAULT 1080,
    background TEXT NOT NULL DEFAULT '#ffffff',
    assets_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'open'
);

CREATE TABLE IF NOT EXISTS design_documents (
    task_id TEXT PRIMARY KEY REFERENCES design_tasks(task_id),
    version INTEGER NOT NULL DEFAULT 0,
    document_json TEXT NOT NULL
);
