// Removes executions of the selected n8n workflow from the SQLite database.
// Older than MAX_AGE_HOURS and stuck waiting ones older than MAX_WAIT_HOURS.
// Configure through environment variables:
//   WORKFLOW_ID      - workflow ID (required)
//   DB_PATH          - path to database.sqlite (default /data/database.sqlite)
//   MAX_AGE_HOURS    - age of regular executions in hours (default 24)
//   MAX_WAIT_HOURS   - age of waiting executions in hours (default 1)
const sqlite3 = require('/usr/local/lib/node_modules/n8n/node_modules/sqlite3');
const db = new sqlite3.Database(process.env.DB_PATH || '/data/database.sqlite');
const WF = process.env.WORKFLOW_ID;
if (!WF) {
  console.error('ERROR: set WORKFLOW_ID');
  process.exit(1);
}
const HOURS = Number(process.env.MAX_AGE_HOURS || 24);
const WAIT_HOURS = Number(process.env.MAX_WAIT_HOURS || 1);
const run = (sql, p = []) => new Promise((res, rej) => db.run(sql, p, (e) => (e ? rej(e) : res())));
const all = (sql, p = []) => new Promise((res, rej) => db.all(sql, p, (e, r) => (e ? rej(e) : res(r))));
(async () => {
  const now = Date.now();
  const cutoffOld = now - HOURS * 3600 * 1000;
  const cutoffWait = now - WAIT_HOURS * 3600 * 1000;
  const rows = await all(
    "SELECT id FROM execution_entity WHERE workflowId = ? AND (startedAt < ? OR (status = 'waiting' AND startedAt < ?))",
    [WF, cutoffOld, cutoffWait]
  );
  for (const r of rows) {
    await run('DELETE FROM execution_data WHERE executionId = ?', [r.id]);
    await run('DELETE FROM execution_entity WHERE id = ?', [r.id]);
  }
  console.log(new Date().toISOString(), 'removed', rows.length);
  db.close();
})().catch((e) => { console.error('ERROR', e.message); process.exit(1); });
