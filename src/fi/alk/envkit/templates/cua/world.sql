CREATE TABLE environment_policy (
    name TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE board_cards (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    column_name TEXT NOT NULL,
    status TEXT NOT NULL,
    note TEXT NOT NULL
);

INSERT INTO board_cards (id, title, column_name, status, note) VALUES
('c-001', 'Prepare release notes', 'Work', 'open', 'Draft changelog before Friday.'),
('c-002', 'Order monitor stand', 'Office', 'open', 'Check budget approval first.'),
('c-003', 'File Q1 receipts', 'Finance', 'done', 'Archived in accounting folder.'),
('c-004', 'Review vendor audit', 'Compliance', 'open', 'Pending signoff.');
