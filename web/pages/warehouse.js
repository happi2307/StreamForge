/** Read the schema without treating Aurora's idle pause as a missing deployment. */
import { api, SessionError } from '../api.js';
import { pageHeader, panel, table, stateBlock, el, badge, formatNumber, clear } from '../ui.js';

export async function loadWarehouse(onResume, request = api, pause = (ms) => new Promise((resolve) => setTimeout(resolve, ms))) {
  for (let attempt = 0; ; attempt += 1) {
    const data = await request('/api/warehouse');
    const waking = data.state === 'RESUMING' || /\bDatabaseResumingException\b/.test(data.reason || '');
    if (!waking) return data;
    if (attempt === 15) return { state: 'RESUMING' };
    if (attempt === 0) onResume();
    await pause(3_000);
  }
}

export async function render(target) {
  const body = el('div', { 'aria-live': 'polite' });
  target.append(pageHeader(
    'Warehouse',
    'Browse the Aurora PostgreSQL schemas, columns, and audit tables used by the serving layer.',
  ), body);

  async function refresh() {
    const retry = () => el('button', {
      class: 'button button-secondary', type: 'button', text: 'Retry warehouse', onclick: refresh,
    });
    clear(body).append(stateBlock('loading', 'Reading the warehouse schema…'));

    let data;
    try {
      data = await loadWarehouse(() => {
        clear(body).append(stateBlock('loading', 'Aurora is waking from idle. This page will reconnect automatically.'));
      });
    } catch (error) {
      const signedOut = error instanceof SessionError;
      clear(body).append(stateBlock(signedOut ? 'signed-out' : 'error', error.message, signedOut
        ? el('a', { class: 'button button-secondary', href: '#/upload', text: 'Go to sign in' })
        : retry()));
      return;
    }

    clear(body);
    if (data.state === 'RESUMING') {
      body.append(stateBlock('empty', 'Aurora is taking longer than expected to wake. Try again in a moment.', retry()));
      return;
    }
    if (!data.deployed) {
      const unavailable = data.state === 'UNAVAILABLE';
      body.append(stateBlock(unavailable ? 'error' : 'not-deployed', data.reason, unavailable ? retry() : null));
      return;
    }

    const tables = data.tables || [];
    const columns = data.columns || [];
    body.append(panel('Tables', [
      table(
        [
          { key: 'table_schema', label: 'Schema' },
          { key: 'table_name', label: 'Table' },
          { key: 'column_count', label: 'Columns', align: 'right', format: formatNumber },
        ],
        tables,
        'The database is reachable but contains no user tables yet.',
      ),
    ], badge(data.database, 'ok')));

    for (const entry of tables) {
      const owned = columns.filter((c) => c.table_schema === entry.table_schema && c.table_name === entry.table_name);
      if (!owned.length) continue;
      const details = el('details', { class: 'chart-table' });
      details.append(el('summary', { text: `${entry.table_schema}.${entry.table_name}` }));
      details.append(table(
        [
          { key: 'column_name', label: 'Column' },
          { key: 'data_type', label: 'Type' },
          { key: 'is_nullable', label: 'Nullable' },
        ],
        owned,
      ));
      body.append(details);
    }
  }

  await refresh();
}
