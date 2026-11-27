"""Actor-owned written work. Text is data; no execution or policy authority."""


def ensure_schema(conn):
    conn.execute('CREATE TABLE IF NOT EXISTS office_dm_events(seq INTEGER PRIMARY KEY AUTOINCREMENT,'
        'message_id TEXT UNIQUE NOT NULL,from_actor_id TEXT NOT NULL,from_generation INTEGER NOT NULL,'
        'to_actor_id TEXT NOT NULL,to_generation INTEGER NOT NULL,created_at REAL NOT NULL,'
        'text TEXT NOT NULL,refs_json TEXT NOT NULL,receipt_id TEXT NOT NULL)')
    conn.execute('CREATE INDEX IF NOT EXISTS office_dm_inbox ON office_dm_events(to_actor_id,to_generation,created_at,seq)')
    conn.execute('CREATE INDEX IF NOT EXISTS office_dm_at ON office_dm_events(created_at,seq)')
    conn.execute('CREATE INDEX IF NOT EXISTS office_dm_pair ON office_dm_events(from_actor_id,to_actor_id,seq)')
    conn.execute('CREATE TABLE IF NOT EXISTS office_task_events(seq INTEGER PRIMARY KEY AUTOINCREMENT,'
        'event_id TEXT UNIQUE NOT NULL,task_id TEXT NOT NULL,actor_id TEXT NOT NULL,generation INTEGER NOT NULL,'
        'status TEXT NOT NULL,title TEXT NOT NULL,note TEXT NOT NULL,created_at REAL NOT NULL,receipt_id TEXT NOT NULL)')
    conn.execute('CREATE INDEX IF NOT EXISTS office_tasks_owner ON office_task_events(actor_id,generation,task_id,seq)')
    conn.execute('CREATE INDEX IF NOT EXISTS office_tasks_history ON office_task_events(task_id,seq)')
    conn.execute('CREATE TABLE IF NOT EXISTS office_task_heads(task_id TEXT PRIMARY KEY,actor_id TEXT NOT NULL,'
        'generation INTEGER NOT NULL,status TEXT NOT NULL,event_id TEXT NOT NULL,title TEXT NOT NULL,updated_at REAL NOT NULL)')
    conn.execute('CREATE INDEX IF NOT EXISTS office_task_head_owner ON office_task_heads(actor_id,generation,status,task_id)')
    conn.execute('CREATE INDEX IF NOT EXISTS office_task_head_cut_status ON office_task_heads(actor_id,generation,status,updated_at DESC,task_id)')
    conn.execute('CREATE INDEX IF NOT EXISTS office_task_head_cut_future ON office_task_heads(actor_id,generation,updated_at DESC,task_id)')
    conn.execute('CREATE TABLE IF NOT EXISTS office_dm_pending(message_id TEXT PRIMARY KEY,to_actor_id TEXT NOT NULL,to_generation INTEGER NOT NULL,created_at REAL NOT NULL,event_seq INTEGER NOT NULL)')
    conn.execute('CREATE INDEX IF NOT EXISTS office_dm_pending_inbox ON office_dm_pending(to_actor_id,to_generation,created_at,event_seq)')
    conn.execute('CREATE TABLE IF NOT EXISTS office_dm_reads(message_id TEXT PRIMARY KEY,actor_id TEXT NOT NULL,'
        'generation INTEGER NOT NULL,turn_id TEXT NOT NULL,read_at REAL NOT NULL)')
    conn.execute('CREATE INDEX IF NOT EXISTS office_dm_reads_turn ON office_dm_reads(turn_id)')
    conn.execute('CREATE TABLE IF NOT EXISTS office_work_contexts(turn_id TEXT PRIMARY KEY,actor_id TEXT NOT NULL,'
        'generation INTEGER NOT NULL,created_at REAL NOT NULL,payload_json TEXT NOT NULL)')
    conn.execute('CREATE INDEX IF NOT EXISTS office_task_at ON office_task_events(created_at,seq)')
    conn.execute('CREATE INDEX IF NOT EXISTS office_dm_read_at ON office_dm_reads(read_at,message_id)')
    conn.execute('CREATE INDEX IF NOT EXISTS office_work_context_at ON office_work_contexts(created_at,turn_id)')
    conn.execute('CREATE TABLE IF NOT EXISTS office_work_retention(table_name TEXT PRIMARY KEY,retained_from REAL,pruned_n INTEGER NOT NULL DEFAULT 0)')
    for table in ('office_dm_events','office_dm_reads','office_task_events','office_work_contexts'):
        conn.execute('INSERT OR IGNORE INTO office_work_retention(table_name) VALUES(?)',(table,))
    for table in ('office_dm_events','office_task_events','office_dm_reads','office_work_contexts'):
        conn.execute('CREATE TRIGGER IF NOT EXISTS '+table+'_no_update BEFORE UPDATE ON '+table+
                     " BEGIN SELECT RAISE(ABORT,'insert_only'); END")
