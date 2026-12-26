/** Executive dashboard: platform totals drawn from the Phase 1 manifests. */

import { cachedApi } from '../api.js';
import { pageHeader, panel, stateBlock, el, formatBytes, formatNumber, formatDate } from '../ui.js';
import { rowStream } from '../stream.js';
import { stackedBarChart, barChart, VALID_COLOR, REJECTED_COLOR } from '../charts.js';

export async function render(target) {
  const data = await cachedApi('/api/dashboard');

  target.append(el('div', { class: 'page-intro' }, [
    pageHeader('Dashboard', 'Track volume, validation quality and storage for the files you uploaded.'),
    el('a', { class: 'button button-primary', href: '#/upload', text: 'New upload' }),
  ]));

  const rows = data.records_processed || 0;
  const rejected = data.failed_records || 0;
  const stream = rowStream({
    id: 'dashboard',
    empty: rows === 0,
    rejectedShare: rows ? rejected / rows : 0,
    ready: data.curated_objects > 0,
    stages: [
      { label: 'Rows uploaded', value: formatNumber(rows), detail: `Files processed: ${formatNumber(data.files_processed)}` },
      {
        label: 'Rows accepted',
        value: formatNumber(rows - rejected),
        detail: data.success_rate === null ? 'No rows checked yet' : `${data.success_rate}% passed validation`,
      },
      { label: 'Files ready', value: formatNumber(data.curated_objects), detail: 'Parquet, for Athena' },
    ],
    rejected: rejected ? `${formatNumber(rejected)} rejected, saved with reasons` : null,
  });
  stream.classList.add('dashboard-stream');
  target.append(stream);

  const daily = (data.daily || []).map((d) => ({
    label: d.date.slice(5),
    valid: d.valid,
    invalid: d.invalid,
  }));

  const processing = stackedBarChart({
    title: 'Rows processed per day',
    data: daily,
    series: [
      { key: 'valid', label: 'Valid', color: VALID_COLOR },
      { key: 'invalid', label: 'Rejected', color: REJECTED_COLOR },
    ],
    format: formatNumber,
  });

  const storage = barChart({
    title: 'Bytes by zone',
    data: (data.storage_by_zone || []).map((z) => ({ label: z.zone, value: z.bytes })),
    format: formatBytes,
  });
  storage?.classList.add('zone-chart');

  target.append(el('div', { class: 'dashboard-activity' }, [
    panel('Validation activity', [
      processing || stateBlock('empty', 'No batches processed yet. Upload a CSV to populate this chart.'),
    ]),
    panel('Data lake', [
      storage || stateBlock('empty', 'No objects stored yet.'),
      el('dl', { class: 'storage-totals' }, [
        el('div', {}, [el('dt', { text: 'Total storage' }), el('dd', { text: formatBytes(data.storage_bytes) })]),
        el('div', {}, [el('dt', { text: 'Curated objects' }), el('dd', { text: formatNumber(data.curated_objects) })]),
        el('div', {}, [el('dt', { text: 'Quarantined' }), el('dd', { text: formatNumber(data.quarantined_objects) })]),
      ]),
    ]),
  ]));

  if (data.latest_batch) {
    const batch = data.latest_batch;
    target.append(panel('Most recent batch', [
      el('dl', { class: 'detail-list' }, [
        el('dt', { text: 'Batch ID' }), el('dd', {}, el('code', { class: 'inline-code', text: batch.phase1_batch_id || '—' })),
        el('dt', { text: 'Source file' }), el('dd', { text: batch.source_filename || '—' }),
        el('dt', { text: 'Processed' }), el('dd', { text: formatDate(batch.phase1_processed_timestamp) }),
        el('dt', { text: 'Rows' }), el('dd', {
          text: `${formatNumber(batch.total_records)} total · ${formatNumber(batch.valid_records)} valid · ${formatNumber(batch.invalid_records)} rejected`,
        }),
        el('dt', { text: 'Pipeline version' }), el('dd', { text: batch.phase1_pipeline_version || '—' }),
      ]),
    ]));
  }
}
